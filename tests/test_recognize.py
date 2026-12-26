"""bot/handlers/recognize.py: recognition of a downloaded or uploaded sound."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.db.models import RecognizedTrack
from bot.handlers import recognize as r


@pytest.fixture
def audio(tmp_path):
    f = tmp_path / "v.ogg"
    f.write_bytes(b"x")
    return f


def make_message():
    status = SimpleNamespace(message_id=500, edit_text=AsyncMock())
    return SimpleNamespace(
        message_id=10, message_thread_id=None, chat=SimpleNamespace(id=777, type="private", is_forum=False),
        from_user=SimpleNamespace(id=42), delete=AsyncMock(), edit_text=AsyncMock(),
        bot=SimpleNamespace(send_message=AsyncMock(return_value=status)),
    )


class TestFromMessage:
    async def test_voice_flow_sends_new_status_and_hint(self, monkeypatch, audio):
        monkeypatch.setattr(r.recognizer, "recognize", AsyncMock(return_value=None))
        msg = make_message()
        await r._recognize_and_search(msg, str(audio))
        msg.bot.send_message.assert_awaited_once()
        status = msg.bot.send_message.return_value
        status.edit_text.assert_awaited_once_with("😔 Ничего не нашлось. Попробуй более длинный фрагмент.")
        assert not audio.exists()


class TestFromLink:
    """The link menu's message is passed as ``status`` and reused."""

    async def test_nothing_recognized_edits_the_same_message(self, monkeypatch, audio):
        monkeypatch.setattr(r.recognizer, "recognize", AsyncMock(return_value=None))
        msg = make_message()
        await r._recognize_and_search(msg, str(audio), status=msg, user_id=42)
        assert [c.args[0] for c in msg.edit_text.await_args_list] == [
            "🎧 Распознаю трек...", "😔 Не удалось распознать музыку в этом видео."]
        msg.bot.send_message.assert_not_called()
        assert not audio.exists()

    async def test_recognized_but_no_full_version(self, monkeypatch, audio):
        from services import spotify, vk_music, youtube
        monkeypatch.setattr(r.recognizer, "recognize", AsyncMock(return_value=RecognizedTrack(title="T", artist="A")))
        monkeypatch.setattr(youtube, "search", AsyncMock(return_value=[]))
        monkeypatch.setattr(vk_music, "search", AsyncMock(return_value=[]))
        monkeypatch.setattr(spotify, "search", AsyncMock(side_effect=RuntimeError("no creds")))
        msg = make_message()
        await r._recognize_and_search(msg, str(audio), status=msg, user_id=42)
        assert msg.edit_text.await_args.args[0] == "🎵 <b>A – T</b>\nПолная версия не найдена."
        assert not audio.exists()
