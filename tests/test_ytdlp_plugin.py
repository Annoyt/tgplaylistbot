"""ytdlp_plugins: the VK fixes, against the real yt-dlp (no network)."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

yt_dlp = pytest.importorskip("yt_dlp")

ROOT = Path(__file__).parents[1] / "ytdlp_plugins"
PLUGIN = ROOT / "musicbot/yt_dlp_plugins/extractor/vk_fixes.py"


@pytest.fixture(scope="module")
def plugin():
    if "vk_fixes" not in sys.modules:       # defining the class replaces VKIE; once is enough
        spec = importlib.util.spec_from_file_location("vk_fixes", PLUGIN)
        module = importlib.util.module_from_spec(spec)
        sys.modules["vk_fixes"] = module
        spec.loader.exec_module(module)
    return sys.modules["vk_fixes"]


def test_ytdlp_finds_the_plugin_by_itself():
    """The folder layout is the one yt-dlp searches (the Dockerfile checks the
    same line). Without a link it prints what it loaded and stops."""
    header = subprocess.run([sys.executable, "-m", "yt_dlp", "--ignore-config", "-v", "--plugin-dirs", str(ROOT)],
                            capture_output=True, text=True, timeout=60).stderr
    assert "Extractor Plugins: musicbot (VKIE)" in header


class TestDropNullSubFields:
    def test_only_nulls_inside_subs(self, plugin):
        data = {"payload": ["0", [{"player": {"params": [{
            "subs": [{"title": None, "lang": "ru", "url": "u"}, {"title": "a.vtt", "lang": None}, "junk"], "poster": None}]}}]]}
        assert plugin.drop_null_sub_fields(data) is data
        assert data["payload"][1][0]["player"]["params"][0] == {"subs": [{"lang": "ru", "url": "u"}, {"title": "a.vtt"}], "poster": None}

    @pytest.mark.parametrize("data", [None, "x", 5, [], {}, {"subs": None}, {"subs": "x"}])
    def test_anything_else_is_untouched(self, plugin, data):
        assert plugin.drop_null_sub_fields(data) == data


PARAMS = {
    "md_title": "ОДИССЕЯ", "duration": 10358,
    "url480": "https://vkvd1.okcdn.ru/480.mp4", "url1080": "https://vkvd1.okcdn.ru/1080.mp4",
    "live_mp4": "https://vkvd1.okcdn.ru/live.mp4",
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
    monkeypatch.setattr(yt_dlp.extractor.common.InfoExtractor, "_download_webpage_handle",
                        lambda self, url_or_request, video_id, *a, **k: (body, SimpleNamespace(url="https://vk.com/al_video.php")))
    ie = yt_dlp.extractor.vk.VKIE(yt_dlp.YoutubeDL({"quiet": True}))
    assert type(ie).__name__ == "_VKFixesIE"
    info = ie.extract(url)
    assert info["title"] == "ОДИССЕЯ" and info["duration"] == 10358
    assert [s["url"] for s in info["subtitles"]["ru"]] == ["https://vk6-11.vkuser.net/s1", "https://vk6-11.vkuser.net/s2"]
    options = {f["format_id"]: f.get("downloader_options") for f in info["formats"]}
    chunked = {"http_chunk_size": 10 * 1024 * 1024}
    assert options == {"url480": chunked, "url1080": chunked, "live_mp4": None}
