"""LLM の呼び出し。複数の Gemini を順に、または競わせて使う。鍵がないときは偽物で動く。"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, AsyncIterator, Protocol
from zoneinfo import ZoneInfo

from .knowledge import KnowledgeBase

log = logging.getLogger(__name__)


@dataclass
class Usage:
    model: str
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0

    def copy_from(self, other: "Usage") -> None:
        self.__dict__.update(other.__dict__)


class LLMProvider(Protocol):
    name: str
    model: str

    def stream(self, system: str, contents: list[dict[str, Any]], usage: Usage) -> AsyncIterator[str]:
        """本文の断片を順に返す。終わった時点で usage を埋める。"""
        ...


class LLMUnavailable(Exception):
    """どのモデルからも答えを得られなかった。"""


class GeminiDeveloperLLM:
    """Gemini Developer API の1つのモデル。"""

    name = "gemini-developer"

    def __init__(self, client, model: str, thinking_level: str | None, temperature: float | None, max_output_tokens: int):
        self._client = client
        self.model = model
        self.thinking_level = thinking_level
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens

    async def stream(self, system: str, contents: list[dict[str, Any]], usage: Usage) -> AsyncIterator[str]:
        from google.genai import types

        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=self.temperature,
            max_output_tokens=self.max_output_tokens,
            thinking_config=types.ThinkingConfig(thinking_level=self.thinking_level) if self.thinking_level else None,
        )
        stream = await self._client.aio.models.generate_content_stream(
            model=self.model, contents=contents, config=config)
        async for chunk in stream:
            meta = getattr(chunk, "usage_metadata", None)
            if meta:
                usage.input_tokens = meta.prompt_token_count or usage.input_tokens
                usage.cached_tokens = meta.cached_content_token_count or usage.cached_tokens
                usage.output_tokens = meta.candidates_token_count or usage.output_tokens
                usage.thinking_tokens = meta.thoughts_token_count or usage.thinking_tokens
            if chunk.text:
                yield chunk.text


def gemini_client(api_key: str):
    """SDK の自動の再試行を切る。混雑のときは待たずに次のモデルへ移るため。"""
    from google import genai
    from google.genai import types

    return genai.Client(api_key=api_key, http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)))


def pause_seconds(error: BaseException) -> float:
    """失敗したモデルを休ませる秒数。1日の上限に達したときは、枠が戻る太平洋時間の0時まで休ませる。"""
    text = str(error)
    if getattr(error, "code", None) == 429:
        if "PerDay" in _violated_quota(error):
            now = datetime.now(ZoneInfo("America/Los_Angeles"))
            midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            return (midnight - now).total_seconds()
        m = re.search(r"retryDelay\W+(\d+)", text)
        return float(m.group(1)) + 1 if m else 60.0
    return 10.0


def _violated_quota(error: BaseException) -> str:
    return " ".join(re.findall(r"quotaId\W+([\w-]+)", str(error)))


@dataclass
class Candidate:
    llm: LLMProvider
    # この秒数のうちに最初の文字が来なければ、次のモデルも走らせる
    hedge_seconds: float
    blocked_until: float = field(default=0.0)
    # 休ませた理由が上限への到達かどうか。混雑による失敗なら、ほかに手がないときに再び試す
    over_quota: bool = field(default=False)


class HedgedLLM:
    """先頭のモデルから呼び、遅いか失敗したら次も走らせて、最初に話し始めたモデルの答えを使う。"""

    def __init__(self, candidates: list[Candidate]):
        if not candidates:
            raise ValueError("モデルの設定がありません")
        self.candidates = candidates
        self.name = candidates[0].llm.name
        self.model = candidates[0].llm.model

    async def stream(self, system: str, contents: list[dict[str, Any]], usage: Usage) -> AsyncIterator[str]:
        usable = [c for c in self.candidates if c.blocked_until <= time.monotonic() or not c.over_quota]
        # 休んでいるモデルは後ろに回す
        waiting = sorted(usable, key=lambda c: c.blocked_until > time.monotonic())
        retried: set[str] = set()
        running: dict[asyncio.Task, tuple[Candidate, AsyncIterator[str], Usage]] = {}
        winner = None
        try:
            while winner is None and (waiting or running):
                hedge: float | None = None
                if waiting:
                    c = waiting.pop(0)
                    u = Usage(model=c.llm.model)
                    agen = c.llm.stream(system, contents, u).__aiter__()
                    running[asyncio.ensure_future(agen.__anext__())] = (c, agen, u)
                    hedge = c.hedge_seconds if waiting else None
                deadline = None if hedge is None else time.monotonic() + hedge
                while running and winner is None:
                    left = None if deadline is None else max(deadline - time.monotonic(), 0)
                    done, _ = await asyncio.wait(running, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    for task in done:
                        c, agen, u = running.pop(task)
                        err = task.exception()
                        if err is None and winner is None:
                            winner = (task.result(), c, agen, u)
                        elif err is not None:
                            self._pause(c, err)
                            # 混雑の 503 はすぐ直ることが多いので、ほかを試したあとに1回だけ再挑戦する
                            if not c.over_quota and c.llm.model not in retried:
                                retried.add(c.llm.model)
                                waiting.append(c)
                    if winner is None and waiting:
                        break
            if winner is None:
                raise LLMUnavailable
        finally:
            for task in running:
                task.cancel()
        first, c, agen, u = winner
        try:
            yield first
            async for piece in agen:
                yield piece
        except Exception as e:
            # 途中で切れたモデルも休ませ、答え直すときに別のモデルを使う
            self._pause(c, e)
            raise
        finally:
            usage.copy_from(u)

    @staticmethod
    def _pause(c: Candidate, err: BaseException) -> None:
        if isinstance(err, StopAsyncIteration):
            log.warning("%s が空の答えを返した", c.llm.model)
            return
        seconds = pause_seconds(err)
        c.blocked_until = time.monotonic() + seconds
        c.over_quota = getattr(err, "code", None) == 429
        log.warning("%s を %.0f 秒休ませる: %s %s %s", c.llm.model, seconds, type(err).__name__,
                    getattr(err, "code", ""), _violated_quota(err))


class FakeLLM:
    """鍵がないときの偽物。知識を文字の重なりで探して答える。"""

    name = "fake"
    model = "fake"

    def __init__(self, kb_getter, delay: float = 0.02):
        self._kb_getter = kb_getter
        self._delay = delay

    async def stream(self, system: str, contents: list[dict[str, Any]], usage: Usage) -> AsyncIterator[str]:
        raw = contents[-1]["parts"][0]["text"]
        m = re.search(r"<customer_message[^>]*>\n(.*)\n</customer_message>", raw, re.S)
        question = m.group(1) if m else raw
        kb: KnowledgeBase = self._kb_getter()
        item = kb.search(question)
        if item:
            short = next(s for s, kid in kb.short_ids.items() if kid == item.id)
            meta = {"e": "smile", "r": [short], "o": False, "s": ""}
            body = f"見本の偽物の答えだ。店の知識にはこうある。{item.answer}"
        else:
            meta = {"e": "sorry", "r": [], "o": True, "s": ""}
            body = "すまん、それは俺の手元の知識にないんだ。公式 LINE のヘルプから店に聞けるが、返事には時間がかかることがあるぞ。"
        text = "#meta " + json.dumps(meta, ensure_ascii=False) + "\n" + body
        usage.input_tokens = len(system) + len(question)
        usage.output_tokens = len(text)
        for i in range(0, len(text), 6):
            await asyncio.sleep(self._delay)
            yield text[i:i + 6]
