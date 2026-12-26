"""Pasted links: one message offering the video, its sound and its track.

That message carries the whole job: "looking" → menu → progress → gone once
the file has arrived. If something fails, the menu comes back with the reason
on top, so another quality is one tap away.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from dataclasses import dataclass
from html import escape
from urllib.parse import parse_qs, urlsplit

import httpx
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import CallbackQuery, FSInputFile, Message
from aiogram.utils.chat_action import ChatActionSender
from magic_filter import RegexpMode

from bot.handlers.recognize import _recognize_and_search
from bot.keyboards.inline import link_kb, size_label
from bot.media import send_file
from bot.signature import with_signature
from config import settings
from services import video
from services.youtube import BROWSER_UA

router = Router()
logger = logging.getLogger(__name__)

URL_REGEX = re.compile(r'https?://\S+', re.IGNORECASE)
VK_PLAYLIST_REGEX = re.compile(
    r'https?://(?:m\.)?vk\.(?:com|ru)/(?:music/playlist/|audio\?z=audio_playlist)', re.IGNORECASE
)

# Google "share" links (share.google, g.co/kgs, google.*/search) open a search
# results page, not a video — yt-dlp can't download them.
GOOGLE_SHARE_REGEX = re.compile(
    r'https?://(?:share\.google/|g\.co/kgs/|(?:www\.)?google\.[a-z.]+/search\?)',
    re.IGNORECASE,
)

EXPIRED = "Ссылка устарела — пришлите её заново."
# Telegram allows a bot ~20 messages a minute in a group, edits included.
EDIT_EVERY_SEC = 5.0


# ── Google share links ─────────────────────────────────────────────────────

def _google_search_query(url: str) -> str | None:
    """``q`` of a google.*/search URL, unwrapping the EU consent redirect."""
    parts = urlsplit(url)
    qs = parse_qs(parts.query)
    if parts.netloc.startswith("consent.") and qs.get("continue"):
        return _google_search_query(qs["continue"][0])
    if parts.path == "/search" and qs.get("q"):
        return qs["q"][0]
    return None


async def _resolve_google_query(url: str) -> str | None:
    """Best effort: what a Google share link searches for (shown as a hint)."""
    if query := _google_search_query(url):
        return query
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=8) as client:
            resp = await client.get(url, headers={"User-Agent": BROWSER_UA})
    except httpx.HTTPError:
        return None
    for u in [*(r.url for r in resp.history), resp.url]:
        if query := _google_search_query(str(u)):
            return query
    return None


# ── links being worked on ──────────────────────────────────────────────────

@dataclass
class _Link:
    url: str
    info: video.VideoInfo
    busy: bool = False


# Short token -> link, so callbacks stay within Telegram's 64-byte
# callback_data limit. Capped to avoid unbounded growth.
_links: "OrderedDict[str, _Link]" = OrderedDict()
_LINK_CACHE_MAX = 1000


def _remember(url: str, info: video.VideoInfo) -> str:
    token = uuid.uuid4().hex[:10]
    _links[token] = _Link(url, info)
    while len(_links) > _LINK_CACHE_MAX:
        _links.popitem(last=False)
    return token


async def _claim(callback: CallbackQuery) -> tuple[str, _Link] | None:
    """The link behind a pressed button, now marked busy; None if it's
    forgotten (the bot restarted) or a download from it is already running."""
    token = callback.data.split(":")[1]
    link = _links.get(token)
    if link is None:
        reply, alert = EXPIRED, True
    elif link.busy:
        reply, alert = "⏳ Уже качаю.", False
        link = None
    else:
        reply, alert = None, False
        link.busy = True   # before any await: a double tap must not start two
    with contextlib.suppress(TelegramAPIError):   # e.g. the tap is too old to answer
        await (callback.answer(reply, show_alert=alert) if reply else callback.answer())
    return (token, link) if link else None


# ── the message ────────────────────────────────────────────────────────────

async def _edit(msg: Message, text: str, *, wait: bool = True, **kwargs) -> None:
    """Edit the job's message. A refusal (same text, flood limit, message
    deleted by the user) must not stop the job itself."""
    try:
        await msg.edit_text(text, parse_mode="HTML", **kwargs)
    except TelegramRetryAfter as e:
        if wait:
            await asyncio.sleep(min(e.retry_after, 30))
            await _edit(msg, text, wait=False, **kwargs)
    except TelegramAPIError as e:
        logger.debug("message not edited: %s", e)


def _clock(seconds: int) -> str:
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _card(info: video.VideoInfo, notice: str = "") -> str:
    lines = [f"🎬 <b>{escape(info.title[:200])}</b>"]
    if info.duration:
        lines.append(_clock(info.duration))
    for extra in (info.note, notice):
        if extra:
            lines.append(f"\n{extra}")
    return "\n".join(lines)


async def _show_menu(msg: Message, token: str, link: _Link, notice: str = "") -> None:
    await _edit(msg, _card(link.info, notice), reply_markup=link_kb(token, link.info))


def _time_left(seconds: float) -> str:
    if seconds < 55:
        return f"~{max(5, round(seconds / 5) * 5)} с"
    return f"~{round(seconds / 60)} мин"


class _Reporter:
    """Shows download progress in the message, every few seconds."""

    def __init__(self, msg: Message, doing: str, finishing: str) -> None:
        self._msg, self._doing, self._finishing = msg, doing, finishing
        self._next = 0.0

    def text(self, p: video.Progress) -> str:
        if p.total and p.got >= p.total:   # everything is here, ffmpeg is at work
            return self._finishing
        done = f"{p.got * 100 // p.total}% из {size_label(p.total)}" if p.total else size_label(p.got)
        if not p.speed:
            return f"{self._doing}: {done}"
        left = f", ещё {_time_left((p.total - p.got) / p.speed)}" if p.total else ""
        return f"{self._doing}: {done}\n{size_label(int(p.speed))}/с{left}"

    async def __call__(self, p: video.Progress) -> None:
        now = time.monotonic()
        if now >= self._next:
            self._next = now + EDIT_EVERY_SEC
            await _edit(self._msg, self.text(p), wait=False)


@contextlib.asynccontextmanager
async def _job(msg: Message, token: str, link: _Link) -> AsyncIterator[list[str]]:
    """Run a download-and-send. Yields a list of files to delete afterwards;
    removes the message on success, returns to the menu on failure."""
    files: list[str] = []
    try:
        yield files
    except video.VideoError as e:
        await _show_menu(msg, token, link, f"❌ {e}")
    except Exception:
        logger.exception("link job failed")
        await _show_menu(msg, token, link, "❌ Не получилось отправить файл в Telegram. Попробуйте ещё раз.")
    else:
        with contextlib.suppress(TelegramAPIError):
            await msg.delete()
    finally:
        link.busy = False
        for f in files:
            with contextlib.suppress(OSError):
                os.remove(f)


# ── a new link ─────────────────────────────────────────────────────────────

def _why(url: str, error: video.VideoError) -> str:
    """Instagram hides nearly everything from guests; say what the admin can do."""
    if "instagram.com" not in url or str(error) == video.NOTHING_FOUND:
        return f"❌ {error}"
    if settings.cookies_path.exists():
        return (
            "❌ Не удалось скачать из Instagram даже с cookies.\n\n"
            "Возможные причины:\n"
            "• cookies устарели — выгрузите свежий <code>cookies.txt</code> и пришлите боту заново\n"
            "• Reels приватный или удалён\n"
            "• Instagram временно ограничил доступ — попробуйте позже"
        )
    return (
        "❌ Instagram блокирует скачивание без авторизации.\n\n"
        "Админу нужно прислать боту файл <code>cookies.txt</code> (формат Netscape), "
        "экспортированный из браузера, где выполнен вход в Instagram."
    )


# VK playlist links belong to search.vk_playlist_url (playlist import) and VK
# login links with a token to auth.handle_vk_token_link; this router runs
# before both. A token must not reach yt-dlp, whose errors are logged.
# SEARCH mode: the default MATCH only fires when the text *starts* with the
# URL, so shared links ("Check out this video … https://…") went to the
# text search, which looked the whole sentence up on VK.
@router.message(
    F.text.regexp(URL_REGEX, mode=RegexpMode.SEARCH),
    ~F.text.regexp(VK_PLAYLIST_REGEX),
    ~F.text.contains("access_token="),
)
async def handle_link(message: Message) -> None:
    url = video.normalize_url(URL_REGEX.search(message.text).group(0))

    # Cross-Topic Routing
    if getattr(message.chat, 'is_forum', False) and getattr(message, 'message_thread_id', None) is not None:
        try:
            await message.delete()
        except Exception:
            pass

    thread_id = None if message.chat.type != "private" else getattr(message, 'message_thread_id', None)

    if GOOGLE_SHARE_REGEX.match(url):
        query = await _resolve_google_query(url)
        what = f"поиск Google «{query}»" if query else "поиск Google"
        await message.bot.send_message(
            chat_id=message.chat.id,
            text=(
                f"🔎 Это ссылка на {what}, а не на само видео — скачать её нельзя.\n\n"
                "Откройте ролик и пришлите прямую ссылку на него "
                "(YouTube, TikTok, Instagram…). Если ищете трек — просто напишите название."
            ),
            message_thread_id=thread_id,
        )
        return

    # Look first, ask second: the menu then holds only what this video really
    # has, and a dead link says so at once instead of after two menus.
    status = await message.bot.send_message(
        chat_id=message.chat.id, text="🔎 Смотрю, что по ссылке…", message_thread_id=thread_id)
    try:
        info = await video.probe(url)
    except video.VideoError as e:
        await _edit(status, _why(url, e))
        return
    except Exception:
        logger.exception("link probe crashed")
        await _edit(status, "❌ Не получилось открыть ссылку. Попробуйте ещё раз.")
        return
    token = _remember(url, info)
    await _show_menu(status, token, _links[token])


# ── buttons ────────────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("lvr:"))
async def cb_video(callback: CallbackQuery) -> None:
    """Download the video in the chosen quality and send it."""
    if not (claimed := await _claim(callback)):
        return
    token, link = claimed
    msg = callback.message
    async with _job(msg, token, link) as files:
        res = callback.data.split(":")[2]
        option = next((o for o in link.info.options if str(o.res) == res), None)
        if option is None:
            raise video.VideoError("Такого качества у этого видео нет.")
        started = time.monotonic()
        await _edit(msg, f"⏬ Скачиваю {option.label}…")
        path = await video.download(
            link.url, option, _Reporter(msg, f"⏬ Скачиваю {option.label}", "⚙️ Собираю файл…"))
        files.append(path)

        size = size_label(os.path.getsize(path))
        await _edit(msg, f"📤 Отправляю в Telegram: {option.label}, {size}…")
        shown = await video.describe(path)
        if thumb := await video.thumbnail(path, link.info.duration):
            files.append(thumb)
        caption = await with_signature(f"🎬 {link.info.title[:200]}", callback.bot, msg.chat.type)
        downloaded = time.monotonic()
        async with ChatActionSender.upload_video(bot=callback.bot, chat_id=msg.chat.id):
            await send_file(lambda file: msg.answer_video(
                video=file, caption=caption, supports_streaming=True,
                thumbnail=FSInputFile(thumb) if thumb else None, **shown,
            ), path)
        logger.info("video sent: %s, %s, download %.0fs, upload %.0fs", option.label, size,
                    downloaded - started, time.monotonic() - downloaded)


@router.callback_query(F.data.startswith("lva:"))
async def cb_audio(callback: CallbackQuery) -> None:
    """Send the video's sound as an MP3."""
    if not (claimed := await _claim(callback)):
        return
    token, link = claimed
    msg, info = callback.message, link.info
    async with _job(msg, token, link) as files:
        await _edit(msg, "⏬ Скачиваю звук…")
        path = await video.download_audio(
            link.url, info.audio, _Reporter(msg, "⏬ Скачиваю звук", "⚙️ Перевожу в MP3…"))
        files.append(path)
        await _edit(msg, f"📤 Отправляю MP3, {size_label(os.path.getsize(path))}…")
        caption = await with_signature("", callback.bot, msg.chat.type)
        async with ChatActionSender.upload_document(bot=callback.bot, chat_id=msg.chat.id):
            await send_file(lambda file: msg.answer_audio(
                audio=file, caption=caption, title=info.title[:64], performer=info.uploader[:64] or None,
                duration=info.duration or None,
            ), path)


@router.callback_query(F.data.startswith("lr:"))
async def cb_recognize(callback: CallbackQuery) -> None:
    """Recognize the music in the video, then search for the full track."""
    if not (claimed := await _claim(callback)):
        return
    token, link = claimed
    msg = callback.message
    try:
        await _edit(msg, "⏳ Скачиваю звук для распознавания…")
        path = await video.download_audio(link.url, link.info.audio)
        await _recognize_and_search(msg, path, status=msg, user_id=callback.from_user.id)
    except video.VideoError as e:
        await _show_menu(msg, token, link, f"❌ {e}")
    except Exception:
        logger.exception("link recognition failed")
        await _show_menu(msg, token, link, "❌ Не получилось распознать трек. Попробуйте ещё раз.")
    finally:
        link.busy = False


@router.callback_query(F.data.startswith(("lv:", "lvf:")))
async def cb_old_menu(callback: CallbackQuery) -> None:
    """Buttons of the two-step menu used before 2026-12-26."""
    await callback.answer(EXPIRED, show_alert=True)
