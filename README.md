# agent-console

Удалённый пульт для сессий **OpenCode**: Telegram-бот и веб-интерфейс с
одинаковым набором действий. Позволяет с телефона или другого ноутбука
выбрать проект, открыть сессию OpenCode, прочитать ответ ассистента и
отправить следующий промпт — при этом сам OpenCode и файлы проектов
остаются на рабочей машине (Work-PC).

```
Телефон / ноутбук
   │ Telegram (polling) или SSH-туннель к веб-интерфейсу
   ▼
VPS: agent-console  ──loopback 127.0.0.1:14937──┐
   ▲                                           │ обратный SSH-туннель
   └──────────── Work-PC: OpenCode API ◄───────┘
```

## Возможности

- `/start` и веб-интерфейс: последние сессии, дерево `~/Projects` с
  папками и хлебными крошками, список сессий в папке, создание новой
  сессии в любой папке с выбором модели.
- Карточка сессии: история/последний ответ, статус, композер с отдельными
  полями для текста и вложений/голоса, очередь/steer, остановка,
  смена модели, быстрый возврат к недавним.
- Permission/form-запросы OpenCode: «Разрешить один раз / Отклонить»,
  формы `Да/Нет`, варианты, multiselect, внешние URL с подтверждением.
- Голосовые сообщения: Groq Whisper (`whisper-large-v3-turbo`) → текст в
  черновик (опционально, нужен `GROQ_API_KEY`).
- Вложения из Telegram (фото/аудио/файл до 20 МБ) прикрепляются к промпту.
- Уведомления в Telegram о завершении ответа и запросах; настройки
  уведомлений и подтверждений.
- Работает в режиме offline, если Work-PC выключен или туннель недоступен:
  бот и веб продолжают отвечать.

Не входит: удаление/архив/форк сессий, несколько пользователей и ролей,
публичный сайт и мобильное приложение.

## Компоненты

- `app/` — процесс `python -m app.main`: Telegram-бот (aiogram 3), веб
  (aiohttp на loopback), SSE-наблюдатель и SQLite-состояние в `data/`.
- `scripts/tunnel-workpc.sh` — обратный SSH-туннель Work-PC → VPS:
  `127.0.0.1:14937` на VPS ведёт к локальному OpenCode API на Work-PC.
  Читает порт из `~/.local/state/opencode/service.json` и переподключается
  при смене порта/обрыве SSH.
- `scripts/agent-console-tunnel.service` — systemd user-unit для туннеля.
- `scripts/run-opencode-service.sh` и `scripts/opencode-serve.service` —
  запуск bundled CLI OpenCode как headless API-сервиса (без GUI/keyring).
- `scripts/agent-console.service` — systemd user-unit для процесса
  `agent-console` на VPS.

## Настройка

Проект рассчитан на два узла: Work-PC с OpenCode и VPS с `agent-console`.
В примерах ниже проект склонирован в `~/agent-console` (systemd-юниты
используют `%h/agent-console`; при другом пути поправьте `ExecStart`).

### 1. VPS

```bash
sudo apt install python3-venv
cd ~/agent-console
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
# заполнить TELEGRAM_BOT_TOKEN, TELEGRAM_ALLOWED_IDS,
# OPENCODE_PASSWORD, AGENT_CONSOLE_WORKSTATION_HOME (домашний каталог Work-PC),
# при желании WEB_PASSWORD_HASH/WEB_SESSION_SECRET и GROQ_API_KEY
install -m644 scripts/agent-console.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agent-console.service
systemctl --user status agent-console.service
```

Для доступа к веб-интерфейсу с ноутбука проще всего SSH-туннель:
`ssh -L 8787:127.0.0.1:8787 user@vps` → `http://127.0.0.1:8787`.
`WEB_PUBLIC_HOSTS` нужен только если публикуете через Nginx с HTTPS.

### 2. Work-PC: OpenCode и обратный туннель

Установите OpenCode (Desktop/CLI). Для headless-режима:

```bash
install -m644 scripts/opencode-serve.service ~/.config/systemd/user/
install -m644 scripts/agent-console-tunnel.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now opencode-serve.service
```

Создайте SSH-ключ только для туннеля (без shell на VPS). В
`~/.ssh/authorized_keys` пользователя-туннеля на VPS:

```
command="/bin/false",restrict,port-forwarding,permitlisten="127.0.0.1:14937" ssh-ed25519 AAAA... tunnel@workpc
```

Создайте `~/.config/agent-console-tunnel.env` (права 600):

```ini
VPS_HOST=your-vps.example.com
VPS_USER=tunnel
TUNNEL_KEY=/home/you/.ssh/agent-console-tunnel
TUNNEL_REMOTE_BIND=127.0.0.1:14937
```

Запустите туннель:

```bash
systemctl --user enable --now agent-console-tunnel.service
```

Проверка: на VPS `curl -s http://127.0.0.1:14937/api/...` (или
`/api/info` OpenCode) должен отвечать через туннель. Порт на VPS слушается
только на loopback.

### Переменные окружения

Основные: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_IDS`,
`OPENCODE_URL` (по умолчанию `http://127.0.0.1:14937`),
`OPENCODE_USERNAME`, `OPENCODE_PASSWORD`, `WEB_HOST`, `WEB_PORT`,
`WEB_PUBLIC_HOSTS`, `WEB_PASSWORD_HASH`, `WEB_SESSION_SECRET`,
`WEB_SESSION_DAYS`, `GROQ_API_KEY`,
`AGENT_CONSOLE_WORKSTATION_HOME` (домашний каталог пользователя на Work-PC,
относительно которого OpenCode отдаёт пути `Projects/...`; по умолчанию
`Path.home()`), `AGENT_CONSOLE_DATA_DIR` (по умолчанию `./data`).

## Безопасность

- Секреты — только в `.env` (600) и переменных окружения; в репозиторий
  они не попадают.
- Telegram-бот отвечает только ID из `TELEGRAM_ALLOWED_IDS`.
- Обратный туннель принимает только `permitlisten="127.0.0.1:14937"` и не
  даёт shell; снаружи порт OpenCode не публикуется.
- Веб-интерфейс по умолчанию слушает `127.0.0.1:8787`; доступ — через SSH
  или Nginx с HTTPS и паролем (`WEB_PASSWORD_HASH`).
- Не публикуйте `.env`, `data/` и приватные SSH-ключи.

## Проверка

```bash
python3 -m pytest -q          # после установки requirements.txt + pytest
node --check app/web_static/app.js
python3 -m py_compile app/*.py
```
