"""SQLite-состояние: настройки, черновики, вложения, токены callback, seen."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "notify_done": True,
    "notify_messages": True,
    "all_notifications": False,
    "show_children": False,
    "show_archived": False,
    "busy_behavior": "ask",  # ask | queue | steer
    "last_model": None,
}

BOOL_SETTINGS = {
    "notify_done",
    "notify_messages",
    "all_notifications",
    "show_children",
    "show_archived",
}


def _new_id(prefix: str, nbytes: int = 8) -> str:
    return prefix + secrets.token_hex(nbytes)


class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.attachments_dir = self.data_dir / "attachments"
        self.attachments_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db_path = self.data_dir / "state.db"
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False, timeout=10)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._migrate()

    def _migrate(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS drafts (
                scope TEXT NOT NULL,
                session_id TEXT NOT NULL,
                text TEXT NOT NULL DEFAULT '',
                prompt_id TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (scope, session_id)
            );
            CREATE TABLE IF NOT EXISTS draft_fragments (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                session_id TEXT NOT NULL,
                text TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS draft_attachments (
                id TEXT PRIMARY KEY,
                scope TEXT NOT NULL,
                session_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                mime TEXT NOT NULL,
                size INTEGER NOT NULL,
                path TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cb_tokens (
                token TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS seen_messages (
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS tg_pending (
                session_id TEXT PRIMARY KEY,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS interactions (
                kind TEXT NOT NULL,
                item_id TEXT NOT NULL,
                sent_at REAL NOT NULL,
                PRIMARY KEY (kind, item_id)
            );
            CREATE TABLE IF NOT EXISTS media_cache (
                media_id TEXT PRIMARY KEY,
                uri TEXT NOT NULL,
                mime TEXT,
                name TEXT,
                created_at REAL NOT NULL
            );
            """
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- settings ---------------------------------------------------------
    def get_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value FROM settings").fetchall()
        data = dict(DEFAULT_SETTINGS)
        for row in rows:
            key = row["key"]
            try:
                data[key] = json.loads(row["value"])
            except Exception:
                data[key] = row["value"]
        # защита от мусора в файле
        for key in BOOL_SETTINGS:
            data[key] = bool(data.get(key))
        if data.get("busy_behavior") not in ("ask", "queue", "steer"):
            data["busy_behavior"] = "ask"
        if data.get("last_model") is not None and not isinstance(data["last_model"], dict):
            data["last_model"] = None
        return data

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        current = self.get_settings()
        with self._lock:
            for key, value in patch.items():
                if key not in DEFAULT_SETTINGS:
                    continue
                if key in BOOL_SETTINGS:
                    value = bool(value)
                elif key == "busy_behavior":
                    if value not in ("ask", "queue", "steer"):
                        continue
                elif key == "last_model":
                    if value is not None and not isinstance(value, dict):
                        continue
                current[key] = value
                self._conn.execute(
                    "INSERT INTO settings(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )
            self._conn.commit()
        return self.get_settings()

    # --- drafts -----------------------------------------------------------
    def _ensure_draft(self, scope: str, session_id: str) -> None:
        now = time.time()
        self._conn.execute(
            "INSERT OR IGNORE INTO drafts(scope, session_id, text, prompt_id, updated_at) "
            "VALUES(?, ?, '', NULL, ?)",
            (scope, session_id, now),
        )

    def _draft_row(self, scope: str, session_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT text, prompt_id, updated_at FROM drafts WHERE scope=? AND session_id=?",
            (scope, session_id),
        ).fetchone()
        return dict(row) if row else None

    def get_draft(self, scope: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._draft_row(scope, session_id)
            text = row["text"] if row else ""
            prompt_id = row["prompt_id"] if row else None
            attachments = [
                {
                    "id": r["id"],
                    "filename": r["filename"],
                    "mime": r["mime"],
                    "size": r["size"],
                    "created_at": r["created_at"],
                }
                for r in self._conn.execute(
                    "SELECT id, filename, mime, size, created_at FROM draft_attachments "
                    "WHERE scope=? AND session_id=? ORDER BY created_at",
                    (scope, session_id),
                ).fetchall()
            ]
            fragments = [
                {
                    "id": r["id"],
                    "text": r["text"],
                    "created_at": r["created_at"],
                }
                for r in self._conn.execute(
                    "SELECT id, text, created_at FROM draft_fragments "
                    "WHERE scope=? AND session_id=? ORDER BY created_at",
                    (scope, session_id),
                ).fetchall()
            ]
        return {
            "session_id": session_id,
            "text": text,
            "prompt_id": prompt_id,
            "attachments": attachments,
            "fragments": fragments,
            "updated_at": row["updated_at"] if row else None,
        }

    def set_draft_text(self, scope: str, session_id: str, text: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_draft(scope, session_id)
            old = self._draft_row(scope, session_id)
            changed = (old or {}).get("text", "") != text
            if changed:
                self._conn.execute(
                    "UPDATE drafts SET text=?, prompt_id=NULL, updated_at=? "
                    "WHERE scope=? AND session_id=?",
                    (text, time.time(), scope, session_id),
                )
            self._conn.commit()
        return self.get_draft(scope, session_id)

    def append_draft_text(self, scope: str, session_id: str, text: str) -> dict[str, Any]:
        with self._lock:
            self._ensure_draft(scope, session_id)
            row = self._draft_row(scope, session_id)
            old = (row or {}).get("text", "")
            new = text if not old else old + "\n" + text
            self._conn.execute(
                "UPDATE drafts SET text=?, prompt_id=NULL, updated_at=? "
                "WHERE scope=? AND session_id=?",
                (new, time.time(), scope, session_id),
            )
            self._conn.commit()
        return self.get_draft(scope, session_id)

    def set_draft_prompt_id(self, scope: str, session_id: str, prompt_id: str) -> None:
        with self._lock:
            self._ensure_draft(scope, session_id)
            self._conn.execute(
                "UPDATE drafts SET prompt_id=?, updated_at=? WHERE scope=? AND session_id=?",
                (prompt_id, time.time(), scope, session_id),
            )
            self._conn.commit()

    def clear_draft(self, scope: str, session_id: str) -> None:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, path FROM draft_attachments WHERE scope=? AND session_id=?",
                (scope, session_id),
            ).fetchall()
            for r in rows:
                try:
                    Path(r["path"]).unlink(missing_ok=True)
                except OSError:
                    pass
            self._conn.execute(
                "DELETE FROM draft_attachments WHERE scope=? AND session_id=?",
                (scope, session_id),
            )
            self._conn.execute(
                "DELETE FROM draft_fragments WHERE scope=? AND session_id=?",
                (scope, session_id),
            )
            self._conn.execute(
                "DELETE FROM drafts WHERE scope=? AND session_id=?",
                (scope, session_id),
            )
            self._conn.commit()

    def add_draft_attachment(
        self,
        scope: str,
        session_id: str,
        filename: str,
        mime: str,
        data: bytes,
    ) -> dict[str, Any]:
        aid = _new_id("att_", 8)
        safe_name = Path(filename or "file").name[:200] or "file"
        path = self.attachments_dir / aid
        path.write_bytes(data)
        try:
            path.chmod(0o600)
        except OSError:
            pass
        with self._lock:
            self._ensure_draft(scope, session_id)
            self._conn.execute(
                "INSERT INTO draft_attachments(id, scope, session_id, filename, mime, size, path, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (aid, scope, session_id, safe_name, mime or "application/octet-stream", len(data), str(path), time.time()),
            )
            self._conn.execute(
                "UPDATE drafts SET prompt_id=NULL, updated_at=? WHERE scope=? AND session_id=?",
                (time.time(), scope, session_id),
            )
            self._conn.commit()
        return {"id": aid, "filename": safe_name, "mime": mime, "size": len(data)}

    def remove_draft_attachment(self, scope: str, session_id: str, attachment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT path FROM draft_attachments WHERE id=? AND scope=? AND session_id=?",
                (attachment_id, scope, session_id),
            ).fetchone()
            if not row:
                return False
            try:
                Path(row["path"]).unlink(missing_ok=True)
            except OSError:
                pass
            self._conn.execute(
                "DELETE FROM draft_attachments WHERE id=? AND scope=? AND session_id=?",
                (attachment_id, scope, session_id),
            )
            self._conn.execute(
                "UPDATE drafts SET prompt_id=NULL, updated_at=? WHERE scope=? AND session_id=?",
                (time.time(), scope, session_id),
            )
            self._conn.commit()
        return True

    def get_draft_attachments_with_paths(self, scope: str, session_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, filename, mime, size, path FROM draft_attachments "
                "WHERE scope=? AND session_id=? ORDER BY created_at",
                (scope, session_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def add_draft_voice(self, scope: str, session_id: str, text: str) -> tuple[str, dict[str, Any]]:
        text = text.strip()
        with self._lock:
            self._ensure_draft(scope, session_id)
            row = self._draft_row(scope, session_id)
            old = (row or {}).get("text", "")
            new = text if not old else old + "\n" + text
            self._conn.execute(
                "UPDATE drafts SET text=?, prompt_id=NULL, updated_at=? WHERE scope=? AND session_id=?",
                (new, time.time(), scope, session_id),
            )
            fid = _new_id("vf_", 6)
            self._conn.execute(
                "INSERT INTO draft_fragments(id, scope, session_id, text, created_at) VALUES(?,?,?,?,?)",
                (fid, scope, session_id, text, time.time()),
            )
            self._conn.commit()
        return fid, self.get_draft(scope, session_id)

    def remove_draft_fragment(self, scope: str, session_id: str, fragment_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT text FROM draft_fragments WHERE id=? AND scope=? AND session_id=?",
                (fragment_id, scope, session_id),
            ).fetchone()
            if not row:
                return False
            frag = row["text"]
            drow = self._draft_row(scope, session_id)
            cur = (drow or {}).get("text", "")
            pos = cur.find(frag)
            if pos >= 0:
                before = cur[:pos]
                after = cur[pos + len(frag):]
                if before.endswith("\n") and after.startswith("\n"):
                    after = after[1:]
                elif before.endswith("\n") and not after:
                    before = before[:-1]
                elif after.startswith("\n") and not before:
                    after = after[1:]
                cur = before + after
            self._conn.execute("DELETE FROM draft_fragments WHERE id=?", (fragment_id,))
            self._conn.execute(
                "UPDATE drafts SET text=?, prompt_id=NULL, updated_at=? WHERE scope=? AND session_id=?",
                (cur, time.time(), scope, session_id),
            )
            self._conn.commit()
        return True

    # --- callback tokens --------------------------------------------------
    def remember(self, value: Any, ttl: float = 86400 * 7) -> str:
        token = secrets.token_urlsafe(6).replace("-", "").replace("_", "")
        token = token[:10]
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO cb_tokens(token, value, created_at) VALUES(?, ?, ?)",
                (token, json.dumps(value, ensure_ascii=False), now),
            )
            # редкая чистка старых токенов
            if secrets.randbelow(25) == 0:
                self._conn.execute("DELETE FROM cb_tokens WHERE created_at < ?", (now - ttl,))
            self._conn.commit()
        return token

    def resolve(self, token: str) -> Any | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM cb_tokens WHERE token=?", (token,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["value"])
        except Exception:
            return None

    # --- seen messages ----------------------------------------------------
    def seen_has_session(self, session_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_messages WHERE session_id=? LIMIT 1", (session_id,)
            ).fetchone()
        return row is not None

    def is_seen(self, session_id: str, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM seen_messages WHERE session_id=? AND message_id=?",
                (session_id, message_id),
            ).fetchone()
        return row is not None

    def mark_seen(self, session_id: str, message_ids: list[str]) -> None:
        if not message_ids:
            return
        now = time.time()
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO seen_messages(session_id, message_id, created_at) VALUES(?,?,?)",
                [(session_id, mid, now) for mid in message_ids],
            )
            self._conn.commit()

    # --- telegram pending prompt source ----------------------------------
    def mark_tg_pending(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tg_pending(session_id, updated_at) VALUES(?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET updated_at=excluded.updated_at",
                (session_id, time.time()),
            )
            self._conn.commit()

    def tg_pending_age(self, session_id: str) -> float | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT updated_at FROM tg_pending WHERE session_id=?", (session_id,)
            ).fetchone()
        if not row:
            return None
        return max(0.0, time.time() - float(row["updated_at"]))

    def has_tg_pending(self, session_id: str, max_age: float = 3600 * 6) -> bool:
        age = self.tg_pending_age(session_id)
        if age is None:
            return False
        return age <= max_age

    def clear_tg_pending(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM tg_pending WHERE session_id=?", (session_id,))
            self._conn.commit()

    # --- delivered interactions ------------------------------------------
    def interaction_delivered(self, kind: str, item_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM interactions WHERE kind=? AND item_id=?", (kind, item_id)
            ).fetchone()
        return row is not None

    def mark_interaction_delivered(self, kind: str, item_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO interactions(kind, item_id, sent_at) VALUES(?,?,?)",
                (kind, item_id, time.time()),
            )
            self._conn.commit()

    # --- media cache (URI -> media_id для веб-прокси) ---------------------
    def put_media(self, media_id: str, uri: str, mime: str | None, name: str | None) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO media_cache(media_id, uri, mime, name, created_at) VALUES(?,?,?,?,?)",
                (media_id, uri, mime, name, time.time()),
            )
            self._conn.commit()

    def get_media(self, media_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT media_id, uri, mime, name FROM media_cache WHERE media_id=?", (media_id,)
            ).fetchone()
        return dict(row) if row else None

    def cleanup_old(self, max_age: float = 86400 * 7) -> None:
        cutoff = time.time() - max_age
        with self._lock:
            self._conn.execute("DELETE FROM seen_messages WHERE created_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM cb_tokens WHERE created_at < ?", (cutoff,))
            self._conn.execute("DELETE FROM interactions WHERE sent_at < ?", (cutoff,))
            self._conn.commit()
