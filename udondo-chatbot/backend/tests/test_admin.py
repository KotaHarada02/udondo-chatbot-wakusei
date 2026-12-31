import uuid

import pytest

from src.bot import api
from src.bot.admin import hash_password
from src.bot.knowledge import KnowledgeCache, load_bundled, merge_answers
from src.bot.store import MemoryStore, ResilientStore
from tests.test_api import ask, parse_sse, start

A = "/api/v1/t/udondo/admin"
PASSWORD = "correct-horse-battery"


@pytest.fixture
def admin(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    api.get_settings.cache_clear()
    assert client.post(f"{A}/login", json={"password": PASSWORD}).status_code == 204
    return client


def write(client, question, answer, **extra):
    return client.post(f"{A}/knowledge", json={"id": str(uuid.uuid4()), "question": question, "answer": answer} | extra)


def say(client, message):
    events = parse_sse(ask(client, start(client)["session_id"], message).text)
    return events[0][1], "".join(d["text"] for n, d in events if n == "delta")


# --- ログイン

@pytest.mark.parametrize("method,path", [
    ("get", "/inbox"), ("post", "/inbox/x/status"), ("get", "/knowledge"), ("post", "/knowledge"),
    ("post", "/knowledge/x/active"), ("post", "/preview")])
def test_every_endpoint_needs_login(client, monkeypatch, method, path):
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    api.get_settings.cache_clear()
    assert getattr(client, method)(A + path).status_code == 401


@pytest.mark.parametrize("password", ["", "short"])
def test_admin_is_closed_without_a_long_password(client, monkeypatch, password):
    monkeypatch.setenv("ADMIN_PASSWORD", password)
    api.get_settings.cache_clear()
    api.get_tenant("udondo").config.pop("admin", None)
    assert client.post(f"{A}/login", json={"password": password}).status_code == 503


def test_stored_hash_is_used_when_the_variable_is_unset(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    api.get_settings.cache_clear()
    api.get_tenant("udondo").config["admin"] = {"password_hash": hash_password("temporary-passphrase", b"0" * 16)}
    assert client.post(f"{A}/login", json={"password": "wrong"}).status_code == 401
    assert client.post(f"{A}/login", json={"password": "temporary-passphrase"}).status_code == 204
    assert client.get(f"{A}/inbox").status_code == 200
    # 環境変数を入れたら、仮の合言葉でのログインも切れる
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    api.get_settings.cache_clear()
    assert client.get(f"{A}/inbox").status_code == 401
    assert client.post(f"{A}/login", json={"password": "temporary-passphrase"}).status_code == 401


def test_wrong_password_and_rate_limit(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    api.get_settings.cache_clear()
    codes = [client.post(f"{A}/login", json={"password": "nope"}).status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_forged_and_old_cookies_are_rejected(admin, monkeypatch):
    good = admin.cookies["udondo_admin"]
    admin.cookies.clear()
    assert admin.get(f"{A}/inbox", headers={"Cookie": f"udondo_admin={good}"}).status_code == 200
    for bad in ("", "9999999999.", "9999999999." + "0" * 64, "²." + "0" * 64, "1." + good.split(".")[1]):
        assert admin.get(f"{A}/inbox", headers={"Cookie": f"udondo_admin={bad}".encode()}).status_code == 401
    monkeypatch.setenv("ADMIN_PASSWORD", "another-long-password")
    api.get_settings.cache_clear()
    assert admin.get(f"{A}/inbox", headers={"Cookie": f"udondo_admin={good}"}).status_code == 401


def test_cookie_is_locked_down(client, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    api.get_settings.cache_clear()
    r = client.post(f"{A}/login", json={"password": PASSWORD}, headers={"x-forwarded-proto": "https"})
    c = r.headers["set-cookie"].lower()
    assert "httponly" in c and "secure" in c and "samesite=strict" in c


# --- 質問を選んで答える

def test_answer_an_unanswered_question(admin):
    meta, _ = say(admin, "トイレはどこ？")
    assert meta["out_of_knowledge"] is True
    say(admin, "トイレはどこ")
    groups = admin.get(f"{A}/inbox").json()["groups"]
    assert [(g["question"], g["count"], g["reasons"]) for g in groups] == [("トイレはどこ", 2, ["out_of_knowledge"])]
    assert "知識にない" in groups[0]["reply"]

    r = write(admin, "トイレはどこ？", "店を出て右の建物の1階にあります。", inbox_keys=[groups[0]["key"]])
    assert r.json()["closed"] == 2
    meta, text = say(admin, "トイレはどこ？")
    assert meta["out_of_knowledge"] is False and "右の建物の1階" in text
    assert admin.get(f"{A}/inbox").json()["groups"] == []
    assert len(admin.get(f"{A}/inbox?status=answered").json()["groups"]) == 1


def test_dismiss_and_undo(admin):
    say(admin, "今日の天気は？")
    key = admin.get(f"{A}/inbox").json()["groups"][0]["key"]
    assert admin.post(f"{A}/inbox/{key}/status", json={"status": "dismissed"}).json() == {"changed": 1}
    assert admin.get(f"{A}/inbox").json()["groups"] == []
    assert admin.post(f"{A}/inbox/{key}/status", json={"status": "open"}).json() == {"changed": 1}
    assert len(admin.get(f"{A}/inbox").json()["groups"]) == 1


def test_not_resolved_question_points_to_its_source(admin):
    s = start(admin)["session_id"]
    done = parse_sse(ask(admin, s, "麺の茹で方と茹で時間を教えて").text)[-1][1]
    admin.post("/api/v1/t/udondo/feedback", json={"turn_id": done["turn_id"], "resolved": False}, headers={"X-Session-Id": s})
    g = admin.get(f"{A}/inbox").json()["groups"][0]
    assert g["reasons"] == ["not_resolved"] and g["sources"] and g["reply"]


# --- 知識を直す

def test_saving_twice_does_not_duplicate(admin):
    body = {"id": str(uuid.uuid4()), "question": "Q", "answer": "A1"}
    admin.post(f"{A}/knowledge", json=body)
    admin.post(f"{A}/knowledge", json=body | {"answer": "A2"})
    added = [i for i in admin.get(f"{A}/knowledge").json()["items"] if i["kind"] == "added"]
    assert [i["answer"] for i in added] == ["A2"]


def test_edit_and_restore_a_bundled_answer(admin):
    before = next(i for i in admin.get(f"{A}/knowledge").json()["items"] if i["id"] == "site-opening-hours")
    assert before["kind"] == "base"
    write(admin, before["question"], "元日だけ休みます。", replaces=before["id"])
    write(admin, before["question"], "元日と2日は休みます。", replaces=before["id"])
    items = admin.get(f"{A}/knowledge").json()["items"]
    after = [i for i in items if i["id"] == before["id"]]
    assert [(i["kind"], i["answer"]) for i in after] == [("edited", "元日と2日は休みます。")]
    assert "2日は休み" in say(admin, "営業時間は？何時まで開いていますか？")[1]
    admin.post(f"{A}/knowledge/{before['id']}/active", json={"active": False})
    assert next(i for i in admin.get(f"{A}/knowledge").json()["items"] if i["id"] == before["id"]) == before


def test_stop_and_reuse_an_added_answer(admin):
    item = write(admin, "トイレはどこ？", "右の建物です。").json()["id"]
    admin.post(f"{A}/knowledge/{item}/active", json={"active": False})
    assert say(admin, "トイレはどこ？")[0]["out_of_knowledge"] is True
    admin.post(f"{A}/knowledge/{item}/active", json={"active": True})
    assert "右の建物" in say(admin, "トイレはどこ？")[1]


def test_answer_that_mentions_the_manga_gets_a_button(admin):
    write(admin, "なんで尊敬してるの？", "故郷の麺だからです。くわしくは漫画を読んでください。")
    events = parse_sse(ask(admin, start(admin)["session_id"], "なんで尊敬してるの？").text)
    labels = [a["label"] for _, d in events for a in d.get("attachments", [])]
    assert labels == ["manga"]


def test_rejects_bad_input(admin):
    assert write(admin, " ", "A").status_code == 400
    assert write(admin, "Q", "あ" * 601).status_code == 422
    assert write(admin, "Q", "A", replaces="nope").status_code == 404
    assert admin.post(f"{A}/knowledge/nope/active", json={"active": False}).status_code == 404


def test_preview_uses_the_draft_without_saving(admin):
    r = admin.post(f"{A}/preview", json={"ask": "トイレはどこ？", "question": "トイレはどこ？", "answer": "右の建物です。"}).json()
    assert "右の建物" in r["text"] and r["out_of_knowledge"] is False
    assert admin.post(f"{A}/preview", json={"ask": "トイレはどこ？"}).json()["out_of_knowledge"] is True
    assert admin.get(f"{A}/inbox").json()["groups"] == []


class CutOnce:
    """最初の1回だけ、答えの途中で切れる。"""
    name = model = "stub"

    def __init__(self, failures):
        self.failures = failures

    async def stream(self, system, contents, usage):
        yield '#meta {"e":"smile","r":[],"o":false,"s":""}\n右の'
        if self.failures:
            self.failures -= 1
            raise ConnectionError("cut")
        yield "建物だ。"


@pytest.mark.parametrize("failures,status", [(1, 200), (2, 503)])
def test_preview_retries_once_when_cut(admin, failures, status):
    api.service_for("udondo").llm = CutOnce(failures)
    r = admin.post(f"{A}/preview", json={"ask": "トイレはどこ？"})
    assert r.status_code == status
    if status == 200:
        assert r.json()["text"] == "右の建物だ。"


# --- DB の障害

class BrokenStore(MemoryStore):
    broken = False

    def fetch_answers(self, tenant_id):
        if self.broken:
            raise ConnectionError("down")
        return super().fetch_answers(tenant_id)

    async def save_answer(self, row, is_new):
        raise ConnectionError("down")


def test_failed_save_is_reported(admin):
    svc = api.service_for("udondo")
    svc.store = ResilientStore(BrokenStore(), MemoryStore())
    assert write(admin, "Q", "A").status_code == 503


def test_last_answers_survive_a_db_outage():
    primary = BrokenStore()
    primary.answers["x"] = {"id": "x", "title": "トイレはどこ？", "content": "右の建物です。", "is_active": True,
                            "metadata": {"tenant_id": "udondo"}, "updated_at": "2026-12-31"}
    load = api._knowledge_loader("udondo", ResilientStore(primary, MemoryStore()))
    assert "x" in load().by_id
    primary.broken = True
    assert "x" in load().by_id


def test_clear_during_load_does_not_return_none():
    cache = KnowledgeCache(lambda: (cache.clear(), load_bundled("udondo"))[1])
    real_clear = cache.clear

    class Clock:
        """読み込んだ直後、返す前に、別のスレッドが clear した状況を作る。"""
        @staticmethod
        def monotonic():
            real_clear()
            return 0.0

    import src.bot.knowledge as k
    original, k.time = k.time, Clock
    try:
        assert cache.get() is not None
    finally:
        k.time = original


def test_merge_keeps_buttons_and_changes_version():
    base = load_bundled("udondo")
    k = next(i for i in base.items if i.video_url)
    row = {"id": "e", "title": "Q", "content": "A", "is_active": True, "metadata": {"replaces": k.id}}
    kb = merge_answers(base, [row])
    assert len(kb.items) == len(base.items) and kb.by_id[k.id].answer == "A"
    assert kb.by_id[k.id].video_url == k.video_url and kb.version != base.version
    assert merge_answers(base, [row | {"is_active": False}]) is base
