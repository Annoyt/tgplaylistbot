"""Videos from pasted links: which qualities exist, and downloading one.

``probe`` makes one ``yt-dlp -J`` call and returns the title, the length and a
short list of real qualities with their sizes, already limited to what Telegram
accepts. ``download`` / ``download_audio`` fetch one of them, report progress
and stop before the server's disk fills up (it hosts other services too).

Whatever goes wrong is a ``VideoError`` whose text can be shown to the user.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

import httpx

from config import settings
from services.youtube import AUDIO_TIMEOUT_SEC, BROWSER_UA, NOT_LIVE, VIDEO_TIMEOUT_SEC, _run, ytdlp_error

logger = logging.getLogger(__name__)

PROBE_TIMEOUT_SEC = 60
SIZE_TIMEOUT_SEC = 5.0
POLL_SEC = 2.0
STALL_SEC = 180                      # no byte written for this long: give up
MIN_FREE = 400 * 1024 * 1024         # never take the disk below this
MAX_OPTIONS = 3
LIGHT = 25 * 1024 * 1024             # nobody needs a lighter copy than this

_COMMON = [
    "--no-playlist", "--playlist-items", "1",   # a post with several videos: the first
    "--user-agent", BROWSER_UA,
    "--extractor-args", "youtube:player_client=default,android_vr",
    "-4",
]


class VideoError(Exception):
    """Why a link can't be downloaded, in words for the user."""


@dataclass(frozen=True)
class VideoOption:
    res: int            # shorter side: 1080 for 1920×1080 and 1080×1920; 0 = unknown
    format: str         # yt-dlp format spec: "url1080" or "137+140"
    size: int = 0       # bytes, 0 = unknown
    parts: int = 1      # 2 = separate video and audio that ffmpeg joins

    @property
    def label(self) -> str:
        return f"{self.res}p" if self.res else "видео"


@dataclass(frozen=True)
class VideoInfo:
    title: str
    duration: int = 0
    uploader: str = ""
    options: tuple[VideoOption, ...] = ()   # best first
    audio: VideoOption | None = None        # best separate audio track, if there is one
    note: str = ""                          # why there is no video to pick, if so


@dataclass(frozen=True)
class Progress:
    got: int        # bytes on disk so far
    total: int      # expected bytes, 0 = unknown
    speed: float    # bytes per second since the previous report


ProgressCallback = Callable[[Progress], Awaitable[None]]


# ── links ──────────────────────────────────────────────────────────────────

_VK_HOST_RE = re.compile(r"(?:^|\.)(?:vk\.com|vk\.ru|vkvideo\.ru)$", re.IGNORECASE)
_VK_VIDEO_RE = re.compile(r"\b(video|clip)(-?\d+_\d+)")
_VK_LIST_RE = re.compile(r"[?&]list=([\da-f]+|ln-[\da-zA-Z]+)")


def normalize_url(url: str) -> str:
    """Reduce VK's many spellings of a link to the one yt-dlp understands.

    A video opened from a playlist, the feed or a community has the playlist
    or page in its address, and yt-dlp then looks at that page instead of the
    video; wall posts are only recognised on vk.com, not on vk.ru.
    """
    if not _VK_HOST_RE.search(urlsplit(url).hostname or ""):
        return url
    plain = unquote(url)
    if m := _VK_VIDEO_RE.search(plain):
        # ``list`` is the access key of a video shared by link: keep it.
        access = _VK_LIST_RE.search(plain)
        return f"https://vkvideo.ru/{m[1]}{m[2]}" + (f"?list={access[1]}" if access else "")
    return re.sub(r"^(https?://)(?:www\.|m\.)?vk\.ru/", r"\1vk.com/", url, flags=re.IGNORECASE)


def _for_log(url: str) -> str:
    """The link without its fragment (may hold tokens) and not too long."""
    return url.split("#", 1)[0][:200]


# ── errors ─────────────────────────────────────────────────────────────────

NOTHING_FOUND = "По этой ссылке видео не нашлось."
TOO_BIG = "Видео больше 2 ГБ — столько Telegram не принимает."
LIVE = "Это прямой эфир. Запись можно будет скачать, когда он закончится."

# yt-dlp's wording → what to tell the user; the first match wins.
_REASONS = tuple((re.compile(rx, re.IGNORECASE), text) for rx, text in (
    (r"unsupported url", "С этого сайта бот скачивать не умеет."),
    (r"not a bot", "YouTube сейчас требует подтвердить, что запрос не от робота. Попробуйте позже."),
    (r"\bip\b.*blocked", "Сайт не пускает сервер бота, скачать отсюда не получится."),
    (r"\bdrm\b", "Видео защищено от копирования, скачать его нельзя."),
    (r"no video|there.s no|no media|no formats", NOTHING_FOUND),
    (r"your (?:region|country|location)|geo.?restrict|geo.?block",
     "Видео закрыто для страны, где стоит сервер бота."),
    (r"live event|premieres? in|is_live|not currently live", LIVE),
    (r"private|access (?:restricted|denied)|log(?:ged)?.?in|sign in|registered users|members.only|subscriber|"
     r"authenticat|cookies|age.?restrict|confirm your age",
     "Видео закрыто: его видно только по приглашению или после входа на сайт."),
    (r"removed|deleted|does not exist|no longer available|unavailable|not found|error 404|blocked",
     "Видео удалено или недоступно."),
    (r"429|too many requests|rate.?limit|403|forbidden", "Сайт временно ограничил скачивание. Попробуйте через несколько минут."),
    (r"timed? ?out|connection|network|resolve", "Сайт не отвечает. Попробуйте ещё раз."),
))


def _reason(stderr: bytes) -> str:
    text = ytdlp_error(stderr)
    return next((msg for rx, msg in _REASONS if rx.search(text)), "Сайт не отдал это видео.")


# ── what can be downloaded ─────────────────────────────────────────────────

_LADDER = (144, 240, 360, 480, 720, 1080, 1440, 2160)


def _res(fmt: dict) -> int:
    sides = [s for s in (fmt.get("width"), fmt.get("height")) if s]
    return int(min(sides)) if sides else 0


def _step(res: int) -> int:
    """Quality step a resolution belongs to: 960 lines count as 1080p."""
    return next((s for s in _LADDER if res <= s), res)


def _estimate(fmt: dict, duration: int) -> int:
    """Size from what the site reports: bytes, or bitrate × length."""
    size = fmt.get("filesize") or fmt.get("filesize_approx") or 0
    return int(size or (fmt.get("tbr") or 0) * 125 * duration)


def _usable(formats: list[dict]) -> list[dict]:
    return [f for f in formats if f.get("format_id") and not f.get("has_drm")]


def _audio_tracks(formats: list[dict]) -> list[dict]:
    """Audio-only formats, best last; those with a known codec if there are any."""
    tracks = [f for f in _usable(formats) if f.get("vcodec") == "none" and f.get("acodec") != "none"]
    return [f for f in tracks if f.get("acodec")] or tracks


def _pick_qualities(formats: list[dict]) -> list[list[dict]]:
    """The best format of every quality step, best step first.

    Each is a list of parts: one file with sound, or video plus audio. yt-dlp
    returns ``formats`` sorted worst to best, so taking the last match repeats
    its own ``bv*+ba/b`` choice.
    """
    audio = _audio_tracks(formats)
    best: dict[int, list[dict]] = {}
    for f in reversed(_usable(formats)):
        if f.get("vcodec") == "none":
            continue
        parts = [f, audio[-1]] if f.get("acodec") == "none" and audio else [f]
        best.setdefault(_step(_res(f)), parts)
    return [best[step] for step in sorted(best, reverse=True)]


async def _remote_size(client: httpx.AsyncClient, fmt: dict) -> int:
    """Exact size of a plain file, from the answer to a 1-byte request.

    VK reports neither size nor bitrate for its MP4s, so the menu had no sizes
    and offered videos too big to send. 0 when the server doesn't say.
    """
    if not str(fmt.get("protocol") or "").startswith("http") or fmt.get("fragments"):
        return 0
    headers = {**(fmt.get("http_headers") or {}), "Range": "bytes=0-0"}
    try:
        async with client.stream("GET", fmt["url"], headers=headers) as r:
            if r.status_code == 206:
                total = r.headers.get("content-range", "").rsplit("/", 1)[-1]
            elif r.status_code == 200:
                total = r.headers.get("content-length", "")
            else:
                return 0
        return int(total) if total.isdigit() else 0
    except (httpx.HTTPError, KeyError):
        return 0


async def _sizes(qualities: list[list[dict]], duration: int, client: httpx.AsyncClient | None) -> list[int]:
    """Size of each quality; the site is asked only where it reported none."""
    async def total(parts: list[dict]) -> int:
        async def one(f: dict) -> int:
            return _estimate(f, duration) or await _remote_size(client, f)
        sizes = await asyncio.gather(*(one(f) for f in parts))
        return sum(sizes) if all(sizes) else 0

    if client is not None:
        return await asyncio.gather(*(total(p) for p in qualities))
    # IPv4 like yt-dlp (-4): VK signs links for the address that asked.
    transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=1)
    async with httpx.AsyncClient(transport=transport, timeout=SIZE_TIMEOUT_SEC, follow_redirects=True) as client:
        return await asyncio.gather(*(total(p) for p in qualities))


def _shortlist(options: list[VideoOption]) -> tuple[VideoOption, ...]:
    """At most three, and none lighter than one that is light already."""
    out: list[VideoOption] = []
    for o in options:
        out.append(o)
        if len(out) == MAX_OPTIONS or 0 < o.size <= LIGHT:
            break
    return tuple(out)


async def probe(url: str, *, client: httpx.AsyncClient | None = None) -> VideoInfo:
    """What the link holds. Raises VideoError when there is nothing to offer."""
    started = time.monotonic()
    rc, out, err = await _run(
        "yt-dlp", "-J", "--no-warnings", *_COMMON, *settings.cookie_args(), url, timeout=PROBE_TIMEOUT_SEC)
    if rc != 0:
        logger.warning("link probe failed: %s: %s", _for_log(url), ytdlp_error(err))
        raise VideoError(_reason(err))
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        data = None
    if data and data.get("_type") == "playlist":
        data = next((e for e in data.get("entries") or [] if e), None)
    if not data:
        logger.warning("link probe found no video: %s", _for_log(url))
        raise VideoError(NOTHING_FOUND)
    if data.get("is_live") or data.get("live_status") in ("is_live", "is_upcoming"):
        raise VideoError(LIVE)

    duration = int(data.get("duration") or 0)
    formats = data.get("formats") or []
    tracks = _audio_tracks(formats)
    qualities = _pick_qualities(formats)
    if not qualities and not tracks:
        raise VideoError(NOTHING_FOUND)

    sizes = await _sizes(qualities, duration, client)
    options = [
        VideoOption(res=_res(parts[0]), format="+".join(f["format_id"] for f in parts), size=size, parts=len(parts))
        for parts, size in zip(qualities, sizes)
    ]
    fitting = [o for o in options if o.size <= settings.send_limit_bytes]
    note = ""
    if options and not fitting:
        note = TOO_BIG if settings.local_bot_api else "Видео слишком большое для отправки в Telegram."
    info = VideoInfo(
        title=str(data.get("title") or "Видео").strip(),
        duration=duration,
        uploader=str(data.get("uploader") or data.get("channel") or "").strip(),
        options=_shortlist(fitting),
        audio=VideoOption(0, tracks[-1]["format_id"], _estimate(tracks[-1], duration)) if tracks else None,
        note=note,
    )
    logger.info("link probe: %s: %ds, %s, took %.1fs", _for_log(url), duration,
                ", ".join(f"{o.label} {o.size >> 20}MB" for o in info.options) or "no video to offer",
                time.monotonic() - started)
    return info


# ── downloading ────────────────────────────────────────────────────────────

# Running downloads: id → bytes each may take on disk in total.
_active: dict[str, int] = {}


def _files(uid: str) -> list[Path]:
    return [p for p in settings.download_path.glob(f"{uid}.*") if p.is_file()]


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:   # yt-dlp removes the parts after joining them
        return 0


def _remove(uid: str) -> None:
    for p in _files(uid):
        with contextlib.suppress(OSError):
            p.unlink()


def _free() -> int:
    return shutil.disk_usage(settings.download_path).free


def _require_disk(need: int) -> None:
    """Refuse a download that, with the ones already running, won't fit."""
    pending = sum(max(0, total - sum(map(_size, _files(uid)))) for uid, total in _active.items())
    if need + pending + MIN_FREE > _free():
        raise VideoError("На сервере сейчас не хватает места для этого файла. "
                         "Выберите качество пониже или попробуйте через несколько минут.")


async def _watch(task: asyncio.Task, uid: str, total: int, on_progress: ProgressCallback | None) -> None:
    """Report progress until ``task`` ends; raise if it must not go on."""
    got, at = 0, time.monotonic()
    moved = at
    while not (await asyncio.wait({task}, timeout=POLL_SEC))[0]:
        now = time.monotonic()
        sizes = [_size(p) for p in _files(uid)]
        if max(sizes, default=0) > settings.send_limit_bytes:
            raise VideoError(TOO_BIG)
        if _free() < MIN_FREE:
            raise VideoError("На сервере закончилось место. Выберите качество пониже.")
        new = sum(sizes)
        if new != got:
            moved = now
        elif now - moved > STALL_SEC:
            raise VideoError("Сайт перестал отдавать видео. Попробуйте ещё раз.")
        speed = max(0, new - got) / (now - at)
        got, at = new, now
        if on_progress and got:
            await on_progress(Progress(got, total, speed))


async def _fetch(
    url: str, args: list[str], *, ext: str, total: int, need: int, timeout: float,
    on_progress: ProgressCallback | None,
) -> str:
    _require_disk(need)
    uid = uuid.uuid4().hex
    _active[uid] = need
    started = time.monotonic()
    task = asyncio.create_task(_run(
        "yt-dlp", *args, *_COMMON, *NOT_LIVE,
        "--fragment-retries", "10", "--retries", "5", "--no-part",
        "-o", str(settings.download_path / f"{uid}.%(ext)s"),
        *settings.cookie_args(), url,
        timeout=timeout,
    ))
    try:
        await _watch(task, uid, total, on_progress)
        rc, _, err = task.result()
        if rc != 0:
            logger.error("yt-dlp download failed: %s %s: %s", _for_log(url), " ".join(args), ytdlp_error(err))
            raise VideoError(_reason(err))
        # The wanted extension if there is one: a failed join leaves its parts.
        done = sorted(_files(uid), key=lambda p: (p.suffix != f".{ext}", -_size(p)))
        if not done or not _size(done[0]):
            logger.error("yt-dlp left no file: %s %s", _for_log(url), " ".join(args))
            raise VideoError("Сайт не отдал это видео.")
        size = _size(done[0])
        if size > settings.send_limit_bytes:
            raise VideoError(TOO_BIG)
        logger.info("downloaded %s: %d MB in %.0fs", _for_log(url), size >> 20, time.monotonic() - started)
        return str(done[0])
    except BaseException:
        task.cancel()   # kills yt-dlp and its ffmpeg, see _run
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task
        _remove(uid)
        raise
    finally:
        del _active[uid]


async def download(url: str, option: VideoOption, on_progress: ProgressCallback | None = None) -> str:
    """Download ``option`` of the video; returns the path of the file."""
    # The ids come from a moment ago; if the site renumbered its formats, take
    # the closest quality instead of failing.
    args = ["-f", f"{option.format}/bv*+ba/b", "--merge-output-format", "mp4"]
    if option.res:
        args += ["-S", f"res:{option.res}"]
    return await _fetch(url, args, ext="mp4", total=option.size, need=option.size * option.parts,
                        timeout=VIDEO_TIMEOUT_SEC, on_progress=on_progress)


async def download_audio(
    url: str, track: VideoOption | None = None, on_progress: ProgressCallback | None = None,
) -> str:
    """Download the sound as MP3; returns the path of the file."""
    spec, size = (f"{track.format}/ba/b", track.size) if track else ("ba/b", 0)
    args = ["-f", spec, "-x", "--audio-format", "mp3", "--audio-quality", "0"]
    # The source track and the MP3 made from it are on disk together.
    return await _fetch(url, args, ext="mp3", total=size, need=size * 2,
                        timeout=AUDIO_TIMEOUT_SEC, on_progress=on_progress)


# ── what Telegram needs to show it ─────────────────────────────────────────

async def describe(path: str) -> dict[str, int]:
    """``width``/``height``/``duration`` as displayed; {} if unreadable.

    Telegram doesn't look inside big files: without these a long video showed
    up as a square with 0:00.
    """
    rc, out, _ = await _run(
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:stream_side_data=rotation:format=duration",
        "-of", "json", path, timeout=30)
    try:
        data = json.loads(out) if rc == 0 else {}
        stream = (data.get("streams") or [{}])[0]
        meta = {"width": int(stream["width"]), "height": int(stream["height"])}
        rotation = next((d["rotation"] for d in stream.get("side_data_list") or [] if "rotation" in d), 0)
        if int(rotation) % 180:
            meta = {"width": meta["height"], "height": meta["width"]}
        if duration := round(float(data["format"].get("duration") or 0)):
            meta["duration"] = duration
        return meta
    except (KeyError, ValueError, TypeError):
        return {}


async def thumbnail(path: str, duration: int = 0) -> str | None:
    """A 320 px JPEG preview next to the video, or None."""
    out = f"{path}.jpg"
    at = min(duration / 10, 30)   # past a black first frame
    rc, _, _ = await _run(
        "ffmpeg", "-v", "error", "-y", "-ss", f"{at:.1f}", "-i", path, "-frames:v", "1",
        "-vf", "scale=w=320:h=320:force_original_aspect_ratio=decrease", "-q:v", "5", out, timeout=30)
    return out if rc == 0 and _size(Path(out)) else None
