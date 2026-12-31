"""客向けの API。docs の openapi.yaml と同じ形にする。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from functools import lru_cache
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from .config import Tenant, get_settings, get_tenant
from .knowledge import KnowledgeBase, KnowledgeCache, KnowledgeItem, load_bundled, merge_answers
from .llm import Candidate, FakeLLM, GeminiDeveloperLLM, HedgedLLM, gemini_client
from .service import DialogueService, GuardError
from .store import MemoryStore, ResilientStore, Store, SupabaseStore

router = APIRouter(prefix="/api/v1")


class SessionRequest(BaseModel):
    language: str | None = None


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    language: str | None = None


class FeedbackRequest(BaseModel):
    turn_id: str
    resolved: bool


@lru_cache
def _store():
    s = get_settings()
    if not s.use_supabase:
        return MemoryStore()
    return ResilientStore(SupabaseStore(s.supabase_url, s.supabase_service_role_key), MemoryStore())


_services: dict[str, DialogueService] = {}


def bundled_knowledge(tenant_id: str) -> KnowledgeBase:
    links = [KnowledgeItem(**r) for r in get_tenant(tenant_id).config.get("link_knowledge", [])]
    kb = load_bundled(tenant_id)
    return KnowledgeBase(kb.items + links, version=kb.version)


def _knowledge_loader(tenant_id: str, store: Store | None = None):
    answers: list[dict[str, Any]] = []

    def load() -> KnowledgeBase:
        nonlocal answers
        fresh = store.fetch_answers(tenant_id) if store else None
        # DB が止まっている間は、最後に読めた答えを使い続ける
        answers = answers if fresh is None else fresh
        return merge_answers(bundled_knowledge(tenant_id), answers)

    return load


def _llm(cfg: dict[str, Any], api_key: str) -> HedgedLLM:
    client = gemini_client(api_key)
    return HedgedLLM([
        Candidate(GeminiDeveloperLLM(client, m["model"], m.get("thinking_level"), m.get("temperature"), cfg["max_output_tokens"]),
                  hedge_seconds=m.get("hedge_seconds", 2.5))
        for m in cfg["models"]
    ])


def service_for(tenant_id: str) -> DialogueService:
    if tenant_id not in _services:
        try:
            tenant = get_tenant(tenant_id)
        except KeyError:
            raise HTTPException(404, detail={"code": "not_found", "message": "店がありません"})
        s = get_settings()
        cache = KnowledgeCache(_knowledge_loader(tenant_id, _store()))
        llm = _llm(tenant.config["llm"], s.gemini_api_key) if s.use_real_llm else FakeLLM(cache.get)
        _services[tenant_id] = DialogueService(tenant, _store(), llm, cache, s.session_secret)
    return _services[tenant_id]


def _first_csv(value: str | None) -> str:
    if not value:
        return ""
    for part in value.split(","):
        s = part.strip()
        if s:
            return s
    return ""


def _last_csv(value: str | None) -> str:
    if not value:
        return ""
    for part in reversed(value.split(",")):
        s = part.strip()
        if s:
            return s
    return ""


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else "unknown"
    if os.environ.get("VERCEL"):
        return (
            _first_csv(request.headers.get("x-vercel-forwarded-for"))
            or (request.headers.get("x-real-ip") or "").strip()
            or _last_csv(request.headers.get("x-forwarded-for"))
            or host
        )
    if get_settings().trust_proxy_headers:
        return (
            (request.headers.get("x-real-ip") or "").strip()
            or _last_csv(request.headers.get("x-forwarded-for"))
            or host
        )
    return host


def error(e: GuardError) -> JSONResponse:
    return JSONResponse({"code": e.code, "message": e.message}, status_code=e.status)


def screen_config(t: Tenant, mode: str) -> dict[str, Any]:
    c = t.copy
    return {
        "shop_name": t.config["shop_name"],
        "character_name": t.persona["character_name"],
        "languages": t.languages,
        "features": t.config["features"],
        "greeting_title": c.get("greeting_title", {}),
        "greeting": c.get("greeting", {}),
        "quick_questions": c.get("quick_questions", {}),
        "sfx": c.get("sfx", {}),
        "fallback_intro": c.get("fallback_intro", {}),
        "fallback_steps": c.get("fallback_steps", {}),
        "links": t.config.get("links", {}),
        "theme": t.theme,
        "mode": mode,
    }


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


@router.get("/t/{tenant_id}/health")
async def health(tenant_id: str):
    """会話に要る部品の状態。DB が止まっても会話は続くので、監視はここを見る。"""
    svc = service_for(tenant_id)
    now_m = time.monotonic()
    last_ping = getattr(svc, "_health_ping_at", None)
    if last_ping is None or now_m - last_ping >= 10.0:
        svc._health_ping_at = now_m
        try:
            await svc.store.daily_cost(tenant_id, "2000-01-01")
        except Exception:  # noqa: BLE001
            pass
    memory_only = isinstance(svc.store, MemoryStore)
    kb = await asyncio.to_thread(svc.knowledge.get)
    return {"llm": svc.llm.name, "knowledge": len(kb.items),
            "store": "memory" if memory_only or svc.store.degraded else "db"}


@router.get("/t/{tenant_id}/config")
async def tenant_config(tenant_id: str):
    """画面の設定だけを返す。セッションを作る前と、縮退画面で使う。"""
    svc = service_for(tenant_id)
    return screen_config(svc.tenant, svc.llm.name)


@router.post("/t/{tenant_id}/sessions")
async def create_session(tenant_id: str, body: SessionRequest, request: Request):
    svc = service_for(tenant_id)
    try:
        # 最初の質問を待たせないよう、知識もここで読んでおく
        s, _ = await asyncio.gather(svc.create_session(client_ip(request), body.language),
                                    asyncio.to_thread(svc.knowledge.get))
    except GuardError as e:
        return error(e)
    return s | {"tenant": screen_config(svc.tenant, svc.llm.name)}


@router.post("/t/{tenant_id}/chat")
async def chat(tenant_id: str, body: ChatRequest, request: Request, x_session_id: str = Header(...)):
    svc = service_for(tenant_id)
    try:
        session = await svc.precheck(x_session_id, client_ip(request), body.message)
    except GuardError as e:
        return error(e)

    async def events():
        async for ev in svc.chat(session, body.message, body.language):
            yield f"event: {ev.name}\ndata: {json.dumps(ev.data, ensure_ascii=False)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache, no-store, private", "X-Accel-Buffering": "no"})


@router.post("/t/{tenant_id}/feedback", status_code=204)
async def feedback(tenant_id: str, body: FeedbackRequest, request: Request, x_session_id: str = Header(...)):
    svc = service_for(tenant_id)
    try:
        await svc.feedback(x_session_id, body.turn_id, body.resolved, client_ip(request))
    except GuardError as e:
        return error(e)
    return Response(status_code=204)
