"""ytdlp_plugins: the VK fixes, against the real yt-dlp (no network)."""

import importlib.util
import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

yt_dlp = pytest.importorskip("yt_dlp")

ROOT = Path(__file__).parents[1] / "ytdlp_plugins"
PLUGIN = ROOT / "musicbot/yt_dlp_plugins/extractor/vk_fixes.py"


@pytest.fixture(scope="module")
def plugin():
    if "vk_fixes" not in sys.modules:       # defining the class replaces VKIE; once is enough
        lookup = socket.getaddrinfo         # wrapped for yt-dlp's own process, not for the test run
        spec = importlib.util.spec_from_file_location("vk_fixes", PLUGIN)
        module = importlib.util.module_from_spec(spec)
        sys.modules["vk_fixes"] = module
        spec.loader.exec_module(module)
        assert socket.getaddrinfo is not lookup
        socket.getaddrinfo = lookup
    return sys.modules["vk_fixes"]


def test_ytdlp_finds_the_plugin_by_itself():
    """The folder layout is the one yt-dlp searches (the Dockerfile checks the
    same line). Without a link it prints what it loaded and stops."""
    header = subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "-v", "--plugin-dirs", str(ROOT)],
                            capture_output=True, text=True, timeout=60).stderr
    assert "Extractor Plugins: musicbot (VKIE)" in header


class TestTidy:
    def test_only_nulls_inside_subs(self, plugin):
        data = {"payload": ["0", [{"player": {"params": [{
            "subs": [{"title": None, "lang": "ru", "url": "u"}, {"title": "a.vtt", "lang": None}, "junk"], "poster": None}]}}]]}
        assert plugin.tidy(data) is data
        assert data["payload"][1][0]["player"]["params"][0] == {"subs": [{"lang": "ru", "url": "u"}, {"title": "a.vtt"}], "poster": None}

    @pytest.mark.parametrize("data", [None, "x", 5, [], {}, {"subs": None}, {"subs": "x"}])
    def test_anything_else_is_untouched(self, plugin, data):
        assert plugin.tidy(data) == data

    @pytest.mark.parametrize("keys,kept", [
        # ready-made files: one manifest is enough, the one with the sound
        (["url240", "url1080", "hls", "hls_fmp4", "dash_sep", "dash_webm", "dash_webm_av1", "jpg"], ["url240", "url1080", "dash_sep", "jpg"]),
        (["dash_sep", "hls"], ["dash_sep", "hls"]),                      # no files: every manifest may matter
        (["url1080", "hls", "dash_webm"], ["url1080", "hls", "dash_webm"]),   # no manifest with the sound
        (["url_x", "url", "dash_sep", "hls"], ["url_x", "url", "dash_sep", "hls"]),   # not a file of some height
    ])
    def test_spare_manifests(self, plugin, keys, kept):
        params = {"player": {"params": [dict.fromkeys(keys, "https://x")]}}
        assert list(plugin.tidy(params)["player"]["params"][0]) == kept


PARAMS = {
    "md_title": "ОДИССЕЯ", "duration": 10358,
    "url480": "https://vkvd1.okcdn.ru/480.mp4", "url1080": "https://vkvd1.okcdn.ru/1080.mp4",
    "live_mp4": "https://vkvd1.okcdn.ru/live.mp4",
    "dash_sep": "https://vkvd1.okcdn.ru/sep.mpd", "dash_webm": "https://vkvd1.okcdn.ru/webm.mpd", "hls": "https://vkvd1.okcdn.ru/v.m3u8",
    # what VK really sent for the video that used to crash
    "subs": [{"url": "https://vk6-11.vkuser.net/s1", "lang": "ru", "title": None, "is_auto": False},
             {"url": "https://vk6-11.vkuser.net/s2", "lang": "ru", "title": "Full (Jaskier)", "is_auto": False}],
}
PAGES = {
    "video": ("https://vkvideo.ru/video-1_2",
              json.dumps({"payload": ["0", ["", "<div></div>", "", {"mvData": {"title": "T"}, "player": {"params": [PARAMS]}}]]})),
    "embed": ("https://vk.com/video_ext.php?oid=-1&id=2&hash=abc", f"<script>var playerParams = {json.dumps({'params': [PARAMS]})};\n</script>"),
}


@pytest.mark.parametrize("page", PAGES)
def test_video_with_unnamed_subtitles(plugin, monkeypatch, page):
    url, body = PAGES[page]
    asked = []

    def answer(self, url_or_request, video_id, *a, **k):
        request = self._create_request(url_or_request)
        asked.append((request.url.split("?")[0], request.extensions.get("timeout")))
        return ("<broken" if "okcdn" in request.url else body), SimpleNamespace(url="https://vk.com/al_video.php")
    monkeypatch.setattr(yt_dlp.extractor.common.InfoExtractor, "_download_webpage_handle", answer)
    ie = yt_dlp.extractor.vk.VKIE(yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}))
    assert type(ie).__name__ == "_VKFixesIE"
    info = ie.extract(url)
    assert info["title"] == "ОДИССЕЯ" and info["duration"] == 10358
    assert [s["url"] for s in info["subtitles"]["ru"]] == ["https://vk6-11.vkuser.net/s1", "https://vk6-11.vkuser.net/s2"]
    options = {f["format_id"]: f.get("downloader_options") for f in info["formats"]}
    chunked = {"http_chunk_size": 10 * 1024 * 1024}
    assert options == {"url480": chunked, "url1080": chunked, "live_mp4": None}      # though the manifest was unreadable
    page_url = "https://vk.com/al_video.php" if page == "video" else "https://vk.com/video_ext.php"
    assert asked == [(page_url, None), ("https://vkvd1.okcdn.ru/sep.mpd", plugin.MANIFEST_TIMEOUT)]


def test_a_timeout_set_by_ytdlp_is_kept(plugin):
    ie = yt_dlp.extractor.vk.VKIE(yt_dlp.YoutubeDL({"quiet": True}))
    assert ie._create_request("https://vkvd1.okcdn.ru/x", extensions={"timeout": 60.0}).extensions["timeout"] == 60.0


# ── an address that never answers ──────────────────────────────────────────

def address(sock_or_addr):
    addr = sock_or_addr if isinstance(sock_or_addr, tuple) else sock_or_addr.getsockname()
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", addr)


@pytest.fixture
def network():
    """Local stand-ins: a server that answers, one that doesn't, a closed port."""
    socks = []

    def listener(backlog):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(backlog)
        socks.append(s)
        return s
    alive, silent, closed = listener(5), listener(0), listener(1)
    for _ in range(3):                      # a full queue: Linux drops further connection attempts
        filler = socket.socket()
        filler.setblocking(False)
        filler.connect_ex(silent.getsockname())
        socks.append(filler)
    gone = address(closed)
    closed.close()
    time.sleep(0.05)
    yield SimpleNamespace(alive=address(alive), silent=address(silent), closed=gone)
    for s in socks:
        s.close()


class TestAnsweringFirst:
    def test_a_silent_address_goes_after_one_that_answers(self, plugin, network):
        started = time.monotonic()
        got = plugin.answering_first([network.silent, network.closed, network.alive])
        assert got == [network.alive, network.silent, network.closed]       # nothing is dropped
        assert time.monotonic() - started < 1                               # and nobody waited for the silent one

    def test_order_is_kept_when_nobody_answers(self, plugin, network):
        started = time.monotonic()
        assert plugin.answering_first([network.silent, network.closed], timeout=0.2) == [network.silent, network.closed]
        assert 0.15 < time.monotonic() - started < 1

    def test_all_refused_returns_at_once(self, plugin, network):
        started = time.monotonic()
        assert plugin.answering_first([network.closed, network.closed], timeout=5) == [network.closed] * 2
        assert time.monotonic() - started < 1

    def test_unusable_addresses_are_skipped(self, plugin, network):
        unknown = (12345, socket.SOCK_STREAM, 6, "", ("::1", 1, 0, 0))
        assert plugin.answering_first([unknown, network.alive]) == [network.alive, unknown]

    def test_sockets_are_closed(self, plugin, network, monkeypatch):
        opened = []
        real = socket.socket

        def spy(*args):
            opened.append(real(*args))
            return opened[-1]
        monkeypatch.setattr(plugin.socket, "socket", spy)
        plugin.answering_first([network.silent, network.alive])
        assert len(opened) == 2 and all(s.fileno() == -1 for s in opened)


class TestPreferAnswering:
    @pytest.mark.parametrize("host,checked", [
        ("vk.com", True), ("api.vk.com", True), ("vkvideo.ru", True), ("m.vk.ru", True),
        ("notvk.com", False), ("vk.com.evil.org", False), ("youtube.com", False), (b"vk.com", False), (None, False),
    ])
    def test_only_vk_names(self, plugin, monkeypatch, host, checked):
        monkeypatch.setattr(plugin, "answering_first", lambda found: ["checked"])
        lookup = plugin.prefer_answering(lambda h, port, family=0: [h, port, family])
        assert lookup(host, 443, family=2) == (["checked"] if checked else [host, 443, 2])

    def test_a_single_address_needs_no_check(self, plugin, monkeypatch):
        monkeypatch.setattr(plugin, "answering_first", lambda found: pytest.fail("nothing to choose from"))
        assert plugin.prefer_answering(lambda *a: ["only"])("vk.com", 443) == ["only"]


def test_ytdlp_connects_through_the_wrapped_lookup(plugin, monkeypatch, network):
    """yt-dlp must look names up through ``socket`` when it connects, or the fix does nothing."""
    from yt_dlp.networking._helper import create_connection
    monkeypatch.setattr(socket, "getaddrinfo", plugin.prefer_answering(lambda *a, **k: [network.silent, network.alive]))
    started = time.monotonic()
    with create_connection(("vk.com", 443), timeout=5) as conn:
        assert conn.getpeername() == network.alive[4]
    assert time.monotonic() - started < 1
