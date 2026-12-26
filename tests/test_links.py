"""bot/handlers/links.py: one message per link — look, menu, progress, done."""

import asyncio
import os
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import Chat, FSInputFile
from aiogram.types import Message as TgMessage

from bot.handlers import auth, links as r, search
from services import video
from services.video import Progress, VideoError, VideoInfo, VideoOption

MB = 1024 * 1024
LONG = VideoInfo("Фильм <1>", 1983, "Канал", (VideoOption(1080, "url1080", 1149 * MB), VideoOption(720, "url720", 553 * MB)),
                 VideoOption(0, "dash-a", 60 * MB))
CLIP = VideoInfo("Clip", 22, "", (VideoOption(1080, "url1080", 19 * MB),))


# ── fakes ──────────────────────────────────────────────────────────────────

def make_bot():
    sent = SimpleNamespace(message_id=500, edit_text=AsyncMock())
    return SimpleNamespace(
        id=1,                                   # ChatActionSender logs it; without it it hangs
        send_message=AsyncMock(return_value=sent),
        send_chat_action=AsyncMock(),
        me=AsyncMock(return_value=SimpleNamespace(username="plcm_bot")),
    )


def make_message(text="https://youtube.com/shorts/x", chat_type="private", is_forum=False, thread=None):
    return SimpleNamespace(
        text=text, message_id=10, message_thread_id=thread,
        chat=SimpleNamespace(id=777, type=chat_type, is_forum=is_forum),
        from_user=SimpleNamespace(id=42), bot=make_bot(), delete=AsyncMock(),
    )


def make_callback(data, chat_type="private"):
    bot = make_bot()
    msg = SimpleNamespace(
        message_id=600, message_thread_id=None, bot=bot,
        chat=SimpleNamespace(id=777, type=chat_type, is_forum=False),
        edit_text=AsyncMock(), answer_video=AsyncMock(), answer_audio=AsyncMock(), delete=AsyncMock(),
    )
    return SimpleNamespace(data=data, from_user=SimpleNamespace(id=42), answer=AsyncMock(), message=msg, bot=bot)


def texts(msg):
    return [c.args[0] for c in msg.edit_text.await_args_list]


def buttons(msg):
    """Texts of the keyboard in the message's last edit ([] if it has none)."""
    kb = msg.edit_text.await_args.kwargs.get("reply_markup")
    return [b.text for row in kb.inline_keyboard for b in row] if kb else []


@pytest.fixture(autouse=True)
def clean_links():
    r._links.clear()
    yield
    r._links.clear()


@pytest.fixture
def files(monkeypatch, tmp_path):
    """Downloads that succeed at once; ``files.video`` / ``files.audio`` are the results."""
    ns = SimpleNamespace(video=tmp_path / "v.mp4", audio=tmp_path / "a.mp3", thumb=tmp_path / "v.mp4.jpg")

    async def download(url, option, on_progress=None):
        ns.video.write_bytes(b"x" * 2048)
        return str(ns.video)

    async def download_audio(url, track=None, on_progress=None):
        ns.audio.write_bytes(b"x")
        return str(ns.audio)

    async def thumbnail(path, duration=0):
        ns.thumb.write_bytes(b"x")
        return str(ns.thumb)
    ns.download, ns.download_audio = AsyncMock(side_effect=download), AsyncMock(side_effect=download_audio)
    monkeypatch.setattr(video, "download", ns.download)
    monkeypatch.setattr(video, "download_audio", ns.download_audio)
    monkeypatch.setattr(video, "describe", AsyncMock(return_value={"width": 1920, "height": 1080, "duration": 1983}))
    monkeypatch.setattr(video, "thumbnail", AsyncMock(side_effect=thumbnail))
    return ns


# ── Google share links ─────────────────────────────────────────────────────

class TestGoogleShare:
    @pytest.mark.parametrize("url", [
        "https://share.google/6ytHTD8O2gX0TrJnL",
        "https://g.co/kgs/abc",
        "https://www.google.com/search?q=x",
        "https://google.de/search?q=x",
        "http://SHARE.GOOGLE/abc",
    ])
    def test_detected(self, url):
        assert r.GOOGLE_SHARE_REGEX.match(url)

    @pytest.mark.parametrize("url", [
        "https://youtube.com/watch?v=1",
        "https://www.google.com/maps/place/x",
        "https://www.instagram.com/reel/x",
        "https://notgoogle.com/search?q=x",
    ])
    def test_not_detected(self, url):
        assert not r.GOOGLE_SHARE_REGEX.match(url)

    def test_query_from_search_url(self):
        assert r._google_search_query("https://www.google.com/search?hl=en&q=%D0%B0+%D1%8F") == "а я"

    def test_query_unwraps_consent_redirect(self):
        url = ("https://consent.google.com/m?continue=https://www.google.com/search"
               "%3Fhl%3Den%26q%3D%25D0%25B0%2B%25D1%258F%26docid%3Dx")
        assert r._google_search_query(url) == "а я"

    def test_share_id_q_is_not_a_search_query(self):
        # www.google.com/share.google?q=<share id> must not be mistaken for the query
        assert r._google_search_query("https://www.google.com/share.google?q=6ytHTD8") is None

    def test_no_query(self):
        assert r._google_search_query("https://www.google.com/search?hl=en") is None
        assert r._google_search_query("https://x.com/?continue=https://google.com/search?q=a") is None     # not a consent page

    async def test_resolve_follows_redirect_chain(self, monkeypatch):
        def handler(request: httpx.Request):
            if request.url.host == "share.google":
                return httpx.Response(302, headers={"location": "https://www.google.com/share.google?q=ID"})
            if request.url.path == "/share.google":
                return httpx.Response(301, headers={"location": "https://www.google.com/search?q=%D0%BC%D0%B5%D0%BC"})
            return httpx.Response(200, text="ok")

        real_client = httpx.AsyncClient
        monkeypatch.setattr(r.httpx, "AsyncClient",
                            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
        assert await r._resolve_google_query("https://share.google/abc") == "мем"

    async def test_resolve_network_error_is_none(self, monkeypatch):
        def handler(request):
            raise httpx.ConnectError("down")
        real_client = httpx.AsyncClient
        monkeypatch.setattr(r.httpx, "AsyncClient",
                            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
        assert await r._resolve_google_query("https://share.google/abc") is None

    async def test_resolve_direct_search_url_needs_no_request(self, monkeypatch):
        monkeypatch.setattr(r.httpx, "AsyncClient", lambda **kw: pytest.fail("no HTTP expected"))
        assert await r._resolve_google_query("https://www.google.com/search?q=hi") == "hi"


# ── a new link ─────────────────────────────────────────────────────────────

class TestHandleLink:
    async def test_one_message_turns_into_the_menu(self, monkeypatch):
        probe = AsyncMock(return_value=LONG)
        monkeypatch.setattr(video, "probe", probe)
        msg = make_message("смотри https://vk.ru/video-1_2?t=5 круто")
        await r.handle_link(msg)
        probe.assert_awaited_once_with("https://vkvideo.ru/video-1_2")          # tidied up first
        msg.bot.send_message.assert_awaited_once()
        assert msg.bot.send_message.await_args.kwargs["text"] == "🔎 Смотрю, что по ссылке…"
        status = msg.bot.send_message.return_value
        assert texts(status) == ["🎬 <b>Фильм &lt;1&gt;</b>\n33:03"]
        assert buttons(status) == ["1080p 1,1 ГБ", "720p 553 МБ", "🎧 MP3"]
        (token, link), = r._links.items()
        kb = status.edit_text.await_args.kwargs["reply_markup"]
        assert kb.inline_keyboard[0][0].callback_data == f"lvr:{token}:1080"
        assert link.url == "https://vkvideo.ru/video-1_2" and link.info is LONG and not link.busy
        assert status.edit_text.await_args.kwargs["parse_mode"] == "HTML"

    async def test_dead_link_says_why_and_offers_nothing(self, monkeypatch):
        monkeypatch.setattr(video, "probe", AsyncMock(side_effect=VideoError("Видео закрыто.")))
        msg = make_message("https://vk.com/video-1_2")
        await r.handle_link(msg)
        status = msg.bot.send_message.return_value
        assert texts(status) == ["❌ Видео закрыто."] and buttons(status) == [] and not r._links

    async def test_crash_is_reported_too(self, monkeypatch):
        monkeypatch.setattr(video, "probe", AsyncMock(side_effect=KeyError("bug")))
        msg = make_message()
        await r.handle_link(msg)
        assert texts(msg.bot.send_message.return_value) == ["❌ Не получилось открыть ссылку. Попробуйте ещё раз."]

    async def test_google_link_gets_a_hint(self, monkeypatch):
        monkeypatch.setattr(r, "_resolve_google_query", AsyncMock(return_value="а я латыш мем"))
        monkeypatch.setattr(video, "probe", AsyncMock(side_effect=AssertionError("must not probe")))
        msg = make_message("https://share.google/xyz")
        await r.handle_link(msg)
        assert "поиск Google «а я латыш мем»" in msg.bot.send_message.await_args.kwargs["text"]
        assert r._links == {}

    async def test_google_link_without_query(self, monkeypatch):
        monkeypatch.setattr(r, "_resolve_google_query", AsyncMock(return_value=None))
        msg = make_message("https://share.google/xyz")
        await r.handle_link(msg)
        assert "ссылка на поиск Google, а не" in msg.bot.send_message.await_args.kwargs["text"]

    async def test_forum_topic_message_is_deleted_and_menu_goes_to_general(self, monkeypatch):
        monkeypatch.setattr(video, "probe", AsyncMock(return_value=CLIP))
        msg = make_message(chat_type="supergroup", is_forum=True, thread=5)
        await r.handle_link(msg)
        msg.delete.assert_awaited_once()
        assert msg.bot.send_message.await_args.kwargs["message_thread_id"] is None

    async def test_private_thread_is_kept(self, monkeypatch):
        monkeypatch.setattr(video, "probe", AsyncMock(return_value=CLIP))
        msg = make_message(thread=9)
        await r.handle_link(msg)
        assert msg.bot.send_message.await_args.kwargs["message_thread_id"] == 9

    def test_note_and_notice_on_the_card(self):
        info = VideoInfo("T", 10358, note="Видео больше 2 ГБ.")
        assert r._card(info, "❌ Ошибка.") == "🎬 <b>T</b>\n2:52:38\n\nВидео больше 2 ГБ.\n\n❌ Ошибка."
        assert r._card(VideoInfo("T")) == "🎬 <b>T</b>"
        assert len(r._card(VideoInfo("Ж" * 500))) < 250

    def test_oldest_links_are_forgotten(self, monkeypatch):
        monkeypatch.setattr(r, "_LINK_CACHE_MAX", 3)
        tokens = [r._remember(f"https://{i}", CLIP) for i in range(5)]
        assert list(r._links) == tokens[2:] and all(len(t) == 10 for t in tokens)


class TestInstagramHint:
    def test_without_cookies(self, tmp_settings):
        text = r._why("https://www.instagram.com/reel/x", VideoError("Видео закрыто."))
        assert text.startswith("❌ Instagram блокирует скачивание без авторизации.\n\nАдмину")

    def test_with_cookies(self, tmp_settings):
        tmp_settings.cookies_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_settings.cookies_path.write_text("x")
        text = r._why("https://www.instagram.com/reel/x", VideoError("Видео закрыто."))
        assert text.startswith("❌ Не удалось скачать из Instagram даже с cookies.\n\nВозможные")

    def test_photo_post_is_not_a_cookie_problem(self, tmp_settings):
        assert r._why("https://www.instagram.com/p/x", VideoError(video.NOTHING_FOUND)) == f"❌ {video.NOTHING_FOUND}"

    def test_other_sites(self):
        assert r._why("https://tiktok.com/x", VideoError("Почему-то.")) == "❌ Почему-то."


# ── buttons ────────────────────────────────────────────────────────────────

class TestVideoButton:
    async def test_downloads_the_chosen_quality_and_sends_it(self, files):
        token = r._remember("https://v", LONG)
        cb = make_callback(f"lvr:{token}:720")
        await r.cb_video(cb)
        cb.answer.assert_awaited_once_with()
        assert files.download.await_args.args[:2] == ("https://v", LONG.options[1])
        kwargs = cb.message.answer_video.await_args.kwargs
        assert kwargs["caption"] == "🎬 Фильм <1>\n\n🤖 @plcm_bot"
        assert (kwargs["width"], kwargs["height"], kwargs["duration"]) == (1920, 1080, 1983)
        assert kwargs["supports_streaming"] is True and kwargs["thumbnail"].path == str(files.thumb)
        assert texts(cb.message) == ["⏬ Скачиваю 720p…", "📤 Отправляю в Telegram: 720p, 2 КБ…"]
        cb.message.delete.assert_awaited_once()
        assert not files.video.exists() and not files.thumb.exists() and not r._links[token].busy

    async def test_group_caption_has_no_signature(self, files):
        token = r._remember("https://v", CLIP)
        cb = make_callback(f"lvr:{token}:1080", chat_type="supergroup")
        await r.cb_video(cb)
        assert cb.message.answer_video.await_args.kwargs["caption"] == "🎬 Clip"

    async def test_no_thumbnail_is_fine(self, files, monkeypatch):
        monkeypatch.setattr(video, "thumbnail", AsyncMock(return_value=None))
        cb = make_callback(f"lvr:{r._remember('https://v', CLIP)}:1080")
        await r.cb_video(cb)
        assert cb.message.answer_video.await_args.kwargs["thumbnail"] is None
        cb.message.delete.assert_awaited_once()

    async def test_download_failure_returns_to_the_menu(self, files):
        files.download.side_effect = VideoError("Сайт не отвечает.")
        token = r._remember("https://v", LONG)
        cb = make_callback(f"lvr:{token}:1080")
        await r.cb_video(cb)
        assert texts(cb.message)[-1].endswith("\n\n❌ Сайт не отвечает.")
        assert buttons(cb.message) == ["1080p 1,1 ГБ", "720p 553 МБ", "🎧 MP3"]      # another try is one tap away
        cb.message.delete.assert_not_called()
        assert not r._links[token].busy

    async def test_send_failure_returns_to_the_menu_and_cleans_up(self, files, caplog):
        token = r._remember("https://v", LONG)
        cb = make_callback(f"lvr:{token}:1080")
        cb.message.answer_video.side_effect = RuntimeError("telegram down")
        await r.cb_video(cb)
        assert "Не получилось отправить файл" in texts(cb.message)[-1] and buttons(cb.message)
        assert "telegram down" not in texts(cb.message)[-1] and "telegram down" in caplog.text
        assert not files.video.exists() and not files.thumb.exists() and not r._links[token].busy

    async def test_unknown_quality(self, files):
        cb = make_callback(f"lvr:{r._remember('https://v', CLIP)}:480")
        await r.cb_video(cb)
        assert "Такого качества" in texts(cb.message)[-1]
        files.download.assert_not_called()

    async def test_double_tap_downloads_once(self, files):
        token = r._remember("https://v", CLIP)
        first, second = make_callback(f"lvr:{token}:1080"), make_callback(f"lvr:{token}:1080")
        await asyncio.gather(r.cb_video(first), r.cb_video(second))
        files.download.assert_awaited_once()
        second.answer.assert_awaited_once_with("⏳ Уже качаю.", show_alert=False)
        second.message.edit_text.assert_not_called()

    async def test_unanswerable_tap_does_not_lock_the_link(self, files):
        token = r._remember("https://v", CLIP)
        cb = make_callback(f"lvr:{token}:1080")
        cb.answer.side_effect = TelegramBadRequest(method=None, message="query is too old")
        await r.cb_video(cb)
        cb.message.answer_video.assert_awaited_once()
        assert not r._links[token].busy

    async def test_message_deleted_by_the_user_does_not_stop_the_job(self, files):
        cb = make_callback(f"lvr:{r._remember('https://v', CLIP)}:1080")
        gone = TelegramBadRequest(method=None, message="message to edit not found")
        cb.message.edit_text.side_effect = cb.message.delete.side_effect = gone
        await r.cb_video(cb)
        cb.message.answer_video.assert_awaited_once()


class TestAudioButton:
    async def test_sends_a_titled_mp3(self, files):
        token = r._remember("https://v", LONG)
        cb = make_callback(f"lva:{token}")
        await r.cb_audio(cb)
        assert files.download_audio.await_args.args[:2] == ("https://v", LONG.audio)
        kwargs = cb.message.answer_audio.await_args.kwargs
        assert {k: kwargs[k] for k in ("caption", "title", "performer", "duration")} == \
            {"caption": "🤖 @plcm_bot", "title": "Фильм <1>", "performer": "Канал", "duration": 1983}
        assert texts(cb.message) == ["⏬ Скачиваю звук…", "📤 Отправляю MP3, 1 КБ…"]
        cb.message.delete.assert_awaited_once()
        assert not files.audio.exists()

    async def test_group_has_empty_caption_and_blanks_are_omitted(self, files):
        cb = make_callback(f"lva:{r._remember('https://v', VideoInfo('T' * 100))}", chat_type="group")
        await r.cb_audio(cb)
        kwargs = cb.message.answer_audio.await_args.kwargs
        assert (kwargs["caption"], kwargs["title"], kwargs["performer"], kwargs["duration"]) == ("", "T" * 64, None, None)

    async def test_failure_returns_to_the_menu(self, files):
        files.download_audio.side_effect = VideoError("Нет места.")
        cb = make_callback(f"lva:{r._remember('https://v', CLIP)}")
        await r.cb_audio(cb)
        assert "❌ Нет места." in texts(cb.message)[-1] and "🎧 MP3" in buttons(cb.message)


class TestRecognizeButton:
    async def test_reuses_the_menu_message_as_status(self, files, monkeypatch):
        ras = AsyncMock()
        monkeypatch.setattr(r, "_recognize_and_search", ras)
        token = r._remember("https://v", CLIP)
        cb = make_callback(f"lr:{token}")
        await r.cb_recognize(cb)
        assert files.download_audio.await_args.args == ("https://v", None)
        ras.assert_awaited_once_with(cb.message, str(files.audio), status=cb.message, user_id=42)
        assert texts(cb.message) == ["⏳ Скачиваю звук для распознавания…"] and not r._links[token].busy

    @pytest.mark.parametrize("error,shown", [(VideoError("Нет звука."), "❌ Нет звука."), (KeyError("bug"), "Не получилось распознать")])
    async def test_failure_returns_to_the_menu(self, files, error, shown):
        files.download_audio.side_effect = error
        token = r._remember("https://v", CLIP)
        cb = make_callback(f"lr:{token}")
        await r.cb_recognize(cb)
        assert shown in texts(cb.message)[-1] and buttons(cb.message) and not r._links[token].busy


class TestForgottenLinks:
    @pytest.mark.parametrize("handler,data", [
        (r.cb_video, "lvr:nope:720"), (r.cb_video, "lvr:nope:best"), (r.cb_audio, "lva:nope"), (r.cb_recognize, "lr:nope"),
        (r.cb_old_menu, "lv:nope"), (r.cb_old_menu, "lvf:nope"),            # buttons of the previous version
    ])
    async def test_alerts_and_does_nothing(self, handler, data):
        cb = make_callback(data)
        await handler(cb)
        cb.answer.assert_awaited_once_with("Ссылка устарела — пришлите её заново.", show_alert=True)
        cb.message.edit_text.assert_not_called()

    async def test_every_button_has_exactly_one_handler(self):
        from aiogram.types import CallbackQuery, User
        for data, name in [("lvr:t:720", "cb_video"), ("lva:t", "cb_audio"), ("lr:t", "cb_recognize"),
                           ("lv:t", "cb_old_menu"), ("lvf:t", "cb_old_menu")]:
            query = CallbackQuery(id="1", from_user=User(id=1, is_bot=False, first_name="U"), chat_instance="1", data=data)
            taken = [h.callback.__name__ for h in r.router.callback_query.handlers if (await h.check(query))[0]]
            assert taken == [name], data


# ── progress ───────────────────────────────────────────────────────────────

class TestReporter:
    def rep(self, msg=None):
        return r._Reporter(msg, "⏬ Скачиваю 1080p", "⚙️ Собираю файл…")

    @pytest.mark.parametrize("p,text", [
        (Progress(500 * MB, 1000 * MB, 25 * MB), "⏬ Скачиваю 1080p: 50% из 1 ГБ\n25 МБ/с, ещё ~20 с"),
        (Progress(100 * MB, 1000 * MB, 5 * MB), "⏬ Скачиваю 1080p: 10% из 1 ГБ\n5 МБ/с, ещё ~3 мин"),
        (Progress(999 * MB, 1000 * MB, 25 * MB), "⏬ Скачиваю 1080p: 99% из 1 ГБ\n25 МБ/с, ещё ~5 с"),
        (Progress(500 * MB, 1000 * MB, 0), "⏬ Скачиваю 1080p: 50% из 1 ГБ"),
        (Progress(30 * MB, 0, 2 * MB), "⏬ Скачиваю 1080p: 30 МБ\n2 МБ/с"),
        (Progress(1000 * MB, 1000 * MB, 9), "⚙️ Собираю файл…"),
        (Progress(1500 * MB, 1000 * MB, 9), "⚙️ Собираю файл…"),
    ])
    def test_text(self, p, text):
        assert self.rep().text(p) == text

    async def test_flood_limit_does_not_hold_up_the_download(self, monkeypatch):
        monkeypatch.setattr(r.asyncio, "sleep", AsyncMock(side_effect=AssertionError("must not wait")))
        msg = SimpleNamespace(edit_text=AsyncMock(side_effect=TelegramRetryAfter(method=None, message="", retry_after=99)))
        await self.rep(msg)(Progress(1, 2, 0))
        assert msg.edit_text.await_count == 1

    @pytest.mark.parametrize("seconds,text", [(0, "~5 с"), (54, "~55 с"), (55, "~1 мин"), (89, "~1 мин"), (91, "~2 мин"), (3000, "~50 мин")])
    def test_time_left(self, seconds, text):
        assert r._time_left(seconds) == text

    async def test_edits_at_most_every_few_seconds(self, monkeypatch):
        now = [100.0]
        monkeypatch.setattr(r.time, "monotonic", lambda: now[0])
        msg = SimpleNamespace(edit_text=AsyncMock())
        rep = self.rep(msg)
        for t in (100.0, 102.0, 104.9, 105.0, 109.0, 110.0):
            now[0] = t
            await rep(Progress(int(t) * MB, 1000 * MB, MB))
        assert [x.split("%")[0][-2:] for x in texts(msg)] == ["10", "10", "11"]


class TestEdit:
    async def test_waits_out_the_flood_limit_once(self, monkeypatch):
        slept = AsyncMock()
        monkeypatch.setattr(r.asyncio, "sleep", slept)
        msg = SimpleNamespace(edit_text=AsyncMock(side_effect=[TelegramRetryAfter(method=None, message="", retry_after=7), None]))
        await r._edit(msg, "x", reply_markup="kb")
        slept.assert_awaited_once_with(7)
        assert msg.edit_text.await_count == 2
        assert msg.edit_text.await_args.args == ("x",) and msg.edit_text.await_args.kwargs["reply_markup"] == "kb"

    async def test_gives_up_after_the_second_refusal(self, monkeypatch):
        slept = AsyncMock()
        monkeypatch.setattr(r.asyncio, "sleep", slept)
        msg = SimpleNamespace(edit_text=AsyncMock(side_effect=TelegramRetryAfter(method=None, message="", retry_after=600)))
        await r._edit(msg, "x")
        slept.assert_awaited_once_with(30)                       # never half a minute more than needed
        assert msg.edit_text.await_count == 2

    async def test_progress_does_not_wait(self, monkeypatch):
        monkeypatch.setattr(r.asyncio, "sleep", AsyncMock(side_effect=AssertionError("must not wait")))
        msg = SimpleNamespace(edit_text=AsyncMock(side_effect=TelegramRetryAfter(method=None, message="", retry_after=99)))
        await r._edit(msg, "x", wait=False)
        assert msg.edit_text.await_count == 1


# ── which texts reach which handler (real aiogram filters) ─────────────────

async def taker(text):
    """Name of the first handler that takes ``text``, in run.py's router order."""
    message = TgMessage(message_id=1, date=datetime.now(), chat=Chat(id=1, type="private"), text=text)
    for router in (r.router, auth.router, search.router):
        for h in router.message.handlers:
            if (await h.check(message, bot=None))[0]:      # Command filters ask for a bot
                return h.callback.__name__
    return None


class TestRouting:
    @pytest.mark.parametrize("text,handler", [
        ("https://youtube.com/shorts/x", "handle_link"),
        ("Посмотри! https://vkvideo.ru/video-1_2", "handle_link"),
        ("HTTPS://VK.COM/video1_2", "handle_link"),
        ("https://vk.ru/video-1_2", "handle_link"),
        ("https://vk.com/music/playlist/1_2", "vk_playlist_url"),
        ("https://vk.ru/music/playlist/262002681_61_77b1398ca2ce3cc601", "vk_playlist_url"),
        ("https://m.vk.ru/audio?z=audio_playlist1_2", "vk_playlist_url"),
        ("https://oauth.vk.com/blank.html#access_token=vk1.a.AbC&expires_in=0", "handle_vk_token_link"),
        ("access_token=vk1.a.AbC", "handle_vk_token_link"),
        ("Кино Группа крови", "text_search"),
    ])
    async def test_who_takes_it(self, text, handler):
        assert await taker(text) == handler


async def test_sends_by_upload_without_a_local_server(files):
    cb = make_callback(f"lvr:{r._remember('https://v', CLIP)}:1080")
    await r.cb_video(cb)
    sent = cb.message.answer_video.await_args.kwargs["video"]
    assert isinstance(sent, FSInputFile) and os.path.basename(sent.path) == "v.mp4"
