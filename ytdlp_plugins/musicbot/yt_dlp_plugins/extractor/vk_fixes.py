"""yt-dlp plugin: VK videos that download at all, and at full speed.

Loaded by every yt-dlp run in the container (the Dockerfile links this folder
into /etc/yt-dlp/plugins), so it survives yt-dlp's self-updates. It replaces
the built-in VK extractor with a subclass that fixes two things:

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
"""

from yt_dlp.extractor.vk import VKIE

CHUNK_SIZE = 10 * 1024 * 1024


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
