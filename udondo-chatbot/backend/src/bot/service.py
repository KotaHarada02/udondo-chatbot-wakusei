"""1ターンの処理。上限の確認、緊急時の判定、生成、記録をまとめる。"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, AsyncIterator

from .config import Tenant
from .knowledge import KnowledgeBase, KnowledgeCache
from .llm import FakeLLM, LLMProvider, Usage
from .meta import Meta, MetaSplitter
from .prompt import answer_language, build_contents, build_system_prompt, looks_leaked
from .safety import SafetyRouter, clean_input, mask_pii
from .store import Store

JST = timezone(timedelta(hours=9))
log = logging.getLogger(__name__)

# 有料枠で呼んだ場合の単価。無料枠でも、見積もりとの突き合わせのために記録する
# 出典 https://aistudio.google.com/docs/pricing 確認日 2026-12-31
PRICES_USD_PER_1M = {
    "gemini-3.5-flash-lite": {"input": 0.30, "cached": 0.03, "output": 2.50},
    "gemini-4-helium": {"input": 1.50, "cached": 0.075, "output": 7.50},
    "gemini-3.1-flash-lite": {"input": 0.25, "cached": 0.025, "output": 1.50},
    "gemini-3-flash-preview": {"input": 0.50, "cached": 0.05, "output": 3.00},
    "fake": {"input": 0.0, "cached": 0.0, "output": 0.0},
}


def cost_usd(u: Usage) -> float:
    p = PRICES_USD_PER_1M.get(u.model, PRICES_USD_PER_1M["gemini-3.5-flash-lite"])
    fresh = max(u.input_tokens - u.cached_tokens, 0)
    return (fresh * p["input"] + u.cached_tokens * p["cached"] + (u.output_tokens + u.thinking_tokens) * p["output"]) / 1e6


def now() -> datetime:
    return datetime.now(JST)


def today() -> str:
    return now().date().isoformat()


class GuardError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


@dataclass
class Event:
    name: str
    data: dict[str, Any]


@dataclass
class CachedAnswer:
    meta: Meta
    text: str
    at: float = field(default_factory=time.monotonic)


class DialogueService:
    CACHE_SECONDS = 6 * 3600
    CACHE_SIZE = 300
    TOKEN_MAX_AGE = timedelta(hours=12)

    def __init__(self, tenant: Tenant, store: Store, llm: LLMProvider, knowledge: KnowledgeCache, salt: str,
                 llm_timeout: float = 20.0):
        self.tenant = tenant
        self.store = store
        self.llm = llm
        self.knowledge = knowledge
        self.safety = SafetyRouter(tenant)
        self.salt = salt
        self.llm_timeout = llm_timeout
        self.usd_jpy = float(tenant.config.get("usd_jpy", 158.73))
        # 無料枠では実際の請求がないので、費用の上限で会話を止めない
        self.paid = tenant.config["llm"].get("billing", "paid") == "paid"
        self._answers: dict[tuple[str, str, str], CachedAnswer] = {}
        self._in_flight: set[str] = set()
        self._quick = {normalize_question(q) for qs in tenant.copy.get("quick_questions", {}).values() for q in qs}

    def ip_hash(self, ip: str) -> str:
        return hashlib.sha256((self.salt + ip).encode()).hexdigest()[:24]

    async def create_session(self, ip: str, language: str | None) -> dict[str, Any]:
        await self._rate_limit(ip)
        lang = language if language in self.tenant.languages else self.tenant.config.get("default_language", "ja")
        t = now()
        sid = self._sign(f"{int(t.timestamp())}.{secrets.token_urlsafe(12)}.{lang}")
        await self.store.create_session(self._new_session(sid, lang, ip, t))
        idle = self.tenant.limits["session_idle_minutes"]
        return {"session_id": sid, "expires_at": (t + timedelta(minutes=idle)).isoformat(),
                "remaining_turns": self.tenant.limits["session_turns"], "language": lang}

    def _new_session(self, sid: str, lang: str, ip: str, t: datetime) -> dict[str, Any]:
        return {"id": sid, "tenant_id": self.tenant.id, "created_at": t, "last_active_at": t,
                "language": lang, "turn_count": 0, "ip_hash": self.ip_hash(ip)}

    def _sign(self, payload: str) -> str:
        sig = hmac.new(self.salt.encode(), f"{self.tenant.id}.{payload}".encode(), hashlib.sha256).hexdigest()[:32]
        return f"{payload}.{sig}"

    async def _restore_session(self, session_id: str, ip: str) -> dict[str, Any] | None:
        """保存先に行がなくても、署名が正しければ続ける。サーバーが入れ替わったときや DB の障害時に使う。"""
        payload, _, _ = session_id.rpartition(".")
        if not payload or not hmac.compare_digest(self._sign(payload).encode(), session_id.encode()):
            return None
        try:
            issued, _, lang = payload.split(".")
            issued_dt = datetime.fromtimestamp(int(issued), JST)
        except ValueError:
            return None
        if now() - issued_dt > self.TOKEN_MAX_AGE:
            return None
        row = self._new_session(session_id, lang, ip, now())
        await self.store.create_session(row)
        return row

    async def _rate_limit(self, ip: str) -> None:
        key = f"ip:{self.ip_hash(ip)}:{now().strftime('%Y%m%d%H%M')}"
        if await self.store.hit(self.tenant.id, key) > self.tenant.limits["ip_per_minute"]:
            raise GuardError(429, "rate_limited", "少し時間をおいてからもう一度試してください")

    async def _load_session(self, session_id: str, ip: str = "") -> dict[str, Any]:
        s = await self.store.get_session(self.tenant.id, session_id) or await self._restore_session(session_id, ip)
        if not s:
            raise GuardError(401, "unauthorized", "セッションがありません")
        last = s["last_active_at"]
        if isinstance(last, str):
            last = datetime.fromisoformat(last)
        if now() - last > timedelta(minutes=self.tenant.limits["session_idle_minutes"]):
            raise GuardError(401, "unauthorized", "セッションの期限が切れました")
        return s

    async def precheck(self, session_id: str, ip: str, message: str) -> dict[str, Any]:
        """SSE を始める前に確かめる。失敗は状態コードで返す。"""
        if not message.strip():
            raise GuardError(400, "invalid_input", "質問が空です")
        if len(message) > self.tenant.limits["question_chars"]:
            raise GuardError(400, "invalid_input", "質問が長すぎます")
        # 確認と知識の読み込みを同時に行い、DB の往復を1回分の待ち時間にする
        _, session, _, _ = await _all_or_first_error(
            self._rate_limit(ip), self._load_session(session_id, ip), self._check_daily_cap(),
            asyncio.to_thread(self.knowledge.get))
        return session

    async def _check_daily_cap(self) -> None:
        if self.paid and await self.store.daily_cost(self.tenant.id, today()) >= self.tenant.limits["daily_cost_jpy"]:
            raise GuardError(503, "daily_cap", "本日の上限に達しました")

    async def chat(self, session: dict[str, Any], message: str, language: str | None) -> AsyncIterator[Event]:
        sid = session["id"]
        if sid in self._in_flight:
            yield Event("degraded", {"reason": "rate_limited"})
            return
        self._in_flight.add(sid)
        try:
            async for ev in self._chat_impl(session, message, language):
                yield ev
        finally:
            self._in_flight.discard(sid)

    async def _chat_impl(self, session: dict[str, Any], message: str, language: str | None) -> AsyncIterator[Event]:
        limits = self.tenant.limits
        ui_lang = language if language in self.tenant.languages else session["language"]
        lang = answer_language(message, ui_lang)
        seq = session["turn_count"] + 1
        remaining = limits["session_turns"] - seq
        turn_id = f"{session['id']}-{seq}-{secrets.token_hex(4)}"
        if seq > limits["session_turns"]:
            yield Event("degraded", {"reason": "session_limit"})
            return
        text = mask_pii(clean_input(message, limits["question_chars"]))
        started = time.monotonic()
        base = {"id": turn_id, "tenant_id": self.tenant.id, "session_id": session["id"], "seq": seq,
                "created_at": now(), "mode": "text", "language": lang, "user_text_masked": text}

        kind = self.safety.detect(text)
        if kind:
            yield Event("meta", {"turn_id": turn_id, "language": lang, "emotion": "serious", "refs": [],
                                 "out_of_knowledge": False, "attachments": []})
            ans = self.safety.answer(kind, lang)
            yield Event("safety", {"template_id": ans.template_id, "title": ans.title, "text": ans.text, "note": ans.note})
            await self._finish(session, base | {"bot_text": ans.text, "emotion": "serious", "safety_id": kind,
                                                "latency_first_ms": _ms(started), "latency_total_ms": _ms(started)}, None)
            yield Event("done", {"turn_id": turn_id, "remaining_turns": remaining, "usage": {"cost_usd": 0}})
            return

        kb = await asyncio.to_thread(self.knowledge.get)
        # 言語が変わったときは、違う言語の履歴を渡さない。履歴の言語に答えが引きずられるため
        turns = await self.store.recent_turns(session["id"], self.tenant.config["llm"]["history_turns"]) if seq > 1 else []
        history = [(t["user_text_masked"], t["bot_text"]) for t in turns
                   if answer_language(t["user_text_masked"], ui_lang) == lang]

        # 前のやり取りに左右されない質問は、同じ答えを使い回して無料枠の回数を節約する
        cache_key = (kb.version, lang, normalize_question(text)) if not history or normalize_question(text) in self._quick else None
        if cached := self._cached(cache_key):
            yield self._meta_event(turn_id, lang, cached.meta, kb)
            yield Event("delta", {"text": cached.text})
            row = base | {"bot_text": cached.text, "emotion": cached.meta.emotion,
                          "refs": [k.id for k in kb.resolve(cached.meta.refs)],
                          "latency_first_ms": _ms(started), "latency_total_ms": _ms(started)}
            await self._finish(session, row, None)
            yield self._done_event(turn_id, remaining, 0.0, kb, row)
            return

        system = build_system_prompt(self.tenant, kb)
        contents = build_contents(history, ui_lang, text)

        first_ms = None
        leaked = False
        for attempt in range(2):
            splitter = MetaSplitter()
            body: list[str] = []
            usage = Usage(model=getattr(self.llm, "model", self.llm.name))
            meta_sent = False
            leaked = False
            try:
                async for piece in self._generate(system, contents, usage):
                    out = splitter.feed(piece)
                    if splitter.meta is None:
                        continue
                    if not meta_sent:
                        meta_sent = True
                        if splitter.meta.safety:
                            break
                        yield self._meta_event(turn_id, lang, splitter.meta, kb)
                    if out:
                        body.append(out)
                        if looks_leaked("".join(body)):
                            leaked = True
                            break
                        first_ms = first_ms or _ms(started)
                        yield Event("delta", {"text": out})
                tail = splitter.finish()
                if not leaked and tail:
                    body.append(tail)
                    if looks_leaked("".join(body)):
                        leaked = True
                if not meta_sent and not leaked and not (splitter.meta and splitter.meta.safety):
                    yield self._meta_event(turn_id, lang, splitter.meta, kb)
                    if tail:
                        yield Event("delta", {"text": tail})
                break
            except Exception as e:  # noqa: BLE001 LLM の失敗はすべて縮退として扱う
                log.error("LLM の失敗: %s %s", type(e).__name__, e)
                if meta_sent and attempt == 0:
                    # 答えの途中で切れた。画面の文を消してもらい、最初から答え直す
                    yield Event("reset", {"turn_id": turn_id})
                    continue
                row = base | {"bot_text": "".join(body), "error": type(e).__name__, "latency_total_ms": _ms(started)}
                # 店の知識から一番近いものをそのまま読み上げる。知識は日本語なので日本語の質問に限る
                item = kb.search(text) if not meta_sent and lang == "ja" else None
                if item:
                    row |= {"bot_text": f"いまは考える力が落ちていてな。店の案内をそのまま読むぞ。\n{item.answer}", "refs": [item.id]}
                    await self._finish(session, row, usage)
                    yield Event("meta", {"turn_id": turn_id, "language": lang, "emotion": "neutral", "refs": [],
                                         "out_of_knowledge": False, "attachments": item.attachments()})
                    yield Event("delta", {"text": row["bot_text"]})
                    yield self._done_event(turn_id, remaining, 0.0, kb, row)
                    return
                await self._finish(session, row, usage)
                yield Event("degraded", {"reason": "llm_error"})
                return

        meta = splitter.meta
        if meta and meta.safety:
            ans = self.safety.answer(meta.safety, lang)
            yield Event("meta", {"turn_id": turn_id, "language": lang, "emotion": "serious", "refs": [],
                                 "out_of_knowledge": False, "attachments": []})
            yield Event("safety", {"template_id": ans.template_id, "title": ans.title, "text": ans.text, "note": ans.note})
            bot_text, safety_id = ans.text, meta.safety
        else:
            bot_text, safety_id = "".join(body).strip(), None
            if leaked or looks_leaked(bot_text):
                leaked = True
                bot_text = "すまん、それには答えられないんだ。店の使い方なら何でも聞いてくれ。"
                if not meta_sent:
                    yield Event("meta", {"turn_id": turn_id, "language": lang, "emotion": "sorry", "refs": [],
                                         "out_of_knowledge": False, "attachments": []})
                yield Event("reset", {"turn_id": turn_id})
                yield Event("delta", {"text": bot_text})

        row = base | {"bot_text": bot_text, "emotion": "sorry" if leaked else (meta.emotion if meta else "neutral"),
                      "refs": [] if leaked else ([k.id for k in kb.resolve(meta.refs)] if meta else []),
                      "out_of_knowledge": False if leaked else bool(meta and meta.out_of_knowledge), "safety_id": safety_id,
                      "latency_first_ms": first_ms, "latency_total_ms": _ms(started)}
        cost = await self._finish(session, row, usage)
        if meta and not (meta.broken or meta.safety or meta.out_of_knowledge or leaked) and bot_text:
            self._remember(cache_key, CachedAnswer(meta, bot_text))
        if row["out_of_knowledge"]:
            await self.store.add_unanswered({"id": f"{turn_id}-ook", "tenant_id": self.tenant.id,
                                             "session_id": session["id"], "turn_id": turn_id,
                                             "question_masked": text, "language": lang, "reason": "out_of_knowledge",
                                             "created_at": now()})
        yield self._done_event(turn_id, remaining, cost, kb, row)

    async def preview(self, kb: KnowledgeBase, question: str) -> dict[str, Any]:
        """渡された知識で答えたらどうなるかを試す。会話としては記録しない。"""
        text = mask_pii(clean_input(question, self.tenant.limits["question_chars"]))
        lang = answer_language(text, "ja")
        if kind := self.safety.detect(text):
            return {"text": self.safety.answer(kind, lang).text, "out_of_knowledge": False}
        system, contents = build_system_prompt(self.tenant, kb), build_contents([], lang, text)
        for attempt in range(2):
            splitter, usage, body = MetaSplitter(), Usage(model=getattr(self.llm, "model", self.llm.name)), ""
            try:
                async for piece in self._generate(system, contents, usage, kb):
                    body += splitter.feed(piece)
                body += splitter.finish()
                break
            except Exception as e:  # noqa: BLE001
                log.error("試しの答えに失敗: %s %s", type(e).__name__, e)
                # 途中で切れることがあるので、1回だけ最初から答え直す
                if attempt:
                    raise GuardError(503, "llm_error", "AI が混み合っています。少し待ってから、もう一度試してください") from e
        await self.store.add_daily_cost(self.tenant.id, today(), cost_usd(usage) * self.usd_jpy, 0, 0)
        meta = splitter.meta
        if meta and meta.safety:
            return {"text": self.safety.answer(meta.safety, lang).text, "out_of_knowledge": False}
        res_text = body.strip()
        if looks_leaked(res_text):
            return {"text": "すまん、それには答えられないんだ。店の使い方なら何でも聞いてくれ。", "out_of_knowledge": False}
        return {"text": res_text, "out_of_knowledge": bool(meta and meta.out_of_knowledge)}

    def _cached(self, key: tuple[str, str, str] | None) -> CachedAnswer | None:
        hit = self._answers.get(key) if key else None
        return hit if hit and time.monotonic() - hit.at < self.CACHE_SECONDS else None

    def _remember(self, key: tuple[str, str, str] | None, answer: CachedAnswer) -> None:
        if key is None:
            return
        while len(self._answers) >= self.CACHE_SIZE:
            self._answers.pop(next(iter(self._answers)))
        self._answers[key] = answer

    def _done_event(self, turn_id: str, remaining: int, cost: float, kb, row: dict[str, Any]) -> Event:
        done = {"turn_id": turn_id, "remaining_turns": remaining, "usage": {"cost_usd": round(cost, 6)}}
        extra = self._mentioned_links(kb, row["bot_text"], row["refs"]) if not row.get("safety_id") else []
        if extra:
            done["attachments"] = extra
        return Event("done", done)

    @staticmethod
    def _mentioned_links(kb, text: str, ref_ids: list[str]) -> list[dict[str, str]]:
        """本文が店のリンクに触れているのに参照がないとき、そのリンクのボタンを足す。"""
        sent = {a["url"] for kid in ref_ids if kid in kb.by_id for a in kb.by_id[kid].attachments()}
        out = []
        for k in kb.items:
            if k.mention_keywords and any(w.lower() in text.lower() for w in k.mention_keywords):
                out += [a for a in k.attachments() if a["url"] not in sent]
        return list({a["url"]: a for a in out}.values())

    async def _generate(self, system: str, contents: list[dict[str, Any]], usage: Usage,
                        kb: KnowledgeBase | None = None) -> AsyncIterator[str]:
        """全体の制限時間を守る。モデルの切り替えは LLM の側が行う。"""
        # 偽の LLM はプロンプトを読まないので、試すときは知識を直に渡す
        llm = FakeLLM(lambda: kb) if kb and isinstance(self.llm, FakeLLM) else self.llm
        agen = llm.stream(system, contents, usage).__aiter__()
        deadline = time.monotonic() + self.llm_timeout
        try:
            while True:
                try:
                    yield await asyncio.wait_for(agen.__anext__(), timeout=max(deadline - time.monotonic(), 0))
                except StopAsyncIteration:
                    return
        finally:
            await agen.aclose()

    @staticmethod
    def _meta_event(turn_id: str, lang: str, m: Meta | None, kb) -> Event:
        items = kb.resolve(m.refs) if m else []
        # 同じ行き先のボタンは1つにまとめる
        attachments = list({a["url"]: a for k in items for a in k.attachments()}.values())
        return Event("meta", {"turn_id": turn_id, "language": lang, "emotion": m.emotion if m else "neutral",
                              "refs": m.refs if m else [], "out_of_knowledge": bool(m and m.out_of_knowledge),
                              "attachments": attachments})

    async def _finish(self, session: dict[str, Any], row: dict[str, Any], usage: Usage | None) -> float:
        cost = cost_usd(usage) if usage else 0.0
        writes = [self.store.add_turn(row),
                  self.store.update_session(session["id"], {"turn_count": row["seq"], "last_active_at": now()}),
                  self.store.add_daily_cost(self.tenant.id, today(), cost * self.usd_jpy, 1 if row["seq"] == 1 else 0, 1)]
        if usage:
            writes.append(self.store.add_usage({"tenant_id": self.tenant.id, "session_id": session["id"], "turn_id": row["id"],
                                        "kind": "llm", "provider": self.llm.name, "model": usage.model,
                                        "input_tokens": usage.input_tokens, "cached_tokens": usage.cached_tokens,
                                        "output_tokens": usage.output_tokens, "thinking_tokens": usage.thinking_tokens,
                                        "cost_usd": round(cost, 6), "cost_jpy": round(cost * self.usd_jpy, 4)}))
        await asyncio.gather(*writes)
        return cost

    async def feedback(self, session_id: str, turn_id: str, resolved: bool, ip: str = "") -> None:
        if ip:
            await self._rate_limit(ip)
        await self._load_session(session_id, ip)
        if not await self.store.set_resolved(self.tenant.id, session_id, turn_id, resolved):
            raise GuardError(404, "not_found", "ターンがありません")
        if not resolved:
            turns = [t for t in await self.store.recent_turns(session_id, 50) if t.get("id", turn_id) == turn_id]
            question = turns[0]["user_text_masked"] if turns else ""
            # 役に立たなかった答えは使い回さない
            bad = {t["bot_text"] for t in turns}
            self._answers = {k: v for k, v in self._answers.items() if v.text not in bad}
            await self.store.add_unanswered({"id": f"{turn_id}-nr", "tenant_id": self.tenant.id, "session_id": session_id,
                                             "turn_id": turn_id, "question_masked": question, "language": "",
                                             "reason": "not_resolved", "created_at": now()})


async def _all_or_first_error(*aws):
    """同時に待ち、失敗があれば引数の順で最初のものを投げる。"""
    results = await asyncio.gather(*aws, return_exceptions=True)
    for r in results:
        if isinstance(r, BaseException):
            raise r
    return results


def normalize_question(text: str) -> str:
    return re.sub(r"[\s?？!！。、.,]+", "", text).lower()


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
