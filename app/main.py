"""Точка входа agent-console: один процесс — бот (aiogram) + веб (aiohttp) + SSE-наблюдатель."""
from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .config import load_config
from .database import Store
from .notifier import Notifier
from .opencode import OpenCodeClient
from .service import AppService
from .telegram_bot import TelegramBot
from .web import WebApp

log = logging.getLogger("agent_console")


def setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)


async def run() -> None:
    config = load_config()
    store = Store(config.data_dir)
    client = OpenCodeClient(config.opencode_url, config.opencode_username, config.opencode_password)
    await client.start()
    service = AppService(config, store, client)
    notifier = Notifier(store, client, service)
    bot = TelegramBot(config, store, service)
    webapp = WebApp(config, store, service, notifier)

    # связываем наблюдатель с ботом (если бот выключен без токена — уведомления просто не шлются)
    notifier.send_assistant = bot.send_assistant_message
    notifier.notify_permission = lambda p: bot.notify_permission(p)
    notifier.notify_form = lambda f: bot.notify_form(f)
    notifier.send_completion = lambda sid, html_text: bot.send_completion_notice(sid, html_text)
    notifier.on_form_closed = bot.close_form_state

    await webapp.start()
    await bot.start()
    await notifier.start()

    log.info(
        "agent-console запущен: web=%s:%s, opencode=%s, telegram=%s",
        config.web_host,
        config.web_port,
        config.opencode_url,
        "on" if config.telegram_bot_token else "off",
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        log.info("Останавливаюсь…")
        await notifier.stop()
        await bot.stop()
        await webapp.stop()
        await client.close()
        store.close()
        log.info("Остановлено")


def main() -> None:
    setup_logging()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
