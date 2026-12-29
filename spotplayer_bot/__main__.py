from __future__ import annotations

import asyncio
import logging
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import SimpleFilesPathWrapper, TelegramAPIServer
from aiogram.filters import CommandStart
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from .botdb import BotDB
from .config import Config
from .converter import SpotConverter
from .handlers import Ctx, router
from .mtproto import MtProtoTransfer
from .rich_ui import EMOJI_FALLBACKS, EmojiRegistry, Ui

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)


async def main() -> None:
    cfg = Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)

    missing = cfg.check_runtime()
    if missing:
        log.warning("Runtime assets missing (conversion will fail until fixed):")
        for item in missing:
            log.warning("  - %s", item)

    db = BotDB(cfg.data_dir / "bot.db")
    emojis = EmojiRegistry()
    for name in EMOJI_FALLBACKS:
        saved = db.get_setting(f"emoji_{name}")
        if saved:
            emojis.set(name, saved)
    ui = Ui(emojis)
    converter = SpotConverter(cfg.runtime_bin, cfg.node_exe, cfg.encoder_exe)

    session = AiohttpSession()
    if cfg.bot_api_base_url:
        # Local Bot API server: files are read from the shared local
        # filesystem (is_local) instead of the cloud 20MB/50MB limits.
        if "127.0.0.1" in cfg.bot_api_base_url or "localhost" in cfg.bot_api_base_url:
            session.api = TelegramAPIServer.from_base(
                cfg.bot_api_base_url,
                is_local=True,
                wrap_local_file=SimpleFilesPathWrapper(
                    "/var/lib/telegram-bot-api", str(cfg.data_dir.parent / "botapi-data")
                ),
            )
        else:
            session.api = TelegramAPIServer.from_base(cfg.bot_api_base_url, is_local=True)
    bot = Bot(token=cfg.token, session=session)
    mtproto = MtProtoTransfer(cfg.api_id, cfg.api_hash, cfg.data_dir / "telethon_bot")
    ctx = Ctx(bot, cfg, db, ui, converter, mtproto=mtproto)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    dp["ctx"] = ctx

    await bot.set_my_commands([
        BotCommand(command="start", description="شروع / منوی اصلی"),
        BotCommand(command="end", description="پایان دریافت فایل‌ها و شروع تبدیل پوشه‌ای"),
        BotCommand(command="cancel", description="لغو عملیات جاری"),
        BotCommand(command="panel", description="پنل مدیریت (مدیر)"),
    ])

    await mtproto.start(cfg.token)  # in-process, no proxy/container needed
    log.info("Bot started. Admin: %s", cfg.admin_id)
    try:
        await dp.start_polling(bot)
    finally:
        await mtproto.stop()
        db.close()


def run() -> None:
    asyncio.run(main())


if __name__ == "__main__":
    run()
