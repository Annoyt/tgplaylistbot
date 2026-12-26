"""YouTube search and download via yt-dlp."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import signal
import sys
import time
import uuid
import weakref
from pathlib import Path

from app.db.models import TrackInfo
from config import settings

logger = logging.getLogger(__name__)

# Realistic desktop browser UA. Instagram's web extractor serves blocked/login
# pages to non-browser agents, so we mimic Chrome alongside the cookies.
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


# Live streams never end, and --max-filesize is checked per HTTP response, not
# across HLS/DASH fragments: a 24/7 "lofi radio" result filled the disk forever.
NOT_LIVE = ["--match-filter", "!is_live", "--no-progress"]
AUDIO_TIMEOUT_SEC = 15 * 60
VIDEO_TIMEOUT_SEC = 60 * 60   # up to 2 GB through the local Bot API


def ytdlp_error(stderr: bytes, limit: int = 300) -> str:
    """The actual ``ERROR:`` lines from yt-dlp stderr, for logging.

    A plain ``stderr[-500:]`` tail often showed only the end of a long URL and
    hid the reason. Each line is clipped so huge URLs can't drown it.
    """
    lines = stderr.decode(errors="replace").strip().splitlines()
    errors = [ln for ln in lines if ln.startswith("ERROR:")] or lines[-3:]
    return " | ".join(ln if len(ln) <= limit else ln[:limit] + "…" for ln in errors)


async def ytdlp_version() -> str:
    _, out, _ = await _run("yt-dlp", "--version", timeout=30)
    return out.decode().strip() or "?"


def _kill(proc) -> None:
    """Kill the process and its children (yt-dlp spawns ffmpeg)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)   # own session, see _run
    except (AttributeError, TypeError, ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass


async def _run(*cmd: str, timeout: float = 300) -> tuple[int, bytes, bytes]:
    """Run a command with a timeout; on timeout or cancellation kill it all."""
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        _kill(proc)
        await proc.wait()
        return -1, b"", b"timed out"
    except asyncio.CancelledError:
        _kill(proc)   # the handler went away; don't leave yt-dlp downloading
        raise
    return proc.returncode, out, err


# One lock per event loop: an asyncio.Lock binds to the loop it first waits
# on, so a single module-level lock breaks when used from another loop.
_update_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


async def update_ytdlp() -> tuple[str, str] | None:
    """Upgrade yt-dlp if a newer release exists (one upgrade at a time)."""
    lock = _update_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
    async with lock:
        return await _update_ytdlp()


def _heal_current(root: Path, current: Path) -> None:
    """Repoint a dangling ``current`` at the newest venv that has yt-dlp.

    ``current.exists()`` is False for a dangling link, so without this the
    updater gave up forever and every yt-dlp call failed until a redeploy.
    """
    if not current.is_symlink() or current.exists():
        return
    venvs = sorted((d for d in root.iterdir() if (d / "bin" / "yt-dlp").exists()),
                   key=lambda d: d.stat().st_mtime, reverse=True)
    if venvs:
        tmp = root / "current.heal"
        tmp.unlink(missing_ok=True)
        tmp.symlink_to(venvs[0].name)
        os.replace(tmp, current)
        logger.warning("yt-dlp: 'current' was dangling, repointed at %s", venvs[0].name)


async def _update_ytdlp() -> tuple[str, str] | None:
    """Upgrade yt-dlp if a newer release exists. Returns (old, new) or None.

    An in-place ``pip install -U`` deletes the yt-dlp entrypoint for a few
    seconds, failing any download started meanwhile. So the new version goes
    into a fresh venv and ``current`` is atomically repointed at it. The
    replaced venv is kept until the next upgrade, since a running yt-dlp may
    still import from it. Skipped when no yt-dlp dir is configured (local dev).
    """
    if not settings.ytdlp_dir:
        return None
    root = Path(settings.ytdlp_dir)
    current = root / "current"
    if root.is_dir():
        _heal_current(root, current)
    if not current.exists():
        return None

    spec = ["--pre"] if settings.ytdlp_channel == "nightly" else []  # nightlies are PyPI pre-releases
    spec.append("yt-dlp[default]")
    pip_flags = ["--no-cache-dir", "--disable-pip-version-check", "--quiet"]

    # Cheap check first: would pip upgrade yt-dlp itself in the live venv?
    rc, out, err = await _run(
        str(current / "bin" / "pip"), "install", "-U", "--dry-run", "--report", "-",
        *pip_flags, *spec,
    )
    if rc != 0:
        logger.warning("yt-dlp update check failed: %s", err.decode(errors="replace")[-300:])
        return None
    planned = json.loads(out or b"{}").get("install", [])
    if not any(p["metadata"]["name"].lower().replace("_", "-") == "yt-dlp" for p in planned):
        logger.info("yt-dlp is up to date (%s)", await ytdlp_version())
        return None

    old = await ytdlp_version()
    new_venv = root / f"v{int(time.time())}"
    rc, out, err = await _run(sys.executable, "-m", "venv", str(new_venv))
    if rc == 0:
        rc, out, err = await _run(str(new_venv / "bin" / "pip"), "install", *pip_flags, *spec)
    if rc == 0:
        rc, out, err = await _run(str(new_venv / "bin" / "yt-dlp"), "--version", timeout=60)
    if rc != 0:
        logger.warning("yt-dlp update failed: %s", err.decode(errors="replace")[-300:])
        shutil.rmtree(new_venv, ignore_errors=True)
        return None
    new = out.decode().strip()

    previous = current.resolve()
    tmp = root / "current.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(new_venv.name)
    os.replace(tmp, current)  # atomic: a download sees the old or the new, never neither

    stale = [d for d in root.iterdir()   # keep only the new venv and the one just replaced
             if d.is_dir() and not d.is_symlink() and d not in (new_venv, previous)]
    for d in stale:
        await asyncio.to_thread(shutil.rmtree, d, ignore_errors=True)
    logger.info("⬆️ yt-dlp updated: %s → %s", old, new)
    return old, new


async def search(query: str, count: int = 30) -> list[TrackInfo]:
    """Search YouTube for audio tracks."""
    cmd = [
        "yt-dlp",
        f"ytsearch{count}:{query}",
        "--dump-json",
        "--flat-playlist",
        "--no-download",
        "--quiet",
    ]
    _, stdout, _ = await _run(*cmd, timeout=60)

    tracks: list[TrackInfo] = []
    for line in stdout.decode().strip().split("\n"):
        if not line:
            continue
        try:
            data = json.loads(line)
            duration = int(data.get("duration") or 0)
            tracks.append(
                TrackInfo(
                    title=data.get("title", "Unknown"),
                    artist=data.get("uploader", data.get("channel", "Unknown")),
                    duration=duration,
                    source="youtube",
                    source_id=data.get("id", data.get("url", "")),
                    # We download the best audio (opus format 251, ~160k). Show
                    # that as a realistic estimate — flat-playlist search carries
                    # no per-track bitrate, and probing each is slow/rate-limited.
                    bitrate=160,
                    filesize=0,
                )
            )
        except (json.JSONDecodeError, KeyError):
            continue
    return tracks


async def download(
    track: TrackInfo,
    quality: str = "mp3_320",
    download_dir: Path | None = None,
) -> str | None:
    """Download audio from YouTube. Returns path to file or None."""
    dl_dir = download_dir or settings.download_path
    dl_dir.mkdir(parents=True, exist_ok=True)

    url = f"https://www.youtube.com/watch?v={track.source_id}"
    uid = uuid.uuid4().hex
    output_template = str(dl_dir / f"{uid}.%(ext)s")

    if quality == "flac":
        cmd = [
            "yt-dlp",
            "-x",
            "--audio-format", "flac",
            "--audio-quality", "0",
            "--user-agent", BROWSER_UA,
            "--extractor-args", "youtube:player_client=default,android_vr",
            "-4",
            "-o", output_template,
            "--max-filesize", f"{settings.max_file_size_mb}m",
            *NOT_LIVE,
            url,
        ]
    else:
        cmd = [
            "yt-dlp",
            "-x",
            "--audio-format", "mp3",
            "--audio-quality", "0",
            "--postprocessor-args", "ffmpeg:-b:a 320k",
            "--user-agent", BROWSER_UA,
            "--extractor-args", "youtube:player_client=default,android_vr",
            "-4",
            "-o", output_template,
            "--max-filesize", f"{settings.max_file_size_mb}m",
            *NOT_LIVE,
            url,
        ]

    rc, _, stderr = await _run(*cmd, timeout=AUDIO_TIMEOUT_SEC)
    if rc != 0:
        logger.error("yt-dlp download failed: %s", ytdlp_error(stderr))
        return None

    ext = "flac" if quality == "flac" else "mp3"
    out_file = dl_dir / f"{uid}.{ext}"
    if out_file.exists() and out_file.stat().st_size > 0:
        return str(out_file)
    return None
