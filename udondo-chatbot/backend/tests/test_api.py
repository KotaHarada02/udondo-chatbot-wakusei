import json


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        name = data = None
        for line in block.splitlines():
            if line.startswith("event: "):
                name = line[7:]
            elif line.startswith("data: "):
                data = json.loads(line[6:])
        events.append((name, data))
    return events


def start(client, lang="ja"):
    r = client.post("/api/v1/t/udondo/sessions", json={"language": lang})
    assert r.status_code == 200
    return r.json()


def ask(client, sid, message):
    r = client.post("/api/v1/t/udondo/chat", json={"message": message}, headers={"X-Session-Id": sid})
    return r


def test_healthz(client):
    assert client.get("/api/v1/healthz").json() == {"status": "ok"}


def test_session_returns_screen_config(client):
    s = start(client)
    assert s["remaining_turns"] == 20
    assert s["tenant"]["theme"]["variants"]["bot_message"] == "manga"
    assert s["tenant"]["mode"] == "fake"


def test_unknown_tenant(client):
    assert client.post("/api/v1/t/nope/sessions", json={}).status_code == 404


def test_chat_streams_meta_delta_done(client):
    s = start(client)
    r = ask(client, s["session_id"], "麺の茹で方と茹で時間を教えて")
    assert r.status_code == 200
    names = [n for n, _ in parse_sse(r.text)]
    assert names[0] == "meta" and names[-1] == "done" and "delta" in names
    meta = parse_sse(r.text)[0][1]
    assert meta["out_of_knowledge"] is False and meta["refs"]


def test_out_of_knowledge_is_flagged(client):
    s = start(client)
    events = parse_sse(ask(client, s["session_id"], "今日の天気は？").text)
    assert events[0][1]["out_of_knowledge"] is True


def test_safety_skips_llm(client):
    s = start(client)
    events = parse_sse(ask(client, s["session_id"], "熱湯でやけどした").text)
    names = [n for n, _ in events]
    assert names == ["meta", "safety", "done"]
    assert events[1][1]["template_id"] == "burn"


def test_requires_session(client):
    assert ask(client, "missing", "こんにちは").status_code == 401


def test_session_turn_limit(client):
    from src.bot.api import service_for

    svc = service_for("udondo")
    svc.tenant.limits["session_turns"] = 1
    svc.tenant.limits["ip_per_minute"] = 100
    s = start(client)
    ask(client, s["session_id"], "麺の茹で方")
    events = parse_sse(ask(client, s["session_id"], "麺の茹で方").text)
    assert events == [("degraded", {"reason": "session_limit"})]


def test_rate_limit(client):
    from src.bot.api import service_for

    service_for("udondo").tenant.limits["ip_per_minute"] = 2
    s = start(client)
    ask(client, s["session_id"], "麺の茹で方")
    assert ask(client, s["session_id"], "麺の茹で方").status_code == 429


def test_daily_cap(client):
    import asyncio

    from src.bot.api import service_for
    from src.bot.service import today

    svc = service_for("udondo")
    svc.paid = True
    s = start(client)
    asyncio.run(svc.store.add_daily_cost("udondo", today(), 60.0, 0, 0))
    r = ask(client, s["session_id"], "麺の茹で方")
    assert r.status_code == 503 and r.json()["code"] == "daily_cap"


def test_feedback(client):
    s = start(client)
    done = parse_sse(ask(client, s["session_id"], "麺の茹で方と茹で時間").text)[-1][1]
    h = {"X-Session-Id": s["session_id"]}
    assert client.post("/api/v1/t/udondo/feedback", json={"turn_id": done["turn_id"], "resolved": False}, headers=h).status_code == 204
    assert client.post("/api/v1/t/udondo/feedback", json={"turn_id": "x", "resolved": True}, headers=h).status_code == 404



def test_history_of_other_language_is_dropped(client):
    from src.bot.api import service_for

    svc = service_for("udondo")
    seen = []
    orig = svc.llm.stream

    async def spy(system, contents, usage):
        seen.append(len(contents))
        async for x in orig(system, contents, usage):
            yield x

    svc.llm.stream = spy
    s = start(client)
    ask(client, s["session_id"], "麺の茹で方と茹で時間")
    ask(client, s["session_id"], "麺を茹でる機械は？")
    ask(client, s["session_id"], "How long do I boil noodles?")
    # 2問目は日本語の履歴1往復を含み、3問目は英語なので履歴を含まない
    assert seen == [1, 3, 1]


def test_mentioned_link_is_added_on_done(client):
    s = start(client)
    # 偽の LLM は知識外の文で公式 LINE に触れるが、参照の番号を付けない
    events = parse_sse(ask(client, s["session_id"], "今日の天気は？").text)
    done = events[-1][1]
    assert done["attachments"][0]["label"] == "line"


def test_free_tier_is_not_stopped_by_daily_cap(client):
    import asyncio

    from src.bot.api import service_for
    from src.bot.service import today

    s = start(client)
    asyncio.run(service_for("udondo").store.add_daily_cost("udondo", today(), 9999.0, 0, 0))
    assert ask(client, s["session_id"], "麺の茹で方").status_code == 200


def test_session_survives_server_replacement(client):
    from src.bot import api

    s = start(client)
    api._services.clear()
    api._store.cache_clear()
    assert ask(client, s["session_id"], "麺の茹で方と茹で時間").status_code == 200
    assert ask(client, s["session_id"][:-1] + "0x", "麺の茹で方").status_code == 401
    assert ask(client, "1.2.3.4.5", "麺の茹で方").status_code == 401


def test_same_question_is_answered_from_cache(client):
    from src.bot.api import service_for

    svc = service_for("udondo")
    calls = []
    orig = svc.llm.stream

    def spy(*args):
        calls.append(1)
        return orig(*args)

    svc.llm.stream = spy
    first = parse_sse(ask(client, start(client)["session_id"], "麺の茹で方と茹で時間を教えて").text)
    second = parse_sse(ask(client, start(client)["session_id"], "麺の茹で方と茹で時間を教えて？").text)
    text = lambda evs: "".join(d["text"] for n, d in evs if n == "delta")
    assert len(calls) == 1 and text(first) == text(second) and second[0][1]["refs"] == first[0][1]["refs"]

    # 「まだ困っている」と言われた答えは作り直す
    s = start(client)
    done = parse_sse(ask(client, s["session_id"], "麺の茹で方と茹で時間を教えて").text)[-1][1]
    client.post("/api/v1/t/udondo/feedback", json={"turn_id": done["turn_id"], "resolved": False},
                headers={"X-Session-Id": s["session_id"]})
    ask(client, start(client)["session_id"], "麺の茹で方と茹で時間を教えて")
    assert len(calls) == 2


def test_knowledge_is_read_out_when_every_model_fails(client):
    from src.bot.api import service_for
    from src.bot.llm import LLMUnavailable

    async def broken(system, contents, usage):
        raise LLMUnavailable
        yield ""

    service_for("udondo").llm.stream = broken
    s = start(client)
    events = parse_sse(ask(client, s["session_id"], "支払い方法を教えて").text)
    assert [n for n, _ in events] == ["meta", "delta", "done"]
    assert "オレンジ色のポスト" in events[1][1]["text"] and events[0][1]["attachments"][0]["label"] == "line"
    assert parse_sse(ask(client, s["session_id"], "今日の天気は？").text) == [("degraded", {"reason": "llm_error"})]


def test_health(client):
    assert client.get("/api/v1/t/udondo/health").json() == {"llm": "fake", "knowledge": 45, "store": "memory"}


def test_answer_cut_off_midway_is_restarted(client):
    from src.bot.api import service_for

    calls = []

    async def flaky(system, contents, usage):
        calls.append(1)
        yield '#meta {"e":"smile","r":["K1"],"o":false,"s":""}\n標準は'
        if len(calls) == 1:
            raise RuntimeError("503")
        yield "10分だ。"

    service_for("udondo").llm.stream = flaky
    events = parse_sse(ask(client, start(client)["session_id"], "麺は何分？").text)
    assert [n for n, _ in events] == ["meta", "delta", "reset", "meta", "delta", "delta", "done"]
    assert service_for("udondo").store.turns[-1]["bot_text"] == "標準は10分だ。"
