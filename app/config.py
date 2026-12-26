"""Конфигурация agent-console. Секреты читаются только из окружения/.env."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def workstation_home() -> str:
    """Домашний каталог пользователя на Work-PC, где запущен OpenCode."""
    return os.environ.get("AGENT_CONSOLE_WORKSTATION_HOME", str(Path.home())).rstrip("/") or "/home/user"


def load_env_file(path: Path) -> None:
    """Минимальный загрузчик KEY=VALUE для локальных запусков (не перетирает env)."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_ids: frozenset[int]
    opencode_url: str
    opencode_username: str
    opencode_password: str
    web_host: str
    web_port: int
    groq_api_key: str
    data_dir: Path
    web_public_hosts: tuple[str, ...] = ()
    web_password_hash: str = ""
    web_session_secret: str = ""
    web_session_days: int = 7

    @property
    def attachments_dir(self) -> Path:
        return self.data_dir / "attachments"

    @property
    def web_static_dir(self) -> Path:
        return Path(__file__).parent / "web_static"


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)) or str(default))
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def load_config() -> Config:
    # Локально .env лежит рядом с проектом (agent-console/.env), но в git его нет.
    project_root = Path(__file__).resolve().parent.parent
    load_env_file(Path(os.environ.get("AGENT_CONSOLE_ENV", project_root / ".env")))

    raw_ids = os.environ.get("TELEGRAM_ALLOWED_IDS", "")
    allowed = frozenset(int(x) for x in raw_ids.replace(",", " ").split() if x.strip().isdigit())
    data_dir = Path(os.environ.get("AGENT_CONSOLE_DATA_DIR", str(project_root / "data"))).expanduser()
    cfg = Config(
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        allowed_ids=allowed,
        opencode_url=os.environ.get("OPENCODE_URL", "http://127.0.0.1:14937").rstrip("/"),
        opencode_username=os.environ.get("OPENCODE_USERNAME", "opencode"),
        opencode_password=os.environ.get("OPENCODE_PASSWORD", ""),
        web_host=os.environ.get("WEB_HOST", "127.0.0.1"),
        web_port=int(os.environ.get("WEB_PORT", "8787")),
        groq_api_key=os.environ.get("GROQ_API_KEY", "").strip(),
        data_dir=data_dir,
        web_public_hosts=tuple(
            h.strip().lower()
            for h in os.environ.get("WEB_PUBLIC_HOSTS", "").replace(",", " ").split()
            if h.strip()
        ),
        web_password_hash=os.environ.get("WEB_PASSWORD_HASH", "").strip(),
        web_session_secret=os.environ.get("WEB_SESSION_SECRET", "").strip(),
        web_session_days=_env_int("WEB_SESSION_DAYS", 7, 1, 90),
    )
    cfg.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    cfg.attachments_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    return cfg
