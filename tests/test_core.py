"""Юнит-тесты ядра agent-console (без сети и без реального Telegram/OpenCode)."""
from __future__ import annotations

import asyncio
import base64
from pathlib import Path

import pytest

from app import forms as forms_mod
from app.auth import SessionSigner, hash_password, verify_password
from app.database import Store
from app.messages import (
    assistant_text_and_files,
    normalize_messages,
    split_telegram_text,
)
from app.notifier import Notifier
from app.config import workstation_home
from app.service import AppService, BusyError, DraftError


# ---------------------------------------------------------------- auth ------
def test_auth_password_and_session():
    encoded = hash_password("correct-horse-battery")
    assert encoded.startswith("pbkdf2_sha256$600000$")
    assert verify_password("correct-horse-battery", encoded)
    assert not verify_password("wrong-password", encoded)
    assert not verify_password("correct-horse-battery", "bad-format")
    assert not verify_password("correct-horse-battery", encoded.replace("$600000$", "$999999999$"))

    signer = SessionSigner("s" * 64, encoded, max_age=60)
    token = signer.create(now=1000)
    assert signer.verify(token, now=1001)
    assert not signer.verify(token, now=1061)
    assert not signer.verify(token + "0", now=1001)
    assert not signer.verify(token, now=900)  # слишком далёкое будущее exp
    assert not SessionSigner("x" * 64, encoded, max_age=60).verify(token, now=1001)
    assert not SessionSigner("s" * 64, hash_password("другой-пароль"), max_age=60).verify(token, now=1001)


def test_web_auth_login_middleware():
    from types import SimpleNamespace

    from aiohttp.test_utils import TestClient, TestServer

    from app.web import WebApp

    async def scenario():
        encoded = hash_password("test-password")
        config = SimpleNamespace(
            web_host="127.0.0.1",
            web_port=8787,
            web_static_dir=Path(__file__).resolve().parent.parent / "app" / "web_static",
            web_public_hosts=("console.example.com",),
            web_password_hash=encoded,
            web_session_secret="s" * 64,
            web_session_days=7,
        )
        webapp = WebApp(config, None, None, None)  # type: ignore[arg-type]
        async with TestClient(TestServer(webapp.build())) as client:
            public = {"Host": "console.example.com"}
            r = await client.get("/", headers=public, allow_redirects=False)
            assert r.status == 302 and r.headers["Location"] == "/login"
            r = await client.get("/api/status", headers=public)
            assert r.status == 401 and (await r.json()).get("auth_required") is True
            r = await client.get("/login", headers=public)
            assert r.status == 200 and "password" in await r.text()
            r = await client.get("/", headers={"Host": "evil.example"}, allow_redirects=False)
            assert r.status == 403

            origin = {**public, "Origin": "https://console.example.com"}
            r = await client.post("/login", data={"password": "wrong"}, headers=origin, allow_redirects=False)
            assert r.status == 401 and "ac_session" not in r.headers.get("Set-Cookie", "")
            r = await client.post(
                "/login", data={"password": "test-password"}, headers={**public, "Origin": "https://evil.example"},
                allow_redirects=False,
            )
            assert r.status == 403
            r = await client.post("/login", data={"password": "test-password"}, headers=origin, allow_redirects=False)
            assert r.status == 303 and r.headers["Location"] == "/"
            set_cookie = r.headers.get("Set-Cookie", "")
            assert "ac_session=" in set_cookie
            assert "HttpOnly" in set_cookie and "Secure" in set_cookie and "SameSite=Lax" in set_cookie
            token = set_cookie.split("ac_session=", 1)[1].split(";", 1)[0]
            auth = {**public, "Cookie": f"ac_session={token}"}
            r = await client.get("/", headers=auth, allow_redirects=False)
            assert r.status == 200
            r = await client.post("/logout", headers=auth, allow_redirects=False)
            assert r.status == 303 and r.headers["Location"] == "/login"

            # Локальный SSH-туннель (Host 127.0.0.1:8787) по-прежнему без пароля.
            r = await client.get("/", headers={"Host": "127.0.0.1:8787"}, allow_redirects=False)
            assert r.status == 200

            # 5 неверных попыток с одного IP → 429 даже с верным паролем.
            ip_headers = {**public, "X-Real-IP": "203.0.113.9"}
            for _ in range(5):
                r = await client.post("/login", data={"password": "bad"}, headers=ip_headers, allow_redirects=False)
                assert r.status == 401
            r = await client.post(
                "/login", data={"password": "test-password"}, headers=ip_headers, allow_redirects=False
            )
            assert r.status == 429 and r.headers.get("Retry-After")

    asyncio.run(scenario())


# ---------------------------------------------------------------- forms ------
def test_form_string_options_custom():
    form = {
        "title": "T",
        "fields": [
            {
                "key": "mode",
                "type": "string",
                "options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}],
                "custom": True,
                "required": True,
            }
        ],
    }
    ok, ans = forms_mod.validate_answers(form, {"mode": "a"})
    assert ok and ans == {"mode": "a"}
    ok, ans = forms_mod.validate_answers(form, {"mode": "свой"})
    assert ok and ans == {"mode": "свой"}
    ok, err = forms_mod.validate_answers(form, {})
    assert not ok and "обязательное" in str(err)
    form_nocustom = {**form, "fields": [{**form["fields"][0], "custom": False}]}
    ok, err = forms_mod.validate_answers(form_nocustom, {"mode": "zzz"})
    assert not ok


def test_form_boolean_number_multiselect_when():
    form = {
        "title": "T",
        "fields": [
            {"key": "agree", "type": "boolean", "required": True},
            {"key": "count", "type": "integer", "minimum": 1, "maximum": 5},
            {"key": "ratio", "type": "number", "minimum": 0.5, "maximum": 1.5},
            {
                "key": "opts",
                "type": "multiselect",
                "options": [{"value": "x", "label": "X"}, {"value": "y", "label": "Y"}],
                "custom": True,
                "minItems": 1,
                "maxItems": 2,
            },
            {
                "key": "why",
                "type": "string",
                "required": True,
                "when": [{"key": "agree", "op": "eq", "value": True}],
            },
            {"key": "ext", "type": "external", "url": "https://example.com", "title": "E"},
            {"key": "hid", "type": "string", "hidden": True, "default": "secret-default"},
        ],
    }
    ok, ans = forms_mod.validate_answers(
        form, {"agree": True, "count": "3", "ratio": "1.25", "opts": ["x", "custom"], "why": "need", "ext": True}
    )
    assert ok, ans
    assert ans["agree"] is True and ans["count"] == 3 and ans["ratio"] == 1.25
    assert ans["opts"] == ["x", "custom"]
    assert ans["hid"] == "secret-default"
    assert ans["ext"] is True
    # внешнее поле обязательно подтвердить
    assert not forms_mod.validate_answers(
        form, {"agree": True, "count": 3, "ratio": 1, "opts": ["x"], "why": "need"}
    )[0]
    # when=false — why не требуется
    ok, ans = forms_mod.validate_answers(form, {"agree": False, "opts": ["x"], "ext": True})
    assert ok and "why" not in ans
    # ошибки
    assert not forms_mod.validate_answers(form, {"agree": True, "count": 3, "ratio": 0.75, "opts": ["x"], "ext": True})[0]
    assert not forms_mod.validate_answers(form, {"agree": False, "count": 9, "ratio": 1, "opts": ["x"], "ext": True})[0]
    assert not forms_mod.validate_answers(form, {"agree": False, "count": 2, "ratio": 1, "opts": [], "ext": True})[0]
    assert not forms_mod.validate_answers(form, {"agree": False, "count": 2, "ratio": 1, "opts": ["x", "y", "z"], "ext": True})[0]


# -------------------------------------------------------------- messages -----
def test_split_telegram_text_no_loss():
    short = "привет"
    assert split_telegram_text(short) == [short]
    long_text = "\n".join(f"строка {i} " + ("x" * 50) for i in range(400))
    chunks = split_telegram_text(long_text)
    assert len(chunks) > 1
    assert all(len(c) <= 4096 for c in chunks)
    assert chunks[0].startswith("(1/")
    bodies = []
    for c in chunks:
        head, _, body = c.partition("\n")
        assert head.startswith("(") and ")" in head
        bodies.append(body)
    assert "".join(bodies) == long_text


def test_normalize_messages_media_and_tool(tmp_path: Path):
    store = Store(tmp_path)
    img = base64.b64encode(b"\xff\xd8\xff\xd9").decode()
    raw = [
        {"id": "u1", "type": "user", "time": {"created": 100}, "text": "hi", "files": [{"name": "a.png", "mime": "image/png"}]},
        {
            "id": "a1",
            "type": "assistant",
            "time": {"created": 101},
            "content": [
                {"type": "reasoning", "text": "скрытое рассуждение"},
                {"type": "text", "text": "Ответ"},
                {
                    "type": "tool",
                    "name": "screenshot",
                    "state": {
                        "status": "completed",
                        "input": {"description": "снимок"},
                        "content": [
                            {"type": "text", "text": "готово"},
                            {
                                "type": "file",
                                "name": "shot.jpeg",
                                "mime": "image/jpeg",
                                "uri": f"data:image/jpeg;base64,{img}",
                            },
                        ],
                    },
                },
            ],
        },
    ]
    msgs = normalize_messages(raw, store)
    assert len(msgs) == 2
    a = msgs[1]
    assert a["text"] == "Ответ"
    assert all(b["type"] != "text" or "рассуждение" not in b["text"] for b in a["blocks"])
    tools = [b for b in a["blocks"] if b["type"] == "tool"]
    assert len(tools) == 1
    assert tools[0]["summary"] == "снимок"
    assert tools[0]["files"][0]["name"] == "shot.jpeg"
    assert tools[0]["files"][0]["media_id"]
    # данные не утекают в блок как строка data:
    assert "base64" not in str(tools[0])
    assert store.get_media(tools[0]["files"][0]["media_id"])["uri"].startswith("data:image/jpeg")
    store.close()


# ---------------------------------------------------------------- store ------
def test_store_drafts_settings_tokens(tmp_path: Path):
    store = Store(tmp_path)
    assert store.get_settings()["all_notifications"] is False
    st = store.update_settings({"all_notifications": True, "busy_behavior": "steer"})
    assert st["all_notifications"] is True and st["busy_behavior"] == "steer"
    store.update_settings({"busy_behavior": "bad"})
    assert store.get_settings()["busy_behavior"] == "steer"

    d = store.get_draft("web", "s1")
    assert d["text"] == "" and d["attachments"] == []
    store.set_draft_text("web", "s1", "текст")
    store.append_draft_text("web", "s1", "ещё")
    assert store.get_draft("web", "s1")["text"] == "текст\nещё"

    fid, draft = store.add_draft_voice("web", "s1", "голос")
    assert draft["text"] == "текст\nещё\nголос"
    assert len(draft["fragments"]) == 1
    assert store.remove_draft_fragment("web", "s1", fid)
    assert store.get_draft("web", "s1")["text"] == "текст\nещё"

    att = store.add_draft_attachment("web", "s1", "../evil.txt", "text/plain", b"abc")
    assert att["filename"] == "evil.txt"
    paths = store.get_draft_attachments_with_paths("web", "s1")
    assert Path(paths[0]["path"]).read_bytes() == b"abc"
    assert store.remove_draft_attachment("web", "s1", att["id"])
    assert not Path(paths[0]["path"]).exists()
    store.clear_draft("web", "s1")
    assert store.get_draft("web", "s1")["text"] == ""

    tok = store.remember({"x": 1})
    assert store.resolve(tok) == {"x": 1}
    assert store.resolve("nope") is None

    store.mark_seen("s1", ["m1"])
    assert store.is_seen("s1", "m1") and not store.is_seen("s1", "m2")
    store.mark_tg_pending("s1")
    assert store.has_tg_pending("s1")
    store.clear_tg_pending("s1")
    assert not store.has_tg_pending("s1")
    store.close()


# --------------------------------------------------------------- service -----
class FakeClient:
    def __init__(self):
        self.active = {}
        self.prompts = []
        self.sent_messages = []
        self.model = None

    async def active_sessions(self):
        return dict(self.active)

    async def send_prompt(self, session_id, text, *, files=None, delivery="steer", message_id=None, resume=None):
        self.prompts.append({"sid": session_id, "text": text, "files": files, "delivery": delivery, "id": message_id})
        return {"id": message_id}

    async def set_model(self, session_id, model):
        self.model = (session_id, model)

    async def get_session(self, session_id):
        return {"id": session_id, "title": "T", "location": {"directory": workstation_home() + "/Projects/infra"}}

    async def recent_messages(self, session_id, max_messages=100):
        return [{"id": "old1", "type": "assistant", "content": [{"type": "text", "text": "old"}]}]

    async def list_permissions(self, directory=None):
        return []

    async def list_forms(self, directory=None):
        return []

    async def list_session_permissions(self, session_id):
        return []

    async def list_session_forms(self, session_id):
        return []

    async def list_messages(self, session_id, **kwargs):
        return {"data": [], "cursor": {}}

    async def default_model(self):
        return None

    async def list_models(self):
        return []


class FakeConfig:
    groq_api_key = ""
    data_dir = None


def test_service_send_draft_idempotent_and_busy(tmp_path: Path):
    store = Store(tmp_path)
    client = FakeClient()
    svc = AppService(FakeConfig(), store, client)  # type: ignore[arg-type]
    store.set_draft_text("tg:1", "s1", "привет")
    client.active["s1"] = {"type": "running"}
    with pytest.raises(BusyError):
        asyncio.run(svc.send_draft("tg:1", "s1", origin="telegram"))
    # черновик не тронут
    assert store.get_draft("tg:1", "s1")["text"] == "привет"
    res = asyncio.run(svc.send_draft("tg:1", "s1", delivery="queue", origin="telegram"))
    assert res["delivery"] == "queue"
    p1 = client.prompts[-1]
    assert p1["id"].startswith("msg_")
    assert p1["delivery"] == "queue"
    assert store.get_draft("tg:1", "s1")["text"] == ""
    assert store.has_tg_pending("s1")
    assert store.is_seen("s1", "old1")
    # повторная отправка с тем же черновиком получает новый prompt_id
    client.active.clear()
    store.set_draft_text("tg:1", "s1", "второй")
    asyncio.run(svc.send_draft("tg:1", "s1", origin="web"))
    assert client.prompts[-1]["id"] != p1["id"]

    with pytest.raises(DraftError):
        asyncio.run(svc.send_draft("tg:1", "s1"))
    # вложения кодируются в data: URL
    store.clear_draft("web", "s2")
    store.add_draft_attachment("web", "s2", "a.txt", "text/plain", b"hi")
    asyncio.run(svc.send_draft("web", "s2", origin="web"))
    f = client.prompts[-1]["files"][0]
    assert f["name"] == "a.txt" and f["uri"].startswith("data:text/plain;base64,")
    store.close()


def test_service_paths_and_models(tmp_path: Path):
    store = Store(tmp_path)
    client = FakeClient()
    svc = AppService(FakeConfig(), store, client)  # type: ignore[arg-type]
    assert svc.normalize_project_path("Projects/infra") == "Projects/infra"
    assert svc.normalize_project_path(workstation_home() + "/Projects/web/") == "Projects/web"
    assert svc.normalize_project_path("infra") == "Projects/infra"
    with pytest.raises(DraftError):
        svc.normalize_project_path("../../etc")
    assert svc.validate_directory("Projects/infra") == workstation_home() + "/Projects/infra"
    with pytest.raises(DraftError):
        svc.validate_directory("/etc/passwd")
    asyncio.run(svc.change_model("s1", {"id": "m", "providerID": "p", "variant": "high"}))
    assert client.model == ("s1", {"id": "m", "providerID": "p", "variant": "high"})
    assert svc.settings()["last_model"]["id"] == "m"
    store.close()


# -------------------------------------------------------------- notifier -----
class FakeClientN(FakeClient):
    def __init__(self):
        super().__init__()
        self.sessions = []
        self.messages = {}
        self.perms = []
        self.forms = []

    async def list_sessions(self, **kwargs):
        return list(self.sessions)

    async def list_permissions(self, directory=None):
        return list(self.perms)

    async def list_forms(self, directory=None):
        return list(self.forms)

    async def list_session_permissions(self, session_id):
        return [p for p in self.perms if p.get("sessionID") == session_id]

    async def list_session_forms(self, session_id):
        return [f for f in self.forms if f.get("sessionID") == session_id]

    async def recent_messages(self, session_id, max_messages=80):
        return list(self.messages.get(session_id, []))

    async def list_dir(self, path="Projects"):
        return {"data": []}


def test_notifier_rules(tmp_path: Path):
    store = Store(tmp_path)
    client = FakeClientN()
    svc = AppService(FakeConfig(), store, client)  # type: ignore[arg-type]
    n = Notifier(store, client, svc)
    sent = []
    perms = []
    forms = []
    completions = []

    async def send_assistant(sid, item):
        sent.append((sid, item))
        return True

    async def notify_perm(p):
        perms.append(p)

    async def notify_form(f):
        forms.append(f)

    async def send_completion(sid, text):
        completions.append((sid, text))

    n.send_assistant = send_assistant
    n.notify_permission = notify_perm
    n.notify_form = notify_form
    n.send_completion = send_completion

    loc = {"directory": workstation_home() + "/Projects/infra"}
    client.sessions = [{"id": "s1", "title": "S1", "location": loc, "time": {"updated": 1}}]
    client.messages["s1"] = [
        {"id": "a0", "type": "assistant", "content": [{"type": "text", "text": "старое"}]},
    ]
    client.perms = [{"id": "p1", "sessionID": "s1", "action": "bash", "resources": ["x"]}]
    client.forms = []
    asyncio.run(n.sync())
    assert sent == [] and completions == []  # первичный seed не спамит историей
    assert len(perms) == 1 and perms[0]["id"] == "p1"

    # новый ответ в desktop-сессии — тишина по умолчанию
    client.sessions = [{"id": "s1", "title": "S1", "location": loc, "time": {"updated": 2}}]
    client.messages["s1"].append({"id": "a1", "type": "assistant", "content": [{"type": "text", "text": "desktop"}]})
    asyncio.run(n.sync())
    assert sent == []
    assert store.is_seen("s1", "a1")

    # новый ответ в TG-инициированной сессии — отправляем
    store.mark_tg_pending("s1")
    # гонка: сессия ещё не in active, ответа ещё нет — pending не должен сброситься
    asyncio.run(n.sync())
    assert store.has_tg_pending("s1")
    client.sessions = [{"id": "s1", "title": "S1", "location": loc, "time": {"updated": 3}}]
    client.messages["s1"].append({"id": "a2", "type": "assistant", "content": [{"type": "text", "text": "ответ tg"}]})
    asyncio.run(n.sync())
    assert len(sent) == 1 and sent[0][1]["text"] == "ответ tg"
    assert store.is_seen("s1", "a2")
    assert not store.has_tg_pending("s1")

    # глобальный тумблер «Все уведомления»
    store.update_settings({"all_notifications": True})
    client.sessions = [{"id": "s1", "title": "S1", "location": loc, "time": {"updated": 4}}]
    client.messages["s1"].append({"id": "a3", "type": "assistant", "content": [{"type": "text", "text": "desktop2"}]})
    asyncio.run(n.sync())
    assert len(sent) == 2 and sent[1][1]["text"] == "desktop2"
    store.close()
