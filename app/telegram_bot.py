"""Telegram-бот agent-console на aiogram 3."""
from __future__ import annotations

import asyncio
import html
import io
import logging
import mimetypes
import time
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.dispatcher.middlewares.base import BaseMiddleware

from . import forms as forms_mod
from . import media
from .config import Config, MAX_UPLOAD_BYTES, workstation_home
from .database import Store
from .messages import (
    assistant_text_and_files,
    format_size,
    latest_assistant_text,
    normalize_messages,
    short_preview,
    split_telegram_text,
)
from .opencode import OpenCodeError, OpenCodeOffline
from .service import AppService, BusyError, DraftError

log = logging.getLogger("agent_console.bot")

STATUS_LABEL = {
    "running": "⏳ работает",
    "idle": "💤 ждёт",
    "error": "⚠️ ошибка",
    "pending": "🟡 ждёт решения",
}


def esc(value: Any) -> str:
    return html.escape(str(value if value is not None else ""), quote=False)


def cut(value: Any, n: int) -> str:
    s = str(value or "")
    return s if len(s) <= n else s[: n - 1] + "…"


def kb(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
            for row in rows
        ]
    )


class OwnerOnlyMiddleware(BaseMiddleware):
    def __init__(self, allowed: frozenset[int]):
        self.allowed = allowed

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        if user is not None and user.id not in self.allowed:
            return None
        return await handler(event, data)


class FormWizard:
    def __init__(self, form: dict[str, Any]):
        self.form = form
        self.form_id = str(form.get("id") or "")
        self.answers: dict[str, Any] = forms_mod.initial_answers(form)
        self.stage = "field"  # field | summary
        self.index = 0  # индекс текущего/следующего поля в form.fields
        self.current_index: int | None = None
        self.message_id: int | None = None
        self.last_error: str | None = None
        self.selected_fragment: str | None = None
        self.awaiting_text = False
        self.advance()  # найти первое видимое поле

    @property
    def fields(self) -> list[dict[str, Any]]:
        return [f for f in (self.form.get("fields") or []) if isinstance(f, dict)]

    def _next_visible_index(self, start: int) -> int | None:
        for i in range(start, len(self.fields)):
            field = self.fields[i]
            if forms_mod.is_hidden(field):
                continue
            if forms_mod.field_visible(field, self.answers):
                return i
        return None

    def advance(self) -> None:
        self.last_error = None
        self.selected_fragment = None
        nxt = self._next_visible_index(self.index)
        if nxt is None:
            self.stage = "summary"
            self.current_index = None
            self.awaiting_text = False
            return
        self.stage = "field"
        self.current_index = nxt
        self.index = nxt
        field = self.fields[nxt]
        ftype = field.get("type")
        custom = bool(field.get("custom"))
        if ftype in ("number", "integer"):
            self.awaiting_text = True
        elif ftype == "string":
            # строка с options без custom заполняется только кнопками
            self.awaiting_text = (not field.get("options")) or custom
        elif ftype == "multiselect":
            self.awaiting_text = custom
        else:
            self.awaiting_text = False
        if self.current_index is None:
            self.awaiting_text = False

    def current_field(self) -> dict[str, Any] | None:
        if self.current_index is None:
            return None
        return self.fields[self.current_index]

    def finish_current(self) -> None:
        self.index = (self.current_index or 0) + 1
        self.advance()


class TelegramBot:
    def __init__(self, config: Config, store: Store, service: AppService):
        self.config = config
        self.store = store
        self.service = service
        self.owner_id = next(iter(config.allowed_ids), 0)
        self.bot = Bot(
            token=config.telegram_bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        self.dp = Dispatcher()
        self.router = Router()
        self.router.message.outer_middleware(OwnerOnlyMiddleware(config.allowed_ids))
        self.router.callback_query.outer_middleware(OwnerOnlyMiddleware(config.allowed_ids))
        self.dp.include_router(self.router)
        self._setup_handlers()
        # состояние UI (только владелец, один чат)
        self.active_composer: dict[int, str] = {}
        self.composer_message: dict[int, int] = {}
        self.active_form: dict[int, str] = {}
        self.form_states: dict[str, FormWizard] = {}
        self.new_session: dict[int, dict[str, Any]] = {}
        self.awaiting_new_title: set[int] = set()
        self._polling_task: asyncio.Task | None = None
        self._last_callback: dict[int, float] = {}

    # --- lifecycle --------------------------------------------------------
    async def start(self) -> None:
        if not self.config.telegram_bot_token:
            log.warning("TELEGRAM_BOT_TOKEN не задан — Telegram-бот не запускается")
            return
        # getMe для проверки токена
        try:
            me = await self.bot.get_me()
            log.info("Telegram bot: @%s (id=%s)", me.username, me.id)
        except Exception as exc:
            log.error("getMe не удался: %s", exc)
        self._polling_task = asyncio.create_task(self._polling(), name="telegram-polling")

    async def _polling(self) -> None:
        try:
            await self.dp.start_polling(self.bot, handle_signals=False)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Polling упал")

    async def stop(self) -> None:
        try:
            await self.dp.stop_polling()
        except Exception:
            pass
        if self._polling_task:
            self._polling_task.cancel()
            try:
                await self._polling_task
            except (asyncio.CancelledError, Exception):
                pass
        try:
            await self.bot.session.close()
        except Exception:
            pass

    # --- helpers ----------------------------------------------------------
    def scope(self, chat_id: int) -> str:
        return f"tg:{chat_id}"

    def is_owner(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.config.allowed_ids

    async def _answer(self, cb: CallbackQuery, text: str | None = None, alert: bool = False) -> None:
        try:
            await cb.answer(text=text or "", show_alert=alert)
        except Exception:
            pass

    async def _send_html(self, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None) -> Message | None:
        try:
            chunks = split_telegram_text(text, 4096)
            msg = None
            for chunk in chunks:
                msg = await self.bot.send_message(chat_id, chunk, reply_markup=markup, parse_mode="HTML")
            return msg
        except Exception:
            log.exception("send_html failed")
            return None

    async def _edit(self, message: Message | None, chat_id: int, text: str, markup: InlineKeyboardMarkup | None = None) -> Message | None:
        """Редактирует сообщение (или шлёт новое). Возвращает актуальное сообщение."""
        if message is not None:
            try:
                await message.edit_text(text, reply_markup=markup, parse_mode="HTML")
                return message
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return message
                # слишком длинное/старое — шлём новое
                log.debug("edit failed: %s", exc)
            except Exception as exc:
                log.debug("edit failed: %s", exc)
        try:
            return await self.bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        except Exception:
            log.exception("send fallback failed")
            return None

    async def _edit_by_id(self, chat_id: int, message_id: int | None, text: str, markup: InlineKeyboardMarkup | None = None) -> Message | None:
        if message_id:
            try:
                return await self.bot.edit_message_text(
                    chat_id=chat_id, message_id=message_id, text=text, reply_markup=markup, parse_mode="HTML"
                )
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return None
            except Exception:
                pass
        try:
            return await self.bot.send_message(chat_id, text, reply_markup=markup, parse_mode="HTML")
        except Exception:
            log.exception("edit_by_id send failed")
            return None

    def _offline_text(self) -> str:
        return "⚠️ <b>Work-PC/OpenCode недоступны</b>\n\nПроверь, включён ли Work-PC и работает ли OpenCode/туннель. Черновики и настройки сохранены на VPS."

    def _offline_kb(self, retry_data: str) -> InlineKeyboardMarkup:
        return kb([[("🔄 Повторить", retry_data)], [("🏠 Старт", "home")]])

    # --- handlers registration -------------------------------------------
    def _setup_handlers(self) -> None:
        self.router.message.register(self.on_start, Command("start"))
        self.router.message.register(self.on_help, Command("help"))
        self.router.message.register(self.on_any_message)
        self.router.callback_query.register(self.on_callback)

    async def on_start(self, message: Message) -> None:
        if not self.is_owner(message.from_user.id if message.from_user else None):
            return
        chat_id = message.chat.id
        self.active_composer.pop(chat_id, None)
        self.active_form.pop(chat_id, None)
        self.awaiting_new_title.discard(chat_id)
        await self.show_recent(chat_id, None)

    async def on_help(self, message: Message) -> None:
        if not self.is_owner(message.from_user.id if message.from_user else None):
            return
        await self._send_html(
            message.chat.id,
            "Команды:\n/start — недавние сессии и меню\n/help — эта справка\n\n"
            "Текст в композере дописывается в черновик; фото/аудио/файлы прикрепляются; "
            "голосовые распознаются в текст. Отправка — только кнопкой «🚀 Отправить промпт».",
        )

    # --- screens: recent --------------------------------------------------
    async def show_recent(self, chat_id: int, message: Message | None, prefix: str = "") -> Message | None:
        try:
            sessions = await self.service.recent_sessions(10)
            status = await self.service.status()
        except OpenCodeError:
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb("home"))
        lines = []
        if prefix:
            lines.append(prefix)
            lines.append("")
        lines.append("🎛 <b>agent-console</b> · Work-PC: " + ("🟢 online" if status.get("online") else "🔴 offline"))
        lines.append("Выбери сессию (10 последних) или открой проекты:")
        if not sessions:
            lines.append("\nСессий пока нет.")
        rows: list[list[tuple[str, str]]] = []
        for s in sessions:
            title = cut(s["title"], 42)
            icon = {"running": "⏳", "pending": "🟡", "error": "⚠️"}.get(s["status"], "💬")
            label = f"{icon} {title} · {cut(s['folder'], 16)}"
            rows.append([(label, f"sess:{s['id']}")])
        rows.append([("📁 Проекты", "rootdir"), ("⚙️ Настройки", "settings")])
        rows.append([("🔄 Обновить", "home")])
        text = "\n".join(lines)
        return await self._edit(message, chat_id, text, kb(rows))

    # --- screens: directory / folder sessions ----------------------------
    async def show_dir(self, chat_id: int, path: str, message: Message | None) -> Message | None:
        try:
            view = await self.service.folder_view(path)
        except (OpenCodeError, DraftError):
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb("home"))
        rel = view["path"]
        dtoken = self.store.remember({"kind": "dir", "path": rel})
        crumbs_text = " / ".join(esc(c["name"]) for c in view["crumbs"])
        lines = [
            f"📁 <b>{crumbs_text}</b>",
            f"Сессий в папке: {len(view['sessions'])}",
        ]
        if view["dirs"]:
            lines.append("\nПодпапки:")
            for d in view["dirs"][:60]:
                lines.append(f"• {esc(d['name'])}")
        else:
            lines.append("\nПодпапок нет.")
        lines.append(f"\nПапка: <code>{workstation_home()}/{esc(rel)}</code>")
        rows: list[list[tuple[str, str]]] = []
        # хлебные крошки кнопками
        crumb_buttons = []
        for c in view["crumbs"]:
            ctok = self.store.remember({"kind": "dir", "path": c["path"]})
            crumb_buttons.append((cut(c["name"], 14), f"d:{ctok}"))
        for i in range(0, len(crumb_buttons), 3):
            rows.append(crumb_buttons[i:i + 3])
        rows.append([(f"🗂 Сессии ({len(view['sessions'])})", f"ss:{dtoken}")])
        for d in view["dirs"]:
            ctok = self.store.remember({"kind": "dir", "path": d["path"]})
            rows.append([(f"📁 {cut(d['name'], 40)}", f"d:{ctok}")])
        rows.append([("➕ Новая сессия здесь", f"nd:{dtoken}")])
        nav = []
        if view.get("parent"):
            ptok = self.store.remember({"kind": "dir", "path": view["parent"]})
            nav.append(("⬆ Наверх", f"d:{ptok}"))
        else:
            nav.append(("🏠 В корень", "rootdir"))
        if rel != "Projects":
            nav.append(("🏠 Старт", "home"))
        else:
            nav.append(("🏠 Старт", "home"))
        rows.append(nav)
        rows.append([("🔄 Обновить", f"d:{dtoken}")])
        return await self._edit(message, chat_id, "\n".join(lines), kb(rows))

    async def show_folder_sessions(self, chat_id: int, path: str, message: Message | None) -> Message | None:
        try:
            view = await self.service.folder_view(path)
        except (OpenCodeError, DraftError):
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb("home"))
        rel = view["path"]
        dtoken = self.store.remember({"kind": "dir", "path": rel})
        crumbs_text = " / ".join(esc(c["name"]) for c in view["crumbs"])
        lines = [f"🗂 <b>Сессии: {crumbs_text}</b>"]
        if not view["sessions"]:
            lines.append("\nВ этой папке пока нет сессий.")
        rows: list[list[tuple[str, str]]] = []
        for s in view["sessions"]:
            icon = {"running": "⏳", "pending": "🟡", "error": "⚠️"}.get(s["status"], "💬")
            label = f"{icon} {cut(s['title'], 40)} · {STATUS_LABEL.get(s['status'], s['status'])}"
            rows.append([(label, f"sess:{s['id']}")])
        rows.append([("➕ Новая сессия здесь", f"nd:{dtoken}")])
        nav = []
        if view.get("parent"):
            ptok = self.store.remember({"kind": "dir", "path": view["parent"]})
            nav.append(("⬆ В папку", f"d:{ptok}"))
        nav.append(("🏠 Старт", "home"))
        rows.append(nav)
        rows.append([("🔄 Обновить", f"ss:{dtoken}")])
        return await self._edit(message, chat_id, "\n".join(lines), kb(rows))

    # --- screens: session card -------------------------------------------
    def _session_status_text(self, s: dict[str, Any]) -> str:
        return STATUS_LABEL.get(s.get("status"), "💤 ждёт")

    async def show_session_card(
        self, chat_id: int, session_id: str, message: Message | None, prefix: str = ""
    ) -> Message | None:
        try:
            detail = await self.service.session_detail(session_id)
        except OpenCodeError:
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb(f"sess:{session_id}"))
        s = detail["session"]
        raw_messages = detail["raw_messages"]
        last_text = latest_assistant_text(raw_messages)
        draft = self.store.get_draft(self.scope(chat_id), session_id)
        has_draft = bool((draft.get("text") or "").strip() or draft.get("attachments"))
        pending_count = len(detail["permissions"]) + len(detail["forms"])
        lines = []
        if prefix:
            lines.append(prefix)
            lines.append("")
        lines.append(f"💬 <b>{esc(s['title'])}</b>")
        lines.append(f"📁 <code>{esc(s['folder'])}</code> · {esc(self._session_status_text(s))}")
        lines.append(f"🧠 {esc(self.service.model_label(s.get('model')))}")
        if has_draft:
            lines.append("✍️ <i>Есть черновик</i>")
        if pending_count:
            lines.append(f"🔐 <i>Ждёт решения: {pending_count}</i>")
        lines.append("")
        if last_text:
            lines.append("Последний ответ:")
            lines.append(f"<pre>{esc(short_preview(last_text, 1900))}</pre>")
        else:
            lines.append("Пока нет ответа ассистента.")
        rows: list[list[tuple[str, str]]] = []
        write_label = "✍️ Написать (есть черновик)" if has_draft else "✍️ Написать"
        rows.append([(write_label, f"wr:{session_id}")])
        rows.append([("⬅️ К недавним", "home"), ("🔄 Обновить", f"sess:{session_id}")])
        if s.get("running"):
            rows.append([("⏹ Остановить", f"stop:{session_id}")])
        rows.append([("🧠 Сменить модель", f"mm:{session_id}")])
        if pending_count:
            rows.append([(f"🔐 Запрос решения ({pending_count})", f"pend:{session_id}")])
        rows.append([("📜 История", f"hist:{session_id}:0"), ("📁 К сессиям", f"kdir:{self.store.remember({'kind': 'dir', 'path': 'Projects/' + s['directory'].split('/Projects/', 1)[-1] if '/Projects/' in s['directory'] else 'Projects'})}")])
        rows.append([("🏠 Старт", "home")])
        return await self._edit(message, chat_id, "\n".join(lines), kb(rows))

    async def _session_dir_rel(self, session: dict[str, Any]) -> str:
        directory = session.get("directory") or ""
        if directory == workstation_home() + "/Projects":
            return "Projects"
        if "/Projects/" in directory:
            return "Projects/" + directory.split("/Projects/", 1)[1]
        return "Projects"

    # --- screens: composer ------------------------------------------------
    def _composer_text(self, chat_id: int, session_id: str, session: dict[str, Any] | None, draft: dict[str, Any], prefix: str = "") -> str:
        lines = []
        if prefix:
            lines.append(prefix)
            lines.append("")
        title = (session or {}).get("title") or session_id
        folder = (session or {}).get("folder") or ""
        lines.append("✍️ <b>Композер промпта</b>")
        lines.append(f"Куда: <b>{esc(title)}</b>" + (f" (<code>{esc(folder)}</code>)" if folder else ""))
        text = (draft.get("text") or "").strip()
        lines.append("\nТекст черновика:")
        if text:
            lines.append(f"<pre>{esc(short_preview(text, 1100))}</pre>")
        else:
            lines.append("<i>текст не введён</i>")
        atts = draft.get("attachments") or []
        if atts:
            lines.append("\nВложения:")
            for a in atts:
                lines.append(f"📎 {esc(a['filename'])} — {esc(format_size(a['size']))}")
        frags = draft.get("fragments") or []
        if frags:
            lines.append("\n🎙 Голосовые фрагменты (отменяются отдельно):")
            for f in frags:
                lines.append(f"• {esc(cut(f['text'], 80))}")
        lines.append("\nПришли текст, фото, аудио, файл или голосовое — добавится в черновик. Отправка — кнопкой ниже.")
        return "\n".join(lines)

    def _composer_kb(self, chat_id: int, session_id: str, draft: dict[str, Any]) -> InlineKeyboardMarkup:
        rows: list[list[tuple[str, str]]] = []
        rows.append([("🚀 Отправить промпт", f"send:{session_id}")])
        if draft.get("attachments"):
            for a in draft["attachments"]:
                tok = self.store.remember({"kind": "att", "session_id": session_id, "attachment_id": a["id"]})
                rows.append([(f"❌ Убрать {cut(a['filename'], 24)}", f"da:{tok}")])
        if draft.get("fragments"):
            for f in draft["fragments"]:
                tok = self.store.remember({"kind": "vf", "session_id": session_id, "fragment_id": f["id"]})
                rows.append([(f"❌ Отменить голос: {cut(f['text'], 22)}", f"vf:{tok}")])
        rows.append([("🗑 Очистить черновик", f"clr:{session_id}"), ("📎 Как прикрепить", "hint")])
        rows.append([("⬅️ К сессии", f"sess:{session_id}"), ("⬅️ К недавним", "home")])
        return kb(rows)

    async def show_composer(
        self, chat_id: int, session_id: str, message: Message | None, prefix: str = ""
    ) -> Message | None:
        self.active_composer[chat_id] = session_id
        draft = self.store.get_draft(self.scope(chat_id), session_id)
        session = None
        try:
            raw = await self.service.client.get_session(session_id)
            session = {"title": raw.get("title") or "Без названия", "folder": (raw.get("location") or {}).get("directory", "").rstrip("/").split("/")[-1]}
        except OpenCodeError:
            session = {"title": session_id, "folder": ""}
        text = self._composer_text(chat_id, session_id, session, draft, prefix=prefix)
        sent = await self._edit(message, chat_id, text, self._composer_kb(chat_id, session_id, draft))
        if sent is not None:
            self.composer_message[chat_id] = sent.message_id
        return sent

    async def refresh_composer(self, chat_id: int, session_id: str, prefix: str = "") -> None:
        if self.active_composer.get(chat_id) != session_id:
            return
        draft = self.store.get_draft(self.scope(chat_id), session_id)
        session = None
        try:
            raw = await self.service.client.get_session(session_id)
            session = {"title": raw.get("title") or "Без названия", "folder": (raw.get("location") or {}).get("directory", "").rstrip("/").split("/")[-1]}
        except OpenCodeError:
            session = {"title": session_id, "folder": ""}
        text = self._composer_text(chat_id, session_id, session, draft, prefix=prefix)
        mid = self.composer_message.get(chat_id)
        msg = await self._edit_by_id(chat_id, mid, text, self._composer_kb(chat_id, session_id, draft))
        if msg is not None:
            self.composer_message[chat_id] = msg.message_id

    # --- screens: models --------------------------------------------------
    async def _render_models(
        self,
        chat_id: int,
        message: Message | None,
        payload: dict[str, Any],
        force: bool = False,
    ) -> Message | None:
        target = payload.get("target", "session")
        session_id = payload.get("session_id")
        provider = payload.get("provider")
        page = int(payload.get("page") or 0)
        try:
            models = await self.service.models(force=force)
        except OpenCodeError:
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb("home"))
        current_ref = None
        title_suffix = ""
        if target == "session" and session_id:
            try:
                sess = await self.service.client.get_session(session_id)
                current_ref = sess.get("model")
                title_suffix = sess.get("title") or session_id
            except OpenCodeError:
                pass
        elif target == "new":
            st = self.new_session.get(chat_id)
            if st:
                current_ref = st.get("model")
                title_suffix = st.get("dir") or ""
        if provider:
            filtered = [m for m in models if m.get("providerID") == provider]
        else:
            filtered = list(models)
        # текущая модель — в начало при отсутствии фильтра? оставим порядок API (новые сначала)
        per_page = 8
        pages = max(1, (len(filtered) + per_page - 1) // per_page)
        page = max(0, min(page, pages - 1))
        chunk = filtered[page * per_page:(page + 1) * per_page]
        lines = [f"🧠 <b>Модель: {esc(cut(title_suffix, 60))}</b>" if title_suffix else "🧠 <b>Выбор модели</b>"]
        if current_ref:
            lines.append(f"Текущая: <code>{esc(self.service.model_label(current_ref))}</code>")
        lines.append(f"Провайдер: <b>{esc(provider or 'все')}</b> · стр. {page + 1}/{pages} · всего {len(filtered)}")
        lines.append("\nНажми модель кнопкой:" if chunk else "\nНет моделей.")
        rows: list[list[tuple[str, str]]] = []
        for m in chunk:
            ref = self.service.model_ref(m)
            label = f"{m.get('providerID')}/{m.get('name') or m.get('modelID') or m.get('id')}"
            is_current = bool(current_ref and current_ref.get("id") == ref.get("id") and current_ref.get("providerID") == ref.get("providerID"))
            if is_current:
                label = "✅ " + label
            pick_payload = {
                "target": target,
                "session_id": session_id,
                "provider": provider,
                "page": page,
                "model": ref,
                "model_name": m.get("name") or ref.get("id"),
            }
            rows.append([(cut(label, 52), f"mp:{self.store.remember(pick_payload)}")])
        nav = []
        if page > 0:
            nav.append(("⬅️ Назад", f"m:{self.store.remember({**payload, 'page': page - 1})}"))
        if page + 1 < pages:
            nav.append(("➡️ Далее", f"m:{self.store.remember({**payload, 'page': page + 1})}"))
        if nav:
            rows.append(nav)
        rows.append([
            ("🌐 Провайдер", f"mv:{self.store.remember({**payload, 'page': 0})}"),
            ("🔄 Обновить", f"mr:{self.store.remember(payload)}"),
        ])
        back_data = f"sess:{session_id}" if target == "session" and session_id else "ns"
        rows.append([("⬅️ Назад", back_data)])
        return await self._edit(message, chat_id, "\n".join(lines), kb(rows))

    async def _render_providers(self, chat_id: int, message: Message | None, payload: dict[str, Any]) -> Message | None:
        try:
            models = await self.service.models()
        except OpenCodeError:
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb("home"))
        counts: dict[str, int] = {}
        for m in models:
            pid = m.get("providerID") or "?"
            counts[pid] = counts.get(pid, 0) + 1
        providers = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        lines = ["🌐 <b>Провайдер моделей</b>\nВыбери провайдера:"]
        rows: list[list[tuple[str, str]]] = []
        all_payload = {**payload, "provider": None, "page": 0}
        rows.append([(f"Все модели ({len(models)})", f"m:{self.store.remember(all_payload)}")])
        for pid, count in providers:
            p = {**payload, "provider": pid, "page": 0}
            rows.append([(f"{pid} ({count})", f"m:{self.store.remember(p)}")])
        back_data = f"sess:{payload.get('session_id')}" if payload.get("target") == "session" and payload.get("session_id") else "ns"
        rows.append([("⬅️ Назад", back_data)])
        return await self._edit(message, chat_id, "\n".join(lines), kb(rows))

    # --- screens: new session ---------------------------------------------
    def _new_session_text(self, chat_id: int) -> str:
        st = self.new_session.get(chat_id)
        if not st:
            return "Состояние создания сессии потеряно. Открой папку заново."
        lines = [
            "➕ <b>Новая сессия</b>",
            f"Папка: <code>{esc(st['dir'])}</code>",
            f"Модель: <code>{esc(self.service.model_label(st.get('model')))}</code>",
            f"Название: {esc(st.get('title')) if st.get('title') else '<i>автоназвание</i>'}",
            "\nМожно сразу создать или выбрать модель/название.",
        ]
        return "\n".join(lines)

    def _new_session_kb(self, chat_id: int) -> InlineKeyboardMarkup:
        st = self.new_session.get(chat_id) or {}
        dir_tok = st.get("dir_token") or self.store.remember({"kind": "dir", "path": st.get("dir_rel", "Projects")})
        rows = [
            [("✅ Создать", "nc")],
            [("🧠 Выбрать модель", f"mmnew:{dir_tok}"), ("🏷 Задать название", "nt")],
            [("⬅️ Назад в папку", f"d:{dir_tok}")],
        ]
        return kb(rows)

    async def show_new_session(self, chat_id: int, message: Message | None) -> Message | None:
        st = self.new_session.get(chat_id)
        if not st:
            return await self.show_recent(chat_id, message)
        return await self._edit(message, chat_id, self._new_session_text(chat_id), self._new_session_kb(chat_id))

    # --- screens: history -------------------------------------------------
    def _build_history_pages(self, raw_messages: list[dict[str, Any]]) -> list[str]:
        parts: list[str] = []
        for m in raw_messages:
            if m.get("type") == "user":
                txt = (m.get("text") or "").strip()
                files = m.get("files") or []
                if txt or files:
                    extra = ("\n📎 " + ", ".join(str(f.get("name") or "файл") for f in files if isinstance(f, dict))) if files else ""
                    parts.append(f"🧑 <b>Пользователь</b>\n{esc(cut(txt, 1500))}{esc(extra)}")
            elif m.get("type") == "assistant":
                txt, files = assistant_text_and_files(m)
                if txt or files:
                    extra = ("\n📎 " + ", ".join(f["name"] for f in files)) if files else ""
                    body = esc(cut(txt, 1500))
                    if body or extra:
                        parts.append(f"🤖 <b>Ассистент</b>\n<pre>{body}</pre>{esc(extra)}")
        if not parts:
            return ["📜 История пуста."]
        # разбиваем на страницы по ~3200 символов, не разрывая сообщения
        pages: list[str] = []
        cur = "📜 <b>История</b>\n\n"
        for p in parts:
            if len(cur) + len(p) + 2 > 3400 and cur.strip() != "📜 <b>История</b>":
                pages.append(cur.rstrip())
                cur = p + "\n\n"
            else:
                cur += p + "\n\n"
        if cur.strip():
            pages.append(cur.rstrip())
        return pages

    async def show_history(self, chat_id: int, session_id: str, page: int, message: Message | None) -> Message | None:
        try:
            raw = await self.service.client.recent_messages(session_id, max_messages=100)
        except OpenCodeError:
            return await self._edit(message, chat_id, self._offline_text(), self._offline_kb(f"sess:{session_id}"))
        pages = self._build_history_pages(raw)
        page = max(0, min(page, len(pages) - 1))
        text = pages[page] + f"\n\n<i>Стр. {page + 1}/{len(pages)}</i>"
        rows: list[list[tuple[str, str]]] = []
        nav = []
        if page > 0:
            nav.append(("⬅️ Назад", f"hist:{session_id}:{page - 1}"))
        if page + 1 < len(pages):
            nav.append(("➡️ Далее", f"hist:{session_id}:{page + 1}"))
        if nav:
            rows.append(nav)
        rows.append([("🔄 Обновить", f"hist:{session_id}:{page}"), ("⬅️ К сессии", f"sess:{session_id}")])
        return await self._edit(message, chat_id, text, kb(rows))

    # --- screens: settings ------------------------------------------------
    def _settings_text_kb(self) -> tuple[str, InlineKeyboardMarkup]:
        st = self.service.settings()
        mark = lambda b: "✅" if b else "❌"
        busy_label = {"ask": "Спрашивать", "queue": "В очередь", "steer": "Вмешаться"}[st["busy_behavior"]]
        lines = [
            "⚙️ <b>Настройки agent-console</b>",
            "",
            "Уведомления (в Telegram):",
            f"• Завершение работы: {mark(st['notify_done'])}",
            f"• Все сообщения ассистента по TG-запросам: {mark(st['notify_messages'])}",
            f"• Все уведомления (включая Desktop): {mark(st['all_notifications'])}",
            "",
            "Отображение сессий:",
            f"• Дочерние сессии: {mark(st['show_children'])}",
            f"• Архивные сессии: {mark(st['show_archived'])}",
            "",
            f"⚡ Занятая сессия: <b>{busy_label}</b>",
            "",
            "Подтверждения отправки нет — всегда явная кнопка «🚀 Отправить промпт».",
        ]
        rows = [
            [(f"🔔 Завершение: {mark(st['notify_done'])}", "set:notify_done")],
            [(f"📨 Сообщения ассистента: {mark(st['notify_messages'])}", "set:notify_messages")],
            [(f"🌐 Все уведомления (Desktop): {mark(st['all_notifications'])}", "set:all_notifications")],
            [(f"👶 Дочерние сессии: {mark(st['show_children'])}", "set:show_children")],
            [(f"📦 Архивные сессии: {mark(st['show_archived'])}", "set:show_archived")],
            [(f"⚡ Занятая сессия: {busy_label}", "set:busy_behavior")],
            [("⬅️ Назад", "home")],
        ]
        return "\n".join(lines), kb(rows)

    async def show_settings(self, chat_id: int, message: Message | None) -> Message | None:
        text, markup = self._settings_text_kb()
        return await self._edit(message, chat_id, text, markup)

    # --- pending interactions --------------------------------------------
    async def notify_permission(self, perm: dict[str, Any], force: bool = False) -> None:
        req_id = str(perm.get("id") or "")
        if not req_id:
            return
        if not force and self.store.interaction_delivered("permission", req_id):
            return
        sid = str(perm.get("sessionID") or "")
        title = sid
        folder = ""
        try:
            sess = await self.service.client.get_session(sid)
            title = sess.get("title") or sid
            folder = (sess.get("location") or {}).get("directory") or ""
        except OpenCodeError:
            pass
        lines = [
            "🔐 <b>Запрос разрешения</b>",
            "",
            f"Сессия: <b>{esc(title)}</b>" + (f" (<code>{esc(folder)}</code>)" if folder else ""),
            f"Действие: <code>{esc(perm.get('action'))}</code>",
        ]
        resources = perm.get("resources") or []
        if resources:
            lines.append("Ресурсы:")
            for r in resources:
                lines.append(f"• <code>{esc(r)}</code>")
        if perm.get("message"):
            lines.append(f"\nСообщение: {esc(perm.get('message'))}")
        source = perm.get("source")
        if isinstance(source, dict):
            source_text = " · ".join(
                f"{k}={v}" for k, v in source.items() if v not in (None, "")
            )
        elif source:
            source_text = str(source)
        else:
            source_text = ""
        if source_text:
            lines.append(f"Источник: <code>{esc(source_text)}</code>")
        tok = self.store.remember({"kind": "perm", "session_id": sid, "request_id": req_id})
        rows = [
            [("✅ Разрешить один раз", f"p:once:{tok}")],
            [("❌ Отклонить", f"p:reject:{tok}")],
            [("⬅️ В сессию", f"sess:{sid}")],
        ]
        sent = await self._send_html(self.owner_id, "\n".join(lines), kb(rows))
        if sent is not None:
            self.store.mark_interaction_delivered("permission", req_id)

    async def notify_form(self, form: dict[str, Any], force: bool = False) -> None:
        form_id = str(form.get("id") or "")
        if not form_id:
            return
        if not force and self.store.interaction_delivered("form", form_id):
            return
        wizard = self.form_states.get(form_id)
        if wizard is None:
            wizard = FormWizard(form)
            self.form_states[form_id] = wizard
        ftok = self.store.remember({"kind": "form", "form_id": form_id})
        # если другой активный мастер — прислать карточку с кнопкой старта
        active_other = self.active_form.get(self.owner_id)
        if active_other and active_other != form_id and form_id in self.form_states:
            lines = [f"📝 <b>Форма: {esc(form.get('title') or 'Без названия')}</b>", "", "Нажми, чтобы заполнить форму."]
            sent = await self._send_html(
                self.owner_id, "\n".join(lines), kb([[("▶️ Заполнить форму", f"fx:{ftok}:start")]])
            )
            if sent is not None:
                self.store.mark_interaction_delivered("form", form_id)
            return
        self.active_form[self.owner_id] = form_id
        text, markup = self._render_wizard(form_id)
        sent = await self._edit(None, self.owner_id, text, markup)
        if sent is not None:
            wizard.message_id = sent.message_id
            self.store.mark_interaction_delivered("form", form_id)

    def _render_wizard(self, form_id: str) -> tuple[str, InlineKeyboardMarkup]:
        wizard = self.form_states.get(form_id)
        if not wizard:
            return "Форма недоступна.", kb([[("🏠 Старт", "home")]])
        form = wizard.form
        ftok = self.store.remember({"kind": "form", "form_id": form_id})
        title = esc(form.get("title") or "Форма")
        if wizard.stage == "summary":
            lines = [f"📝 <b>{title}</b> — проверка ответов", ""]
            for field in wizard.fields:
                if forms_mod.is_hidden(field):
                    continue
                key = field.get("key")
                ftype = field.get("type")
                fname = forms_mod.field_title(field)
                if ftype == "external":
                    mark = "подтверждено" if wizard.answers.get(key) is True else "не подтверждено"
                    lines.append(
                        f"• <b>{esc(fname)}</b>: внешнее действие — {esc(field.get('url') or '')} ({mark})"
                    )
                    continue
                if not forms_mod.field_visible(field, wizard.answers):
                    continue
                if key in wizard.answers:
                    val = wizard.answers[key]
                    if isinstance(val, list):
                        val_s = ", ".join(str(x) for x in val)
                    elif isinstance(val, bool):
                        val_s = "Да" if val else "Нет"
                    else:
                        val_s = str(val)
                    lines.append(f"• <b>{esc(fname)}</b>: {esc(val_s)}")
                elif field.get("required"):
                    lines.append(f"• <b>{esc(fname)}</b>: <i>не заполнено</i>")
                else:
                    lines.append(f"• <b>{esc(fname)}</b>: <i>пропущено</i>")
            if wizard.last_error:
                lines.append(f"\n⚠️ {esc(wizard.last_error)}")
            rows = [
                [("✅ Отправить ответ", f"fx:{ftok}:submit")],
                [("❌ Отменить форму", f"fx:{ftok}:cancel")],
            ]
            return "\n".join(lines), kb(rows)
        field = wizard.current_field()
        if field is None:
            wizard.advance()
            return self._render_wizard(form_id)
        fields = wizard.fields
        visible_total = len([f for f in fields if not forms_mod.is_hidden(f) and (f.get("type") == "external" or forms_mod.field_visible(f, wizard.answers))])
        # номер шага среди видимых (приблизительно по порядку)
        step_no = len([
            f for f in fields[: (wizard.current_index or 0)]
            if not forms_mod.is_hidden(f) and (f.get("type") == "external" or forms_mod.field_visible(f, wizard.answers))
        ]) + 1
        ftype = field.get("type")
        fname = forms_mod.field_title(field)
        lines = [f"📝 <b>{title}</b> · шаг {step_no}/{max(visible_total, step_no)}", "", f"<b>{esc(fname)}</b>"]
        if field.get("description"):
            lines.append(esc(field.get("description")))
        options = field.get("options") or []
        if options:
            lines.append("")
            for opt in options:
                label = esc(opt.get("label") or opt.get("value"))
                desc = f" — {esc(opt.get('description'))}" if opt.get("description") else ""
                lines.append(f"• {label}{desc}")
        if ftype == "external":
            lines.append(f"\n🔗 URL (скопируй/открой, действие выполняется во внешнем сервисе):\n<code>{esc(field.get('url'))}</code>")
            if field.get("description"):
                lines.append(f"\n{esc(field.get('description'))}")
            lines.append("\nПосле выполнения действия нажми «Подтвердить и продолжить».")
        default = field.get("default")
        rows: list[list[tuple[str, str]]] = []
        if ftype == "boolean":
            lines.append("\nВыбери: Да или Нет.")
            cur = wizard.answers.get(field.get("key"))
            yes = "✅ Да" if cur is True else "Да"
            no = "✅ Нет" if cur is False else "Нет"
            rows.append([(yes, f"fx:{ftok}:bool:1"), (no, f"fx:{ftok}:bool:0")])
        elif ftype == "string" and options:
            lines.append("\nВыбери кнопкой" + (" или введи свой вариант текстом." if field.get("custom") else "."))
            for idx, opt in enumerate(options):
                val = str(opt.get("value"))
                mark = "✅ " if wizard.answers.get(field.get("key")) == val else ""
                rows.append([(f"{mark}{cut(opt.get('label') or val, 40)}", f"fx:{ftok}:opt:{idx}")])
            if field.get("custom"):
                lines.append("<i>Свой вариант — просто отправь текстом.</i>")
        elif ftype == "multiselect":
            selected = wizard.answers.get(field.get("key")) or []
            lines.append("\nОтметь варианты кнопками-переключателями" + (" или введи свой вариант текстом." if field.get("custom") else ".") + (" Затем «✅ Готово»." if True else ""))
            for idx, opt in enumerate(options):
                val = str(opt.get("value"))
                mark = "✅ " if val in selected else "▫️ "
                rows.append([(f"{mark}{cut(opt.get('label') or val, 40)}", f"fx:{ftok}:tog:{idx}")])
            if field.get("custom"):
                lines.append("<i>Свой вариант — отправь текстом, он добавится в выбранные.</i>")
            rows.append([("✅ Готово", f"fx:{ftok}:done")])
        elif ftype in ("string", "number", "integer"):
            hint = []
            if field.get("placeholder"):
                hint.append(f"подсказка: {esc(field.get('placeholder'))}")
            if field.get("minLength") is not None:
                hint.append(f"мин. символов: {field.get('minLength')}")
            if field.get("maxLength") is not None:
                hint.append(f"макс. символов: {field.get('maxLength')}")
            if field.get("minimum") is not None:
                hint.append(f"минимум: {field.get('minimum')}")
            if field.get("maximum") is not None:
                hint.append(f"максимум: {field.get('maximum')}")
            if default is not None:
                hint.append(f"по умолчанию: {esc(default)}")
            lines.append("\nВведи значение текстом" + (" (можно свой вариант)." if options else "."))
            if hint:
                lines.append("<i>" + "; ".join(hint) + "</i>")
            if default is not None:
                rows.append([(f"✅ Оставить по умолчанию ({cut(default, 24)})", f"fx:{ftok}:default")])
        elif ftype == "external":
            done = wizard.answers.get(field.get("key")) is True
            rows.append([("✅ Подтверждено" if done else "✅ Подтвердить и продолжить", f"fx:{ftok}:ack")])
        if wizard.last_error:
            lines.append(f"\n⚠️ {esc(wizard.last_error)}")
        rows.append([("❌ Отменить форму", f"fx:{ftok}:cancel")])
        return "\n".join(lines), kb(rows)

    async def _form_step_edit(self, chat_id: int, form_id: str, message: Message | None = None) -> None:
        wizard = self.form_states.get(form_id)
        if not wizard:
            return
        text, markup = self._render_wizard(form_id)
        mid = message.message_id if message is not None else wizard.message_id
        if message is not None:
            wizard.message_id = message.message_id
        edited = await self._edit_by_id(chat_id, mid, text, markup)
        if edited is not None:
            wizard.message_id = edited.message_id

    def close_form_state(self, form_id: str) -> None:
        self.form_states.pop(form_id, None)
        for chat_id, fid in list(self.active_form.items()):
            if fid == form_id:
                self.active_form.pop(chat_id, None)

    async def _load_form_wizard(self, form_id: str, *, verify: bool = False) -> FormWizard | None:
        w = self.form_states.get(form_id)
        if w is not None and not verify:
            return w
        if w is not None:
            # форма могла быть отвечена/отменена из веба или Desktop — проверим
            try:
                sid = str(w.form.get("sessionID") or "")
                pending = await self.service.client.list_session_forms(sid) if sid else []
            except OpenCodeError:
                return w
            if not any(str(f.get("id")) == form_id for f in pending):
                self.close_form_state(form_id)
                return None
            return w
        try:
            w = self.form_states.get(form_id)
            if w is not None and not verify:
                return w
            pending = await self.service.pending_forms()
        except OpenCodeError:
            return None
        for f in pending:
            if str(f.get("id")) == form_id:
                w = FormWizard(f)
                self.form_states[form_id] = w
                return w
        return None

    # --- assistant delivery / media --------------------------------------
    async def send_assistant_message(self, session_id: str, item: dict[str, Any]) -> bool:
        """Отправляет текст (целиком) и медиа. True если отправка прошла успешно."""
        text = item.get("text") or ""
        title = ""
        try:
            sess = await self.service.client.get_session(session_id)
            title = sess.get("title") or session_id
        except OpenCodeError:
            title = session_id
        ok = True
        if text.strip():
            chunks = split_telegram_text(text)
            for idx, chunk in enumerate(chunks):
                try:
                    markup = None
                    if idx == len(chunks) - 1 and not item.get("files"):
                        markup = kb([[("⬅️ В сессию", f"sess:{session_id}")]])
                    await self.bot.send_message(self.owner_id, chunk, parse_mode=None, reply_markup=markup)
                except Exception:
                    log.exception("send assistant text failed")
                    ok = False
                    break
        for f in item.get("files") or []:
            sent_ok = await self.send_media_item(session_id, f)
            ok = ok and sent_ok
        if not text.strip() and not item.get("files"):
            return True
        return ok

    async def send_media_item(self, session_id: str, file_info: dict[str, Any]) -> bool:
        uri = file_info.get("uri") or ""
        name = media.safe_filename(file_info.get("name"), "file")
        mime = file_info.get("mime") or media.guess_mime(name, None)
        try:
            data = await self.service.fetch_media_by_uri(uri)
        except Exception as exc:
            log.warning("media fetch failed: %s", exc)
            try:
                await self.bot.send_message(self.owner_id, f"⚠️ Не удалось получить файл {name}: {exc}")
            except Exception:
                pass
            return False
        is_image = (mime or "").startswith("image/")
        if is_image:
            preview = media.make_preview(data, 640)
            if preview:
                tok = self.store.remember({"kind": "fullfile", "session_id": session_id, "uri": uri, "name": name, "mime": mime})
                markup = kb([[("🖼 Полное разрешение", f"full:{tok}")], [("⬅️ В сессию", f"sess:{session_id}")]])
                try:
                    await self.bot.send_photo(
                        self.owner_id,
                        BufferedInputFile(preview, filename="preview.jpg"),
                        caption=f"🖼 {name}",
                        reply_markup=markup,
                    )
                    return True
                except Exception:
                    log.exception("send_photo failed")
                    # fallback документом
        else:
            tok = self.store.remember({"kind": "fullfile", "session_id": session_id, "uri": uri, "name": name, "mime": mime})
            markup = kb([[("📎 Полный файл", f"full:{tok}")], [("⬅️ В сессию", f"sess:{session_id}")]])
        try:
            if len(data) <= 50 * 1024 * 1024:
                await self.bot.send_document(
                    self.owner_id,
                    BufferedInputFile(data, filename=name),
                    caption=f"📎 {name}",
                    reply_markup=kb([[("⬅️ В сессию", f"sess:{session_id}")]]) if not is_image else None,
                )
                return True
        except Exception:
            log.exception("send_document failed")
        return False

    async def send_full_file(self, cb: CallbackQuery, payload: dict[str, Any]) -> None:
        try:
            data = await self.service.fetch_media_by_uri(payload["uri"])
            await self.bot.send_document(
                cb.from_user.id,
                BufferedInputFile(data, filename=payload.get("name") or "file"),
                caption=f"📎 {payload.get('name') or 'file'}",
            )
            await self._answer(cb, "Файл отправлен")
        except Exception as exc:
            await self._answer(cb, f"Ошибка: {exc}", alert=True)

    # --- message input ----------------------------------------------------
    async def on_any_message(self, message: Message) -> None:
        if not self.is_owner(message.from_user.id if message.from_user else None):
            return
        chat_id = message.chat.id
        # 1) активная форма ждёт текст
        form_id = self.active_form.get(chat_id)
        if form_id and message.text is not None and not message.text.startswith("/"):
            wizard = await self._load_form_wizard(form_id, verify=True)
            if wizard is None:
                await self._send_html(chat_id, "Форма уже закрыта.", kb([[("🏠 Старт", "home")]]))
                return
            if wizard is not None and wizard.stage == "field" and wizard.awaiting_text:
                await self._handle_form_text(chat_id, message, wizard)
                return
            if wizard is not None and wizard.stage == "field" and not wizard.awaiting_text:
                await self._send_html(chat_id, "Для этого шага используй кнопки под сообщением формы.")
                return
        # 2) ввод названия новой сессии
        if chat_id in self.awaiting_new_title and message.text is not None:
            self.new_session.setdefault(chat_id, {})["title"] = message.text.strip()[:120]
            self.awaiting_new_title.discard(chat_id)
            await self.show_new_session(chat_id, None)
            return
        # 3) композер: текст/медиа/голос
        sid = self.active_composer.get(chat_id)
        if sid:
            if message.text is not None and not message.text.startswith("/"):
                self.store.append_draft_text(self.scope(chat_id), sid, message.text)
                await self.refresh_composer(chat_id, sid)
                return
            if message.photo or message.document or message.audio or message.voice:
                await self._handle_composer_media(message, sid)
                return
        # вне режимов
        if message.photo or message.document or message.audio or message.voice:
            await self._send_html(chat_id, "Сначала выбери сессию → «✍️ Написать», затем пришли файл/голосовое.")
        elif message.text and not message.text.startswith("/"):
            await self._send_html(chat_id, "Выбери сессию в /start или нажми «✍️ Написать» в карточке сессии.")

    async def _download_tg_file(self, file_id: str) -> bytes:
        tg_file = await self.bot.get_file(file_id)
        if not tg_file.file_path:
            raise DraftError("Telegram не вернул путь файла")
        buf = io.BytesIO()
        await self.bot.download_file(tg_file.file_path, destination=buf)
        return buf.getvalue()

    async def _handle_composer_media(self, message: Message, sid: str) -> None:
        chat_id = message.chat.id
        scope = self.scope(chat_id)
        try:
            if message.photo:
                photo = message.photo[-1]
                if photo.file_size and photo.file_size > MAX_UPLOAD_BYTES:
                    raise DraftError("Фото больше 20 МБ")
                data = await self._download_tg_file(photo.file_id)
                await self.service.add_draft_attachment(scope, sid, "photo.jpg", "image/jpeg", data)
                await self.refresh_composer(chat_id, sid, prefix="📎 Фото прикреплено.")
            elif message.document:
                doc = message.document
                if doc.file_size and doc.file_size > MAX_UPLOAD_BYTES:
                    raise DraftError("Файл больше 20 МБ")
                data = await self._download_tg_file(doc.file_id)
                fname = media.safe_filename(doc.file_name, "file")
                mime = doc.mime_type or media.guess_mime(fname, None)
                await self.service.add_draft_attachment(scope, sid, fname, mime, data)
                await self.refresh_composer(chat_id, sid, prefix=f"📎 Файл {cut(fname, 40)} прикреплён.")
            elif message.audio:
                aud = message.audio
                if aud.file_size and aud.file_size > MAX_UPLOAD_BYTES:
                    raise DraftError("Аудио больше 20 МБ")
                data = await self._download_tg_file(aud.file_id)
                fname = media.safe_filename(aud.file_name, "audio.mp3")
                mime = aud.mime_type or media.guess_mime(fname, "audio/mpeg")
                await self.service.add_draft_attachment(scope, sid, fname, mime, data)
                await self.refresh_composer(chat_id, sid, prefix="📎 Аудио прикреплено.")
            elif message.voice:
                voice = message.voice
                if voice.file_size and voice.file_size > MAX_UPLOAD_BYTES:
                    raise DraftError("Голосовое больше 20 МБ")
                await self._send_html(chat_id, "🎙 Распознаю голосовое…")
                data = await self._download_tg_file(voice.file_id)
                fid, text, draft = await self.service.add_voice(scope, sid, data, "voice.ogg", voice.mime_type or "audio/ogg")
                tok = self.store.remember({"kind": "vf", "session_id": sid, "fragment_id": fid})
                await self._send_html(
                    chat_id,
                    f"🎙 <b>Распознано:</b>\n\n<pre>{esc(text)}</pre>\n\nДобавлено в черновик.",
                    kb([[("❌ Отменить", f"vf:{tok}")]]),
                )
                await self.refresh_composer(chat_id, sid)
        except OpenCodeError as exc:
            if isinstance(exc, OpenCodeOffline):
                await self._send_html(chat_id, self._offline_text())
            else:
                await self._send_html(chat_id, f"⚠️ {esc(str(exc))}")
        except DraftError as exc:
            await self._send_html(chat_id, f"⚠️ {esc(str(exc))}")
        except Exception as exc:
            log.exception("media handling failed")
            await self._send_html(chat_id, f"⚠️ Не удалось обработать файл: {esc(str(exc))}")

    # --- form text/callbacks ---------------------------------------------
    async def _handle_form_text(self, chat_id: int, message: Message, wizard: FormWizard) -> None:
        field = wizard.current_field()
        if field is None:
            return
        ftype = field.get("type")
        key = field.get("key")
        text = (message.text or "").strip()
        if ftype == "multiselect":
            selected = list(wizard.answers.get(key) or [])
            if not field.get("custom"):
                wizard.last_error = "Выбери варианты кнопками"
                await self._form_step_edit(chat_id, wizard.form_id)
                return
            if not text:
                return
            if text not in selected:
                max_items = field.get("maxItems")
                if isinstance(max_items, int) and len(selected) >= max_items:
                    wizard.last_error = f"Можно выбрать не более {max_items}"
                    await self._form_step_edit(chat_id, wizard.form_id)
                    return
                selected.append(text)
            wizard.answers[key] = selected
            wizard.last_error = None
            await self._form_step_edit(chat_id, wizard.form_id)
            return
        ok, val = forms_mod.validate_field(field, text, wizard.answers)
        if not ok:
            wizard.last_error = str(val)
            await self._form_step_edit(chat_id, wizard.form_id)
            return
        if val is None:
            wizard.answers.pop(key, None)
        else:
            wizard.answers[key] = val
        wizard.finish_current()
        await self._form_step_edit(chat_id, wizard.form_id)

    async def _handle_form_action(self, cb: CallbackQuery, chat_id: int, ftok: str, action: str, arg: str) -> None:
        info = self.store.resolve(ftok)
        if not isinstance(info, dict) or not info.get("form_id"):
            await self._answer(cb, "Форма устарела", alert=True)
            return
        form_id = str(info["form_id"])
        wizard = await self._load_form_wizard(form_id, verify=True)
        if wizard is None:
            await self._answer(cb, "Форма уже закрыта", alert=True)
            try:
                await cb.message.edit_text("Форма уже закрыта или недоступна.", reply_markup=None)
            except Exception:
                pass
            return
        if action == "start" or action == "resume":
            self.active_form[chat_id] = form_id
            wizard.message_id = cb.message.message_id if cb.message else wizard.message_id
            await self._form_step_edit(chat_id, form_id, cb.message)
            await self._answer(cb)
            return
        self.active_form[chat_id] = form_id
        if cb.message:
            wizard.message_id = cb.message.message_id
        field = wizard.current_field()
        if action == "cancel":
            try:
                await self.service.cancel_form(str(wizard.form.get("sessionID")), form_id)
            except OpenCodeError as exc:
                if exc.status == 404:
                    pass
                else:
                    wizard.last_error = f"Не удалось отменить: {exc}"
                    await self._form_step_edit(chat_id, form_id, cb.message)
                    await self._answer(cb)
                    return
            self.form_states.pop(form_id, None)
            if self.active_form.get(chat_id) == form_id:
                self.active_form.pop(chat_id, None)
            try:
                await cb.message.edit_text(
                    f"❌ Форма отменена: {esc(wizard.form.get('title') or '')}",
                    reply_markup=kb([[("🏠 Старт", "home")]]),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await self._answer(cb, "Форма отменена")
            return
        if action == "submit":
            ok, result = forms_mod.validate_answers(wizard.form, wizard.answers)
            if not ok:
                wizard.last_error = str(result)
                await self._form_step_edit(chat_id, form_id, cb.message)
                await self._answer(cb)
                return
            try:
                await self.service.reply_form(str(wizard.form.get("sessionID")), form_id, result)
            except OpenCodeError as exc:
                wizard.last_error = f"OpenCode отклонил ответ: {exc}"
                await self._form_step_edit(chat_id, form_id, cb.message)
                await self._answer(cb)
                return
            self.form_states.pop(form_id, None)
            if self.active_form.get(chat_id) == form_id:
                self.active_form.pop(chat_id, None)
            try:
                await cb.message.edit_text(
                    f"✅ <b>Ответ отправлен:</b> {esc(wizard.form.get('title') or '')}",
                    reply_markup=kb([[("🏠 Старт", "home")], [("⬅️ В сессию", f"sess:{wizard.form.get('sessionID')}")]]),
                    parse_mode="HTML",
                )
            except Exception:
                pass
            await self._answer(cb, "Ответ отправлен")
            return
        if wizard.stage != "field" or field is None:
            await self._answer(cb, "Форма уже заполнена")
            return
        ftype = field.get("type")
        key = field.get("key")
        options = field.get("options") or []
        if action == "bool" and ftype == "boolean":
            wizard.answers[key] = arg == "1"
            wizard.finish_current()
            await self._form_step_edit(chat_id, form_id, cb.message)
        elif action == "opt" and ftype == "string" and options:
            try:
                idx = int(arg)
                val = str(options[idx].get("value"))
            except Exception:
                wizard.last_error = "Некорректный вариант"
                await self._form_step_edit(chat_id, form_id, cb.message)
                await self._answer(cb)
                return
            wizard.answers[key] = val
            wizard.finish_current()
            await self._form_step_edit(chat_id, form_id, cb.message)
        elif action == "tog" and ftype == "multiselect":
            try:
                idx = int(arg)
                val = str(options[idx].get("value"))
            except Exception:
                wizard.last_error = "Некорректный вариант"
                await self._form_step_edit(chat_id, form_id, cb.message)
                await self._answer(cb)
                return
            selected = list(wizard.answers.get(key) or [])
            if val in selected:
                selected.remove(val)
            else:
                max_items = field.get("maxItems")
                if isinstance(max_items, int) and len(selected) >= max_items:
                    wizard.last_error = f"Можно выбрать не более {max_items}"
                    await self._form_step_edit(chat_id, form_id, cb.message)
                    await self._answer(cb)
                    return
                selected.append(val)
            wizard.answers[key] = selected
            wizard.last_error = None
            await self._form_step_edit(chat_id, form_id, cb.message)
        elif action == "done" and ftype == "multiselect":
            ok, val = forms_mod.validate_field(field, wizard.answers.get(key) or [], wizard.answers)
            if not ok:
                wizard.last_error = str(val)
                await self._form_step_edit(chat_id, form_id, cb.message)
            else:
                wizard.answers[key] = val
                wizard.finish_current()
                await self._form_step_edit(chat_id, form_id, cb.message)
        elif action == "default" and "default" in field:
            ok, val = forms_mod.validate_field(field, field.get("default"), wizard.answers)
            if ok:
                wizard.answers[key] = val
                wizard.finish_current()
                await self._form_step_edit(chat_id, form_id, cb.message)
        elif action == "ack" and ftype == "external":
            wizard.answers[key] = True
            wizard.finish_current()
            await self._form_step_edit(chat_id, form_id, cb.message)
        else:
            await self._answer(cb, "Действие не подходит к текущему шагу")
            return
        await self._answer(cb)

    # --- callback router --------------------------------------------------
    async def on_callback(self, cb: CallbackQuery) -> None:
        if not self.is_owner(cb.from_user.id if cb.from_user else None):
            return
        if not cb.message:
            await self._answer(cb)
            return
        chat_id = cb.message.chat.id
        msg = cb.message  # type: ignore[assignment]
        data = cb.data or ""
        try:
            await self._dispatch_callback(cb, chat_id, msg, data)
        except OpenCodeOffline:
            await self._edit(msg, chat_id, self._offline_text(), self._offline_kb("home"))
            await self._answer(cb)
        except Exception:
            log.exception("callback failed: %s", data)
            await self._answer(cb, "Ошибка обработки", alert=True)

    async def _dispatch_callback(self, cb: CallbackQuery, chat_id: int, msg: Message, data: str) -> None:
        parts = data.split(":")
        action = parts[0]
        arg = parts[1] if len(parts) > 1 else ""
        if action == "home":
            self.active_composer.pop(chat_id, None)
            self.active_form.pop(chat_id, None)
            self.awaiting_new_title.discard(chat_id)
            await self.show_recent(chat_id, msg)
            await self._answer(cb)
        elif action == "rootdir":
            await self.show_dir(chat_id, "Projects", msg)
            await self._answer(cb)
        elif action == "settings":
            await self.show_settings(chat_id, msg)
            await self._answer(cb)
        elif action == "set":
            key = arg
            st = self.service.settings()
            if key == "busy_behavior":
                order = ["ask", "queue", "steer"]
                self.store.update_settings({"busy_behavior": order[(order.index(st["busy_behavior"]) + 1) % 3]})
            else:
                self.store.update_settings({key: not st.get(key)})
            await self.show_settings(chat_id, msg)
            await self._answer(cb)
        elif action == "sess":
            self.active_composer.pop(chat_id, None)
            self.active_form.pop(chat_id, None)
            await self.show_session_card(chat_id, arg, msg)
            await self._answer(cb)
        elif action == "wr":
            await self.show_composer(chat_id, arg, msg)
            await self._answer(cb)
        elif action == "hint":
            await self._send_html(
                chat_id,
                "📎 <b>Как прикрепить</b>\n\nПока открыт композер, пришли фото, аудио, файл или голосовое сообщение — оно добавится в черновик.\n"
                "Текст можно писать несколькими сообщениями — части склеиваются.\nГолосовое распознаётся через Groq Whisper; под ним будет кнопка «❌ Отменить».\n"
                "Файлы до 20 МБ.",
            )
            await self._answer(cb)
        elif action == "clr":
            self.store.clear_draft(self.scope(chat_id), arg)
            await self.show_composer(chat_id, arg, msg, prefix="🗑 Черновик очищен.")
            await self._answer(cb)
        elif action == "send" or action == "sendq" or action == "sends":
            delivery = {"send": None, "sendq": "queue", "sends": "steer"}[action]
            await self._handle_send(chat_id, arg, msg, delivery)
            await self._answer(cb)
        elif action == "stop":
            try:
                res = await self.service.client.interrupt(arg)
                stopped = res.get("interrupted")
                await self.show_session_card(chat_id, arg, msg, prefix="⏹ Остановлено." if stopped else "⏹ Ничего не выполнялось.")
            except OpenCodeError as exc:
                await self._edit(msg, chat_id, f"⚠️ Не удалось остановить: {esc(str(exc))}", kb([[("⬅️ К сессии", f"sess:{arg}")]]))
            await self._answer(cb)
        elif action == "mm":
            payload = {"target": "session", "session_id": arg, "provider": None, "page": 0}
            await self._render_models(chat_id, msg, payload)
            await self._answer(cb)
        elif action == "mmnew":
            st = self.new_session.get(chat_id)
            if not st:
                await self._answer(cb, "Открой папку и создай новую сессию заново", alert=True)
                return
            payload = {"target": "new", "provider": None, "page": 0, "dir_token": arg}
            await self._render_models(chat_id, msg, payload)
            await self._answer(cb)
        elif action == "m":
            payload = self.store.resolve(arg)
            if isinstance(payload, dict):
                await self._render_models(chat_id, msg, payload)
            await self._answer(cb)
        elif action == "mr":
            payload = self.store.resolve(arg)
            if isinstance(payload, dict):
                await self._render_models(chat_id, msg, payload, force=True)
            await self._answer(cb)
        elif action == "mv":
            payload = self.store.resolve(arg)
            if isinstance(payload, dict):
                await self._render_providers(chat_id, msg, payload)
            await self._answer(cb)
        elif action == "mp":
            payload = self.store.resolve(arg)
            if not isinstance(payload, dict):
                await self._answer(cb, "Модель устарела", alert=True)
                return
            ref = payload.get("model")
            try:
                if payload.get("target") == "session" and payload.get("session_id"):
                    await self.service.change_model(payload["session_id"], ref)
                    await self.show_session_card(chat_id, payload["session_id"], msg, prefix=f"🧠 Модель изменена на <code>{esc(self.service.model_label(ref))}</code>.")
                else:
                    st = self.new_session.get(chat_id)
                    if st is None:
                        await self._answer(cb, "Состояние новой сессии потеряно", alert=True)
                        return
                    st["model"] = {"id": ref.get("id"), "providerID": ref.get("providerID"), "variant": ref.get("variant") or "default"}
                    await self.show_new_session(chat_id, msg)
            except OpenCodeError as exc:
                await self._edit(msg, chat_id, f"⚠️ Не удалось сменить модель: {esc(str(exc))}", kb([[("⬅️ Назад", "home")]]))
            await self._answer(cb)
        elif action == "d":
            info = self.store.resolve(arg)
            if isinstance(info, dict) and info.get("path"):
                await self.show_dir(chat_id, info["path"], msg)
            await self._answer(cb)
        elif action == "ss":
            info = self.store.resolve(arg)
            if isinstance(info, dict) and info.get("path"):
                await self.show_folder_sessions(chat_id, info["path"], msg)
            await self._answer(cb)
        elif action == "nd":
            info = self.store.resolve(arg)
            if not isinstance(info, dict) or not info.get("path"):
                await self._answer(cb, "Папка устарела", alert=True)
                return
            rel = info["path"]
            self.active_composer.pop(chat_id, None)
            self.active_form.pop(chat_id, None)
            try:
                model = await self.service.default_model_ref()
            except OpenCodeError:
                model = self.service.settings().get("last_model")
            self.new_session[chat_id] = {
                "dir": workstation_home() + "/" + rel,
                "dir_rel": rel,
                "dir_token": arg,
                "model": model,
                "title": "",
            }
            await self.show_new_session(chat_id, msg)
            await self._answer(cb)
        elif action == "ns":
            await self.show_new_session(chat_id, msg)
            await self._answer(cb)
        elif action == "nt":
            if chat_id not in self.new_session:
                await self._answer(cb, "Открой папку заново", alert=True)
                return
            self.awaiting_new_title.add(chat_id)
            await self._edit(msg, chat_id, "🏷 Введи название новой сессии одним сообщением (или отправь /start, чтобы отменить):", kb([[("⬅️ Назад", "ns")]]))
            await self._answer(cb)
        elif action == "nc":
            st = self.new_session.get(chat_id)
            if not st:
                await self._answer(cb, "Состояние потеряно", alert=True)
                return
            try:
                session = await self.service.create_session(st["dir"], model=st.get("model"), title=st.get("title") or None)
            except (OpenCodeError, DraftError) as exc:
                await self._edit(msg, chat_id, f"⚠️ Не удалось создать сессию: {esc(str(exc))}", kb([[("⬅️ Назад", "ns")]]))
                await self._answer(cb)
                return
            self.new_session.pop(chat_id, None)
            sid = session.get("id")
            if sid:
                await self.show_session_card(chat_id, sid, msg, prefix="✅ Сессия создана.")
            else:
                await self.show_recent(chat_id, msg, prefix="✅ Сессия создана.")
            await self._answer(cb)
        elif action == "hist":
            # формат hist:<sid>:<page> (без токена)
            try:
                page = int(parts[2]) if len(parts) > 2 else 0
            except ValueError:
                page = 0
            await self.show_history(chat_id, arg, page, msg)
            await self._answer(cb)
        elif action == "kdir":
            info = self.store.resolve(arg)
            path = info.get("path") if isinstance(info, dict) else "Projects"
            await self.show_dir(chat_id, path or "Projects", msg)
            await self._answer(cb)
        elif action == "pend":
            await self._resend_pending(chat_id, arg)
            await self._answer(cb)
        elif action == "p":
            decision = arg
            tok = parts[2] if len(parts) > 2 else ""
            info = self.store.resolve(tok)
            if not isinstance(info, dict) or not info.get("session_id") or not info.get("request_id"):
                await self._answer(cb, "Запрос устарел", alert=True)
                return
            if decision not in ("once", "reject"):
                await self._answer(cb, "Недопустимое решение", alert=True)
                return
            try:
                await self.service.reply_permission(info["session_id"], info["request_id"], decision)
            except OpenCodeError as exc:
                await self._answer(cb, f"Ошибка: {exc}", alert=True)
                return
            label = "✅ Разрешено один раз" if decision == "once" else "❌ Отклонено"
            try:
                await msg.edit_text(f"{label}.\n\n<i>{esc(msg.text or '')[:800]}</i>", reply_markup=None, parse_mode="HTML")
            except Exception:
                pass
            await self._answer(cb, label)
        elif action == "fx":
            ftok = arg
            f_action = parts[2] if len(parts) > 2 else ""
            f_arg = parts[3] if len(parts) > 3 else ""
            await self._handle_form_action(cb, chat_id, ftok, f_action, f_arg)
        elif action == "da":
            info = self.store.resolve(arg)
            if isinstance(info, dict) and info.get("attachment_id"):
                sid = info.get("session_id") or self.active_composer.get(chat_id)
                if sid:
                    self.store.remove_draft_attachment(self.scope(chat_id), sid, info["attachment_id"])
                    await self.refresh_composer(chat_id, sid, prefix="❌ Вложение убрано.")
            await self._answer(cb)
        elif action == "vf":
            info = self.store.resolve(arg)
            if isinstance(info, dict) and info.get("fragment_id"):
                sid = info.get("session_id")
                if sid:
                    self.store.remove_draft_fragment(self.scope(chat_id), sid, info["fragment_id"])
                    await self.refresh_composer(chat_id, sid, prefix="❌ Голосовой фрагмент удалён.")
            try:
                await cb.message.edit_text("❌ Транскрипт удалён из черновика.", reply_markup=None)
            except Exception:
                pass
            await self._answer(cb, "Удалено")
        elif action == "full":
            payload = self.store.resolve(arg)
            if isinstance(payload, dict):
                await self.send_full_file(cb, payload)
            else:
                await self._answer(cb, "Файл устарел", alert=True)
        else:
            await self._answer(cb)

    async def _resend_pending(self, chat_id: int, session_id: str) -> None:
        try:
            perms, forms = await self.service.pending_interactions()
        except OpenCodeError:
            await self._send_html(chat_id, self._offline_text())
            return
        sent_any = False
        for p in perms:
            if p.get("sessionID") == session_id:
                await self.notify_permission(p, force=True)
                sent_any = True
        for f in forms:
            if f.get("sessionID") == session_id:
                await self.notify_form(f, force=True)
                sent_any = True
        if not sent_any:
            await self._send_html(chat_id, "Активных запросов разрешения/форм по этой сессии нет.")

    async def _handle_send(self, chat_id: int, session_id: str, msg: Message, delivery: str | None) -> None:
        scope = self.scope(chat_id)
        settings = self.service.settings()
        try:
            if delivery is None:
                try:
                    await self.service.send_draft(scope, session_id, delivery=None, origin="telegram")
                except BusyError:
                    if settings["busy_behavior"] == "ask":
                        text = await self._busy_screen_text(session_id)
                        await self._edit(msg, chat_id, text, kb([[("⏳ В очередь", f"sendq:{session_id}")], [("⚡ Вмешаться", f"sends:{session_id}")], [("⬅️ Назад к черновику", f"wr:{session_id}")]]))
                        return
                    chosen = settings["busy_behavior"]
                    await self.service.send_draft(scope, session_id, delivery=chosen, origin="telegram")
            else:
                await self.service.send_draft(scope, session_id, delivery=delivery, origin="telegram")
            self.active_composer.pop(chat_id, None)
            self.composer_message.pop(chat_id, None)
            title = session_id
            try:
                sess = await self.service.client.get_session(session_id)
                title = sess.get("title") or session_id
            except OpenCodeError:
                pass
            await self.show_recent(chat_id, msg, prefix=f"✅ Отправлено в <b>{esc(title)}</b>.")
        except DraftError as exc:
            await self.show_composer(chat_id, session_id, msg, prefix=f"⚠️ {esc(str(exc))}")
        except OpenCodeError as exc:
            await self._edit(
                msg, chat_id,
                self._offline_text() + f"\n\n<i>{esc(str(exc))}</i>\n\nЧерновик сохранён.",
                kb([[("🔄 Повторить", f"send:{session_id}")], [("⬅️ К черновику", f"wr:{session_id}")], [("🏠 Старт", "home")]]),
            )

    async def send_completion_notice(self, session_id: str, html_text: str) -> None:
        """Короткое уведомление (завершение/ошибка/«новый ответ») с кнопкой в сессию."""
        if not self.config.telegram_bot_token or not self.owner_id:
            return
        await self._send_html(
            self.owner_id,
            html_text,
            kb([[("⬅️ В сессию", f"sess:{session_id}")]]),
        )

    async def _busy_screen_text(self, session_id: str) -> str:
        return (
            "⏳ <b>Сессия сейчас работает</b>\n\n"
            "Выбери, как отправить промпт:\n"
            "• <b>В очередь</b> — дождётся окончания текущей работы.\n"
            "• <b>Вмешаться (steer)</b> — передать агенту при следующем шаге.\n\n"
            "Черновик сохранён."
        )
