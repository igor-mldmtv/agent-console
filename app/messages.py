"""Разбор сообщений OpenCode: текст, tool-блоки, медиа, разбиение для Telegram."""
from __future__ import annotations

import json
from typing import Any

from .database import Store
from .media import guess_mime, register_media, safe_filename

TELEGRAM_LIMIT = 4096


def extract_tool_files(tool: dict[str, Any]) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    state = tool.get("state") or {}
    content = state.get("content") if isinstance(state, dict) else None
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "file":
                uri = item.get("uri")
                if isinstance(uri, str) and uri:
                    files.append(
                        {
                            "uri": uri,
                            "mime": item.get("mime") or guess_mime(item.get("name") or "", None),
                            "name": safe_filename(item.get("name"), "file"),
                        }
                    )
    return files


def assistant_text_and_files(message: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    text_parts: list[str] = []
    files: list[dict[str, Any]] = []
    seen_uri: set[str] = set()
    content = message.get("content")
    if not isinstance(content, list):
        return "", []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            txt = part.get("text")
            if isinstance(txt, str) and txt.strip():
                text_parts.append(txt)
        elif part.get("type") == "tool":
            for f in extract_tool_files(part):
                if f["uri"] not in seen_uri:
                    seen_uri.add(f["uri"])
                    files.append(f)
    return "\n\n".join(text_parts), files


def _tool_summary(tool: dict[str, Any]) -> tuple[str, str]:
    state = tool.get("state") or {}
    if not isinstance(state, dict):
        return "", ""
    uniq: list[str] = []
    inp = state.get("input")
    if isinstance(inp, dict):
        for key in ("description", "command", "filePath", "path", "pattern", "url", "query"):
            val = inp.get(key)
            if isinstance(val, str) and val.strip():
                val = val.strip()
                if val not in uniq:
                    uniq.append(val)
    summary = " · ".join(uniq)[:400]
    out_parts: list[str] = []
    if state.get("status") == "error":
        err = state.get("error")
        if isinstance(err, dict):
            out_parts.append(str(err.get("message") or err.get("type") or "ошибка"))
    content = state.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    out_parts.append(txt.strip())
    output = "\n".join(out_parts)
    if len(output) > 600:
        output = output[:600] + "…"
    return summary, output


def normalize_message(message: dict[str, Any], store: Store) -> dict[str, Any] | None:
    mtype = message.get("type")
    mid = str(message.get("id") or "")
    time_info = message.get("time") or {}
    created = time_info.get("created") if isinstance(time_info, dict) else None
    if mtype == "user":
        text = message.get("text") or ""
        files = []
        for f in message.get("files") or []:
            if isinstance(f, dict):
                files.append(
                    {
                        "name": safe_filename(f.get("name"), "file"),
                        "mime": f.get("mime") or guess_mime(f.get("name") or "", None),
                    }
                )
        return {
            "id": mid,
            "role": "user",
            "time": created,
            "text": text,
            "files": files,
            "blocks": ([{"type": "text", "text": text}] if text else []),
            "media": [],
        }
    if mtype == "assistant":
        text_parts: list[str] = []
        blocks: list[dict[str, Any]] = []
        media: list[dict[str, Any]] = []
        content = message.get("content")
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = part.get("type")
                if ptype == "text":
                    txt = part.get("text")
                    if isinstance(txt, str) and txt.strip():
                        text_parts.append(txt)
                        blocks.append({"type": "text", "text": txt})
                elif ptype == "tool":
                    summary, output = _tool_summary(part)
                    files_meta = []
                    for f in extract_tool_files(part):
                        mid_media = register_media(store, f["uri"], f["mime"], f["name"])
                        meta = {"name": f["name"], "mime": f["mime"], "media_id": mid_media}
                        files_meta.append(meta)
                        media.append(meta)
                    blocks.append(
                        {
                            "type": "tool",
                            "name": part.get("name") or "tool",
                            "status": (part.get("state") or {}).get("status") if isinstance(part.get("state"), dict) else "",
                            "summary": summary,
                            "output": output,
                            "files": files_meta,
                        }
                    )
        error = message.get("error")
        error_text = ""
        if isinstance(error, dict):
            error_text = str(error.get("message") or error.get("type") or "")
        return {
            "id": mid,
            "role": "assistant",
            "time": created,
            "text": "\n\n".join(text_parts),
            "blocks": blocks,
            "media": media,
            "finish": message.get("finish"),
            "error": error_text or None,
            "model": message.get("model"),
        }
    return None


def normalize_messages(messages: list[dict[str, Any]], store: Store) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in messages:
        item = normalize_message(m, store)
        if item is not None:
            out.append(item)
    return out


def latest_assistant_text(messages: list[dict[str, Any]]) -> str:
    for m in reversed(messages):
        if m.get("type") == "assistant":
            text, _files = assistant_text_and_files(m)
            if text.strip():
                return text.strip()
    return ""


def new_assistant_messages(
    messages: list[dict[str, Any]], store: Store, session_id: str
) -> list[dict[str, Any]]:
    """Невиденные assistant-сообщения с текстом/файлами, в хронологическом порядке."""
    result: list[dict[str, Any]] = []
    for m in messages:
        if m.get("type") != "assistant":
            continue
        mid = m.get("id")
        if not mid or store.is_seen(session_id, mid):
            continue
        text, files = assistant_text_and_files(m)
        if not text.strip() and not files:
            continue
        result.append(
            {
                "id": mid,
                "time": (m.get("time") or {}).get("created"),
                "text": text,
                "files": files,
                "error": (m.get("error") or {}).get("message") if isinstance(m.get("error"), dict) else None,
            }
        )
    return result


def split_telegram_text(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Целиком, без потерь; длинный текст — частями с пометкой (i/N)."""
    if len(text) <= limit:
        return [text]
    # запас под префикс "(999/999)\n"
    budget = limit - 24
    if budget < 100:
        budget = max(100, limit // 2)
    raw_chunks: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        end = min(n, i + budget)
        if end < n:
            # стараемся резать по переводу строки/пробелу в последней трети
            window_start = i + int(budget * 0.6)
            cut = text.rfind("\n", window_start, end)
            if cut <= i:
                cut = text.rfind(" ", window_start, end)
            if cut > i:
                end = cut + 1
        chunk = text[i:end]
        if chunk == "":
            end = min(n, i + budget)
            chunk = text[i:end]
        raw_chunks.append(chunk)
        i = end
    total = len(raw_chunks)
    result: list[str] = []
    for idx, chunk in enumerate(raw_chunks, 1):
        prefix = f"({idx}/{total})\n"
        max_body = limit - len(prefix)
        if len(chunk) > max_body:
            # страховка: режем остаток на части (маловероятно)
            sub = [chunk[j:j + max_body] for j in range(0, len(chunk), max_body)]
            for sub_chunk in sub:
                result.append(prefix + sub_chunk)
        else:
            result.append(prefix + chunk)
    return result


def short_preview(text: str, limit: int = 2600) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "…" + text[-limit:]


def format_size(n: int | float) -> str:
    n = float(n or 0)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if n < 1024 or unit == "ГБ":
            if unit == "Б":
                return f"{int(n)} {unit}"
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} ГБ"


def tool_label(name: str) -> str:
    return str(name or "tool")
