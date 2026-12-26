"""Веб-интерфейс agent-console: JSON API + одностраничный UI (aiohttp, только loopback)."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from aiohttp import web

from . import auth as auth_mod
from . import forms as forms_mod
from . import media as media_mod
from .config import Config, MAX_UPLOAD_BYTES
from .database import Store
from .notifier import Notifier
from .opencode import OpenCodeError, OpenCodeOffline
from .service import AppService, BusyError, DraftError

log = logging.getLogger("agent_console.web")

WEB_SCOPE = "web"
LOGIN_FAILURE_LIMIT = 5
LOGIN_FAILURE_WINDOW = 600.0
LOGIN_TEMPLATE = Path(__file__).with_name("login.html").read_text(encoding="utf-8")


def json_error(status: int, message: str, **extra: Any) -> web.Response:
    return web.json_response({"ok": False, "error": message, **extra}, status=status)


@web.middleware
async def error_middleware(request: web.Request, handler):
    try:
        return await handler(request)
    except OpenCodeOffline as exc:
        return json_error(503, str(exc) or "Work-PC/OpenCode недоступны", offline=True)
    except OpenCodeError as exc:
        status = 502
        if exc.status == 404:
            status = 404
        elif exc.status in (400, 409, 422):
            status = exc.status if exc.status in (400, 409, 422) else 400
        return json_error(status, exc.message or "Ошибка OpenCode", opencode_status=exc.status)
    except BusyError as exc:
        return json_error(409, str(exc), busy=True)
    except DraftError as exc:
        return json_error(400, str(exc))
    except web.HTTPException:
        raise
    except json.JSONDecodeError:
        return json_error(400, "Некорректный JSON")
    except Exception:
        log.exception("web handler failed: %s %s", request.method, request.path)
        return json_error(500, "Внутренняя ошибка")


class WebApp:
    def __init__(self, config: Config, store: Store, service: AppService, notifier: Notifier):
        self.config = config
        self.store = store
        self.service = service
        self.notifier = notifier
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._sse_clients: set[web.StreamResponse] = set()
        self._stop_event = asyncio.Event()
        self._public_hosts = tuple(
            h.strip().lower() for h in getattr(config, "web_public_hosts", ()) if h and h.strip()
        )
        password_hash = getattr(config, "web_password_hash", "")
        session_secret = getattr(config, "web_session_secret", "")
        session_days = getattr(config, "web_session_days", 7)
        self._session: auth_mod.SessionSigner | None = None
        if password_hash and session_secret:
            self._session = auth_mod.SessionSigner(
                session_secret, password_hash, max_age=int(session_days) * 86400
            )
        self._login_failures: dict[str, list[float]] = {}

    # --- app factory ------------------------------------------------------
    def build(self) -> web.Application:
        app = web.Application(
            middlewares=[self._host_middleware, self._auth_middleware, error_middleware],
            client_max_size=MAX_UPLOAD_BYTES + 4 * 1024 * 1024,
        )
        app["webapp"] = self
        app.router.add_get("/login", self.login_page)
        app.router.add_post("/login", self.login_submit)
        app.router.add_post("/logout", self.logout)
        app.router.add_get("/", self.index)
        app.router.add_get("/static/{name}", self.static_file)
        api = web.RouteTableDef()

        @api.get("/api/status")
        async def api_status(request):
            status = await self.service.status(force=request.query.get("force") == "1")
            return web.json_response({"ok": True, "status": status})

        @api.get("/api/recent")
        async def api_recent(request):
            try:
                limit = max(1, min(50, int(request.query.get("limit", "10"))))
            except ValueError:
                limit = 10
            sessions = await self.service.recent_sessions(limit)
            return web.json_response({"ok": True, "sessions": sessions})

        @api.get("/api/folders")
        async def api_folders(request):
            path = request.query.get("path", "Projects")
            view = await self.service.folder_view(path)
            return web.json_response({"ok": True, **view})

        @api.get("/api/models")
        async def api_models(request):
            force = request.query.get("force") == "1"
            models = await self.service.models(force=force)
            out = []
            for m in models:
                out.append(
                    {
                        "id": m.get("modelID") or m.get("id"),
                        "modelID": m.get("modelID") or m.get("id"),
                        "providerID": m.get("providerID"),
                        "name": m.get("name") or m.get("modelID") or m.get("id"),
                        "variants": m.get("variants") or [],
                    }
                )
            default = await self.service.default_model_ref()
            return web.json_response({"ok": True, "models": out, "default": default})

        @api.post("/api/sessions")
        async def api_create_session(request):
            body = await self._body(request)
            directory = body.get("directory")
            if not isinstance(directory, str) or not directory.strip():
                raise DraftError("Не указана папка")
            session = await self.service.create_session(
                directory,
                model=body.get("model") if isinstance(body.get("model"), dict) else None,
                title=body.get("title") if isinstance(body.get("title"), str) else None,
            )
            return web.json_response({"ok": True, "session": session})

        @api.get("/api/sessions/{sid}")
        async def api_session_detail(request):
            sid = request.match_info["sid"]
            detail = await self.service.session_detail(sid)
            draft = self.service.get_draft(WEB_SCOPE, sid)
            settings = self.service.settings()
            return web.json_response(
                {
                    "ok": True,
                    "session": detail["session"],
                    "raw_session": detail["raw_session"],
                    "messages": detail["messages"],
                    "permissions": detail["permissions"],
                    "forms": detail["forms"],
                    "draft": draft,
                    "settings": settings,
                    "pulse_sig": detail["pulse_sig"],
                    "online": True,
                }
            )

        @api.get("/api/sessions/{sid}/pulse")
        async def api_session_pulse(request):
            sid = request.match_info["sid"]
            pulse = await self.service.session_pulse(sid)
            return web.json_response({"ok": True, **pulse})

        @api.post("/api/sessions/{sid}/model")
        async def api_set_model(request):
            sid = request.match_info["sid"]
            body = await self._body(request)
            model = body.get("model") if isinstance(body.get("model"), dict) else body
            await self.service.change_model(sid, model)
            return web.json_response({"ok": True})

        @api.post("/api/sessions/{sid}/interrupt")
        async def api_interrupt(request):
            sid = request.match_info["sid"]
            res = await self.service.client.interrupt(sid)
            return web.json_response({"ok": True, "result": res, "interrupted": res.get("interrupted")})

        @api.post("/api/sessions/{sid}/send")
        async def api_send(request):
            sid = request.match_info["sid"]
            body = await self._body(request)
            delivery = body.get("delivery")
            if delivery not in (None, "queue", "steer"):
                raise DraftError("Некорректный режим доставки")
            result = await self.service.send_draft(WEB_SCOPE, sid, delivery=delivery, origin="web")
            self.notifier.wake(0.2)
            return web.json_response({"ok": True, **result})

        @api.post("/api/sessions/{sid}/permission/{rid}")
        async def api_permission(request):
            sid = request.match_info["sid"]
            rid = request.match_info["rid"]
            body = await self._body(request)
            decision = body.get("decision")
            if decision not in ("once", "reject"):
                raise DraftError("Разрешены только once/reject")
            await self.service.reply_permission(sid, rid, decision)
            self.notifier.broadcast("permission", session_id=sid, request_id=rid, decision=decision)
            self.notifier.wake(0.2)
            return web.json_response({"ok": True})

        @api.post("/api/sessions/{sid}/form/{fid}")
        async def api_form_reply(request):
            sid = request.match_info["sid"]
            fid = request.match_info["fid"]
            body = await self._body(request)
            raw_answer = body.get("answer")
            if not isinstance(raw_answer, dict):
                raise DraftError("Некорректный ответ формы")
            forms = await self.service.client.list_session_forms(sid)
            form = next((f for f in forms if str(f.get("id")) == fid), None)
            if form is None:
                all_forms = await self.service.pending_forms()
                form = next((f for f in all_forms if str(f.get("id")) == fid), None)
            if form is None:
                raise DraftError("Форма не найдена или уже закрыта")
            ok, validated = forms_mod.validate_answers(form, raw_answer)
            if not ok:
                raise DraftError(str(validated))
            await self.service.reply_form(sid, fid, validated)  # type: ignore[arg-type]
            self.notifier.notify_form_closed(fid)
            self.notifier.broadcast("form", session_id=sid, form_id=fid)
            self.notifier.wake(0.2)
            return web.json_response({"ok": True, "answer": validated})

        @api.delete("/api/sessions/{sid}/form/{fid}")
        async def api_form_cancel(request):
            sid = request.match_info["sid"]
            fid = request.match_info["fid"]
            await self.service.cancel_form(sid, fid)
            self.notifier.notify_form_closed(fid)
            self.notifier.broadcast("form", session_id=sid, form_id=fid, cancelled=True)
            return web.json_response({"ok": True})

        # --- drafts -------------------------------------------------------
        @api.get("/api/drafts/{sid}")
        async def api_get_draft(request):
            sid = request.match_info["sid"]
            return web.json_response({"ok": True, "draft": self.service.get_draft(WEB_SCOPE, sid)})

        @api.put("/api/drafts/{sid}")
        async def api_put_draft(request):
            sid = request.match_info["sid"]
            body = await self._body(request)
            text = body.get("text", "")
            if not isinstance(text, str):
                raise DraftError("Текст должен быть строкой")
            draft = self.store.set_draft_text(WEB_SCOPE, sid, text)
            return web.json_response({"ok": True, "draft": draft})

        @api.post("/api/drafts/{sid}")
        async def api_put_draft_beacon(request):
            # sendBeacon при закрытии вкладки умеет только POST
            return await api_put_draft(request)

        @api.delete("/api/drafts/{sid}")
        async def api_clear_draft(request):
            sid = request.match_info["sid"]
            self.store.clear_draft(WEB_SCOPE, sid)
            return web.json_response({"ok": True, "draft": self.service.get_draft(WEB_SCOPE, sid)})

        @api.post("/api/drafts/{sid}/attachments")
        async def api_add_attachment(request):
            sid = request.match_info["sid"]
            if not request.content_type.startswith("multipart/"):
                raise DraftError("Ожидается multipart/form-data")
            reader = await request.multipart()
            added = []
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name not in ("file", "files"):
                    continue
                data = await part.read(decode=False)
                fname = part.filename or "file"
                mime = part.headers.get("Content-Type") or "application/octet-stream"
                if len(data) > MAX_UPLOAD_BYTES:
                    raise DraftError("Файл больше 20 МБ")
                await self.service.add_draft_attachment(WEB_SCOPE, sid, fname, mime, data)
                added.append(fname)
            if not added:
                raise DraftError("Файл не передан")
            draft = self.service.get_draft(WEB_SCOPE, sid)
            return web.json_response({"ok": True, "draft": draft, "added": added})

        @api.delete("/api/drafts/{sid}/attachments/{aid}")
        async def api_remove_attachment(request):
            sid = request.match_info["sid"]
            aid = request.match_info["aid"]
            if not self.store.remove_draft_attachment(WEB_SCOPE, sid, aid):
                raise DraftError("Вложение не найдено")
            return web.json_response({"ok": True, "draft": self.service.get_draft(WEB_SCOPE, sid)})

        @api.post("/api/drafts/{sid}/voice")
        async def api_add_voice(request):
            sid = request.match_info["sid"]
            if not request.content_type.startswith("multipart/"):
                raise DraftError("Ожидается multipart/form-data")
            reader = await request.multipart()
            audio = b""
            fname = "voice.webm"
            mime = "audio/webm"
            while True:
                part = await reader.next()
                if part is None:
                    break
                if part.name not in ("audio", "file", "voice"):
                    continue
                audio = await part.read(decode=False)
                fname = part.filename or fname
                mime = part.headers.get("Content-Type") or mime
            if not audio:
                raise DraftError("Аудио не передано")
            if len(audio) > MAX_UPLOAD_BYTES:
                raise DraftError("Аудио больше 20 МБ")
            fid, text, draft = await self.service.add_voice(WEB_SCOPE, sid, audio, fname, mime)
            return web.json_response({"ok": True, "fragment_id": fid, "text": text, "draft": draft})

        @api.delete("/api/drafts/{sid}/fragments/{fid}")
        async def api_remove_fragment(request):
            sid = request.match_info["sid"]
            fid = request.match_info["fid"]
            if not self.store.remove_draft_fragment(WEB_SCOPE, sid, fid):
                raise DraftError("Фрагмент не найден")
            return web.json_response({"ok": True, "draft": self.service.get_draft(WEB_SCOPE, sid)})

        # --- settings -----------------------------------------------------
        @api.get("/api/settings")
        async def api_get_settings(request):
            return web.json_response({"ok": True, "settings": self.service.settings()})

        @api.patch("/api/settings")
        async def api_patch_settings(request):
            body = await self._body(request)
            updated = self.store.update_settings(body)
            self.notifier.broadcast("settings", settings=updated)
            return web.json_response({"ok": True, "settings": updated})

        # --- media --------------------------------------------------------
        @api.get("/api/media/{mid}")
        async def api_media(request):
            mid = request.match_info["mid"]
            data, row = await self.service.fetch_cached_media(mid)
            mime = row.get("mime") or "application/octet-stream"
            headers = {"Cache-Control": "private, max-age=3600"}
            if request.query.get("download") == "1":
                name = row.get("name") or "file"
                headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{_quote_filename(name)}"
            elif request.query.get("preview") == "1" and mime.startswith("image/"):
                preview = media_mod.make_preview(data, 640)
                if preview:
                    return web.Response(body=preview, content_type="image/jpeg", headers=headers)
            return web.Response(body=data, content_type=mime.split(";")[0].strip() or "application/octet-stream", headers=headers)

        # --- SSE ----------------------------------------------------------
        @api.get("/api/events")
        async def api_events(request):
            resp = web.StreamResponse(
                status=200,
                headers={
                    "Content-Type": "text/event-stream",
                    "Cache-Control": "no-cache",
                    "X-Accel-Buffering": "no",
                    "Connection": "keep-alive",
                },
            )
            await resp.prepare(request)
            q = self.notifier.subscribe()
            try:
                await resp.write(b": connected\n\n")
                last_heartbeat = time.monotonic()
                while not self._stop_event.is_set():
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=0.5)
                        data = json.dumps(event, ensure_ascii=False)
                        await resp.write(f"data: {data}\n\n".encode("utf-8"))
                        last_heartbeat = time.monotonic()
                    except asyncio.TimeoutError:
                        if self._stop_event.is_set():
                            break
                        if time.monotonic() - last_heartbeat >= 15.0:
                            await resp.write(b": heartbeat\n\n")
                            last_heartbeat = time.monotonic()
            except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
                pass
            finally:
                self.notifier.unsubscribe(q)
            return resp

        app.add_routes(api)
        return app

    # --- middleware / helpers --------------------------------------------
    def _local_hosts(self) -> set[str]:
        port = self.config.web_port
        return {
            f"127.0.0.1:{port}",
            f"localhost:{port}",
            f"{self.config.web_host}:{port}",
            f"[::1]:{port}",
        }

    def _allowed_hosts(self) -> set[str]:
        hosts = self._local_hosts()
        for host in self._public_hosts:
            hosts.add(host)
            hosts.add(f"{host}:443")
        return hosts

    def _allowed_origins(self) -> set[str]:
        origins = {f"http://{h}" for h in self._local_hosts()}
        for host in self._public_hosts:
            origins.add(f"https://{host}")
            origins.add(f"https://{host}:443")
        return origins

    @staticmethod
    def _request_host(request: web.Request) -> str:
        return (request.headers.get("Host") or "").strip().lower()

    def _is_local_host(self, request: web.Request) -> bool:
        return self._request_host(request) in self._local_hosts()

    @web.middleware
    async def _host_middleware(self, request: web.Request, handler):
        host = self._request_host(request)
        if host not in self._allowed_hosts():
            return json_error(403, "Недопустимый Host")
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("Origin")
            if origin and origin.rstrip("/") not in self._allowed_origins():
                return json_error(403, "Недопустимый Origin")
        return await handler(request)

    @staticmethod
    def _is_https(request: web.Request) -> bool:
        proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        return proto == "https" or request.scheme == "https"

    def _check_session(self, request: web.Request) -> bool:
        if self._session is None:
            return False
        token = request.cookies.get(auth_mod.SESSION_COOKIE, "")
        return self._session.verify(token)

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler):
        # Доступ через локальный SSH-туннель (Host 127.0.0.1:8787) уже требует SSH-ключ.
        if self._is_local_host(request):
            return await handler(request)
        if request.path == "/login":
            return await handler(request)
        if self._check_session(request):
            return await handler(request)
        if request.path.startswith("/api/"):
            return json_error(401, "Требуется вход", auth_required=True)
        if request.method in ("GET", "HEAD"):
            return web.Response(status=302, headers={"Location": "/login", "Cache-Control": "no-store"})
        return json_error(401, "Требуется вход", auth_required=True)

    @staticmethod
    def _client_ip(request: web.Request) -> str:
        real = (request.headers.get("X-Real-IP") or "").strip()
        if real:
            return real[:64]
        xff = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if xff:
            return xff[:64]
        return (request.remote or "unknown")[:64]

    def _prune_failures(self, ip: str, now: float) -> list[float]:
        fresh = [ts for ts in self._login_failures.get(ip, []) if now - ts < LOGIN_FAILURE_WINDOW]
        if fresh:
            self._login_failures[ip] = fresh
        else:
            self._login_failures.pop(ip, None)
        if len(self._login_failures) > 500:
            for key in list(self._login_failures):
                self._prune_failures(key, now)
        return fresh

    def _login_retry_after(self, ip: str) -> int:
        now = time.time()
        failures = self._prune_failures(ip, now)
        if len(failures) < LOGIN_FAILURE_LIMIT:
            return 0
        return max(1, int(math.ceil(failures[0] + LOGIN_FAILURE_WINDOW - now)))

    def _record_login_failure(self, ip: str) -> None:
        now = time.time()
        failures = self._prune_failures(ip, now)
        failures.append(now)
        self._login_failures[ip] = failures[-20:]

    def _login_page(
        self, error: str = "", status: int = 200, extra_headers: dict[str, str] | None = None
    ) -> web.Response:
        body = LOGIN_TEMPLATE.replace("{{ERROR}}", html.escape(error))
        headers = {
            "Cache-Control": "no-store",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
            ),
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        }
        if extra_headers:
            headers.update(extra_headers)
        return web.Response(text=body, status=status, content_type="text/html", headers=headers)

    async def login_page(self, request: web.Request) -> web.StreamResponse:
        if self._is_local_host(request) or self._check_session(request):
            return web.Response(status=303, headers={"Location": "/", "Cache-Control": "no-store"})
        if self._session is None:
            return self._login_page("Вход не настроен на сервере.", status=503)
        return self._login_page()

    async def login_submit(self, request: web.Request) -> web.StreamResponse:
        if self._session is None:
            return self._login_page("Вход не настроен на сервере.", status=503)
        ip = self._client_ip(request)
        retry_after = self._login_retry_after(ip)
        if retry_after > 0:
            return self._login_page(
                f"Слишком много попыток. Повторите через {retry_after} с.",
                status=429,
                extra_headers={"Retry-After": str(retry_after)},
            )
        if request.content_length and request.content_length > 4096:
            return self._login_page("Слишком большой запрос.", status=413)
        try:
            form = await request.post()
        except Exception:
            return self._login_page("Некорректная форма.", status=400)
        password = form.get("password")
        if not isinstance(password, str) or not auth_mod.verify_password(password, self.config.web_password_hash):
            self._record_login_failure(ip)
            log.warning("Web login failed from %s", ip)
            return self._login_page("Неверный пароль.", status=401)
        self._login_failures.pop(ip, None)
        token = self._session.create()
        resp = web.Response(status=303, headers={"Location": "/", "Cache-Control": "no-store"})
        resp.set_cookie(
            auth_mod.SESSION_COOKIE,
            token,
            max_age=self._session.max_age,
            path="/",
            httponly=True,
            secure=self._is_https(request) or not self._is_local_host(request),
            samesite="Lax",
        )
        log.info("Web login ok from %s", ip)
        return resp

    async def logout(self, request: web.Request) -> web.StreamResponse:
        resp = web.Response(status=303, headers={"Location": "/login", "Cache-Control": "no-store"})
        resp.del_cookie(auth_mod.SESSION_COOKIE, path="/")
        return resp

    @staticmethod
    async def _body(request: web.Request) -> dict[str, Any]:
        if not request.can_read_body:
            return {}
        try:
            data = await request.json()
        except json.JSONDecodeError:
            raise DraftError("Некорректный JSON")
        if not isinstance(data, dict):
            raise DraftError("Ожидается JSON-объект")
        return data

    # --- static -----------------------------------------------------------
    async def index(self, request: web.Request) -> web.StreamResponse:
        index = self.config.web_static_dir / "index.html"
        if not index.is_file():
            return web.Response(text="UI not found", status=500)
        return web.FileResponse(index, headers={"Cache-Control": "no-cache"})

    async def static_file(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if "/" in name or "\\" in name or name.startswith("."):
            raise web.HTTPNotFound()
        path = self.config.web_static_dir / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.FileResponse(path, headers={"Cache-Control": "no-cache"})

    # --- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        app = self.build()
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.config.web_host, self.config.web_port)
        await self._site.start()
        log.info("Web UI: http://%s:%s", self.config.web_host, self.config.web_port)

    async def stop(self) -> None:
        self._stop_event.set()
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None


def _quote_filename(name: str) -> str:
    from urllib.parse import quote

    return quote(name, safe="")
