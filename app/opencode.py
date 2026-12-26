"""Лёгкий асинхронный клиент OpenCode API 2.4.5 через туннель."""
from __future__ import annotations

import asyncio
from typing import Any
from urllib.parse import quote

import aiohttp


class OpenCodeError(Exception):
    def __init__(self, status: int, message: str, payload: Any = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.payload = payload


class OpenCodeOffline(OpenCodeError):
    def __init__(self, message: str = "Work-PC/OpenCode недоступны"):
        super().__init__(0, message)


class OpenCodeClient:
    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self._session: aiohttp.ClientSession | None = None
        self._auth = aiohttp.BasicAuth(username, password)

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=25, connect=5, sock_read=25)
            self._session = aiohttp.ClientSession(timeout=timeout)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise RuntimeError("OpenCodeClient.start() was not called")
        return self._session

    @staticmethod
    def _error_message(payload: Any, fallback: str) -> str:
        if isinstance(payload, dict):
            for key in ("message", "error", "details"):
                val = payload.get(key)
                if isinstance(val, str) and val:
                    return val
                if isinstance(val, dict):
                    msg = val.get("message") or val.get("error")
                    if isinstance(msg, str) and msg:
                        return msg
            data = payload.get("data")
            if isinstance(data, dict):
                msg = data.get("message") or data.get("error")
                if isinstance(msg, str) and msg:
                    return msg
        if isinstance(payload, str) and payload:
            return payload[:500]
        return fallback

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        raw: bool = False,
        timeout: aiohttp.ClientTimeout | None = None,
    ) -> Any:
        session = self._get_session()
        url = self.base_url + path
        kwargs: dict[str, Any] = {"auth": self._auth}
        if params:
            kwargs["params"] = {k: v for k, v in params.items() if v is not None}
        if json_body is not None:
            kwargs["json"] = json_body
        if data is not None:
            kwargs["data"] = data
        if headers:
            kwargs["headers"] = headers
        if timeout is not None:
            kwargs["timeout"] = timeout
        try:
            async with session.request(method, url, **kwargs) as resp:
                if raw and resp.status < 400:
                    return await resp.read()
                body = await resp.read()
                parsed: Any = None
                if body:
                    ctype = resp.headers.get("content-type", "")
                    if "json" in ctype:
                        try:
                            parsed = await resp.json(content_type=None)
                        except Exception:
                            parsed = body.decode("utf-8", "replace")
                    else:
                        parsed = body.decode("utf-8", "replace")
                if resp.status >= 400:
                    msg = self._error_message(parsed, f"HTTP {resp.status}")
                    # если ошибка в JSON-обёртке, попробуем достать вложенное
                    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
                        nested = parsed["data"]
                        if nested.get("message") or nested.get("error"):
                            msg = self._error_message(nested, msg)
                    raise OpenCodeError(resp.status, msg, parsed)
                if raw:
                    return body
                return parsed if parsed is not None else None
        except OpenCodeError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise OpenCodeOffline() from exc

    @staticmethod
    def _q(value: str) -> str:
        return quote(value, safe="")

    # --- info / sessions --------------------------------------------------
    async def info(self) -> dict[str, Any]:
        res = await self.request("GET", "/api/info", timeout=aiohttp.ClientTimeout(total=5, connect=3, sock_read=5))
        return res if isinstance(res, dict) else {}

    async def list_sessions(
        self,
        *,
        limit: int = 50,
        order: str = "desc",
        directory: str | None = None,
        show_children: bool = False,
        show_archived: bool = False,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": str(limit), "order": order}
        if directory:
            params["directory"] = directory
        if not show_children:
            params["parentID"] = "null"
        if not show_archived:
            params["archived"] = "false"
        res = await self.request("GET", "/api/session", params=params)
        data = res.get("data", []) if isinstance(res, dict) else []
        return [s for s in data if isinstance(s, dict)]

    async def get_session(self, session_id: str) -> dict[str, Any]:
        res = await self.request("GET", f"/api/session/{self._q(session_id)}")
        return res.get("data", {}) if isinstance(res, dict) else {}

    async def active_sessions(self) -> dict[str, dict[str, Any]]:
        res = await self.request("GET", "/api/session/active")
        data = res.get("data", {}) if isinstance(res, dict) else {}
        return data if isinstance(data, dict) else {}

    async def create_session(
        self,
        directory: str,
        model: dict[str, Any] | None = None,
        title: str | None = None,
        agent: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"location": {"directory": directory}}
        if model:
            body["model"] = model
        if title:
            body["title"] = title
        if agent:
            body["agent"] = agent
        if session_id:
            body["id"] = session_id
        res = await self.request("POST", "/api/session", json_body=body)
        return res.get("data", {}) if isinstance(res, dict) else {}

    async def list_messages(
        self,
        session_id: str,
        *,
        limit: int = 100,
        order: str = "desc",
        cursor: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": str(limit)}
        if cursor:
            params["cursor"] = cursor
        else:
            params["order"] = order
        res = await self.request("GET", f"/api/session/{self._q(session_id)}/message", params=params)
        return res if isinstance(res, dict) else {"data": [], "cursor": {}}

    async def recent_messages(self, session_id: str, max_messages: int = 200) -> list[dict[str, Any]]:
        """Последние сообщения в хронологическом порядке (старые -> новые)."""
        collected: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_ids: set[str] = set()
        for _ in range(8):
            res = await self.list_messages(session_id, limit=min(100, max_messages), order="desc", cursor=cursor)
            page = [m for m in res.get("data", []) if isinstance(m, dict)]
            for m in page:
                mid = m.get("id")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    collected.append(m)
            if len(collected) >= max_messages:
                break
            cursor = (res.get("cursor") or {}).get("next")
            if not cursor:
                break
        collected = collected[-max_messages:]
        # desc-выборка: новые сначала; развернём в хронологию
        collected.reverse()
        return collected

    async def send_prompt(
        self,
        session_id: str,
        text: str,
        *,
        files: list[dict[str, Any]] | None = None,
        delivery: str = "steer",
        message_id: str | None = None,
        resume: bool | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"text": text, "delivery": delivery}
        if files:
            body["files"] = files
        if message_id:
            body["id"] = message_id
        if resume is not None:
            body["resume"] = resume
        res = await self.request("POST", f"/api/session/{self._q(session_id)}/prompt", json_body=body)
        return res.get("data", {}) if isinstance(res, dict) else {}

    async def interrupt(self, session_id: str, resume: bool | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if resume is not None:
            params["resume"] = "true" if resume else "false"
        res = await self.request("POST", f"/api/session/{self._q(session_id)}/interrupt", params=params)
        return res if isinstance(res, dict) else {}

    async def set_model(self, session_id: str, model: dict[str, Any]) -> None:
        await self.request("POST", f"/api/session/{self._q(session_id)}/model", json_body={"model": model})

    # --- models / agents --------------------------------------------------
    async def list_models(self) -> list[dict[str, Any]]:
        res = await self.request("GET", "/api/model", params={"types": "chat"})
        data = res.get("data", []) if isinstance(res, dict) else []
        return [m for m in data if isinstance(m, dict) and m.get("enabled", True)]

    async def default_model(self) -> dict[str, Any] | None:
        try:
            res = await self.request("GET", "/api/model/default")
            m = res.get("data") if isinstance(res, dict) else None
            return m if isinstance(m, dict) else None
        except OpenCodeError:
            return None

    async def list_agents(self) -> list[dict[str, Any]]:
        res = await self.request("GET", "/api/agent")
        data = res.get("data", []) if isinstance(res, dict) else []
        return [a for a in data if isinstance(a, dict)]

    # --- filesystem -------------------------------------------------------
    async def list_dir(self, path: str = "Projects") -> dict[str, Any]:
        res = await self.request("GET", "/api/fs/list", params={"path": path})
        return res if isinstance(res, dict) else {"data": []}

    async def read_file(self, path: str) -> bytes:
        # path относительно домашнего каталога пользователя
        return await self.request("GET", f"/api/fs/read/{self._q(path)}", raw=True)

    # --- permissions / forms ---------------------------------------------
    async def list_permissions(self, directory: str | None = None) -> list[dict[str, Any]]:
        path = "/api/permission/request"
        if directory:
            path += f"?location%5Bdirectory%5D={self._q(directory)}"
        res = await self.request("GET", path)
        data = res.get("data", []) if isinstance(res, dict) else []
        return [p for p in data if isinstance(p, dict)]

    async def list_session_permissions(self, session_id: str) -> list[dict[str, Any]]:
        res = await self.request("GET", f"/api/session/{self._q(session_id)}/permission")
        data = res.get("data", []) if isinstance(res, dict) else []
        return [p for p in data if isinstance(p, dict)]

    async def reply_permission(
        self, session_id: str, request_id: str, decision: str, message: str | None = None
    ) -> None:
        if decision not in ("once", "reject"):
            raise ValueError("Разрешены только once/reject")
        body: dict[str, Any] = {"decision": decision}
        if message:
            body["message"] = message
        await self.request(
            "POST",
            f"/api/session/{self._q(session_id)}/permission/{self._q(request_id)}/reply",
            json_body=body,
        )

    async def list_forms(self, directory: str | None = None) -> list[dict[str, Any]]:
        path = "/api/form"
        if directory:
            path += f"?location%5Bdirectory%5D={self._q(directory)}"
        res = await self.request("GET", path)
        data = res.get("data", []) if isinstance(res, dict) else []
        return [f for f in data if isinstance(f, dict)]

    async def list_session_forms(self, session_id: str) -> list[dict[str, Any]]:
        res = await self.request("GET", f"/api/session/{self._q(session_id)}/form")
        data = res.get("data", []) if isinstance(res, dict) else []
        return [f for f in data if isinstance(f, dict)]

    async def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any]) -> None:
        await self.request(
            "POST",
            f"/api/session/{self._q(session_id)}/form/{self._q(form_id)}/reply",
            json_body={"answer": answer},
        )

    async def delete_form(self, session_id: str, form_id: str) -> None:
        await self.request(
            "DELETE",
            f"/api/session/{self._q(session_id)}/form/{self._q(form_id)}",
        )

    # --- media ------------------------------------------------------------
    async def get_media(self, hash_value: str) -> bytes:
        return await self.request("GET", f"/api/experimental/media/{self._q(hash_value)}", raw=True)

    async def get_blob_content(self, blob_id: str) -> bytes:
        return await self.request("GET", f"/api/experimental/blob/{self._q(blob_id)}/content", raw=True)

    async def create_blob(
        self, data: bytes, *, name: str | None = None, session_id: str | None = None, mime: str = "application/octet-stream"
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if name:
            params["name"] = name
        if session_id:
            params["sessionID"] = session_id
        res = await self.request(
            "POST",
            "/api/experimental/blob",
            params=params,
            data=data,
            headers={"Content-Type": mime},
        )
        return res.get("data", {}) if isinstance(res, dict) else {}

    # --- SSE --------------------------------------------------------------
    async def event_lines(self):
        """Асинхронный генератор распарсенных JSON-событий SSE (/api/event)."""
        session = self._get_session()
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=None)
        url = self.base_url + "/api/event"
        try:
            async with session.get(url, auth=self._auth, timeout=timeout, headers={"Accept": "text/event-stream"}) as resp:
                if resp.status != 200:
                    text = await resp.text()
                    raise OpenCodeError(resp.status, self._error_message(text, f"HTTP {resp.status}"))
                buf: list[str] = []
                async for raw in resp.content:
                    try:
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                    except Exception:
                        continue
                    if line.startswith(":") or line.startswith("event:") or line.startswith("id:") or line.startswith("retry:"):
                        continue
                    if line.startswith("data:"):
                        buf.append(line[5:].lstrip())
                        continue
                    if line == "":
                        if not buf:
                            continue
                        payload = "\n".join(buf)
                        buf.clear()
                        try:
                            import json

                            data = json.loads(payload)
                        except Exception:
                            continue
                        if isinstance(data, dict):
                            yield data
        except OpenCodeError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            raise OpenCodeOffline() from exc
