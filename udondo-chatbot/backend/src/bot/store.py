"""セッション、会話、使用量、費用、未回答質問、レート制限の保存先。"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Protocol

log = logging.getLogger(__name__)

ANSWER_SOURCE = "admin"


class Store(Protocol):
    async def create_session(self, row: dict[str, Any]) -> None: ...
    async def get_session(self, tenant_id: str, session_id: str) -> dict[str, Any] | None: ...
    async def update_session(self, session_id: str, fields: dict[str, Any]) -> None: ...
    async def add_turn(self, row: dict[str, Any]) -> None: ...
    async def recent_turns(self, session_id: str, n: int) -> list[dict[str, Any]]: ...
    async def set_resolved(self, tenant_id: str, session_id: str, turn_id: str, resolved: bool) -> bool: ...
    async def add_usage(self, row: dict[str, Any]) -> None: ...
    async def add_daily_cost(self, tenant_id: str, day: str, jpy: float, conversations: int, turns: int) -> None: ...
    async def daily_cost(self, tenant_id: str, day: str) -> float: ...
    async def add_unanswered(self, row: dict[str, Any]) -> None: ...
    async def hit(self, tenant_id: str, key: str) -> int: ...
    # ここから下は管理画面と、店が書いた答えの読み込みに使う
    async def list_unanswered(self, tenant_id: str, status: str, limit: int) -> list[dict[str, Any]]: ...
    async def set_unanswered_status(self, tenant_id: str, ids: list[str], status: str) -> None: ...
    async def turns_by_id(self, tenant_id: str, ids: list[str]) -> list[dict[str, Any]]: ...
    async def save_answer(self, row: dict[str, Any], is_new: bool) -> None: ...
    def fetch_answers(self, tenant_id: str) -> list[dict[str, Any]] | None: ...


class MemoryStore:
    """手元とテスト、DB の障害時に使う。プロセスが止まると消える。"""

    MAX_ROWS = 5000

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.turns: list[dict[str, Any]] = []
        self.usage: list[dict[str, Any]] = []
        self.costs: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: {"jpy": 0.0, "conversations": 0, "turns": 0})
        self.unanswered: list[dict[str, Any]] = []
        self.hits: dict[tuple[str, str], int] = defaultdict(int)
        self.answers: dict[str, dict[str, Any]] = {}

    async def create_session(self, row):
        while len(self.sessions) >= self.MAX_ROWS:
            self.sessions.pop(next(iter(self.sessions)))
        self.sessions[row["id"]] = dict(row)

    async def get_session(self, tenant_id, session_id):
        s = self.sessions.get(session_id)
        return dict(s) if s and s["tenant_id"] == tenant_id else None

    async def update_session(self, session_id, fields):
        self.sessions.setdefault(session_id, {}).update(fields)

    async def add_turn(self, row):
        self.turns.append(dict(row))
        del self.turns[:-self.MAX_ROWS]

    async def recent_turns(self, session_id, n):
        rows = [t for t in self.turns if t["session_id"] == session_id]
        return rows[-n:]

    async def set_resolved(self, tenant_id, session_id, turn_id, resolved):
        for t in self.turns:
            if t["id"] == turn_id and t["session_id"] == session_id and t["tenant_id"] == tenant_id:
                t["resolved"] = resolved
                return True
        return False

    async def add_usage(self, row):
        self.usage.append(dict(row))
        del self.usage[:-self.MAX_ROWS]

    async def add_daily_cost(self, tenant_id, day, jpy, conversations, turns):
        c = self.costs[(tenant_id, day)]
        c["jpy"] += jpy
        c["conversations"] += conversations
        c["turns"] += turns

    async def daily_cost(self, tenant_id, day):
        return self.costs[(tenant_id, day)]["jpy"]

    async def add_unanswered(self, row):
        if any(r["id"] == row["id"] for r in self.unanswered):
            return
        self.unanswered.append({"status": "open"} | row)
        del self.unanswered[:-self.MAX_ROWS]

    async def hit(self, tenant_id, key):
        while len(self.hits) >= self.MAX_ROWS:
            self.hits.pop(next(iter(self.hits)))
        self.hits[(tenant_id, key)] += 1
        return self.hits[(tenant_id, key)]

    async def list_unanswered(self, tenant_id, status, limit):
        rows = [_jsonable(r) for r in self.unanswered if r["tenant_id"] == tenant_id and r["status"] == status]
        return rows[::-1][:limit]

    async def set_unanswered_status(self, tenant_id, ids, status):
        for r in self.unanswered:
            if r["tenant_id"] == tenant_id and r["id"] in ids:
                r["status"] = status

    async def turns_by_id(self, tenant_id, ids):
        return [t for t in self.turns if t["tenant_id"] == tenant_id and t["id"] in ids]

    async def save_answer(self, row, is_new):
        self.answers[row["id"]] = self.answers.get(row["id"], {}) | _jsonable(row)

    def fetch_answers(self, tenant_id):
        rows = [dict(r) for r in self.answers.values() if r["metadata"]["tenant_id"] == tenant_id]
        return sorted(rows, key=lambda r: r["updated_at"])


class SupabaseStore:
    """Supabase の bot_ で始まるテーブルに書く。サービスロールの鍵で接続する。"""

    def __init__(self, url: str, key: str):
        from supabase import create_client

        self._db = create_client(url, key)

    async def _run(self, fn):
        return await asyncio.to_thread(fn)

    async def create_session(self, row):
        await self._run(lambda: self._db.table("bot_sessions")
                        .upsert(_jsonable(row), on_conflict="id", ignore_duplicates=True).execute())

    async def get_session(self, tenant_id, session_id):
        res = await self._run(lambda: self._db.table("bot_sessions").select("*")
                              .eq("id", session_id).eq("tenant_id", tenant_id).limit(1).execute())
        return res.data[0] if res.data else None

    async def update_session(self, session_id, fields):
        await self._run(lambda: self._db.table("bot_sessions").update(_jsonable(fields)).eq("id", session_id).execute())

    async def add_turn(self, row):
        await self._run(lambda: self._db.table("bot_turns").insert(_jsonable(row)).execute())

    async def recent_turns(self, session_id, n):
        res = await self._run(lambda: self._db.table("bot_turns").select("id,user_text_masked,bot_text,seq")
                              .eq("session_id", session_id).order("seq", desc=True).limit(n).execute())
        return list(reversed(res.data or []))

    async def set_resolved(self, tenant_id, session_id, turn_id, resolved):
        res = await self._run(lambda: self._db.table("bot_turns").update({"resolved": resolved})
                              .eq("id", turn_id).eq("session_id", session_id).eq("tenant_id", tenant_id).execute())
        return bool(res.data)

    async def add_usage(self, row):
        await self._run(lambda: self._db.table("bot_usage").insert(_jsonable(row)).execute())

    async def add_daily_cost(self, tenant_id, day, jpy, conversations, turns):
        await self._run(lambda: self._db.rpc("bot_add_daily_cost", {
            "p_tenant_id": tenant_id, "p_day": day, "p_jpy": jpy,
            "p_conversations": conversations, "p_turns": turns}).execute())

    async def daily_cost(self, tenant_id, day):
        res = await self._run(lambda: self._db.table("bot_daily_costs").select("cost_jpy")
                              .eq("tenant_id", tenant_id).eq("day", day).limit(1).execute())
        return float(res.data[0]["cost_jpy"]) if res.data else 0.0

    async def add_unanswered(self, row):
        await self._run(lambda: self._db.table("bot_unanswered")
                        .upsert(_jsonable(row), on_conflict="id", ignore_duplicates=True).execute())

    async def hit(self, tenant_id, key):
        res = await self._run(lambda: self._db.rpc("bot_hit", {"p_tenant_id": tenant_id, "p_key": key}).execute())
        return int(res.data)

    async def list_unanswered(self, tenant_id, status, limit):
        res = await self._run(lambda: self._db.table("bot_unanswered")
                              .select("id,turn_id,question_masked,language,reason,created_at")
                              .eq("tenant_id", tenant_id).eq("status", status)
                              .order("created_at", desc=True).limit(limit).execute())
        return res.data or []

    async def set_unanswered_status(self, tenant_id, ids, status):
        for part in _chunks(ids):
            await self._run(lambda part=part: self._db.table("bot_unanswered").update({"status": status})
                            .eq("tenant_id", tenant_id).in_("id", part).execute())

    async def turns_by_id(self, tenant_id, ids):
        found = await asyncio.gather(*(
            self._run(lambda part=part: self._db.table("bot_turns").select("id,bot_text,refs")
                      .eq("tenant_id", tenant_id).in_("id", part).execute())
            for part in _chunks(ids)))
        return [t for res in found for t in res.data or []]

    # 店が書いた答えは knowledge_base に置き、metadata の source で前からある行と見分ける
    async def save_answer(self, row, is_new):
        table = self._db.table("knowledge_base")
        if is_new:
            await self._run(lambda: table.insert(_jsonable(row)).execute())
        else:
            q = table.update(_jsonable(row)).eq("id", row["id"]).eq("metadata->>source", ANSWER_SOURCE)
            if tenant_id := (row.get("metadata") or {}).get("tenant_id"):
                q = q.eq("metadata->>tenant_id", tenant_id)
            await self._run(lambda: q.execute())

    def fetch_answers(self, tenant_id):
        res = (self._db.table("knowledge_base").select("id,title,content,is_active,metadata,created_at,updated_at")
               .eq("metadata->>source", ANSWER_SOURCE).eq("metadata->>tenant_id", tenant_id)
               .order("updated_at").limit(1000).execute())
        return res.data or []


class ResilientStore:
    """DB に書けないときはメモリに切り替える。記録の失敗で客との会話を止めない。"""

    def __init__(self, primary: Store, fallback: Store, timeout: float = 2.5, cooldown: float = 60.0):
        self.primary, self.fallback = primary, fallback
        self._timeout, self._cooldown = timeout, cooldown
        self._down_until = 0.0
        self._pool = ThreadPoolExecutor(max_workers=2)

    @property
    def degraded(self) -> bool:
        return time.monotonic() < self._down_until

    def _mark_down(self, name: str, e: Exception) -> None:
        self._down_until = time.monotonic() + self._cooldown
        log.error("DB の %s に失敗。%.0f 秒はメモリに保存する: %s %s", name, self._cooldown, type(e).__name__, e)

    def fetch_answers(self, tenant_id: str) -> list[dict[str, Any]] | None:
        """店が書いた答えを読む。DB が使えないときは None を返し、呼ぶ側が前の値を使い続ける。"""
        if self.degraded:
            return None
        try:
            return self._pool.submit(self.primary.fetch_answers, tenant_id).result(timeout=self._timeout)
        except Exception as e:  # noqa: BLE001
            self._mark_down("fetch_answers", e)
            return None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        async def call(*args):
            if not self.degraded:
                try:
                    return await asyncio.wait_for(getattr(self.primary, name)(*args), self._timeout)
                except Exception as e:  # noqa: BLE001 DB の障害はすべてメモリで続ける
                    self._mark_down(name, e)
            return await getattr(self.fallback, name)(*args)

        return call


def _chunks(ids: list[str], size: int = 30) -> list[list[str]]:
    """ID は URL に並ぶので、長くなりすぎないように分ける。"""
    return [ids[i:i + size] for i in range(0, len(ids), size)]


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}
