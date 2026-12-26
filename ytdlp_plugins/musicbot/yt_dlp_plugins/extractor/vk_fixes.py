"""yt-dlp plugin: VK videos that download at all, and at full speed.

Loaded by every yt-dlp run in the container (the Dockerfile links this folder
into /etc/yt-dlp/plugins), so it survives yt-dlp's self-updates. It fixes four
things, most of them by replacing the built-in VK extractor with a subclass:

1. Subtitles without a name. VK sends ``"title": null`` for some of them and
   the extractor does ``sub.get('title', '.srt').split('.')`` — the default
   covers a missing key, not a null one, so the whole video failed with
   "'NoneType' object has no attribute 'split'". Known upstream since spring
   2026 and still open: https://github.com/yt-dlp/yt-dlp/issues/16530
2. Throttling. VK's CDN sends the first ~30 MB of a response at full speed and
   then holds the connection at ~1.25 MB/s: a 1.2 GB video took 15 minutes.
   Every new request gets a fresh burst, so asking for the file in 10 MB
   pieces runs at ~26 MB/s (measured on the server, 2026-12-26). yt-dlp's
   YouTube extractor passes the same per-format option for the same reason.
3. An address that never answers. vk.com has six, and from the bot's server one
   of them (VK's 93.186.* range) is unreachable. yt-dlp tries them in the
   random order DNS gives and waited 20 seconds whenever that one came first.
4. Track lists nobody needs. The extractor downloads four or five DASH/HLS
   manifests per video, and now and then VK's CDN leaves one hanging for the
   whole 20 seconds. The ready-made files don't need them; one is kept because
   it has the separate sound track.
"""

import contextlib
import errno
import re
import select
import socket
import time
import urllib.parse

from yt_dlp.extractor.vk import VKIE

CHUNK_SIZE = 10 * 1024 * 1024
VK_DOMAINS = ('vk.com', 'vk.ru', 'vkvideo.ru')
ANSWER_TIMEOUT = 2.0
SOUND_MANIFEST = 'dash_sep'
MANIFEST_TIMEOUT = 5.0


def drop_null_sub_fields(params):
    """Remove null fields from the subtitles, so the extractor's own defaults
    apply (``sub.get('title', '.srt')`` returns a null that is there)."""
    if isinstance(params.get('subs'), list):
        params['subs'] = [
            {k: v for k, v in sub.items() if v is not None}
            for sub in params['subs'] if isinstance(sub, dict)
        ]


def drop_spare_manifests(params):
    """If the video has ready-made files, keep only the manifest with its sound."""
    if SOUND_MANIFEST in params and any(re.fullmatch(r'url\d+', key) for key in params):
        for key in [k for k in params if k.startswith(('hls', 'dash')) and k != SOUND_MANIFEST]:
            del params[key]


def tidy(data):
    """Apply both to every object in VK's JSON, in place: where the player's
    parameters sit depends on the page."""
    stack = [data]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            drop_null_sub_fields(cur)
            drop_spare_manifests(cur)
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return data


def answering_first(addresses, timeout=ANSWER_TIMEOUT):
    """``getaddrinfo`` results with one that accepts connections in front.

    All are tried at once and the first to answer wins, so this costs a single
    round trip. If none does in time the order stays as it was.
    """
    waiting = {}
    socks = []
    try:
        for info in addresses:
            with contextlib.suppress(OSError):   # e.g. no IPv6 here
                sock = socket.socket(*info[:3])
                socks.append(sock)
                sock.setblocking(False)
                if sock.connect_ex(info[4]) in (0, errno.EINPROGRESS):
                    waiting[sock] = info
        deadline = time.monotonic() + timeout
        while waiting and (left := deadline - time.monotonic()) > 0:
            for sock in select.select([], list(waiting), [], left)[1]:
                info = waiting.pop(sock)
                with contextlib.suppress(OSError):   # refused, unreachable…
                    sock.getpeername()
                    return [info, *(a for a in addresses if a is not info)]
        return addresses
    finally:
        for sock in socks:
            sock.close()


def is_vk(host):
    return isinstance(host, str) and any(host == d or host.endswith(f'.{d}') for d in VK_DOMAINS)


def prefer_answering(lookup):
    """Wrap ``socket.getaddrinfo`` for VK's own names."""
    def getaddrinfo(host, *args, **kwargs):
        found = lookup(host, *args, **kwargs)
        return answering_first(found) if len(found) > 1 and is_vk(host) else found
    return getaddrinfo


# yt-dlp has no hook between looking a name up and connecting. This process
# only ever runs yt-dlp, and other sites' names pass through untouched.
socket.getaddrinfo = prefer_answering(socket.getaddrinfo)


# The leading underscore keeps yt-dlp from registering it as one more
# extractor; ``plugin_name`` makes it replace VKIE.
class _VKFixesIE(VKIE, plugin_name='musicbot'):
    def _parse_json(self, *args, **kwargs):
        # Both ways in (the al_video.php payload and the embedded player's
        # params) parse their JSON here.
        return tidy(super()._parse_json(*args, **kwargs))

    def _create_request(self, *args, **kwargs):
        # Anything outside VK's own names is a manifest on its CDN, and doing
        # without it is fine.
        request = super()._create_request(*args, **kwargs)
        if not is_vk(urllib.parse.urlsplit(request.url).hostname):
            request.extensions.setdefault('timeout', MANIFEST_TIMEOUT)
        return request

    def _real_extract(self, url):
        info = super()._real_extract(url)
        for fmt in info.get('formats') or []:
            # url144…url2160: one MP4 file each, the throttled kind. The DASH
            # and HLS formats aren't throttled.
            if str(fmt.get('format_id', '')).startswith(('url', 'cache')):
                fmt.setdefault('downloader_options', {}).setdefault('http_chunk_size', CHUNK_SIZE)
        return info
