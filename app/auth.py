"""Аутентификация веб-интерфейса: пароль PBKDF2 и подписанные cookie-сессии.

Секреты (хеш пароля, ключ подписи) живут только в окружении/`.env` на VPS.
Пароль в открытом виде в коде и документации не хранится.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import time

PBKDF2_ITERATIONS = 600_000
PASSWORD_SCHEME = "pbkdf2_sha256"
SESSION_COOKIE = "ac_session"
SESSION_VERSION = "v1"


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64d(value: str) -> bytes:
    pad = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + pad)


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Вернуть строку для WEB_PASSWORD_HASH (без самого пароля)."""
    if not password:
        raise ValueError("пустой пароль")
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"{PASSWORD_SCHEME}${iterations}${_b64e(salt)}${_b64e(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    if not password or not encoded:
        return False
    parts = encoded.split("$")
    if len(parts) != 4 or parts[0] != PASSWORD_SCHEME:
        return False
    try:
        iterations = int(parts[1])
        salt = _b64d(parts[2])
        expected = _b64d(parts[3])
    except (ValueError, TypeError):
        return False
    if iterations < 100_000 or iterations > 5_000_000 or len(salt) < 8 or len(expected) < 16:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(digest, expected)


class SessionSigner:
    """HMAC-подписанная сессия; ключ зависит от секрета и хеша пароля."""

    def __init__(self, secret: str, password_hash: str, max_age: int = 7 * 24 * 3600):
        if not secret or not password_hash:
            raise ValueError("нужны WEB_SESSION_SECRET и WEB_PASSWORD_HASH")
        self._key = hmac.new(
            secret.encode("utf-8"),
            b"agent-console-web-session\x00" + password_hash.encode("utf-8"),
            hashlib.sha256,
        ).digest()
        self.max_age = int(max_age)

    def create(self, now: float | None = None) -> str:
        now = time.time() if now is None else now
        exp = int(now + self.max_age)
        nonce = _b64e(os.urandom(12))
        payload = f"{SESSION_VERSION}.{exp}.{nonce}"
        sig = hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{payload}.{sig}"

    def verify(self, token: str, now: float | None = None) -> bool:
        if not token or len(token) > 512:
            return False
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != SESSION_VERSION:
            return False
        payload = ".".join(parts[:3])
        try:
            exp = int(parts[1])
        except ValueError:
            return False
        now = time.time() if now is None else now
        if exp <= int(now) or exp > int(now + self.max_age + 60):
            return False
        expected = hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).hexdigest()
        return hmac.compare_digest(parts[3], expected)


if __name__ == "__main__":
    import getpass
    import secrets
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "generate":
        new_password = getpass.getpass("Новый пароль веб-входа: ")
        if len(new_password) < 12:
            raise SystemExit("Пароль должен быть не короче 12 символов")
        if new_password != getpass.getpass("Повторите пароль: "):
            raise SystemExit("Пароли не совпадают")
        print("WEB_PASSWORD_HASH=" + hash_password(new_password))
        print("WEB_SESSION_SECRET=" + secrets.token_hex(32))
    else:
        print("Использование: python3 -m app.auth generate")
