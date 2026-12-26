"""Распознавание голоса через Groq Whisper (free tier)."""
from __future__ import annotations

import aiohttp

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
GROQ_MODEL = "whisper-large-v3-turbo"


class TranscriptionError(Exception):
    pass


async def transcribe(api_key: str, audio: bytes, filename: str = "voice.ogg", mime: str = "audio/ogg") -> str:
    if not api_key:
        raise TranscriptionError("GROQ_API_KEY не задан")
    if not audio:
        raise TranscriptionError("Пустой аудиофайл")
    form = aiohttp.FormData()
    form.add_field("file", audio, filename=filename or "voice.ogg", content_type=mime or "audio/ogg")
    form.add_field("model", GROQ_MODEL)
    form.add_field("response_format", "json")
    timeout = aiohttp.ClientTimeout(total=90, connect=10, sock_read=80)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                GROQ_URL,
                headers={"Authorization": f"Bearer {api_key}"},
                data=form,
            ) as resp:
                payload: dict = {}
                try:
                    payload = await resp.json(content_type=None)
                except Exception:
                    text = await resp.text()
                    payload = {"error": text}
                if resp.status >= 400:
                    err = payload.get("error") if isinstance(payload, dict) else payload
                    if isinstance(err, dict):
                        msg = err.get("message") or str(err)
                    else:
                        msg = str(err or f"HTTP {resp.status}")
                    raise TranscriptionError(f"Groq: {msg[:300]}")
                text = payload.get("text") if isinstance(payload, dict) else None
                if not isinstance(text, str) or not text.strip():
                    raise TranscriptionError("Groq вернул пустой текст")
                return text.strip()
    except TranscriptionError:
        raise
    except (aiohttp.ClientError, TimeoutError, OSError) as exc:
        raise TranscriptionError("Сервис распознавания недоступен") from exc
