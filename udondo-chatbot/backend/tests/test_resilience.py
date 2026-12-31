import asyncio

import pytest

from src.bot.llm import Candidate, HedgedLLM, LLMUnavailable, Usage, pause_seconds
from src.bot.store import MemoryStore, ResilientStore


class Model:
    name = "stub"

    def __init__(self, model, wait=0.0, error=None):
        self.model, self.wait, self.error, self.calls = model, wait, error, 0

    async def stream(self, system, contents, usage):
        self.calls += 1
        await asyncio.sleep(self.wait)
        if self.error:
            raise self.error
        yield self.model
        usage.output_tokens = 7
        yield "!"


async def run(*models, hedge=0.05):
    llm = HedgedLLM([Candidate(m, hedge) for m in models])
    usage = Usage(model="")
    text = "".join([x async for x in llm.stream("", [], usage)])
    return llm, text, usage


async def test_fast_first_model_is_used_alone():
    a, b = Model("a"), Model("b")
    _, text, usage = await run(a, b)
    assert text == "a!" and b.calls == 0 and (usage.model, usage.output_tokens) == ("a", 7)


async def test_slow_first_model_loses_to_second():
    _, text, usage = await run(Model("a", wait=5), Model("b"))
    assert text == "b!" and usage.model == "b"


async def test_first_model_can_still_win_after_second_starts():
    _, text, _ = await run(Model("a", wait=0.1), Model("b", wait=5))
    assert text == "a!"


class QuotaError(Exception):
    code = 429


@pytest.mark.parametrize("error", [RuntimeError("503"), QuotaError()])
async def test_failed_model_rests_and_next_answers_at_once(error):
    a = Model("a", error=error)
    llm, text, _ = await run(a, Model("b"), hedge=10)
    assert text == "b!"
    assert "".join([x async for x in llm.stream("", [], Usage(model=""))]) == "b!" and a.calls == 1


async def test_busy_model_is_tried_again_when_others_are_out_of_quota():
    class BusyOnce(Model):
        async def stream(self, system, contents, usage):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("503")
            yield self.model

    a, b = BusyOnce("a"), Model("b", error=QuotaError())
    _, text, _ = await run(a, b, hedge=10)
    assert text == "a" and a.calls == 2


async def test_model_over_quota_is_not_called_until_reset():
    a = Model("a", error=QuotaError())
    llm = HedgedLLM([Candidate(a, 1)])
    for _ in range(2):
        with pytest.raises(LLMUnavailable):
            [x async for x in llm.stream("", [], Usage(model=""))]
    assert a.calls == 1


async def test_all_models_fail():
    with pytest.raises(LLMUnavailable):
        await run(Model("a", error=RuntimeError()), Model("b", error=RuntimeError()))


def test_daily_quota_rests_longer_than_minute_quota():
    class E(Exception):
        code = 429

    minute = E("'quotaId': 'GenerateRequestsPerMinutePerProjectPerModel-FreeTier' 'retryDelay': '12s'")
    day = E("'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier' 'retryDelay': '12s'")
    assert pause_seconds(minute) == 13
    assert pause_seconds(day) > 13


async def test_store_falls_back_to_memory():
    class Down:
        calls = 0

        async def hit(self, *args):
            Down.calls += 1
            raise ConnectionError

    store = ResilientStore(Down(), MemoryStore())
    assert [await store.hit("t", "k"), await store.hit("t", "k")] == [1, 2]
    # 失敗したあとは、しばらく DB を呼ばない
    assert Down.calls == 1 and store.degraded


async def test_model_that_breaks_midway_rests():
    class Broken(Model):
        async def stream(self, system, contents, usage):
            self.calls += 1
            yield "a"
            raise RuntimeError("503")

    a, b = Broken("a"), Model("b")
    llm = HedgedLLM([Candidate(a, 1), Candidate(b, 1)])
    with pytest.raises(RuntimeError):
        [x async for x in llm.stream("", [], Usage(model=""))]
    assert "".join([x async for x in llm.stream("", [], Usage(model=""))]) == "b!" and a.calls == 1
