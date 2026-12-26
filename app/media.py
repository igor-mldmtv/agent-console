"""Медиа: data:/media:/file: URI, кэш для веб-прокси, превью для Telegram."""
from __future__ import annotations

import base64
import hashlib
import io
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .config import workstation_home
from .database import Store
from .opencode import OpenCodeClient, OpenCodeError


def media_id_for_uri(uri: str) -> str:
    return hashlib.sha256(uri.encode("utf-8", "replace")).hexdigest()[:24]


def register_media(store: Store, uri: str, mime: str | None, name: str | None) -> str:
    mid = media_id_for_uri(uri)
    store.put_media(mid, uri, mime, name)
    return mid


def decode_data_uri(uri: str) -> tuple[bytes, str, str | None]:
    if not uri.startswith("data:"):
        raise ValueError("not a data URI")
    header, sep, payload = uri[5:].partition(",")
    if not sep:
        raise ValueError("bad data URI")
    parts = header.split(";")
    mime = parts[0] or "application/octet-stream"
    is_base64 = "base64" in parts[1:]
    if is_base64:
        data = base64.b64decode(payload, validate=False)
    else:
        data = unquote(payload).encode("utf-8", "replace")
    return data, mime, None


async def fetch_uri_bytes(client: OpenCodeClient, uri: str) -> bytes:
    if uri.startswith("data:"):
        data, _mime, _ = decode_data_uri(uri)
        return data
    if uri.startswith("media:"):
        hash_value = uri[len("media:"):].strip()
        return await client.get_media(hash_value)
    if uri.startswith("file://") or uri.startswith("file:"):
        parsed = urlsplit(uri)
        path = unquote(parsed.path if parsed.scheme else uri[len("file:"):])
        home_prefix = workstation_home() + "/"
        if path.startswith(home_prefix):
            rel = path[len(home_prefix):]
        elif path.startswith("/"):
            rel = path.lstrip("/")
        else:
            rel = path
        return await client.read_file(rel)
    if uri.startswith("http://") or uri.startswith("https://"):
        # Внутренние ссылки OpenCode на медиа: /api/experimental/... — не поддерживаем
        # произвольный SSRF; такие ссылки не ожидаются в tool content.
        raise OpenCodeError(400, "Неподдерживаемая внешняя ссылка на медиа")
    # иногда uri может быть просто hash
    if len(uri) == 64 and all(c in "0123456789abcdef" for c in uri):
        return await client.get_media(uri)
    raise OpenCodeError(400, f"Неподдерживаемый URI медиа: {uri[:60]}")


def guess_mime(name: str, fallback: str | None = None) -> str:
    if fallback:
        return fallback
    mt, _ = mimetypes.guess_type(name or "")
    return mt or "application/octet-stream"


def make_preview(data: bytes, max_side: int = 640) -> bytes | None:
    """JPEG-превью с длинной стороной <= max_side. None, если Pillow/формат недоступны."""
    try:
        from PIL import Image  # type: ignore

        with Image.open(io.BytesIO(data)) as img:
            img.load()
            if img.mode in ("RGBA", "LA", "P"):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[-1])
                img2 = bg
            else:
                img2 = img.convert("RGB")
            img2.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img2.save(out, format="JPEG", quality=82, optimize=True)
            return out.getvalue()
    except Exception:
        return None


def safe_filename(name: str | None, default: str = "file") -> str:
    base = Path(name or default).name
    return base[:200] or default


def data_uri_for_file(data: bytes, mime: str) -> str:
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{encoded}"
