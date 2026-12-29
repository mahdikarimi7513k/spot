"""Large-file transfer via MTProto (Telethon), in-process — no proxy
server and no extra container. The bot logs in as itself with its bot
token (API_ID/API_HASH from my.telegram.org) solely to download files
>20MB and upload results >50MB, which the cloud Bot API refuses.

aiogram (Bot API polling) remains the main handler; this client only
caches incoming messages/entities and moves big files.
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
            log.info("API_ID/API_HASH missing; MTProto large-file transfer disabled.")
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
            log.warning("MTProto start failed (%s); cloud limits only.", exc)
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
            log.warning("MTProto download_media failed (%s: %s)", type(exc).__name__, exc)
            return False

    async def _resolve_entity(self, chat_id: int):
        """Resolve a Telethon input peer (bots cannot use GetDialogs/GetUsers,
        so fall back to entities cached from incoming messages)."""
        try:
            return await self.client.get_input_entity(chat_id)
        except Exception:
            pass
        for (cid, _mid), msg in list(self._cache.items())[::-1]:
            if cid == chat_id:
                try:
                    return msg.get_input_chat()
                except Exception:
                    continue
        return chat_id

    async def upload(self, chat_id: int, path: Path, caption: str, progress_cb=None) -> bool:
        if self.client is None:
            log.warning("MTProto upload skipped: client not connected")
            return False
        entity = await self._resolve_entity(chat_id)
        try:
            await self.client.send_file(
                entity,
                str(path),
                caption=caption,
                force_document=True,
                progress_callback=progress_cb,
            )
            log.info("MTProto upload OK: %s -> chat %s", path.name, chat_id)
            return True
        except Exception as exc:
            log.warning("MTProto send_file failed (%s: %s) entity=%r", type(exc).__name__, exc, entity)
            return False
