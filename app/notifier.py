"""Фоновый наблюдатель: SSE + периодическая сверка, уведомления и live-события веба."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

from .database import Store
from .messages import assistant_text_and_files
from .opencode import OpenCodeClient, OpenCodeError, OpenCodeOffline
from .service import AppService

log = logging.getLogger("agent_console.notifier")

# Типы событий SSE, которые стоит обрабатывать немедленно (остальные игнорируем до плановой сверки).
RELEVANT_EVENT_PARTS = (
    "permission",
    "form",
    "session.execution",
    "session.text",
    "session.message",
    "session.tool",
    "session.updated",
    "session.created",
    "session.error",
)


class Notifier:
    def __init__(self, store: Store, client: OpenCodeClient, service: AppService):
        self.store = store
        self.client = client
        self.service = service
        # Колбэки задаются из main после создания бота (бот может быть отключён без токена).
        self.send_assistant: Callable[[str, dict[str, Any]], Awaitable[bool]] | None = None
        self.notify_permission: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.notify_form: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.send_completion: Callable[[str, str], Awaitable[None]] | None = None
        self.on_form_closed: Callable[[str], None] | None = None

        self._subscribers: set[asyncio.Queue] = set()
        self._wake = asyncio.Event()
        self._debounce_until = 0.0
        self._sync_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []
        self._stopping = False
        self._last_sync = 0.0
        self._prev_running: dict[str, bool] = {}
        self._last_updated: dict[str, Any] = {}
        self._known_dirs: set[str] = set()
        # настройки, которые влияют на содержимое веба
        self._settings_marker: dict[str, Any] | None = None

    # --- web live events --------------------------------------------------
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=50)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def broadcast(self, kind: str, **data: Any) -> None:
        payload = {"kind": kind, "ts": time.time(), **data}
        for q in list(self._subscribers):
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                # медленный клиент — пропускаем событие
                pass

    def wake(self, delay: float = 0.0) -> None:
        target = time.monotonic() + delay
        if target > self._debounce_until:
            self._debounce_until = target
        self._wake.set()

    def notify_form_closed(self, form_id: str) -> None:
        if self.on_form_closed is not None:
            try:
                self.on_form_closed(form_id)
            except Exception:
                log.exception("on_form_closed failed")

    # --- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        self._stopping = False
        self._tasks = [
            asyncio.create_task(self._sse_loop(), name="notifier-sse"),
            asyncio.create_task(self._sync_loop(), name="notifier-sync"),
        ]

    async def stop(self) -> None:
        self._stopping = True
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        self._tasks = []

    # --- SSE watcher ------------------------------------------------------
    async def _sse_loop(self) -> None:
        backoff = 2.0
        while not self._stopping:
            try:
                async for event in self.client.event_lines():
                    backoff = 2.0
                    etype = str(event.get("type") or "")
                    if any(part in etype for part in RELEVANT_EVENT_PARTS):
                        self.broadcast("opencode", type=etype)
                        self.wake(0.25)
                # поток завершился штатно — пауза и переподключение
                await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except OpenCodeOffline:
                # Work-PC offline — плановый sync тоже покажет offline
                self.wake(0.5)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 20.0)
            except OpenCodeError as exc:
                log.warning("SSE ошибка: %s", exc)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 20.0)
            except Exception:
                log.exception("SSE упал неожиданно")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 1.6, 20.0)

    # --- periodic sync ----------------------------------------------------
    async def _sync_loop(self) -> None:
        # небольшая пауза при старте, чтобы бот успел инициализироваться
        await asyncio.sleep(1.5)
        cleanup_at = 0.0
        while not self._stopping:
            try:
                await self._wake.wait()
            except asyncio.CancelledError:
                raise
            self._wake.clear()
            delay = self._debounce_until - time.monotonic()
            if delay > 0:
                await asyncio.sleep(min(delay, 5.0))
            try:
                await self.sync()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("sync failed")
            now = time.time()
            if now - cleanup_at > 3600:
                cleanup_at = now
                try:
                    self.store.cleanup_old()
                except Exception:
                    log.exception("cleanup failed")
            if self._stopping:
                break
            # следующий плановый опрос
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=5.0)
            except asyncio.TimeoutError:
                pass
            else:
                # проснулись по событию — цикл обработает его сверху
                continue

    async def sync(self) -> None:
        async with self._sync_lock:
            if not self._stopping:
                await self._sync_once()
                self._last_sync = time.time()

    # --- helpers ----------------------------------------------------------
    def _settings_marker_value(self) -> dict[str, Any]:
        s = self.service.settings()
        return {
            "all_notifications": s.get("all_notifications"),
            "show_children": s.get("show_children"),
            "show_archived": s.get("show_archived"),
            "notify_done": s.get("notify_done"),
            "notify_messages": s.get("notify_messages"),
            "busy_behavior": s.get("busy_behavior"),
            "last_model": s.get("last_model"),
        }

    def _check_settings_changed(self) -> None:
        cur = self._settings_marker_value()
        if self._settings_marker is not None and cur != self._settings_marker:
            self.broadcast("settings", settings=cur)
        self._settings_marker = cur

    async def _seed_session(self, session_id: str) -> None:
        try:
            messages = await self.client.recent_messages(session_id, max_messages=100)
        except OpenCodeOffline:
            raise
        except OpenCodeError:
            messages = []
        ids = [str(m.get("id")) for m in messages if m.get("id")]
        ids.append("__seeded__")
        self.store.mark_seen(session_id, ids)

    async def _sync_once(self) -> None:
        settings_before = self._settings_marker_value()
        self._check_settings_changed()
        try:
            sessions = await self.client.list_sessions(
                limit=40,
                order="desc",
                show_children=True,
                show_archived=False,
            )
            active = await self.client.active_sessions()
        except OpenCodeError as exc:
            # Work-PC offline: молча ждём; веб узнает статус сам через /api/status
            log.debug("sync: OpenCode недоступен: %s", exc)
            return

        settings = self.service.settings()

        # 1) pending permissions/forms — всегда показываем карточки
        # OpenCode отдаёт их только в разрезе location[directory], поэтому
        # опрашиваем каталоги всех известных сессий.
        for s in sessions:
            d = self.service.session_directory(s)
            if d:
                self._known_dirs.add(d)
        try:
            perms, forms = await self.service.pending_for_dirs(self._known_dirs)
        except OpenCodeError:
            perms, forms = [], []
        for p in perms:
            rid = str(p.get("id") or "")
            if not rid:
                continue
            if self.store.interaction_delivered("permission", rid):
                continue
            if self.notify_permission is not None:
                try:
                    await self.notify_permission(p)
                except Exception:
                    log.exception("notify_permission failed")
        for f in forms:
            fid = str(f.get("id") or "")
            if not fid:
                continue
            if self.store.interaction_delivered("form", fid):
                continue
            if self.notify_form is not None:
                try:
                    await self.notify_form(f)
                except Exception:
                    log.exception("notify_form failed")

        initial_run = not self._last_updated

        for s in sessions:
            sid = s.get("id")
            if not sid:
                continue
            updated = (s.get("time") or {}).get("updated")
            is_active = sid in active
            tg_pending = self.store.has_tg_pending(sid)
            needs_seed = not self.store.seen_has_session(sid)
            changed = self._last_updated.get(sid) != updated
            if needs_seed:
                try:
                    await self._seed_session(sid)
                except OpenCodeOffline:
                    return
                self._last_updated[sid] = updated
                self._prev_running[sid] = is_active
                if not is_active and tg_pending:
                    self.store.clear_tg_pending(sid)
                continue
            if not (is_active or changed or tg_pending):
                self._prev_running[sid] = is_active
                continue

            try:
                raw_messages = await self.client.recent_messages(sid, max_messages=80)
            except OpenCodeOffline:
                return
            except OpenCodeError:
                self._prev_running[sid] = is_active
                continue

            new_items: list[dict[str, Any]] = []
            ids_to_mark: list[str] = []
            for m in raw_messages:
                if m.get("type") != "assistant":
                    continue
                mid = str(m.get("id") or "")
                if not mid or self.store.is_seen(sid, mid):
                    continue
                ids_to_mark.append(mid)
                text, files = assistant_text_and_files(m)
                err = ""
                if isinstance(m.get("error"), dict):
                    err = str(m["error"].get("message") or m["error"].get("type") or "")
                if text.strip() or files or err:
                    new_items.append({"id": mid, "text": text, "files": files, "error": err})

            allow = bool(tg_pending or settings.get("all_notifications"))
            delivered_text = False
            handled_new = False

            if new_items and allow:
                handled_new = True
                for item in new_items:
                    if item.get("error") and not (item.get("text") or "").strip() and not item.get("files"):
                        await self._notify_error(sid, item["error"])
                        continue
                    if settings.get("notify_messages"):
                        if self.send_assistant is not None:
                            try:
                                await self.send_assistant(sid, {"text": item["text"], "files": item["files"]})
                                if item["text"].strip():
                                    delivered_text = True
                            except Exception:
                                log.exception("send_assistant failed")
                    elif settings.get("notify_done"):
                        await self._notify_completion_once(sid, "✅ <b>Новый ответ готов</b>")
                        delivered_text = True
                    if item.get("error"):
                        await self._notify_error(sid, item["error"])

            if ids_to_mark:
                self.store.mark_seen(sid, ids_to_mark)

            prev_running = bool(self._prev_running.get(sid))
            if allow and settings.get("notify_done") and not delivered_text:
                if prev_running and not is_active and not new_items:
                    title = s.get("title") or sid
                    if self.send_completion is not None:
                        try:
                            await self.send_completion(sid, f"✅ Сессия завершила работу: <b>{title}</b>")
                        except Exception:
                            log.exception("send_completion failed")

            self._prev_running[sid] = is_active
            self._last_updated[sid] = updated
            if tg_pending and not is_active:
                # Не сбрасываем сразу после отправки: сессия могла ещё не успеть
                # перейти в running. Ждём нового ответа, окончания работы или таймаута.
                age = self.store.tg_pending_age(sid) or 0.0
                finished = bool(handled_new or prev_running)
                if finished or age > 45.0:
                    self.store.clear_tg_pending(sid)

        # очистить prev_running для пропавших/старых сессий
        current_ids = {s.get("id") for s in sessions if s.get("id")}
        for old_id in list(self._prev_running.keys()):
            if old_id not in current_ids:
                self._prev_running.pop(old_id, None)
                self._last_updated.pop(old_id, None)

        # веб-клиентам: если настройки поменялись в процессе — сообщим
        if initial_run:
            self.broadcast("sync", initial=True)
        if self._settings_marker_value() != settings_before:
            self._check_settings_changed()

    async def _notify_completion_once(self, session_id: str, prefix: str) -> None:
        if self.send_completion is None:
            return
        title = session_id
        try:
            sess = await self.client.get_session(session_id)
            title = sess.get("title") or session_id
        except OpenCodeError:
            pass
        try:
            await self.send_completion(session_id, f"{prefix}: <b>{title}</b>")
        except Exception:
            log.exception("send_completion failed")

    async def _notify_error(self, session_id: str, error: str) -> None:
        if self.send_completion is None:
            return
        title = session_id
        try:
            sess = await self.client.get_session(session_id)
            title = sess.get("title") or session_id
        except OpenCodeError:
            pass
        short = (error or "ошибка").strip().replace("<", "&lt;").replace(">", "&gt;")[:400]
        try:
            await self.send_completion(session_id, f"⚠️ <b>Ошибка в сессии {title}</b>\n\n{short}")
        except Exception:
            log.exception("notify_error failed")
