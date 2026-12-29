#!/usr/bin/env python3
"""Telegram-агент поверх KoboldCpp. Запуск: python agent.py"""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path


def _recover_install() -> None:
    """Если обновление оборвалось на замене файлов, вернуть прежние до импорта модулей."""
    base = Path(__file__).resolve().parent
    marker = base / ".installing"
    if not marker.is_file():
        return
    for rel, backup in json.loads(marker.read_text("utf-8") or "{}").items():
        if backup:
            shutil.copyfile(base / backup, base / rel)
        else:
            (base / rel).unlink(missing_ok=True)
    marker.unlink()


if __name__ == "__main__":
    _recover_install()

import telegram_ui  # noqa: E402

from config import (
    ADMINS,
    ALLOWED,
    BASE,
    DATA,
    KOBOLD,
    PRIMARY_ADMIN,
    TOKEN,
    TOOL_MODE,
    WORKSPACE,
    log,
    migrate_layout,
)
from core import Agent
from kobold import Kobold
from mcp_hub import MCPHub
from sandbox import Sandbox
from storage import Store
from telegram_ui import (
    cmd_auto,
    cmd_cron,
    cmd_docs,
    cmd_mcp,
    cmd_mcp_add,
    cmd_mcp_remove,
    cmd_memory,
    cmd_rag,
    cmd_reset,
    cmd_sandbox_reset,
    cmd_undo,
    cmd_start,
    cmd_status,
    cmd_stop,
    deny,
    on_approval,
    on_business_connection,
    on_business_message,
    on_document,
    on_photo,
    on_text,
    post_init,
    post_shutdown,
)
from updater import (
    RESTART,
    cmd_env,
    cmd_restart,
    on_update_file,
    respawn,
)


def register_handlers(app) -> None:
    from telegram.ext import (
        BusinessConnectionHandler,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    # UpdateType.MESSAGE обязателен: иначе ваши сообщения друзьям (business_message) ушли бы агенту как команды
    auth = filters.User(user_id=list(ALLOWED)) & filters.UpdateType.MESSAGE
    admin = filters.User(user_id=list(ADMINS)) & filters.UpdateType.MESSAGE
    app.add_handler(BusinessConnectionHandler(on_business_connection))
    app.add_handler(MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, on_business_message))
    app.add_handler(CommandHandler("auto", cmd_auto, filters=admin))
    app.add_handler(CommandHandler("auto", deny, filters=auth & ~admin))
    for name, cb in [("start", cmd_start), ("help", cmd_start), ("reset", cmd_reset), ("stop", cmd_stop), ("undo", cmd_undo),
                     ("status", cmd_status), ("mcp", cmd_mcp), ("sandbox_reset", cmd_sandbox_reset),
                     ("cron", cmd_cron), ("memory", cmd_memory), ("docs", cmd_docs), ("rag", cmd_rag)]:
        app.add_handler(CommandHandler(name, cb, filters=auth))
    for name, cb in [("mcp_add", cmd_mcp_add), ("mcp_remove", cmd_mcp_remove),
                     ("restart", cmd_restart), ("env", cmd_env)]:  # только администраторы
        app.add_handler(CommandHandler(name, cb, filters=admin))
        app.add_handler(CommandHandler(name, deny, filters=auth & ~admin))
    app.add_handler(MessageHandler(auth & filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(auth & filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(admin & filters.Document.ALL & filters.CaptionRegex(r"^/update"), on_update_file))
    app.add_handler(MessageHandler(auth & ~admin & filters.Document.ALL & filters.CaptionRegex(r"^/update"), deny))
    app.add_handler(MessageHandler(auth & filters.Document.ALL, on_document))
    app.add_handler(CallbackQueryHandler(on_approval, pattern=r"^ap:"))


def main() -> None:
    if not TOKEN or not ALLOWED:
        sys.exit("Задайте TELEGRAM_TOKEN и ALLOWED_USER_IDS в файле .env")
    if os.name == "posix" and (BASE / ".env").exists():
        try:
            (BASE / ".env").chmod(0o600)
        except OSError as e:
            log.warning("Не удалось ограничить права .env: %s", e)
    from telegram.ext import Application

    WORKSPACE.mkdir(parents=True, exist_ok=True)
    migrate_layout()
    kobold = Kobold()
    telegram_ui.agent = Agent(kobold, Sandbox(), MCPHub(kobold), Store(DATA / "agent.db", PRIMARY_ADMIN))

    app = (Application.builder().token(TOKEN).concurrent_updates(True)
           .read_timeout(30).write_timeout(120).post_init(post_init).post_shutdown(post_shutdown).build())
    register_handlers(app)
    log.info("Бот запущен. Kobold: %s, режим инструментов: %s", KOBOLD, TOOL_MODE)
    app.run_polling(allowed_updates=["message", "callback_query", "business_connection", "business_message"])
    if RESTART["requested"]:
        respawn()

if __name__ == "__main__":
    main()
