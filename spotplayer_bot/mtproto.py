"""Large-file transfer via MTProto (Telethon) using the bot token itself.

Cloud Bot API limits downloads to 20 MB and uploads to 50 MB.  Logging in
as the *same bot* over MTProto (``bot_token`` auth, API_ID/API_HASH from
my.telegram.org) lets us download user files and upload results up to
Telegram's MTProto limits (~2 GB) without a local Bot API server.

The Telethon client runs in background only to cache entities/messages
from incoming updates; aiogram (Bot API polling) remains the main handler.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

log = logging.getLogger(__name__)


class MtProtoTransfer:
    def __init__(self, api_id: int | None, api_hash: str | None, session_path: Path):
        self.enabled = bool(api_id and api_hash)
        self.api_id = api_id
        self.api_hash = api_hash
        self.session_path = session_path
        self.client = None
        self._task: asyncio.Task | None = None
        self._cache: dict[tuple[int, int], object] = {}
        self._cache_order: list[tuple[int, int]] = []

    async def start(self, bot_token: str) -> bool:
        if not self.enabled:
            log.info("API_ID/API_HASH not set; large-file MTProto transfer disabled (20MB/50MB cloud limits apply).")
            return False
        try:
            from telethon import TelegramClient, events

            self.session_path.parent.mkdir(parents=True, exist_ok=True)
            client = TelegramClient(str(self.session_path), self.api_id, self.api_hash)
            await client.start(bot_token=bot_token)
            me = await client.get_me()
            log.info("MTProto bot session OK: @%s", getattr(me, "username", "?"))

            @client.on(events.NewMessage)
            async def _on_msg(event):
                try:
                    msg = event.message
                    key = (event.chat_id, msg.id)
                    self._cache[key] = msg
                    self._cache_order.append(key)
                    while len(self._cache_order) > 300:
                        old = self._cache_order.pop(0)
                        self._cache.pop(old, None)
                except Exception:
                    pass

            self.client = client
            self._task = asyncio.create_task(client.run_until_disconnected())
            return True
        except Exception as exc:
            log.warning("MTProto start failed (%s); continuing with cloud limits only.", exc)
            self.client = None
            return False

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None

    async def download(self, chat_id: int, message_id: int, dest: Path, progress_cb=None) -> bool:
        """Download a media message (received by the bot) to dest."""
        if self.client is None:
            return False
        msg = None
        for _ in range(50):  # up to ~10s for the MTProto update to land
            msg = self._cache.get((chat_id, message_id))
            if msg is not None:
                break
            await asyncio.sleep(0.2)
        if msg is None:
            try:
                msg = await self.client.get_messages(chat_id, ids=message_id)
            except Exception as exc:
                log.warning("MTProto get_messages failed: %s", exc)
                return False
        if msg is None or getattr(msg, "media", None) is None:
            return False
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            await self.client.download_media(msg, file=str(dest), progress_callback=progress_cb)
            return dest.exists() and dest.stat().st_size > 0
        except Exception as exc:
            log.warning("MTProto download_media failed: %s", exc)
            return False

    async def upload(self, chat_id: int, path: Path, caption: str, progress_cb=None) -> bool:
        if self.client is None:
            return False
        try:
            await self.client.send_file(
                chat_id,
                str(path),
                caption=caption,
                force_document=True,
                progress_callback=progress_cb,
            )
            return True
        except Exception as exc:
            log.warning("MTProto send_file failed: %s", exc)
            return False
