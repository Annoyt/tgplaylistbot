"""services/video.py: what a link offers, and downloading it safely."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from services import video as v

MB = 1024 * 1024


# ── links ──────────────────────────────────────────────────────────────────

class TestNormalizeUrl:
    @pytest.mark.parametrize("url,expected", [
        ("https://vk.com/video-1_2", "https://vkvideo.ru/video-1_2"),
        ("https://vk.ru/video-1_2", "https://vkvideo.ru/video-1_2"),
        ("https://m.vkvideo.ru/video-1_2?t=1m", "https://vkvideo.ru/video-1_2"),
        ("https://vkvideo.ru/playlist/-1_5/video-1_2", "https://vkvideo.ru/video-1_2"),
        ("https://vk.com/videos-77521?z=video-77521_162222515%2Fclub77521", "https://vkvideo.ru/video-77521_162222515"),
        ("https://vk.com/feed?z=video1_2%2Fbb50cacd3177146d7a", "https://vkvideo.ru/video1_2"),
        ("https://vk.com/clips-74006511?z=clip-74006511_456247211", "https://vkvideo.ru/clip-74006511_456247211"),
        # the access key of a video shared by link must survive
        ("https://vk.com/video-1_2?list=ln-cBjJ7S4jYYx3ADnmDT", "https://vkvideo.ru/video-1_2?list=ln-cBjJ7S4jYYx3ADnmDT"),
        ("https://vk.com/video-1_2?list=cca524a0f0d5557e16", "https://vkvideo.ru/video-1_2?list=cca524a0f0d5557e16"),
        ("https://vk.ru/wall-1_2", "https://vk.com/wall-1_2"),            # wall posts are known on vk.com only
        ("https://m.vk.ru/wall-1_2", "https://vk.com/wall-1_2"),
        ("https://VK.RU/wall-1_2", "https://vk.com/wall-1_2"),
    ])
    def test_vk_forms(self, url, expected):
        assert v.normalize_url(url) == expected

    @pytest.mark.parametrize("url", [
        "https://vk.com/video_ext.php?oid=-77521&id=162222515&hash=87b0",   # embeds carry their own key
        "https://live.vkvideo.ru/lebwa/record/33a4e4ce",
        "https://www.youtube.com/watch?v=abc",
        "https://notvk.com/video-1_2",
        "https://example.com/?u=vk.com/video-1_2",
    ])
    def test_left_alone(self, url):
        assert v.normalize_url(url) == url

    def test_log_form_hides_the_fragment(self):
        assert v._for_log("https://a/b?c=1#access_token=SECRET") == "https://a/b?c=1"
        assert len(v._for_log("https://a/" + "x" * 500)) == 200


class TestReason:
    @pytest.mark.parametrize("stderr,part", [
        ("ERROR: Unsupported URL: https://www.threads.com/x", "скачивать не умеет"),
        ("ERROR: [vk] Access restricted", "Видео закрыто"),
        ("ERROR: [vk] Video source unavailable", "удалено или недоступно"),
        ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", "Видео закрыто"),
        ("ERROR: [youtube] x: Sign in to confirm you’re not a bot", "не от робота"),
        ("ERROR: [youtube] x: The uploader has not made this video available in your country", "для страны"),
        ("ERROR: [twitter] 1: No video could be found in this tweet", v.NOTHING_FOUND),
        ("ERROR: [Instagram] x: There is no video in this post", v.NOTHING_FOUND),
        ("ERROR: [TikTok] 7: Your IP address is blocked from accessing this post", "не пускает сервер"),
        ("ERROR: [youtube] x: This live event will begin in 2 hours.", v.LIVE),
        ("ERROR: [x] This video is DRM protected", "защищено"),
        ("ERROR: unable to download video data: HTTP Error 403: Forbidden", "временно ограничил"),
        ("ERROR: [generic] Unable to download webpage: HTTP Error 404: Not Found", "удалено или недоступно"),
        ("ERROR: [x] Unable to download webpage: The read operation timed out", "не отвечает"),
        ("timed out", "не отвечает"),
        ("ERROR: something new", "Сайт не отдал это видео."),
    ])
    def test_messages(self, stderr, part):
        assert part in v._reason(stderr.encode())


# ── choosing qualities ─────────────────────────────────────────────────────

def fmt(fid, res=None, *, vcodec="h264", acodec="aac", **kw):
    """A format as in ``yt-dlp -J``; ``res`` is (width, height) or a height."""
    w, h = res if isinstance(res, tuple) else (None, res)
    return {"format_id": fid, "width": w, "height": h, "vcodec": vcodec, "acodec": acodec,
            "protocol": "https", "url": f"https://cdn/{fid}", **kw}


# Sorted worst to best, as yt-dlp prints them for a VK video.
VK = [
    fmt("dash-a1", vcodec="none", acodec="mp4a", tbr=36),
    fmt("dash-a2", vcodec="none", acodec="opus", tbr=192),
    fmt("hls-a", vcodec="none", acodec=None, protocol="m3u8_native"),
    fmt("url240", 240, vcodec=None, acodec=None),
    fmt("dash-360", (640, 320), acodec="none", tbr=600),
    fmt("url360", 360, vcodec=None, acodec=None),
    fmt("url480", 480, vcodec=None, acodec=None),
    fmt("url720", 720, vcodec=None, acodec=None),
    fmt("dash-1080", (1920, 960), acodec="none", tbr=5000),
    fmt("url1080", 1080, vcodec=None, acodec=None),
]


class TestPickQualities:
    def ids(self, formats):
        return ["+".join(f["format_id"] for f in parts) for parts in v._pick_qualities(formats)]

    def test_vk_takes_the_ready_made_files(self):
        assert self.ids(VK) == ["url1080", "url720", "url480", "url360", "url240"]

    def test_video_only_gets_the_best_audio(self):
        formats = [fmt("139", vcodec="none"), fmt("140", vcodec="none"),
                   fmt("134", (640, 360), acodec="none"), fmt("137", (1920, 1080), acodec="none")]
        assert self.ids(formats) == ["137+140", "134+140"]

    def test_vertical_video_counts_by_its_shorter_side(self):
        assert [v._res(f) for f in (fmt("a", (720, 1280)), fmt("b", (1920, 1080)), fmt("c", 480), fmt("d"))] == [720, 1080, 480, 0]

    def test_silent_video_without_audio_tracks(self):
        assert self.ids([fmt("v", 720, acodec="none")]) == ["v"]

    def test_images_and_protected_formats_are_skipped(self):
        assert self.ids([fmt("sb0", (48, 27), vcodec="none", acodec="none"), fmt("drm", 1080, has_drm=True),
                         {"url": "x"}, fmt("ok", 480)]) == ["ok"]
        assert self.ids([fmt("ok", 480), fmt("sound", vcodec="none")]) == ["ok"]      # sound may be listed last

    def test_unknown_resolution_is_offered_last(self):
        assert self.ids([fmt("src"), fmt("hd", 720)]) == ["hd", "src"]
        assert self.ids([fmt("only")]) == ["only"]

    def test_audio_prefers_a_known_codec(self):
        assert [f["format_id"] for f in v._audio_tracks(VK)] == ["dash-a1", "dash-a2"]
        assert [f["format_id"] for f in v._audio_tracks([VK[2]])] == ["hls-a"]

    @pytest.mark.parametrize("res,step", [(0, 144), (144, 144), (145, 240), (960, 1080), (1080, 1080), (1440, 1440), (4320, 4320)])
    def test_steps(self, res, step):
        assert v._step(res) == step


class TestShortlist:
    def opts(self, *sizes):
        return [v.VideoOption(1000 - i, str(i), s) for i, s in enumerate(sizes)]

    def test_three_at_most(self):
        assert [o.format for o in v._shortlist(self.opts(900 * MB, 500 * MB, 200 * MB, 100 * MB))] == ["0", "1", "2"]

    def test_stops_after_a_light_one(self):
        assert [o.format for o in v._shortlist(self.opts(19 * MB, 9 * MB))] == ["0"]
        assert [o.format for o in v._shortlist(self.opts(40 * MB, 25 * MB, 5 * MB))] == ["0", "1"]
        assert [o.format for o in v._shortlist(self.opts(40 * MB, 25 * MB + 1, 5 * MB))] == ["0", "1", "2"]

    def test_unknown_sizes_are_not_light(self):
        assert len(v._shortlist(self.opts(0, 0, 0, 0))) == 3

    def test_empty(self):
        assert v._shortlist([]) == ()


def client_for(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def cdn(sizes, seen=None):
    """Answers a 1-byte request like VK's CDN; ``sizes`` by format id."""
    def handler(request):
        if seen is not None:
            seen.append((request.url.path, request.headers.get("range"), request.headers.get("referer")))
        size = sizes.get(request.url.path.strip("/"))
        if size is None:
            return httpx.Response(404)
        return httpx.Response(206, headers={"content-range": f"bytes 0-0/{size}"}, content=b"x")
    return handler


class TestRemoteSize:
    async def size(self, response, **kw):
        async with client_for(lambda r: response) as c:
            return await v._remote_size(c, fmt("f", 720, **kw))

    async def test_range_answer(self):
        assert await self.size(httpx.Response(206, headers={"content-range": "bytes 0-0/1205223491"}, content=b"x")) == 1205223491

    async def test_server_without_ranges(self):
        assert await self.size(httpx.Response(200, headers={"content-length": "4096"}, content=b"x" * 4096)) == 4096

    @pytest.mark.parametrize("response", [
        httpx.Response(403), httpx.Response(206, headers={"content-range": "bytes 0-0/*"}, content=b"x"), httpx.Response(206, content=b"x"),
    ])
    async def test_unknown(self, response):
        assert await self.size(response) == 0

    async def test_only_plain_files_are_asked(self):
        async with client_for(lambda r: pytest.fail("no request expected")) as c:
            assert await v._remote_size(c, fmt("f", 720, protocol="m3u8_native")) == 0
            assert await v._remote_size(c, fmt("f", 720, fragments=[{}])) == 0
            assert await v._remote_size(c, fmt("f", 720, protocol=None)) == 0

    async def test_network_error(self):
        def down(request):
            raise httpx.ConnectTimeout("no route")
        async with client_for(down) as c:
            assert await v._remote_size(c, fmt("f", 720)) == 0

    async def test_sends_the_formats_headers_and_one_byte_range(self):
        seen = []
        async with client_for(cdn({"f": 5}, seen)) as c:
            assert await v._remote_size(c, fmt("f", 720, http_headers={"Referer": "https://vk.com/"})) == 5
        assert seen == [("/f", "bytes=0-0", "https://vk.com/")]


async def test_sizes_are_asked_from_the_address_the_links_are_signed_for(monkeypatch):
    """VK binds links to the IPv4 address yt-dlp used (-4); over IPv6 it refuses."""
    made = {}
    real = httpx.AsyncClient

    def transport(**kw):
        made["transport"] = kw
        return httpx.MockTransport(cdn({"f": 5 * MB}))

    def client(**kw):
        made["client"] = {k: val for k, val in kw.items() if k != "transport"}
        return real(**kw)
    monkeypatch.setattr(v.httpx, "AsyncHTTPTransport", transport)
    monkeypatch.setattr(v.httpx, "AsyncClient", client)
    assert await v._sizes([[fmt("f", 720)]], 0, None) == [5 * MB]
    assert made == {"transport": {"local_address": "0.0.0.0", "retries": 1},
                    "client": {"timeout": v.SIZE_TIMEOUT_SEC, "follow_redirects": True}}


# ── probe ──────────────────────────────────────────────────────────────────

@pytest.fixture
def ytdlp(monkeypatch, tmp_settings):
    """``ytdlp(data)`` makes ``yt-dlp -J`` answer with it; records commands."""
    calls = []

    def answer(data=None, rc=0, err=b"", raw=None):
        async def run(*cmd, timeout):
            calls.append((cmd, timeout))
            return rc, raw if raw is not None else json.dumps(data).encode(), err
        monkeypatch.setattr(v, "_run", run)
        return calls
    monkeypatch.setattr(tmp_settings, "telegram_api_base_url", "http://local")   # 2 GB sends
    return answer


class TestProbe:
    async def test_vk_menu_has_exact_sizes_and_only_what_fits(self, ytdlp):
        calls = ytdlp({"title": " Фильм ", "duration": 100, "uploader": "Канал", "formats": VK})
        sizes = {"url1080": 3780 * MB, "url720": 1600 * MB, "url480": 892 * MB, "url360": 560 * MB, "url240": 300 * MB}
        async with client_for(cdn(sizes)) as c:
            info = await v.probe("https://vkvideo.ru/video-1_2", client=c)
        assert (info.title, info.duration, info.uploader, info.note) == ("Фильм", 100, "Канал", "")
        assert [(o.res, o.format, o.size, o.parts) for o in info.options] == [
            (720, "url720", 1600 * MB, 1), (480, "url480", 892 * MB, 1), (360, "url360", 560 * MB, 1)]
        assert info.audio == v.VideoOption(0, "dash-a2", 192 * 125 * 100)
        (cmd, timeout), = calls
        assert cmd == ("yt-dlp", "-J", "--no-warnings", "--no-playlist", "--playlist-items", "1",
                       "--user-agent", v.BROWSER_UA, "--extractor-args", "youtube:player_client=default,android_vr",
                       "-4", "https://vkvideo.ru/video-1_2")
        assert timeout == v.PROBE_TIMEOUT_SEC

    async def test_reported_sizes_need_no_requests(self, ytdlp):
        ytdlp({"title": "T", "duration": 10, "formats": [
            fmt("140", vcodec="none", filesize=3 * MB), fmt("137", (1920, 1080), acodec="none", filesize_approx=90 * MB)]})
        async with client_for(lambda r: pytest.fail("no request expected")) as c:
            info = await v.probe("https://y", client=c)
        assert info.options == (v.VideoOption(1080, "137+140", 93 * MB, 2),)

    async def test_one_unknown_part_makes_the_sum_unknown(self, ytdlp):
        ytdlp({"title": "T", "formats": [fmt("a", vcodec="none"), fmt("b", 720, acodec="none", filesize=5)]})
        async with client_for(cdn({})) as c:
            assert (await v.probe("https://y", client=c)).options[0].size == 0

    async def test_everything_too_big(self, ytdlp):
        ytdlp({"title": "T", "formats": VK})
        async with client_for(cdn(dict.fromkeys(("url1080", "url720", "url480", "url360", "url240"), 2001 * MB))) as c:
            info = await v.probe("https://y", client=c)
        assert info.options == () and info.note == v.TOO_BIG and info.audio

    async def test_exactly_the_limit_fits(self, ytdlp):
        ytdlp({"title": "T", "formats": [fmt("a", 720, filesize=2000 * MB)]})
        assert len((await v.probe("https://y")).options) == 1

    async def test_cloud_limit_has_its_own_note(self, ytdlp, tmp_settings, monkeypatch):
        monkeypatch.setattr(tmp_settings, "telegram_api_base_url", "")
        ytdlp({"title": "T", "formats": [fmt("a", 720, filesize=51 * MB)]})
        info = await v.probe("https://y")
        assert info.options == () and "слишком большое" in info.note

    async def test_sound_only(self, ytdlp):
        ytdlp({"title": "T", "channel": "C", "formats": [fmt("mp3", vcodec="none", filesize=7)]})
        info = await v.probe("https://soundcloud.com/x")
        assert info.options == () and info.audio == v.VideoOption(0, "mp3", 7) and info.uploader == "C" and info.note == ""

    async def test_no_separate_audio(self, ytdlp):
        ytdlp({"title": None, "formats": [fmt("a", 720, filesize=1)]})
        info = await v.probe("https://y")
        assert info.audio is None and info.title == "Видео"

    async def test_first_video_of_a_post(self, ytdlp):
        ytdlp({"_type": "playlist", "entries": [None, {"title": "Second", "formats": [fmt("a", 720, filesize=1)]}]})
        assert (await v.probe("https://y")).title == "Second"

    @pytest.mark.parametrize("data", [
        {"_type": "playlist", "entries": []}, {"_type": "playlist"}, {"title": "T", "formats": []}, {"title": "T"}, None,
        {"title": "T", "formats": [fmt("sb", (48, 27), vcodec="none", acodec="none")]},
    ])
    async def test_nothing_to_offer(self, ytdlp, data):
        ytdlp(data)
        with pytest.raises(v.VideoError, match=v.NOTHING_FOUND):
            await v.probe("https://y")

    async def test_garbage_output(self, ytdlp):
        ytdlp(raw=b"not json")
        with pytest.raises(v.VideoError, match=v.NOTHING_FOUND):
            await v.probe("https://y")

    @pytest.mark.parametrize("extra", [{"is_live": True}, {"live_status": "is_live"}, {"live_status": "is_upcoming"}])
    async def test_live(self, ytdlp, extra):
        ytdlp({"title": "T", "formats": [fmt("a", 720)], **extra})
        with pytest.raises(v.VideoError, match="прямой эфир"):
            await v.probe("https://y")

    async def test_cookies_are_passed(self, ytdlp, tmp_settings):
        tmp_settings.cookies_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_settings.cookies_path.write_text("x")
        calls = ytdlp({"title": "T", "formats": [fmt("a", 720, filesize=1)]})
        await v.probe("https://y")
        assert calls[0][0][-3:] == ("--cookies", str(tmp_settings.cookies_path), "https://y")

    async def test_outcome_is_logged(self, ytdlp, caplog, monkeypatch):
        clock = iter([100.0, 102.5])
        monkeypatch.setattr(v.time, "monotonic", lambda: next(clock))
        ytdlp({"title": "T", "duration": 61, "formats": [fmt("a", 480, filesize=30 * MB), fmt("b", 720, filesize=1500 * MB)]})
        with caplog.at_level("INFO", logger="services.video"):
            await v.probe("https://vkvideo.ru/video-1_2")
        assert caplog.messages == ["link probe: https://vkvideo.ru/video-1_2: 61s, 720p 1500MB, 480p 30MB, took 2.5s"]

    async def test_nothing_found_is_logged(self, ytdlp, caplog):
        ytdlp({"_type": "playlist", "entries": []})
        with pytest.raises(v.VideoError):
            await v.probe("https://y/#secret")
        assert caplog.messages == ["link probe found no video: https://y/"]

    async def test_sound_only_log(self, ytdlp, caplog):
        ytdlp({"title": "T", "formats": [fmt("mp3", vcodec="none", filesize=7)]})
        with caplog.at_level("INFO", logger="services.video"):
            info = await v.probe("https://y")
        assert ": 0s, no video to offer, took " in caplog.messages[0] and info.duration == 0 and info.uploader == ""

    async def test_failure_tells_the_reason_and_logs_the_link(self, ytdlp, caplog):
        ytdlp(rc=1, raw=b"", err=b"ERROR: [vk] Access restricted")
        with pytest.raises(v.VideoError, match="Видео закрыто"):
            await v.probe("https://vkvideo.ru/video-1_2")
        assert "https://vkvideo.ru/video-1_2: ERROR: [vk] Access restricted" in caplog.text


# ── downloading ────────────────────────────────────────────────────────────

@pytest.fixture
def disk(monkeypatch, tmp_settings):
    """Roomy fake disk and a fast poll; ``disk.free`` can be changed."""
    class Disk:
        free = 10_000 * MB
    monkeypatch.setattr(v, "_free", lambda: Disk.free)
    monkeypatch.setattr(v, "POLL_SEC", 0.01)
    monkeypatch.setattr(tmp_settings, "telegram_api_base_url", "http://local")
    assert v._active == {}
    yield Disk
    assert v._active == {}, "a finished download must free its reservation"


@pytest.fixture
def fake_ytdlp(monkeypatch):
    """Acts like yt-dlp: writes the given files step by step, then exits."""
    calls = []

    def install(*writes, rc=0, err=b"", hold=0.03, forever=False):
        async def run(*cmd, timeout):
            calls.append((cmd, timeout))
            template = cmd[cmd.index("-o") + 1]
            for ext, size in writes:
                path = Path(template.replace("%(ext)s", ext))
                if size is None:
                    path.unlink()
                else:
                    path.write_bytes(b"x" * size)
                await asyncio.sleep(hold)
            if forever:
                await asyncio.sleep(30)
            return rc, b"", err
        monkeypatch.setattr(v, "_run", run)
        return calls
    return install


def left_files():
    return [p.name for p in v.settings.download_path.iterdir()]


OPTION = v.VideoOption(1080, "url1080", 1000)


class TestDownload:
    async def test_file_and_command(self, disk, fake_ytdlp):
        calls = fake_ytdlp(("mp4", 1000))
        path = Path(await v.download("https://vkvideo.ru/video-1_2", OPTION))
        assert path.read_bytes() == b"x" * 1000 and path.parent == v.settings.download_path
        (cmd, timeout), = calls
        assert cmd == (
            "yt-dlp", "-f", "url1080/bv*+ba/b", "--merge-output-format", "mp4", "-S", "res:1080",
            "--no-playlist", "--playlist-items", "1", "--user-agent", v.BROWSER_UA,
            "--extractor-args", "youtube:player_client=default,android_vr", "-4",
            "--match-filter", "!is_live", "--no-progress",
            "--fragment-retries", "10", "--retries", "5", "--no-part",
            "-o", str(path.with_suffix(".%(ext)s")), "https://vkvideo.ru/video-1_2")
        assert timeout == v.VIDEO_TIMEOUT_SEC

    async def test_unknown_resolution_has_no_sort(self, disk, fake_ytdlp):
        calls = fake_ytdlp(("webm", 5))
        assert (await v.download("https://x", v.VideoOption(0, "0"))).endswith(".webm")
        assert "-S" not in calls[0][0]

    async def test_mp3(self, disk, fake_ytdlp):
        calls = fake_ytdlp(("m4a", 500), ("mp3", 400), ("m4a", None))
        path = await v.download_audio("https://x", v.VideoOption(0, "dash-a2", 500))
        assert path.endswith(".mp3")
        assert calls[0][0][1:8] == ("-f", "dash-a2/ba/b", "-x", "--audio-format", "mp3", "--audio-quality", "0")
        assert calls[0][1] == v.AUDIO_TIMEOUT_SEC

    async def test_wanted_file_wins_over_a_bigger_leftover(self, disk, fake_ytdlp):
        fake_ytdlp(("m4a", 900), ("mp3", 400))
        assert (await v.download_audio("https://x")).endswith(".mp3")
        fake_ytdlp(("webm", 900), ("mp4", 400))
        assert (await v.download("https://x", OPTION)).endswith(".mp4")

    async def test_biggest_file_when_the_wanted_kind_is_missing(self, disk, fake_ytdlp):
        fake_ytdlp(("webm", 900), ("f140.m4a", 100))
        assert (await v.download("https://x", OPTION)).endswith(".webm")

    async def test_success_is_logged_with_size_and_time(self, disk, fake_ytdlp, caplog, monkeypatch):
        fake_ytdlp(("mp4", 3 * MB))
        monkeypatch.setattr(v, "_watch", lambda task, *a: asyncio.wait({task}))
        clock = iter([100.0, 139.4])
        monkeypatch.setattr(v.time, "monotonic", lambda: next(clock))
        with caplog.at_level("INFO", logger="services.video"):
            await v.download("https://vkvideo.ru/video-1_2#t", OPTION)
        assert caplog.messages == ["downloaded https://vkvideo.ru/video-1_2: 3 MB in 39s"]

    async def test_parallel_downloads_do_not_mix(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 700))
        a, b = await asyncio.gather(v.download("https://x", OPTION), v.download("https://y", OPTION))
        assert a != b and Path(a).stat().st_size == Path(b).stat().st_size == 700

    async def test_mp3_progress(self, disk, fake_ytdlp):
        fake_ytdlp(("m4a", 500), hold=0.05)
        seen = []

        async def on_progress(p):
            seen.append((p.got, p.total))
        await v.download_audio("https://x", v.VideoOption(0, "a", 500), on_progress)
        assert (500, 500) in seen

    async def test_mp3_without_a_separate_track(self, disk, fake_ytdlp):
        calls = fake_ytdlp(("mp3", 4))
        await v.download_audio("https://x")
        assert calls[0][0][2] == "ba/b"

    async def test_cookies_are_passed(self, disk, fake_ytdlp, tmp_settings):
        tmp_settings.cookies_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_settings.cookies_path.write_text("x")
        calls = fake_ytdlp(("mp4", 1))
        await v.download("https://x", OPTION)
        cmd = calls[0][0]
        assert cmd[-3:] == ("--cookies", str(tmp_settings.cookies_path), "https://x")

    async def test_progress(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 250), ("mp4", 500), ("mp4", 1000), hold=0.05)
        seen = []

        async def on_progress(p):
            seen.append(p)
        await v.download("https://x", OPTION, on_progress)
        got = [p.got for p in seen]
        assert got == sorted(got) and {250, 500, 1000} <= set(got) and all(p.total == 1000 for p in seen)
        assert max(p.speed for p in seen) > 0 and min(p.speed for p in seen) == 0

    async def test_progress_counts_all_parts(self, disk, fake_ytdlp):
        fake_ytdlp(("f137.mp4", 700), ("f140.m4a", 300), ("mp4", 1000), ("f137.mp4", None), ("f140.m4a", None), hold=0.04)
        seen = []

        async def on_progress(p):
            seen.append(p.got)
        path = await v.download("https://x", v.VideoOption(1080, "137+140", 1000, 2), on_progress)
        assert 1000 in seen and 2000 in seen        # both parts, then the joined file next to them
        assert path.endswith(".mp4") and ".f137" not in path

    async def test_failure_removes_the_partial_file(self, disk, fake_ytdlp, caplog):
        fake_ytdlp(("mp4", 700), rc=1, err=b"ERROR: unable to download video data: HTTP Error 403: Forbidden")
        with pytest.raises(v.VideoError, match="временно ограничил"):
            await v.download("https://vkvideo.ru/video-1_2", OPTION)
        assert left_files() == []
        assert "https://vkvideo.ru/video-1_2 -f url1080/bv*+ba/b" in caplog.text

    @pytest.mark.parametrize("writes", [(), (("mp4", 0),)])
    async def test_success_without_a_file_is_a_failure(self, disk, fake_ytdlp, writes, caplog):
        fake_ytdlp(*writes)
        with pytest.raises(v.VideoError, match="^Сайт не отдал это видео.$"):
            await v.download("https://x", v.VideoOption(0, "0"))
        assert left_files() == []
        assert caplog.messages == ["yt-dlp left no file: https://x -f 0/bv*+ba/b --merge-output-format mp4"]

    async def test_bigger_than_promised_is_stopped(self, disk, fake_ytdlp, tmp_settings, monkeypatch):
        monkeypatch.setattr(type(tmp_settings), "send_limit_bytes", property(lambda self: 1000))
        fake_ytdlp(("mp4", 1001), forever=True)
        with pytest.raises(v.VideoError, match="больше 2 ГБ"):
            await v.download("https://x", v.VideoOption(0, "0"))
        assert left_files() == []

    async def test_bigger_than_the_limit_at_the_end(self, disk, fake_ytdlp, tmp_settings, monkeypatch):
        monkeypatch.setattr(type(tmp_settings), "send_limit_bytes", property(lambda self: 1000))
        monkeypatch.setattr(v, "POLL_SEC", 5)
        fake_ytdlp(("mp4", 1001))
        with pytest.raises(v.VideoError, match="больше 2 ГБ"):
            await v.download("https://x", v.VideoOption(0, "0"))
        fake_ytdlp(("mp4", 1000))
        assert await v.download("https://x", v.VideoOption(0, "0"))

    async def test_stalled_download_is_given_up(self, disk, fake_ytdlp, monkeypatch):
        monkeypatch.setattr(v, "STALL_SEC", 0.1)
        fake_ytdlp(("mp4", 10), forever=True)
        with pytest.raises(v.VideoError, match="перестал отдавать"):
            await v.download("https://x", OPTION)
        assert left_files() == []

    async def test_cancelling_stops_ytdlp_and_cleans_up(self, disk, monkeypatch):
        state = {}

        async def run(*cmd, timeout):
            Path(cmd[cmd.index("-o") + 1].replace("%(ext)s", "mp4")).write_bytes(b"x")
            state["started"] = True
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state["killed"] = True
                raise
        monkeypatch.setattr(v, "_run", run)
        task = asyncio.create_task(v.download("https://x", OPTION))
        while not state.get("started"):
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state["killed"] and left_files() == []

    async def test_failing_progress_callback_does_not_leak(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 10), forever=True)

        async def broken(p):
            raise RuntimeError("bug")
        with pytest.raises(RuntimeError):
            await v.download("https://x", OPTION, broken)
        assert left_files() == []


class TestDiskGuard:
    async def test_refuses_what_does_not_fit(self, disk, fake_ytdlp):
        calls = fake_ytdlp(("mp4", 1))
        disk.free = 1000 * MB + v.MIN_FREE - 1
        with pytest.raises(v.VideoError, match="не хватает места"):
            await v.download("https://x", v.VideoOption(1080, "a", 1000 * MB))
        assert calls == []
        disk.free += 1
        assert await v.download("https://x", v.VideoOption(1080, "a", 1000 * MB))

    async def test_joined_video_needs_twice_the_room(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 1))
        disk.free = 1900 * MB + v.MIN_FREE
        with pytest.raises(v.VideoError, match="не хватает места"):
            await v.download("https://x", v.VideoOption(1080, "a+b", 1000 * MB, 2))

    async def test_mp3_needs_room_for_source_and_result(self, disk, fake_ytdlp):
        fake_ytdlp(("mp3", 1))
        disk.free = 199 * MB + v.MIN_FREE
        with pytest.raises(v.VideoError, match="не хватает места"):
            await v.download_audio("https://x", v.VideoOption(0, "a", 100 * MB))

    async def test_mp3_reserves_exactly_twice(self, disk, fake_ytdlp):
        fake_ytdlp(("mp3", 1))
        disk.free = 200 * MB + v.MIN_FREE
        assert await v.download_audio("https://x", v.VideoOption(0, "a", 100 * MB))
        disk.free = v.MIN_FREE
        assert await v.download_audio("https://x")          # size unknown: only the reserve must be free

    def test_what_is_already_written_is_not_counted_twice(self, disk, tmp_settings, monkeypatch):
        # 1000 bytes reserved, 800 of them on disk (and so gone from the free space) → 200 still to come
        (tmp_settings.download_path / "one.mp4").write_bytes(b"x" * 800)
        monkeypatch.setitem(v._active, "one", 1000)
        try:
            disk.free = v.MIN_FREE + 200 + 50
            v._require_disk(50)
            with pytest.raises(v.VideoError, match="^На сервере сейчас не хватает места для этого файла. Выберите"):
                v._require_disk(51)
            (tmp_settings.download_path / "one.mp4").write_bytes(b"x" * 1500)     # took more than planned
            disk.free = v.MIN_FREE + 50
            v._require_disk(50)
        finally:
            del v._active["one"]

    async def test_running_downloads_count(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 1), forever=True)
        disk.free = 1500 * MB + v.MIN_FREE
        first = asyncio.create_task(v.download("https://x", v.VideoOption(1080, "a", 1000 * MB)))
        while not v._active:
            await asyncio.sleep(0.005)
        with pytest.raises(v.VideoError, match="не хватает места"):      # 1000 reserved + 600 > 1500
            await v.download("https://x", v.VideoOption(720, "b", 600 * MB))
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

    async def test_disk_filling_up_meanwhile_stops_it(self, disk, fake_ytdlp):
        fake_ytdlp(("mp4", 10), forever=True)

        async def fill(p):
            disk.free = v.MIN_FREE - 1
        with pytest.raises(v.VideoError, match="закончилось место"):
            await v.download("https://x", v.VideoOption(0, "0"), fill)
        assert left_files() == []

    def test_real_free_space(self, tmp_settings):
        assert v._free() == pytest.approx(shutil.disk_usage(tmp_settings.download_path).free, rel=0.05)


class TestWatch:
    """_watch with a controlled clock: one look every 2 seconds."""

    async def run(self, monkeypatch, tmp_settings, sizes, *, step=2.0, free=10**12):
        looks = iter(sizes)
        now = [0.0]

        async def wait(tasks, timeout):
            assert timeout == v.POLL_SEC
            now[0] += step
            size = next(looks, None)
            if size is None:
                return tasks, set()
            (tmp_settings.download_path / "u.mp4").write_bytes(b"x" * size)
            return set(), tasks
        monkeypatch.setattr(v.asyncio, "wait", wait)
        monkeypatch.setattr(v.time, "monotonic", lambda: now[0])
        monkeypatch.setattr(v, "_free", lambda: free)
        seen = []

        async def on_progress(p):
            seen.append(p)
        await v._watch("task", "u", 900, on_progress)
        return seen

    async def test_speed_is_bytes_per_second_since_the_last_look(self, monkeypatch, tmp_settings):
        assert await self.run(monkeypatch, tmp_settings, [300, 900, 500]) == [
            v.Progress(300, 900, 150.0), v.Progress(900, 900, 300.0), v.Progress(500, 900, 0.0)]

    async def test_silent_until_something_arrives(self, monkeypatch, tmp_settings):
        assert await self.run(monkeypatch, tmp_settings, [0, 0]) == []

    async def test_stall_is_measured_from_the_last_byte(self, monkeypatch, tmp_settings):
        half = v.STALL_SEC / 2
        assert len(await self.run(monkeypatch, tmp_settings, [5, 5, 5], step=half)) == 3        # exactly the limit is fine
        with pytest.raises(v.VideoError, match="^Сайт перестал отдавать видео. Попробуйте ещё раз.$"):
            await self.run(monkeypatch, tmp_settings, [5, 5, 5, 5], step=half)
        assert len(await self.run(monkeypatch, tmp_settings, [5, 5, 6, 6, 7, 7], step=half)) == 6

    async def test_limits_are_inclusive(self, monkeypatch, tmp_settings):
        monkeypatch.setattr(type(tmp_settings), "send_limit_bytes", property(lambda self: 100))
        assert len(await self.run(monkeypatch, tmp_settings, [100], free=v.MIN_FREE)) == 1
        with pytest.raises(v.VideoError, match=v.TOO_BIG):
            await self.run(monkeypatch, tmp_settings, [101])
        with pytest.raises(v.VideoError, match="^На сервере закончилось место. Выберите качество пониже.$"):
            await self.run(monkeypatch, tmp_settings, [100], free=v.MIN_FREE - 1)


# ── what Telegram needs ────────────────────────────────────────────────────

class TestDescribe:
    async def meta(self, monkeypatch, data, rc=0):
        async def run(*cmd, timeout):
            return rc, json.dumps(data).encode(), b""
        monkeypatch.setattr(v, "_run", run)
        return await v.describe("/x.mp4")

    async def test_plain(self, monkeypatch):
        assert await self.meta(monkeypatch, {"streams": [{"width": 1920, "height": 1080}], "format": {"duration": "61.6"}}) == \
            {"width": 1920, "height": 1080, "duration": 62}

    @pytest.mark.parametrize("rotation,size", [(-90, (1080, 1920)), (90, (1080, 1920)), (180, (1920, 1080)), (0, (1920, 1080))])
    async def test_rotated(self, monkeypatch, rotation, size):
        got = await self.meta(monkeypatch, {"streams": [{"width": 1920, "height": 1080, "side_data_list": [{}, {"rotation": rotation}]}],
                                            "format": {}})
        assert (got["width"], got["height"]) == size and "duration" not in got

    @pytest.mark.parametrize("data,rc", [({}, 0), ({"streams": []}, 0), ({"streams": [{"width": 1}]}, 0), ({}, 1)])
    async def test_unreadable(self, monkeypatch, data, rc):
        assert await self.meta(monkeypatch, data, rc) == {}


class TestThumbnail:
    async def test_command_and_failure(self, monkeypatch, tmp_path):
        calls = []

        async def run(*cmd, timeout):
            calls.append(cmd)
            return 1, b"", b""
        monkeypatch.setattr(v, "_run", run)
        assert await v.thumbnail(str(tmp_path / "a.mp4"), 100) is None
        assert calls[0][calls[0].index("-ss") + 1] == "10.0"
        await v.thumbnail(str(tmp_path / "a.mp4"), 9000)
        assert calls[1][calls[1].index("-ss") + 1] == "30.0"
        await v.thumbnail(str(tmp_path / "a.mp4"))
        assert calls[2][calls[2].index("-ss") + 1] == "0.0"          # unknown length: the first frame

    async def test_a_failed_ffmpeg_leaves_no_thumbnail(self, monkeypatch, tmp_path):
        (tmp_path / "a.mp4.jpg").write_bytes(b"half a picture")

        async def run(*cmd, timeout):
            return 1, b"", b""
        monkeypatch.setattr(v, "_run", run)
        assert await v.thumbnail(str(tmp_path / "a.mp4")) is None


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
class TestRealFfmpeg:
    async def test_describe_and_thumbnail(self, tmp_path):
        clip = tmp_path / "clip.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=720x1280:rate=10:duration=2",
                        "-pix_fmt", "yuv420p", str(clip)], check=True)
        assert await v.describe(str(clip)) == {"width": 720, "height": 1280, "duration": 2}
        thumb = await v.thumbnail(str(clip), 2)
        assert await v.describe(thumb) == {"width": 180, "height": 320}
        assert Path(thumb).stat().st_size < 200_000          # Telegram's limit for a thumbnail

    async def test_not_a_video(self, tmp_path):
        bad = tmp_path / "bad.mp4"
        bad.write_bytes(b"nope")
        assert await v.describe(str(bad)) == {} and await v.thumbnail(str(bad)) is None
