"""bot/media.py: big files go by path, and get time to upload."""

from unittest.mock import AsyncMock

import pytest
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText, GetUpdates, SendAudio, SendDocument, SendMessage, SendVideo
from aiogram.types import FSInputFile

from bot import media


class TestUploadSession:
    @pytest.mark.parametrize("method,expected", [
        (SendVideo(chat_id=1, video="x"), media.UPLOAD_TIMEOUT_SEC),
        (SendAudio(chat_id=1, audio="x"), media.UPLOAD_TIMEOUT_SEC),
        (SendDocument(chat_id=1, document="x"), media.UPLOAD_TIMEOUT_SEC),
        (SendMessage(chat_id=1, text="x"), None),
        (EditMessageText(text="x"), None),
        (GetUpdates(), None),                       # polling must notice a dead connection
    ])
    async def test_only_uploads_get_the_long_timeout(self, monkeypatch, method, expected):
        parent = AsyncMock(return_value="ok")
        monkeypatch.setattr(AiohttpSession, "make_request", parent)
        assert await media.UploadSession().make_request("bot", method) == "ok"
        parent.assert_awaited_once_with("bot", method, timeout=expected)

    async def test_explicit_timeout_wins(self, monkeypatch):
        parent = AsyncMock()
        monkeypatch.setattr(AiohttpSession, "make_request", parent)
        await media.UploadSession().make_request("bot", SendVideo(chat_id=1, video="x"), timeout=5)
        assert parent.await_args.kwargs == {"timeout": 5}


class TestSendFile:
    async def test_local_server_gets_the_path(self, monkeypatch):
        monkeypatch.setattr(media.settings, "telegram_api_base_url", "http://telegram-bot-api:8081")
        send = AsyncMock(return_value="sent")
        assert await media.send_file(send, "/tmp/musicbot/a.mp4") == "sent"
        send.assert_awaited_once_with("file:///tmp/musicbot/a.mp4")

    async def test_falls_back_to_uploading(self, monkeypatch, caplog):
        monkeypatch.setattr(media.settings, "telegram_api_base_url", "http://telegram-bot-api:8081")
        send = AsyncMock(side_effect=[TelegramBadRequest(method=None, message="wrong file"), "sent"])
        assert await media.send_file(send, "/tmp/musicbot/a.mp4") == "sent"
        second = send.await_args.args[0]
        assert isinstance(second, FSInputFile) and second.path == "/tmp/musicbot/a.mp4"
        assert caplog.messages == [
            "Bot API server can't read /tmp/musicbot/a.mp4 (Telegram server says - wrong file), uploading it instead"]

    async def test_cloud_api_always_uploads(self, monkeypatch):
        monkeypatch.setattr(media.settings, "telegram_api_base_url", "")
        send = AsyncMock()
        await media.send_file(send, "/a.mp4")
        assert isinstance(send.await_args.args[0], FSInputFile)

    async def test_other_errors_are_not_retried(self, monkeypatch):
        monkeypatch.setattr(media.settings, "telegram_api_base_url", "http://local")
        send = AsyncMock(side_effect=RuntimeError("timeout"))
        with pytest.raises(RuntimeError):
            await media.send_file(send, "/a.mp4")
        assert send.await_count == 1
