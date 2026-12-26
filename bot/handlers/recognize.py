"""Audio/video recognition handler: voice, video_note, video, audio files (links: links.py)."""

from __future__ import annotations

import asyncio
import logging
from html import escape
import os
import tempfile

from aiogram import F, Router
from aiogram.types import Message

from bot.handlers.search import (
    SP_SEARCH_COUNT,
    VK_SEARCH_COUNT,
    YT_SEARCH_COUNT,
    _format_results,
    _search_cache,
)
from bot.keyboards.inline import search_results_kb
from config import settings
from services import recognizer
from services import youtube as yt_svc
from services.vk_captcha import captcha_manager

router = Router()
logger = logging.getLogger(__name__)


async def _download_tg_file(message: Message, file_id: str) -> str:
    """Download a Telegram file to a temp path."""
    bot = message.bot
    file = await bot.get_file(file_id)
    tmp = tempfile.mktemp(suffix=os.path.splitext(file.file_path or "")[-1] or ".tmp")
    await bot.download_file(file.file_path, tmp)
    return tmp


async def _recognize_and_search(
    message: Message,
    audio_path: str,
    *,
    status: Message | None = None,
    user_id: int | None = None,
) -> None:
    """Recognize track from audio file, then search for full version.

    ``message`` is the user's message. From a button press there is none:
    pass the bot's message to reuse as ``status`` and the presser's ``user_id``.
    """
    from_button = status is not None
    user_id = user_id or message.from_user.id

    if from_button:
        await status.edit_text("🎧 Распознаю трек...")
    else:
        # Cross-Topic Routing
        if getattr(message.chat, 'is_forum', False) and getattr(message, 'message_thread_id', None) is not None:
            try:
                await message.delete()
            except Exception:
                pass

        status = await message.bot.send_message(
            chat_id=message.chat.id,
            text="🎧 Распознаю трек...",
            message_thread_id=None if message.chat.type != "private" else getattr(message, 'message_thread_id', None)
        )

    try:
        result = await recognizer.recognize(audio_path, settings.acoustid_api_key)

        if not result:
            await status.edit_text(
                "😔 Не удалось распознать музыку в этом видео." if from_button
                else "😔 Ничего не нашлось. Попробуй более длинный фрагмент."
            )
            return

        await status.edit_text(
            f"✅ <b>Распознан трек:</b> {escape(result.artist)} – {escape(result.title)}",
            parse_mode="HTML",
        )

        # Search for full version
        c_handler = captcha_manager.get_captcha_handler(
            message.bot,
            message.chat.id,
            user_id
        )
        # Wrap artist and title in quotes for more precise search
        query = f'"{result.artist}" "{result.title}"'
        yt_task = yt_svc.search(query, count=YT_SEARCH_COUNT)
        from services import spotify as sp_svc
        from services import vk_music as vk_svc
        vk_task = vk_svc.search(query, count=VK_SEARCH_COUNT, captcha_handler=c_handler)
        sp_task = sp_svc.search(query, count=SP_SEARCH_COUNT)

        results = await asyncio.gather(yt_task, vk_task, sp_task, return_exceptions=True)
        all_tracks: list[TrackInfo] = []

        for r in results:
            if isinstance(r, list):
                all_tracks.extend(r)

        if not all_tracks:
            await status.edit_text(f"🎵 <b>{escape(result.artist)} – {escape(result.title)}</b>\nПолная версия не найдена.", parse_mode="HTML")
            return

        # Rank by closeness to the recognized official name. Drop weak matches,
        # but if the threshold filters everything keep a best-effort ranking.
        from bot.handlers.search import rank_by_relevance
        ranked = rank_by_relevance(all_tracks, result.artist, result.title, min_score=0.45)
        all_tracks = ranked or rank_by_relevance(all_tracks, result.artist, result.title)

        # 2. Update memory cache
        _search_cache[user_id] = all_tracks
        
        import json
        import uuid
        from dataclasses import asdict

        from app.db.database import get_db
        session_id = str(uuid.uuid4())

        db = await get_db()
        try:
            tracks_json = json.dumps([asdict(t) for t in all_tracks])
            # From a button, ``message`` is the bot's own (status) message.
            orig_id = None if from_button else (
                message.message_id if getattr(message, 'message_thread_id', None) is None else None
            )

            await db.execute(
                "INSERT INTO search_sessions (session_id, user_id, chat_id, general_msg_ids, query, state_data, original_msg_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (session_id, user_id, message.chat.id, "[]", query, tracks_json, orig_id)
            )
            await db.commit()

            text = _format_results(all_tracks, 1, 10, len(all_tracks))
            kb = search_results_kb(all_tracks, 1, len(all_tracks), artist_name=result.artist)
            
            # Send results as a NEW message
            results_msg = await message.bot.send_message(
                chat_id=message.chat.id,
                text=text,
                reply_markup=kb,
                parse_mode="HTML",
                message_thread_id=None if message.chat.type != "private" else getattr(message, 'message_thread_id', None)
            )

            # Record both messages for cleanup
            msg_ids = json.dumps([status.message_id, results_msg.message_id])
            await db.execute("UPDATE search_sessions SET general_msg_ids = ? WHERE session_id = ?", (msg_ids, session_id))
            await db.commit()
        except Exception as db_e:
            logger.error(f"Failed to save session: {db_e}")
        finally:
            await db.close()

    finally:
        if os.path.exists(audio_path):
            os.remove(audio_path)


# ── Voice message ──────────────────────────────────
@router.message(F.voice)
async def handle_voice(message: Message) -> None:


    path = await _download_tg_file(message, message.voice.file_id)
    try:
        await _recognize_and_search(message, path)
    except Exception as e:
        logger.error(f"Voice handling error: {e}")
        if os.path.exists(path):
            os.remove(path)


# ── Video note (circle) ────────────────────────────
@router.message(F.video_note)
async def handle_video_note(message: Message) -> None:


    path = await _download_tg_file(message, message.video_note.file_id)
    try:
        await _recognize_and_search(message, path)
    except Exception as e:
        logger.error(f"Video note handling error: {e}")
        if os.path.exists(path):
            os.remove(path)


# ── Video file (forwarded clips) ───────────────────
@router.message(F.video)
async def handle_video(message: Message) -> None:


    if message.video.file_size and message.video.file_size > 20 * 1024 * 1024:
        await message.answer("⚠️ Видео слишком большое (>20MB). Отправь покороче.")
        return
    path = await _download_tg_file(message, message.video.file_id)
    try:
        await _recognize_and_search(message, path)
    except Exception as e:
        logger.error(f"Video handling error: {e}")
        if os.path.exists(path):
            os.remove(path)


# ── Audio file ─────────────────────────────────────
@router.message(F.audio)
async def handle_audio(message: Message) -> None:


    path = await _download_tg_file(message, message.audio.file_id)
    try:
        await _recognize_and_search(message, path)
    except Exception as e:
        logger.error(f"Audio handling error: {e}")
        if os.path.exists(path):
            os.remove(path)
