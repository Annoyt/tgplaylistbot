"""Inline keyboard builders for MusicBot."""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from app.db.models import TrackInfo

if TYPE_CHECKING:
    from services.video import VideoInfo

# Reply-keyboard labels (also matched as text in the audiobook handler).
BTN_MUSIC = "🎵 Музыка"
BTN_AUDIOBOOKS = "📚 Аудиокниги"


def main_reply_kb() -> ReplyKeyboardMarkup:
    """Persistent menu: switch between music and audiobook search modes."""
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=BTN_MUSIC), KeyboardButton(text=BTN_AUDIOBOOKS)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Название трека или книги…",
    )



_CALLBACK_LIMIT = 64  # Telegram's callback_data limit, in bytes


def _fit_callback(prefix: str, value: str) -> str:
    """``prefix + value``, with ``value`` cut to fit 64 bytes (marked by "..").

    The limit is in UTF-8 bytes: a 37-character cut let a Cyrillic or emoji
    artist name overflow it, and Telegram then rejected the whole results message.
    """
    room = _CALLBACK_LIMIT - len(prefix.encode())
    raw = value.encode()
    if len(raw) <= room:
        return prefix + value
    return prefix + raw[:room - 2].decode("utf-8", "ignore") + ".."


_PAGE_WINDOW = 5  # page-number buttons shown at once (one row)


def search_results_kb(
    tracks: list[TrackInfo],
    page: int,
    total: int,
    per_page: int = 10,
    sort_by: str = "",
    lossless_only: bool = False,
    artist_name: str | None = None,
    index_map: list[int] | None = None,
    has_more: bool = False,
) -> InlineKeyboardMarkup:
    """Build keyboard for search results: pagination + filters + playlist emojis.

    ``index_map[i]`` is the position of displayed track ``i`` in the user's
    cached result list, which select/download look tracks up in. Pass it when
    ``tracks`` is a sorted/filtered view of that list. ``has_more`` adds the
    "Ещё" button that fetches the next batch from the sources.
    """
    total_pages = max(1, (total + per_page - 1) // per_page)
    buttons: list[list[InlineKeyboardButton]] = []

    start = (page - 1) * per_page
    end = min(start + per_page, total)

    # Render track select buttons in rows of 5
    track_row1 = []
    track_row2 = []

    for i in range(start, end):
        display_idx = i + 1
        cache_idx = index_map[i] if index_map is not None else i
        btn = InlineKeyboardButton(text=f"[{display_idx}] Выбрать", callback_data=f"select_track:{cache_idx}:{page}")
        if len(track_row1) < 5:
            track_row1.append(btn)
        else:
            track_row2.append(btn)

    if track_row1: buttons.append(track_row1)
    if track_row2: buttons.append(track_row2)

    def page_btn(p: int, text: str | None = None) -> InlineKeyboardButton:
        if text is None:
            text = f"·{p}·" if p == page else str(p)
        return InlineKeyboardButton(text=text, callback_data=f"page:{p}:{sort_by}:{int(lossless_only)}")

    # Five page numbers that slide with the current page, so every page of a
    # long list is reachable and marked as current.
    first = 1
    if total_pages > _PAGE_WINDOW:
        first = min(max(1, page - _PAGE_WINDOW // 2), total_pages - _PAGE_WINDOW + 1)
    window = list(range(first, min(total_pages, first + _PAGE_WINDOW - 1) + 1))

    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(page_btn(page - 1, "◀️"))
    nav.extend(page_btn(p) for p in window)
    if total_pages > _PAGE_WINDOW and page < total_pages:
        nav.append(page_btn(page + 1, "▶️"))
    buttons.append(nav)

    # Jumps to the ends once they scroll out of the window.
    jumps: list[InlineKeyboardButton] = []
    if window[0] > 1:
        jumps.append(page_btn(1, "⏮ 1"))
    if window[-1] < total_pages:
        jumps.append(page_btn(total_pages, f"{total_pages} ⏭"))
    if jumps:
        buttons.append(jumps)

    # Shown until a fetch comes back empty: whether a source has more is only
    # known by asking it.
    if has_more:
        buttons.append([InlineKeyboardButton(
            text="🔎 Ещё результаты", callback_data=f"more:{sort_by}:{int(lossless_only)}")])

    # Row 3: Filters
    br_text = "BR: ↑" if sort_by != "bitrate_desc" else "BR: ↓"
    br_val = "bitrate_desc" if sort_by != "bitrate_desc" else "bitrate_asc"
    lossless_text = "Lossless: ✅" if lossless_only else "Lossless: ❌"

    buttons.append([
        InlineKeyboardButton(text=br_text, callback_data=f"filter:br:{br_val}:{page}"),
        InlineKeyboardButton(text=lossless_text, callback_data=f"filter:lossless:{int(not lossless_only)}:{page}"),
    ])

    if artist_name:
        buttons.append([
            InlineKeyboardButton(text="🌟 Популярные треки", callback_data=_fit_callback("popular_artist:", artist_name))
        ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)

def track_detail_kb(track_index: int, source_name: str = "MP3", is_admin: bool = False, is_cached: bool = False, page: int = 1) -> InlineKeyboardMarkup:
    """Keyboard for a specific track: only downloads."""
    buttons = []

    if is_cached:
        buttons.append([
            InlineKeyboardButton(text="⚡ Скачать быстро (из кэша)", callback_data=f"dl:{track_index}:mp3_320"),
        ])
        buttons.append([
            InlineKeyboardButton(text="🔄 Перекачать заново", callback_data=f"dl:{track_index}:mp3_320:1")
        ])
    else:
        buttons.append([
            InlineKeyboardButton(text=f"📥 Скачать из {source_name}", callback_data=f"dl:{track_index}:mp3_320"),
        ])

    buttons.append([
        InlineKeyboardButton(text="⬅️ Назад к списку", callback_data=f"back_to_list:{page}")
    ])

    return InlineKeyboardMarkup(inline_keyboard=buttons)



def size_label(size: int) -> str:
    """'220 КБ', '5,3 МБ', '553 МБ', '1,1 ГБ'."""
    value, unit = max(size, 1024) / 1024, "КБ"
    for bigger in ("МБ", "ГБ"):
        if value < 1000:
            break
        value, unit = value / 1024, bigger
    digits = f"{value:.1f}" if value < 10 and unit != "КБ" else f"{value:.0f}"
    return f"{digits.removesuffix('.0').replace('.', ',')} {unit}"


# Recognition listens to a short piece; "the track" of a film makes no sense.
RECOGNIZE_MAX_SEC = 10 * 60


def link_kb(token: str, info: VideoInfo) -> InlineKeyboardMarkup:
    """Everything a pasted link offers, in one step: the qualities this video
    really has (with sizes), its sound, and its track if it's short."""
    def quality(option, prefix: str = "") -> InlineKeyboardButton:
        size = f" {size_label(option.size)}" if option.size else ""
        return InlineKeyboardButton(text=f"{prefix}{option.label}{size}", callback_data=f"lvr:{token}:{option.res}")

    rows: list[list[InlineKeyboardButton]] = []
    if len(info.options) == 1:
        rows.append([quality(info.options[0], "🎬 Скачать ")])
    elif info.options:
        rows.append([quality(o) for o in info.options])
    other = [InlineKeyboardButton(text="🎧 MP3", callback_data=f"lva:{token}")]
    if info.duration <= RECOGNIZE_MAX_SEC:
        other.append(InlineKeyboardButton(text="🎵 Найти трек", callback_data=f"lr:{token}"))
    rows.append(other)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def settings_kb(quality: str, priority: str) -> InlineKeyboardMarkup:
    """Settings menu keyboard."""
    q_mp3 = "✅ " if quality == "mp3_320" else ""
    q_flac = "✅ " if quality == "flac" else ""

    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🎵 Качество", callback_data="set:header")],
        [
            InlineKeyboardButton(text=f"{q_mp3}MP3 320kbps", callback_data="set:quality:mp3_320"),
            InlineKeyboardButton(text=f"{q_flac}FLAC", callback_data="set:quality:flac"),
        ],
        [InlineKeyboardButton(text="🔄 Приоритет платформ", callback_data="set:header2")],
        [InlineKeyboardButton(text=f"📋 {priority}", callback_data="set:priority:cycle")],
        [InlineKeyboardButton(text="❌ Закрыть", callback_data="set:close")],
    ])


def confirm_topic_kb(emoji: str, track_idx: int = 0) -> InlineKeyboardMarkup:
    """Confirm creating a new forum topic."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Да", callback_data=f"topic:create:{emoji}:{track_idx}"),
            InlineKeyboardButton(text="❌ Нет", callback_data="topic:cancel"),
        ],
    ])


# ── Audiobooks ────────────────────────────────────────────────────────────
def audiobook_results_kb(
    total: int, page: int, per_page: int = 6
) -> InlineKeyboardMarkup:
    """Select buttons + pagination for audiobook search results."""
    total_pages = max(1, (total + per_page - 1) // per_page)
    start = (page - 1) * per_page
    end = min(start + per_page, total)
    buttons: list[list[InlineKeyboardButton]] = []

    for i in range(start, end):
        buttons.append([
            InlineKeyboardButton(text=f"📖 [{i + 1}] Выбрать", callback_data=f"bsel:{i}:{page}")
        ])

    nav: list[InlineKeyboardButton] = []
    if page > 1:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"bpage:{page - 1}"))
    nav.append(InlineKeyboardButton(text=f"{page}/{total_pages}", callback_data="bpage:noop"))
    if page < total_pages:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"bpage:{page + 1}"))
    buttons.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def audiobook_detail_kb(book_index: int, source_name: str = "", page: int = 1) -> InlineKeyboardMarkup:
    """Keyboard for one audiobook: download + back."""
    label = f"📥 Скачать книгу из {source_name}" if source_name else "📥 Скачать книгу"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=f"bdl:{book_index}")],
        [InlineKeyboardButton(text="⬅️ Назад к списку", callback_data=f"bback:{page}")],
    ])
