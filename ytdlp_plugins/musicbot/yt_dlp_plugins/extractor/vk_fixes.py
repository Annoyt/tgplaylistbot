"""yt-dlp plugin: VK videos that download at all, and at full speed.

Loaded by every yt-dlp run in the container (the Dockerfile links this folder
into /etc/yt-dlp/plugins), so it survives yt-dlp's self-updates. It fixes three
things, the first two by replacing the built-in VK extractor with a subclass:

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
"""

import contextlib
import errno
import select
import socket
import time

from yt_dlp.extractor.vk import VKIE

CHUNK_SIZE = 10 * 1024 * 1024
VK_DOMAINS = ('vk.com', 'vk.ru', 'vkvideo.ru')
ANSWER_TIMEOUT = 2.0


def drop_null_sub_fields(node):
    """Remove null fields from every ``subs`` entry in VK's JSON, in place,
    so the extractor's own defaults apply."""
    stack = [node]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            subs = cur.get('subs')
            if isinstance(subs, list):
                cur['subs'] = [
                    {k: v for k, v in sub.items() if v is not None}
                    for sub in subs if isinstance(sub, dict)
                ]
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)
    return node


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


def prefer_answering(lookup, domains=VK_DOMAINS):
    """Wrap ``socket.getaddrinfo`` for names under ``domains``."""
    def getaddrinfo(host, *args, **kwargs):
        found = lookup(host, *args, **kwargs)
        ours = isinstance(host, str) and any(host == d or host.endswith(f'.{d}') for d in domains)
        return answering_first(found) if ours and len(found) > 1 else found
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
        return drop_null_sub_fields(super()._parse_json(*args, **kwargs))

    def _real_extract(self, url):
        info = super()._real_extract(url)
        for fmt in info.get('formats') or []:
            # url144…url2160: one MP4 file each, the throttled kind. The DASH
            # and HLS formats aren't throttled.
            if str(fmt.get('format_id', '')).startswith(('url', 'cache')):
                fmt.setdefault('downloader_options', {}).setdefault('http_chunk_size', CHUNK_SIZE)
        return info
