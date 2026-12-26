"""Сервисный слой: сессии, модели, черновики, отправка, статусы, медиа."""
from __future__ import annotations

import asyncio
import hashlib
import json
import posixpath
import secrets
import time
from typing import Any
from urllib.parse import quote

from . import media
from .config import Config, MAX_UPLOAD_BYTES, workstation_home
from .database import Store
from .messages import normalize_messages
from .opencode import OpenCodeClient, OpenCodeError, OpenCodeOffline

PROJECTS_ROOT_ABS = workstation_home() + "/Projects"
PROJECTS_ROOT_REL = "Projects"


class BusyError(Exception):
    pass


class DraftError(Exception):
    pass


class AppService:
    def __init__(self, config: Config, store: Store, client: OpenCodeClient):
        self.config = config
        self.store = store
        self.client = client
        self._status_cache: tuple[float, dict[str, Any]] | None = None
        self._status_lock = asyncio.Lock()
        self._models_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._dirs_cache: tuple[float, list[str]] | None = None

    # --- status -----------------------------------------------------------
    async def status(self, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and self._status_cache and now - self._status_cache[0] < 2.5:
            return self._status_cache[1]
        async with self._status_lock:
            now = time.monotonic()
            if not force and self._status_cache and now - self._status_cache[0] < 2.5:
                return self._status_cache[1]
            try:
                info = await self.client.info()
                res = {
                    "online": True,
                    "version": info.get("version"),
                    "hostname": info.get("hostname"),
                    "error": None,
                }
            except OpenCodeError as exc:
                res = {"online": False, "version": None, "hostname": None, "error": str(exc)}
            self._status_cache = (time.monotonic(), res)
            return res

    # --- settings/models --------------------------------------------------
    def settings(self) -> dict[str, Any]:
        return self.store.get_settings()

    @staticmethod
    def model_ref(model_info: dict[str, Any]) -> dict[str, Any]:
        model_id = model_info.get("modelID") or model_info.get("id")
        return {
            "id": model_id,
            "providerID": model_info.get("providerID"),
            "variant": model_info.get("variant") or "default",
        }

    @staticmethod
    def model_label(ref: dict[str, Any] | None) -> str:
        if not ref:
            return "модель не выбрана"
        return f"{ref.get('providerID')}/{ref.get('id')}" + (
            f" ({ref.get('variant')})" if ref.get("variant") and ref.get("variant") != "default" else ""
        )

    async def models(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        if not force and self._models_cache and now - self._models_cache[0] < 60:
            return self._models_cache[1]
        models = await self.client.list_models()
        self._models_cache = (time.monotonic(), models)
        return models

    async def default_model_ref(self) -> dict[str, Any] | None:
        last = self.settings().get("last_model")
        if isinstance(last, dict) and last.get("id") and last.get("providerID"):
            return last
        m = await self.client.default_model()
        if m:
            return self.model_ref(m)
        try:
            models = await self.models()
            if models:
                return self.model_ref(models[0])
        except OpenCodeError:
            pass
        return None

    async def save_last_model(self, ref: dict[str, Any]) -> None:
        self.store.update_settings({"last_model": ref})

    # --- session enrichment ----------------------------------------------
    @staticmethod
    def _is_archived(s: dict[str, Any]) -> bool:
        t = s.get("time") or {}
        return bool(t.get("archived")) if isinstance(t, dict) else False

    @staticmethod
    def _session_status(
        s: dict[str, Any],
        active: dict[str, Any],
        perm_sessions: set[str],
        form_sessions: set[str],
    ) -> str:
        sid = s.get("id")
        if sid in perm_sessions or sid in form_sessions:
            return "pending"
        if sid in active:
            return "running"
        if s.get("outcome") == "failed":
            return "error"
        return "idle"

    def enrich_session(
        self,
        s: dict[str, Any],
        active: dict[str, Any] | None = None,
        perm_sessions: set[str] | None = None,
        form_sessions: set[str] | None = None,
    ) -> dict[str, Any]:
        active = active or {}
        perm_sessions = perm_sessions or set()
        form_sessions = form_sessions or set()
        directory = (s.get("location") or {}).get("directory") or ""
        t = s.get("time") or {}
        status = self._session_status(s, active, perm_sessions, form_sessions)
        return {
            "id": s.get("id"),
            "title": s.get("title") or "Без названия",
            "directory": directory,
            "folder": posixpath.basename(directory.rstrip("/")) or directory,
            "parentID": s.get("parentID"),
            "archived": self._is_archived(s),
            "created": t.get("created"),
            "updated": t.get("updated"),
            "model": s.get("model"),
            "agent": s.get("agent"),
            "outcome": s.get("outcome"),
            "running": s.get("id") in active,
            "status": status,
        }

    @staticmethod
    def session_directory(session: dict[str, Any] | None) -> str:
        if not isinstance(session, dict):
            return ""
        loc = session.get("location")
        if isinstance(loc, dict):
            return str(loc.get("directory") or "")
        return ""

    async def _pending_in_dir(self, directory: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        perms, forms = await asyncio.gather(
            self.client.list_permissions(directory=directory),
            self.client.list_forms(directory=directory),
        )
        return perms, forms

    async def pending_for_dirs(
        self, directories: Any
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Pending permissions/forms по списку каталогов (OpenCode фильтрует по location)."""
        dirs = sorted({str(d) for d in directories if d})
        if not dirs:
            return [], []
        results = await asyncio.gather(*(self._pending_in_dir(d) for d in dirs))
        perms: list[dict[str, Any]] = []
        forms: list[dict[str, Any]] = []
        seen_p: set[str] = set()
        seen_f: set[str] = set()
        for p_list, f_list in results:
            for p in p_list:
                pid = str(p.get("id") or "")
                if pid and pid not in seen_p:
                    seen_p.add(pid)
                    perms.append(p)
            for f in f_list:
                fid = str(f.get("id") or "")
                if fid and fid not in seen_f:
                    seen_f.add(fid)
                    forms.append(f)
        return perms, forms

    async def _pending_maps(
        self, directories: Any
    ) -> tuple[set[str], set[str], list[dict[str, Any]], list[dict[str, Any]]]:
        perms, forms = await self.pending_for_dirs(directories)
        perm_sessions = {p.get("sessionID") for p in perms if p.get("sessionID")}
        form_sessions = {f.get("sessionID") for f in forms if f.get("sessionID")}
        return perm_sessions, form_sessions, perms, forms

    async def recent_sessions(self, limit: int = 10) -> list[dict[str, Any]]:
        settings = self.settings()
        sessions, active = await asyncio.gather(
            self.client.list_sessions(
                limit=limit,
                order="desc",
                show_children=settings["show_children"],
                show_archived=settings["show_archived"],
            ),
            self.client.active_sessions(),
        )
        dirs = [self.session_directory(s) for s in sessions]
        pending = await self._pending_maps(dirs)
        perm_sessions, form_sessions, _perms, _forms = pending
        result = [
            self.enrich_session(s, active, perm_sessions, form_sessions)
            for s in sessions
        ]
        result.sort(key=lambda x: x.get("updated") or 0, reverse=True)
        return result[:limit]

    async def sessions_in_directory(self, directory: str) -> list[dict[str, Any]]:
        settings = self.settings()
        sessions, active, pending = await asyncio.gather(
            self.client.list_sessions(
                limit=100,
                order="desc",
                directory=directory,
                show_children=settings["show_children"],
                show_archived=settings["show_archived"],
            ),
            self.client.active_sessions(),
            self._pending_maps([directory]),
        )
        perm_sessions, form_sessions, _perms, _forms = pending
        result = [self.enrich_session(s, active, perm_sessions, form_sessions) for s in sessions]
        result.sort(key=lambda x: x.get("updated") or 0, reverse=True)
        return result

    async def folder_view(self, path: str | None = None) -> dict[str, Any]:
        rel = self.normalize_project_path(path or PROJECTS_ROOT_REL)
        directory_abs = workstation_home() + "/" + rel
        listing, sessions_data, active, pending = await asyncio.gather(
            self.client.list_dir(rel),
            self._list_dir_sessions(rel),
            self.client.active_sessions(),
            self._pending_maps([directory_abs]),
        )
        dirs = []
        for entry in listing.get("data", []) if isinstance(listing, dict) else []:
            if not isinstance(entry, dict) or entry.get("type") != "directory":
                continue
            epath = str(entry.get("path") or "").rstrip("/")
            if not epath:
                continue
            # API возвращает пути относительно домашнего каталога: Projects/...
            if epath.startswith("Projects/"):
                child_rel = epath
            else:
                child_rel = posixpath.join(rel, epath)
            dirs.append({"name": posixpath.basename(child_rel), "path": child_rel})
        dirs.sort(key=lambda d: d["name"].lower())
        perm_sessions, form_sessions, _p, _f = pending
        sessions = [self.enrich_session(s, active, perm_sessions, form_sessions) for s in sessions_data]
        sessions.sort(key=lambda x: x.get("updated") or 0, reverse=True)
        parts = rel.split("/")
        crumbs = []
        acc = ""
        for part in parts:
            acc = part if not acc else acc + "/" + part
            crumbs.append({"name": part, "path": acc})
        parent = None
        if rel != PROJECTS_ROOT_REL:
            parent_rel = posixpath.dirname(rel)
            if parent_rel == PROJECTS_ROOT_REL or parent_rel.startswith(PROJECTS_ROOT_REL + "/"):
                parent = parent_rel
        return {
            "path": rel,
            "directory": directory_abs,
            "parent": parent,
            "crumbs": crumbs,
            "dirs": dirs,
            "sessions": sessions,
        }

    async def _list_dir_sessions(self, rel: str) -> list[dict[str, Any]]:
        settings = self.settings()
        directory = workstation_home() + "/" + rel
        return await self.client.list_sessions(
            limit=100,
            order="desc",
            directory=directory,
            show_children=settings["show_children"],
            show_archived=settings["show_archived"],
        )

    @staticmethod
    def normalize_project_path(path: str) -> str:
        raw = (path or PROJECTS_ROOT_REL).strip()
        home = workstation_home()
        if raw.startswith(home + "/"):
            raw = raw[len(home) + 1:]
        raw = raw.strip("/")
        if raw.startswith("Projects"):
            rel = raw
        else:
            rel = "Projects/" + raw
        # нормализация без выхода за Projects
        norm = posixpath.normpath("/" + rel).lstrip("/")
        if norm != "Projects" and not norm.startswith("Projects/"):
            raise DraftError("Путь вне ~/Projects")
        if ".." in norm.split("/"):
            raise DraftError("Некорректный путь")
        return norm

    @staticmethod
    def validate_directory(directory: str) -> str:
        if not isinstance(directory, str):
            raise DraftError("Некорректная папка")
        d = directory.strip().rstrip("/")
        if not d.startswith("/"):
            d = workstation_home() + "/" + d.lstrip("/")
        norm = posixpath.normpath(d)
        if norm != PROJECTS_ROOT_ABS and not norm.startswith(PROJECTS_ROOT_ABS + "/"):
            raise DraftError("Сессии можно создавать только внутри ~/Projects")
        return norm

    @staticmethod
    def _last_message_sig(msg: dict[str, Any] | None) -> Any:
        if not isinstance(msg, dict):
            return None
        t = msg.get("time") or {}
        parts: list[Any] = []
        content = msg.get("content")
        if isinstance(content, list):
            for c in content:
                if not isinstance(c, dict):
                    continue
                ctype = c.get("type")
                if ctype == "text":
                    parts.append(["text", len(str(c.get("text") or ""))])
                elif ctype == "tool":
                    state = c.get("state") or {}
                    raw_content = state.get("content") if isinstance(state, dict) else None
                    content_sig: list[Any] = []
                    if isinstance(raw_content, list):
                        for item in raw_content:
                            if not isinstance(item, dict):
                                content_sig.append(type(item).__name__)
                            elif item.get("type") == "text":
                                content_sig.append(["text", len(str(item.get("text") or ""))])
                            elif item.get("type") == "file":
                                content_sig.append(
                                    [
                                        "file",
                                        item.get("mime"),
                                        item.get("name"),
                                        len(str(item.get("uri") or "")),
                                    ]
                                )
                            else:
                                content_sig.append([str(item.get("type"))])
                    elif raw_content is not None:
                        content_sig.append(type(raw_content).__name__)
                    parts.append(
                        [
                            "tool",
                            c.get("name"),
                            state.get("status") if isinstance(state, dict) else None,
                            content_sig,
                        ]
                    )
                elif ctype == "reasoning":
                    parts.append(["reasoning", len(str(c.get("text") or ""))])
                else:
                    parts.append([ctype])
        files_sig: list[Any] = []
        if msg.get("type") == "user" and isinstance(msg.get("files"), list):
            for f in msg["files"]:
                if isinstance(f, dict):
                    files_sig.append([f.get("name"), f.get("mime")])
        return {
            "id": msg.get("id"),
            "type": msg.get("type"),
            "time": t if isinstance(t, dict) else {},
            "parts": parts,
            "files": files_sig,
            "error": bool(msg.get("error")),
            "text_head": (str(msg.get("text") or "")[:80] if msg.get("type") == "user" else None),
        }

    def _pulse_sig(
        self,
        session: dict[str, Any],
        perms: list[dict[str, Any]],
        forms: list[dict[str, Any]],
        last_msg: dict[str, Any] | None,
        draft: dict[str, Any],
    ) -> str:
        payload = {
            "s": [
                session.get("id"),
                session.get("title"),
                session.get("status"),
                session.get("running"),
                session.get("updated"),
                session.get("model"),
                session.get("directory"),
            ],
            "p": [[p.get("id"), p.get("action"), p.get("resources")] for p in perms],
            "f": [[f.get("id"), f.get("title")] for f in forms],
            "m": self._last_message_sig(last_msg),
            "d": [
                hashlib.sha256(str(draft.get("text") or "").encode("utf-8", "replace")).hexdigest()[:12],
                [(a.get("id"), a.get("filename"), a.get("size")) for a in draft.get("attachments") or []],
                [(f.get("id"), f.get("text")) for f in draft.get("fragments") or []],
            ],
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:32]

    async def session_detail(self, session_id: str) -> dict[str, Any]:
        session = await self.client.get_session(session_id)
        messages, active, sid_perms, sid_forms = await asyncio.gather(
            self.client.recent_messages(session_id, max_messages=200),
            self.client.active_sessions(),
            self.client.list_session_permissions(session_id),
            self.client.list_session_forms(session_id),
        )
        perm_sessions = {p.get("sessionID") for p in sid_perms if p.get("sessionID")}
        form_sessions = {f.get("sessionID") for f in sid_forms if f.get("sessionID")}
        enriched = self.enrich_session(session, active, perm_sessions, form_sessions)
        normalized = normalize_messages(messages, self.store)
        draft = self.get_draft("web", session_id)
        last_msg = messages[-1] if messages else None
        return {
            "session": enriched,
            "raw_session": session,
            "messages": normalized,
            "raw_messages": messages,
            "permissions": sid_perms,
            "forms": sid_forms,
            "pulse_sig": self._pulse_sig(enriched, sid_perms, sid_forms, last_msg, draft),
        }

    async def session_pulse(self, session_id: str) -> dict[str, Any]:
        """Лёгкая проверка изменений сессии для веб-опроса (без полной истории)."""
        session, last_page, active, sid_perms, sid_forms = await asyncio.gather(
            self.client.get_session(session_id),
            self.client.list_messages(session_id, limit=1, order="desc"),
            self.client.active_sessions(),
            self.client.list_session_permissions(session_id),
            self.client.list_session_forms(session_id),
        )
        perm_sessions = {p.get("sessionID") for p in sid_perms if p.get("sessionID")}
        form_sessions = {f.get("sessionID") for f in sid_forms if f.get("sessionID")}
        enriched = self.enrich_session(session, active, perm_sessions, form_sessions)
        draft = self.get_draft("web", session_id)
        page_data = last_page.get("data") if isinstance(last_page, dict) else None
        last_msg = page_data[0] if isinstance(page_data, list) and page_data and isinstance(page_data[0], dict) else None
        return {
            "pulse_sig": self._pulse_sig(enriched, sid_perms, sid_forms, last_msg, draft),
            "session": enriched,
        }

    # --- pending interactions --------------------------------------------
    async def _known_session_dirs(self) -> list[str]:
        now = time.monotonic()
        if self._dirs_cache is not None and now - self._dirs_cache[0] < 20.0:
            return self._dirs_cache[1]
        sessions = await self.client.list_sessions(
            limit=100,
            order="desc",
            show_children=True,
            show_archived=False,
        )
        dirs = sorted({self.session_directory(s) for s in sessions if self.session_directory(s)})
        self._dirs_cache = (now, dirs)
        return dirs

    async def pending_interactions(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        dirs = await self._known_session_dirs()
        return await self.pending_for_dirs(dirs)

    async def pending_permissions(self) -> list[dict[str, Any]]:
        perms, _forms = await self.pending_interactions()
        return perms

    async def pending_forms(self) -> list[dict[str, Any]]:
        _perms, forms = await self.pending_interactions()
        return forms

    async def reply_permission(self, session_id: str, request_id: str, decision: str) -> None:
        await self.client.reply_permission(session_id, request_id, decision)
        # чтобы карточка не пришла повторно, если запрос исчезнет/останется
        self.store.mark_interaction_delivered("permission", request_id)

    async def reply_form(self, session_id: str, form_id: str, answer: dict[str, Any]) -> None:
        await self.client.reply_form(session_id, form_id, answer)
        self.store.mark_interaction_delivered("form", form_id)

    async def cancel_form(self, session_id: str, form_id: str) -> None:
        await self.client.delete_form(session_id, form_id)
        self.store.mark_interaction_delivered("form", form_id)

    # --- create session ---------------------------------------------------
    async def create_session(
        self, directory: str, *, model: dict[str, Any] | None = None, title: str | None = None
    ) -> dict[str, Any]:
        directory = self.validate_directory(directory)
        if model is None:
            model = await self.default_model_ref()
        session = await self.client.create_session(directory=directory, model=model, title=(title or "").strip() or None)
        if model:
            await self.save_last_model(model)
        return session

    async def change_model(self, session_id: str, model: dict[str, Any]) -> None:
        ref = {"id": model.get("id") or model.get("modelID"), "providerID": model.get("providerID"), "variant": model.get("variant") or "default"}
        if not ref["id"] or not ref["providerID"]:
            raise DraftError("Некорректная модель")
        await self.client.set_model(session_id, ref)
        await self.save_last_model(ref)

    # --- drafts -----------------------------------------------------------
    def get_draft(self, scope: str, session_id: str) -> dict[str, Any]:
        return self.store.get_draft(scope, session_id)

    async def add_draft_attachment(
        self, scope: str, session_id: str, filename: str, mime: str, data: bytes
    ) -> dict[str, Any]:
        if len(data) > MAX_UPLOAD_BYTES:
            raise DraftError("Файл больше 20 МБ")
        if not data:
            raise DraftError("Пустой файл")
        self.store.add_draft_attachment(scope, session_id, filename, mime, data)
        return self.get_draft(scope, session_id)

    async def add_voice(
        self, scope: str, session_id: str, audio: bytes, filename: str = "voice.ogg", mime: str = "audio/ogg"
    ) -> tuple[str, str, dict[str, Any]]:
        from .groq import TranscriptionError, transcribe

        if len(audio) > MAX_UPLOAD_BYTES:
            raise DraftError("Аудио больше 20 МБ")
        try:
            text = await transcribe(self.config.groq_api_key, audio, filename, mime)
        except TranscriptionError as exc:
            raise DraftError(str(exc)) from exc
        fid, draft = self.store.add_draft_voice(scope, session_id, text)
        return fid, text, draft

    async def ensure_seen_seeded(self, session_id: str) -> None:
        if self.store.seen_has_session(session_id):
            return
        messages = await self.client.recent_messages(session_id, max_messages=100)
        ids = [str(m.get("id")) for m in messages if m.get("id")]
        ids.append("__seeded__")
        self.store.mark_seen(session_id, ids)

    async def send_draft(
        self,
        scope: str,
        session_id: str,
        *,
        delivery: str | None = None,
        origin: str = "web",
    ) -> dict[str, Any]:
        draft = self.store.get_draft(scope, session_id)
        text = draft.get("text") or ""
        attachments = self.store.get_draft_attachments_with_paths(scope, session_id)
        if not text.strip() and not attachments:
            raise DraftError("Черновик пуст")
        active = await self.client.active_sessions()
        busy = session_id in active
        if delivery is None:
            if busy:
                raise BusyError("Сессия занята")
            delivery = "steer"
        if delivery not in ("steer", "queue"):
            raise DraftError("Некорректный режим доставки")
        prompt_id = draft.get("prompt_id") or ("msg_" + secrets.token_hex(12))
        self.store.set_draft_prompt_id(scope, session_id, prompt_id)
        files: list[dict[str, Any]] = []
        for att in attachments:
            from pathlib import Path

            try:
                data = Path(att["path"]).read_bytes()
            except OSError as exc:
                raise DraftError(f"Не удалось прочитать вложение {att['filename']}") from exc
            if len(data) > MAX_UPLOAD_BYTES:
                raise DraftError(f"Файл {att['filename']} больше 20 МБ")
            files.append({"uri": media.data_uri_for_file(data, att["mime"]), "name": att["filename"]})
        await self.ensure_seen_seeded(session_id)
        result = await self.client.send_prompt(
            session_id,
            text,
            files=files or None,
            delivery=delivery,
            message_id=prompt_id,
        )
        if origin == "telegram":
            self.store.mark_tg_pending(session_id)
        self.store.clear_draft(scope, session_id)
        return {"result": result, "delivery": delivery, "prompt_id": prompt_id}

    # --- messages/media ---------------------------------------------------
    async def fetch_media_by_uri(self, uri: str) -> bytes:
        return await media.fetch_uri_bytes(self.client, uri)

    async def fetch_cached_media(self, media_id: str) -> tuple[bytes, dict[str, Any]]:
        row = self.store.get_media(media_id)
        if not row:
            raise DraftError("Медиа не найдено (обновите страницу)")
        data = await media.fetch_uri_bytes(self.client, row["uri"])
        return data, row
