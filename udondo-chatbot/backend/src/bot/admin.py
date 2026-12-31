"""店の人が使う管理画面の API。届いた質問を選び、答えを書いて、ボットの知識に加える。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import time
import unicodedata
import uuid
from typing import Any, Awaitable, Literal, TypeVar
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from .api import bundled_knowledge, client_ip, service_for
from .config import get_settings, get_tenant
from .knowledge import merge_answers
from .service import DialogueService, GuardError, normalize_question, now
from .store import ANSWER_SOURCE, ResilientStore, Store

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/t/{tenant_id}/admin")

COOKIE = "udondo_admin"
LOGIN_DAYS = 30
MIN_PASSWORD = 12
LOGIN_PER_MINUTE = 5
# 全員の合計。小さくすると、他人のいたずらで店の人が入れなくなる
LOGIN_PER_HOUR = 300
PREVIEW_PER_MINUTE = 10
DB_TIMEOUT = 8.0
MAX_ROWS = 500
MAX_GROUPS = 100

T = TypeVar("T")


class LoginRequest(BaseModel):
    password: str = Field(max_length=200)


class StatusRequest(BaseModel):
    status: Literal["open", "dismissed"]


class AnswerRequest(BaseModel):
    # 画面が決めた ID。通信が切れて送り直しても、同じ答えが2つにならない
    id: uuid.UUID
    question: str = Field(min_length=1, max_length=200)
    answer: str = Field(min_length=1, max_length=600)
    replaces: str | None = None
    inbox_keys: list[str] = Field(default_factory=list, max_length=MAX_GROUPS)


class ActiveRequest(BaseModel):
    active: bool


class PreviewRequest(BaseModel):
    ask: str = Field(min_length=1, max_length=200)
    question: str = Field(default="", max_length=200)
    answer: str = Field(default="", max_length=600)
    id: uuid.UUID | None = None
    replaces: str | None = None


def fail(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


# --- ログイン ---

def hash_password(password: str, salt: bytes) -> str:
    digest = hashlib.scrypt(password.strip().encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"{salt.hex()}${digest.hex()}"


def _stored_hash(tenant_id: str) -> str:
    return (get_tenant(tenant_id).config.get("admin") or {}).get("password_hash", "")


def _matches(tenant_id: str, password: str) -> bool:
    if expected := get_settings().admin_password.strip():
        return hmac.compare_digest(password.strip().encode(), expected.encode())
    stored = _stored_hash(tenant_id)
    salt_hex, sep, _ = stored.partition("$")
    if not sep:
        return False
    try:
        salt = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    return hmac.compare_digest(hash_password(password, salt), stored)


def _sign(tenant_id: str, expires: int) -> str:
    s = get_settings()
    # 合言葉を混ぜるので、合言葉を変えると前のログインはすべて切れる
    key = f"{s.session_secret}|{s.admin_password.strip() or _stored_hash(tenant_id)}".encode()
    return hmac.new(key, f"admin.{tenant_id}.{expires}".encode(), hashlib.sha256).hexdigest()


def _enabled(tenant_id: str) -> bool:
    password = get_settings().admin_password.strip()
    return len(password) >= MIN_PASSWORD if password else bool(_stored_hash(tenant_id))


def _check_same_origin(request: Request) -> None:
    if sec_fetch := request.headers.get("sec-fetch-site"):
        if sec_fetch.strip().lower() not in ("same-origin", "none"):
            raise fail(403, "forbidden", "不正な送信元です")
    if origin := request.headers.get("origin"):
        origin_s = origin.strip()
        parsed = urlparse(origin_s)
        expected = (request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc).split(",")[0].strip().lower()
        if (
            origin_s.lower() == "null"
            or parsed.scheme not in ("http", "https")
            or not parsed.netloc
            or parsed.netloc.lower() != expected
        ):
            raise fail(403, "forbidden", "不正な送信元です")


def require_admin(tenant_id: str, request: Request) -> DialogueService:
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        _check_same_origin(request)
    svc = service_for(tenant_id)
    expires, _, sig = request.cookies.get(COOKIE, "").partition(".")
    valid = _enabled(tenant_id) and expires.isascii() and expires.isdigit() and int(expires) > time.time() \
        and hmac.compare_digest(sig.encode(), _sign(tenant_id, int(expires)).encode())
    if not valid:
        raise fail(401, "unauthorized", "ログインしてください")
    return svc


@router.post("/login", status_code=204, dependencies=[Depends(_check_same_origin)])
async def login(tenant_id: str, body: LoginRequest, request: Request):
    svc = service_for(tenant_id)
    if not _enabled(tenant_id):
        raise fail(503, "admin_disabled", f"管理画面の合言葉がまだ設定されていません。ADMIN_PASSWORD に{MIN_PASSWORD}文字以上を入れてください")
    ip, t = svc.ip_hash(client_ip(request)), now()
    minute, hour = await asyncio.gather(
        svc.store.hit(tenant_id, f"admin-login:{ip}:{t:%Y%m%d%H%M}"),
        svc.store.hit(tenant_id, f"admin-login-all:{t:%Y%m%d%H}"))
    if minute > LOGIN_PER_MINUTE or hour > LOGIN_PER_HOUR:
        raise fail(429, "rate_limited", "試した回数が多すぎます。少し時間をおいてください")
    if not await asyncio.to_thread(_matches, tenant_id, body.password):
        raise fail(401, "wrong_password", "合言葉が違います")
    expires = int(time.time()) + LOGIN_DAYS * 86400
    res = Response(status_code=204)
    res.set_cookie(COOKIE, f"{expires}.{_sign(tenant_id, expires)}", max_age=LOGIN_DAYS * 86400, httponly=True,
                   secure=_is_https(request), samesite="strict", path=f"/api/v1/t/{tenant_id}/admin")
    return res


@router.post("/logout", status_code=204, dependencies=[Depends(_check_same_origin)])
async def logout(tenant_id: str, request: Request):
    res = Response(status_code=204)
    res.delete_cookie(COOKIE, path=f"/api/v1/t/{tenant_id}/admin", httponly=True,
                      secure=_is_https(request), samesite="strict")
    return res


def _is_https(request: Request) -> bool:
    return (
        bool(os.environ.get("VERCEL"))
        or request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower() == "https"
    )


# --- 保存先 ---

def _db(svc: DialogueService) -> Store:
    """管理画面は DB に直に書く。メモリに逃がすと、保存できたように見えて消えるため。"""
    return svc.store.primary if isinstance(svc.store, ResilientStore) else svc.store


async def _run(work: Awaitable[T]) -> T:
    try:
        return await asyncio.wait_for(work, DB_TIMEOUT)
    except Exception as e:
        log.error("管理画面の DB の処理に失敗: %s %s", type(e).__name__, e)
        raise fail(503, "db_error", "データベースにつながりません。保存されていないかもしれないので、少し待ってからもう一度試してください") from e


async def _answers(svc: DialogueService) -> list[dict[str, Any]]:
    return await _run(asyncio.to_thread(_db(svc).fetch_answers, svc.tenant.id)) or []


# --- 届いた質問 ---

def group_key(question: str) -> str:
    """表記が少し違うだけの質問を1つにまとめる。"""
    return hashlib.sha256(normalize_question(unicodedata.normalize("NFKC", question)).encode()).hexdigest()[:16]


@router.get("/inbox")
async def inbox(status: Literal["open", "dismissed", "answered"] = "open", svc: DialogueService = Depends(require_admin)):
    db = _db(svc)
    rows = await _run(db.list_unanswered(svc.tenant.id, status, MAX_ROWS))
    groups: dict[str, dict[str, Any]] = {}
    latest_turn: dict[str, str] = {}
    for r in rows:  # 新しい順に並んでいる
        if not r["question_masked"].strip():
            continue
        key = group_key(r["question_masked"])
        g = groups.setdefault(key, {"key": key, "question": r["question_masked"], "count": 0, "last_at": r["created_at"],
                                    "reasons": [], "reply": "", "sources": []})
        g["count"] += 1
        latest_turn.setdefault(key, r["turn_id"])
        if r["reason"] not in g["reasons"]:
            g["reasons"].append(r["reason"])
    shown = list(groups.values())[:MAX_GROUPS]
    turns = await _run(db.turns_by_id(svc.tenant.id, [latest_turn[g["key"]] for g in shown])) if shown else []
    by_id = {t["id"]: t for t in turns}
    kb = await asyncio.to_thread(svc.knowledge.get)
    for g in shown:
        turn = by_id.get(latest_turn[g["key"]])
        if turn:
            g["reply"] = turn["bot_text"]
            g["sources"] = [k for k in turn.get("refs") or [] if k in kb.by_id]
    return {"groups": shown}


async def _set_status(svc: DialogueService, keys: set[str], before: list[str], after: str) -> int:
    db = _db(svc)
    found = await asyncio.gather(*(_run(db.list_unanswered(svc.tenant.id, s, MAX_ROWS)) for s in before))
    ids = [r["id"] for rows in found for r in rows if group_key(r["question_masked"]) in keys]
    if ids:
        await _run(db.set_unanswered_status(svc.tenant.id, ids, after))
    return len(ids)


@router.post("/inbox/{key}/status", dependencies=[Depends(_check_same_origin)])
async def set_status(key: str, body: StatusRequest, svc: DialogueService = Depends(require_admin)):
    before = ["open"] if body.status == "dismissed" else ["dismissed", "answered"]
    return {"changed": await _set_status(svc, {key}, before, body.status)}


# --- 知識 ---

def _clean(text: str) -> str:
    # プロンプトの区切りと紛れる記号を全角にする
    return text.strip().replace("<", "＜").replace(">", "＞")


@router.get("/knowledge")
async def knowledge(svc: DialogueService = Depends(require_admin)):
    rows = await _answers(svc)
    edits = {r["metadata"]["replaces"]: r for r in rows if r["metadata"].get("replaces") and r["is_active"]}
    base = [k for k in bundled_knowledge(svc.tenant.id).items if k.category != "link"]
    items = [{"id": r["id"], "question": r["title"], "answer": r["content"], "kind": "added",
              "active": r["is_active"], "updated_at": r["updated_at"]}
             for r in reversed(rows) if not r["metadata"].get("replaces")]
    for k in base:
        edit = edits.get(k.id)
        items.append({"id": k.id, "question": edit["title"] if edit else k.question,
                      "answer": edit["content"] if edit else k.answer, "kind": "edited" if edit else "base",
                      "active": True, "updated_at": edit["updated_at"] if edit else None})
    return {"items": items}


def _edit_id(tenant_id: str, target: str) -> str:
    """元からある知識を直した行の ID。1つの知識に、直した行は1つだけにする。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{tenant_id}/{target}"))


@router.post("/knowledge", dependencies=[Depends(_check_same_origin)])
async def save(body: AnswerRequest, svc: DialogueService = Depends(require_admin)):
    tenant = svc.tenant.id
    question, answer = " ".join(_clean(body.question).split()), _clean(body.answer)
    if not question or not answer:
        raise fail(400, "invalid_input", "質問と答えの両方を書いてください")
    if body.replaces and body.replaces not in bundled_knowledge(tenant).by_id:
        raise fail(404, "not_found", "直す知識が見つかりません")
    row_id = _edit_id(tenant, body.replaces) if body.replaces else str(body.id)
    is_new = row_id not in {r["id"] for r in await _answers(svc)}
    meta = {"source": ANSWER_SOURCE, "tenant_id": tenant} | ({"replaces": body.replaces} if body.replaces else {})
    row = {"id": row_id, "title": question, "content": answer, "category": "about", "is_active": True,
           "metadata": meta, "updated_at": now()} | ({"created_at": now()} if is_new else {})
    await _run(_db(svc).save_answer(row, is_new))
    svc.knowledge.clear()
    closed = await _set_status(svc, set(body.inbox_keys), ["open", "dismissed"], "answered") if body.inbox_keys else 0
    return {"id": row_id, "closed": closed}


@router.post("/knowledge/{item_id}/active", dependencies=[Depends(_check_same_origin)])
async def set_active(item_id: str, body: ActiveRequest, svc: DialogueService = Depends(require_admin)):
    """足した答えを止める、また使う。元からある知識の ID なら、直した文をやめて元の文に戻す。"""
    rows = {r["id"]: r for r in await _answers(svc)}
    row = rows.get(item_id) or rows.get(_edit_id(svc.tenant.id, item_id))
    if not row:
        raise fail(404, "not_found", "知識が見つかりません")
    await _run(_db(svc).save_answer({"id": row["id"], "is_active": body.active, "updated_at": now()}, False))
    svc.knowledge.clear()
    return {"id": item_id, "active": body.active}


@router.post("/preview", dependencies=[Depends(_check_same_origin)])
async def preview(body: PreviewRequest, svc: DialogueService = Depends(require_admin)):
    """保存する前に、ウドンドがどう答えるかを試す。"""
    tenant = svc.tenant.id
    if await svc.store.hit(tenant, f"admin-preview:{now():%Y%m%d%H%M}") > PREVIEW_PER_MINUTE:
        raise fail(429, "rate_limited", "続けて試しすぎました。1分ほど待ってください")
    rows = await _answers(svc)
    if body.question.strip() and body.answer.strip():
        row_id = _edit_id(tenant, body.replaces) if body.replaces else str(body.id or uuid.uuid4())
        meta = {"replaces": body.replaces} if body.replaces else {}
        rows = [r for r in rows if r["id"] != row_id]
        rows.append({"id": row_id, "title": _clean(body.question), "content": _clean(body.answer), "is_active": True, "metadata": meta})
    try:
        return await svc.preview(merge_answers(bundled_knowledge(tenant), rows), body.ask)
    except GuardError as e:
        raise fail(e.status, e.code, e.message) from e
