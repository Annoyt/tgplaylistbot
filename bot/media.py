"""Sending big files through the Bot API."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendAudio, SendDocument, SendVideo, TelegramMethod
from aiogram.types import FSInputFile

from config import settings

logger = logging.getLogger(__name__)

UPLOAD_TIMEOUT_SEC = 30 * 60


class UploadSession(AiohttpSession):
    """Gives file uploads half an hour instead of aiogram's 60 seconds.

    The Bot API server answers only after the whole file has reached Telegram,
    so a video that uploads for longer than a minute was reported as
    "Request timeout error" although it was on its way. Other calls keep the
    short timeout: polling must notice a dead connection quickly.
    """

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None):
        if timeout is None and isinstance(method, (SendVideo, SendAudio, SendDocument)):
            timeout = UPLOAD_TIMEOUT_SEC
        return await super().make_request(bot, method, timeout=timeout)


async def send_file(send: Callable[[FSInputFile | str], Awaitable], path: str):
    """``send(file)`` the file at ``path`` the cheapest way that works.

    The local Bot API server shares the download folder, so it gets the path
    and reads the file itself. Uploading it over HTTP made the server store a
    second copy first, up to 2 GB on a 10 GB disk.
    """
    if settings.local_bot_api:
        try:
            return await send(f"file://{path}")
        except TelegramBadRequest as e:
            logger.warning("Bot API server can't read %s (%s), uploading it instead", path, e)
    return await send(FSInputFile(path))
