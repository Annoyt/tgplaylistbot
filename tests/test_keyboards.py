"""Inline keyboards: labels, callback payloads, Telegram's 64-byte callback_data limit."""

import pytest

from bot.keyboards import inline as kb
from services.video import VideoInfo, VideoOption

TELEGRAM_CALLBACK_LIMIT = 64  # bytes, not characters


def all_callback_data(markup):
    return [b.callback_data for row in markup.inline_keyboard for b in row if b.callback_data]


def assert_within_limit(markup):
    for data in all_callback_data(markup):
        assert len(data.encode("utf-8")) <= TELEGRAM_CALLBACK_LIMIT, data


class TestSizeLabel:
    @pytest.mark.parametrize("size,expected", [
        (0, "1 КБ"), (1, "1 КБ"), (1024, "1 КБ"), (2 * 1024 + 300, "2 КБ"), (220 * 1024, "220 КБ"), (999 * 1024, "999 КБ"),
        (1000 * 1024, "1 МБ"), (int(5.3 * 2**20), "5,3 МБ"), (9 * 2**20, "9 МБ"), (10 * 2**20, "10 МБ"), (int(10.4 * 2**20), "10 МБ"),
        (553 * 2**20, "553 МБ"), (999 * 2**20, "999 МБ"), (1000 * 2**20, "1 ГБ"),
        (int(1.1 * 2**30), "1,1 ГБ"), (2000 * 2**20, "2 ГБ"), (40 * 2**30, "40 ГБ"),
    ])
    def test_formats(self, size, expected):
        assert kb.size_label(size) == expected


def info(*options, **kw):
    kw.setdefault("title", "T")
    return VideoInfo(options=tuple(VideoOption(res, f"f{res}", size) for res, size in options), **kw)


class TestLinkKb:
    def test_qualities_in_one_row_with_sizes(self):
        m = kb.link_kb("tok", info((1080, int(1.1 * 2**30)), (720, 553 * 2**20), (480, 228 * 2**20), duration=1983))
        assert snapshot(m) == [
            [("1080p 1,1 ГБ", "lvr:tok:1080"), ("720p 553 МБ", "lvr:tok:720"), ("480p 228 МБ", "lvr:tok:480")],
            [("🎧 MP3", "lva:tok")],                                    # 33 minutes: no track to look for
        ]

    def test_single_quality_is_one_plain_button(self):
        assert snapshot(kb.link_kb("tok", info((1080, 19 * 2**20), duration=22))) == [
            [("🎬 Скачать 1080p 19 МБ", "lvr:tok:1080")],
            [("🎧 MP3", "lva:tok"), ("🎵 Найти трек", "lr:tok")],
        ]

    def test_unknown_resolution_and_size(self):
        assert snapshot(kb.link_kb("tok", info((0, 0))))[0] == [("🎬 Скачать видео", "lvr:tok:0")]

    def test_no_video_leaves_the_sound(self):
        assert snapshot(kb.link_kb("tok", info(duration=200))) == [[("🎧 MP3", "lva:tok"), ("🎵 Найти трек", "lr:tok")]]

    @pytest.mark.parametrize("duration,offered", [(0, True), (600, True), (601, False)])
    def test_track_search_only_for_short_videos(self, duration, offered):
        assert ("lr:tok" in all_callback_data(kb.link_kb("tok", info((720, 1), duration=duration)))) is offered

    def test_callbacks_fit(self):
        assert_within_limit(kb.link_kb("0123456789", info((2160, 1), (1440, 1), (1080, 1))))


class TestSearchResults:
    def test_select_buttons_rows_of_five(self, make_track):
        m = kb.search_results_kb([make_track()] * 30, page=2, total=30)
        assert all_callback_data(m)[:10] == [f"select_track:{i}:2" for i in range(10, 20)]
        assert len(m.inline_keyboard[0]) == 5 and len(m.inline_keyboard[1]) == 5

    def test_last_partial_page(self, make_track):
        m = kb.search_results_kb([make_track()] * 12, page=2, total=12)
        selects = [d for d in all_callback_data(m) if d.startswith("select_track")]
        assert selects == ["select_track:10:2", "select_track:11:2"]

    def test_pagination_marks_current_page_and_prev(self, make_track):
        m = kb.search_results_kb([make_track()] * 30, page=2, total=30, sort_by="bitrate_desc")
        nav = [b for b in m.inline_keyboard[2]]
        assert nav[0].text == "◀️" and nav[0].callback_data == "page:1:bitrate_desc:0"
        assert [b.text for b in nav[1:]] == ["1", "·2·", "3"]

    def test_next_arrow_and_jump_to_last_for_many_pages(self, make_track):
        m = kb.search_results_kb([make_track()] * 100, page=1, total=100)
        rows = m.inline_keyboard
        assert [b.text for b in rows[2]] == ["·1·", "2", "3", "4", "5", "▶️"]
        assert rows[2][-1].callback_data == "page:2::0"
        assert [(b.text, b.callback_data) for b in rows[3]] == [("10 ⏭", "page:10::0")]

    def test_filter_toggles(self, make_track):
        m = kb.search_results_kb([make_track()], page=1, total=1, sort_by="bitrate_desc", lossless_only=True)
        flt = m.inline_keyboard[-1]
        assert flt[0].text == "BR: ↓" and flt[0].callback_data == "filter:br:bitrate_asc:1"
        assert flt[1].text == "Lossless: ✅" and flt[1].callback_data == "filter:lossless:0:1"

    def test_popular_artist_button(self, make_track):
        m = kb.search_results_kb([make_track()], page=1, total=1, artist_name="Imagine Dragons")
        assert m.inline_keyboard[-1][0].callback_data == "popular_artist:Imagine Dragons"

    @pytest.mark.parametrize("artist", [
        "A" * 80,
        "Очень Длинное Имя Исполнителя Из Кириллицы",   # 2 bytes per letter
        "🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸🎸",               # 4 bytes per emoji
    ])
    def test_callback_data_never_exceeds_64_bytes(self, make_track, artist):
        m = kb.search_results_kb([make_track()] * 120, page=12, total=120, sort_by="bitrate_desc",
                                 lossless_only=True, artist_name=artist)
        assert_within_limit(m)

    def test_truncated_artist_is_valid_utf8_prefix(self, make_track):
        artist = "Очень Длинное Имя Исполнителя Из Кириллицы"
        m = kb.search_results_kb([make_track()], page=1, total=1, artist_name=artist)
        data = m.inline_keyboard[-1][0].callback_data
        name = data.removeprefix("popular_artist:").removesuffix("..")
        assert artist.startswith(name) and len(name) > 0


class TestLongResultPagination:
    """Five page numbers that slide with the current page, plus end jumps."""

    @staticmethod
    def nav(make_track, page, pages, **kw):
        m = kb.search_results_kb([make_track()] * (pages * 10), page=page, total=pages * 10, **kw)
        rows = snapshot(m)[2:-1]                      # between selects and filters
        return [[text for text, _ in row] for row in rows], rows

    def test_first_page_of_26(self, make_track):
        texts, rows = self.nav(make_track, 1, 26)
        assert texts == [["·1·", "2", "3", "4", "5", "▶️"], ["26 ⏭"]]
        assert rows[1][0][1] == "page:26::0"

    def test_middle_page_keeps_current_centred(self, make_track):
        texts, rows = self.nav(make_track, 13, 26)
        assert texts == [["◀️", "11", "12", "·13·", "14", "15", "▶️"], ["⏮ 1", "26 ⏭"]]
        assert rows[0][0][1] == "page:12::0" and rows[0][-1][1] == "page:14::0"
        assert rows[1][0][1] == "page:1::0"

    def test_last_page_window_ends_at_last(self, make_track):
        texts, _ = self.nav(make_track, 26, 26)
        assert texts == [["◀️", "22", "23", "24", "25", "·26·"], ["⏮ 1"]]

    def test_six_pages(self, make_track):
        assert self.nav(make_track, 1, 6)[0] == [["·1·", "2", "3", "4", "5", "▶️"], ["6 ⏭"]]
        assert self.nav(make_track, 4, 6)[0] == [["◀️", "2", "3", "·4·", "5", "6", "▶️"], ["⏮ 1"]]

    def test_five_pages_need_no_arrows_or_jumps(self, make_track):
        assert self.nav(make_track, 3, 5)[0] == [["◀️", "1", "2", "·3·", "4", "5"]]

    def test_every_page_of_a_long_list_is_reachable_and_marked(self, make_track):
        pages = 30
        for page in range(1, pages + 1):
            texts, _ = self.nav(make_track, page, pages)
            flat = [t for row in texts for t in row]
            assert f"·{page}·" in flat
            assert ("◀️" in flat) == (page > 1) and ("▶️" in flat) == (page < pages)

    def test_three_digit_pages_fit_callback_limit(self, make_track):
        m = kb.search_results_kb([make_track()] * 1500, page=120, total=1500, sort_by="bitrate_desc",
                                 lossless_only=True, artist_name="Очень Длинное Имя Исполнителя Из Кириллицы",
                                 has_more=True)
        assert_within_limit(m)


class TestMoreButton:
    def test_shown_with_current_view_state(self, make_track):
        m = kb.search_results_kb([make_track()] * 50, page=5, total=50, sort_by="bitrate_desc",
                                 lossless_only=True, has_more=True)
        rows = snapshot(m)
        assert rows[3] == [("🔎 Ещё результаты", "more:bitrate_desc:1")]
        assert rows[4][0][0].startswith("BR")

    def test_hidden_by_default(self, make_track):
        m = kb.search_results_kb([make_track()] * 50, page=1, total=50)
        assert not [d for d in all_callback_data(m) if d.startswith("more:")]

    def test_on_a_single_page(self, make_track):
        rows = snapshot(kb.search_results_kb([make_track()], page=1, total=1, has_more=True))
        assert rows[1:3] == [[("·1·", "page:1::0")], [("🔎 Ещё результаты", "more::0")]]


class TestOtherKeyboards:
    def test_track_detail_cached(self):
        m = kb.track_detail_kb(7, is_cached=True, page=3)
        assert all_callback_data(m) == ["dl:7:mp3_320", "dl:7:mp3_320:1", "back_to_list:3"]

    def test_track_detail_uncached_names_source(self):
        m = kb.track_detail_kb(7, source_name="VK")
        assert m.inline_keyboard[0][0].text == "📥 Скачать из VK"
        assert all_callback_data(m) == ["dl:7:mp3_320", "back_to_list:1"]

    def test_settings_marks_quality(self):
        m = kb.settings_kb("flac", "vk,youtube")
        row = m.inline_keyboard[1]
        assert row[0].text == "MP3 320kbps" and row[1].text == "✅ FLAC"
        assert m.inline_keyboard[3][0].text == "📋 vk,youtube"

    def test_confirm_topic(self):
        assert all_callback_data(kb.confirm_topic_kb("🔥", 4)) == ["topic:create:🔥:4", "topic:cancel"]

    def test_audiobook_results_pagination(self):
        m = kb.audiobook_results_kb(total=14, page=2, per_page=6)
        assert all_callback_data(m) == [f"bsel:{i}:2" for i in range(6, 12)] + ["bpage:1", "bpage:noop", "bpage:3"]
        assert m.inline_keyboard[-1][1].text == "2/3"

    def test_audiobook_single_page_has_no_arrows(self):
        assert all_callback_data(kb.audiobook_results_kb(total=2, page=1)) == ["bsel:0:1", "bsel:1:1", "bpage:noop"]

    def test_audiobook_detail(self):
        m = kb.audiobook_detail_kb(3, "LibriVox", page=2)
        assert m.inline_keyboard[0][0].text == "📥 Скачать книгу из LibriVox"
        assert all_callback_data(m) == ["bdl:3", "bback:2"]
        assert kb.audiobook_detail_kb(3).inline_keyboard[0][0].text == "📥 Скачать книгу"

    def test_main_reply_kb(self):
        m = kb.main_reply_kb()
        assert [b.text for b in m.keyboard[0]] == [kb.BTN_MUSIC, kb.BTN_AUDIOBOOKS]


class TestFitCallback:
    def test_short_value_untouched(self):
        assert kb._fit_callback("p:", "abc") == "p:abc"

    def test_exactly_at_limit_untouched(self):
        value = "a" * (64 - 2)
        assert kb._fit_callback("p:", value) == "p:" + value

    def test_one_byte_over_is_cut_and_marked(self):
        out = kb._fit_callback("p:", "a" * 63)
        assert out == "p:" + "a" * 60 + ".." and len(out.encode()) == 64

    def test_never_splits_a_multibyte_character(self):
        out = kb._fit_callback("p:", "Ж" * 40)          # 80 bytes of 2-byte letters
        assert out.endswith("..") and len(out.encode()) <= 64
        assert set(out[2:-2]) == {"Ж"}


# ── full snapshots (kill text/flag mutants) ────────────────────────────────

def snapshot(markup):
    return [[(b.text, b.callback_data) for b in row] for row in markup.inline_keyboard]


class TestSnapshots:
    def test_settings_mp3(self):
        assert snapshot(kb.settings_kb("mp3_320", "youtube,vk,spotify")) == [
            [("🎵 Качество", "set:header")],
            [("✅ MP3 320kbps", "set:quality:mp3_320"), ("FLAC", "set:quality:flac")],
            [("🔄 Приоритет платформ", "set:header2")],
            [("📋 youtube,vk,spotify", "set:priority:cycle")],
            [("❌ Закрыть", "set:close")],
        ]

    def test_main_reply_keyboard_flags(self):
        m = kb.main_reply_kb()
        assert [b.text for b in m.keyboard[0]] == ["🎵 Музыка", "📚 Аудиокниги"]
        assert m.resize_keyboard is True and m.is_persistent is True
        assert m.input_field_placeholder == "Название трека или книги…"

    def test_track_detail_full(self):
        assert snapshot(kb.track_detail_kb(2, is_cached=True, page=4)) == [
            [("⚡ Скачать быстро (из кэша)", "dl:2:mp3_320")],
            [("🔄 Перекачать заново", "dl:2:mp3_320:1")],
            [("⬅️ Назад к списку", "back_to_list:4")],
        ]
        assert snapshot(kb.track_detail_kb(2)) == [
            [("📥 Скачать из MP3", "dl:2:mp3_320")], [("⬅️ Назад к списку", "back_to_list:1")]]

    def test_confirm_topic_full(self):
        assert snapshot(kb.confirm_topic_kb("🔥")) == [[("✅ Да", "topic:create:🔥:0"), ("❌ Нет", "topic:cancel")]]

    def test_search_results_full_small(self, make_track):
        m = kb.search_results_kb([make_track()] * 3, page=1, total=3, artist_name="A")
        assert snapshot(m) == [
            [("[1] Выбрать", "select_track:0:1"), ("[2] Выбрать", "select_track:1:1"), ("[3] Выбрать", "select_track:2:1")],
            [("·1·", "page:1::0")],
            [("BR: ↑", "filter:br:bitrate_desc:1"), ("Lossless: ❌", "filter:lossless:1:1")],
            [("🌟 Популярные треки", "popular_artist:A")],
        ]

    def test_search_results_last_of_many_pages(self, make_track):
        m = kb.search_results_kb([make_track()] * 100, page=10, total=100, sort_by="title")
        nav1, jumps = m.inline_keyboard[2], m.inline_keyboard[3]
        assert [b.text for b in nav1] == ["◀️", "6", "7", "8", "9", "·10·"]          # no ▶️ on the last page
        assert nav1[0].callback_data == "page:9:title:0"
        assert [(b.text, b.callback_data) for b in jumps] == [("⏮ 1", "page:1:title:0")]

    def test_search_results_exactly_five_pages_has_one_row_and_no_arrow(self, make_track):
        m = kb.search_results_kb([make_track()] * 50, page=1, total=50)
        assert [b.text for b in m.inline_keyboard[2]] == ["·1·", "2", "3", "4", "5"]
        assert m.inline_keyboard[3][0].text.startswith("BR")

    def test_audiobook_first_page(self):
        assert snapshot(kb.audiobook_results_kb(total=8, page=1, per_page=6))[-1] == [
            ("1/2", "bpage:noop"), ("▶️", "bpage:2")]
        assert snapshot(kb.audiobook_results_kb(total=8, page=1, per_page=6))[0] == [("📖 [1] Выбрать", "bsel:0:1")]

    def test_audiobook_detail_full(self):
        assert snapshot(kb.audiobook_detail_kb(1)) == [[("📥 Скачать книгу", "bdl:1")], [("⬅️ Назад к списку", "bback:1")]]


class TestPageCountBoundaries:
    def test_one_track_past_a_full_page_makes_a_new_page(self, make_track):
        m = kb.search_results_kb([make_track()] * 11, page=1, total=11)
        assert [b.text for b in m.inline_keyboard[2]] == ["·1·", "2"]

    def test_six_pages_show_next_arrow(self, make_track):
        m = kb.search_results_kb([make_track()] * 60, page=1, total=60)
        assert [b.text for b in m.inline_keyboard[2]] == ["·1·", "2", "3", "4", "5", "▶️"]
        assert [b.text for b in m.inline_keyboard[3]] == ["6 ⏭"]
