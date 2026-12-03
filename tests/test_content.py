"""Content model: formats (promo/recap), per-account routing, library credit."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from shutil import which

from clipforge import accounts, formats
from clipforge.caption import caption_for
from clipforge.edit import probe_duration
from clipforge.fetch import _normalize_source

HAVE_FFMPEG = bool(which("ffmpeg") and which("ffprobe"))


class SourceEntryTests(unittest.TestCase):
    def test_plain_url_is_a_clip(self):
        e = _normalize_source("https://youtube.com/@x")
        self.assertEqual(e["content_type"], "clip")
        self.assertEqual(e["series"], "")
        self.assertEqual(e["source_name"], "")

    def test_full_episode_flag_becomes_a_format(self):
        self.assertEqual(_normalize_source({"url": "u", "full_episode": True})["content_type"], "full")

    def test_unknown_format_falls_back_to_clip(self):
        self.assertEqual(_normalize_source({"url": "u", "content_type": "nonsense"})["content_type"], "clip")

    def test_library_and_series_survive(self):
        e = _normalize_source({"url": "u", "content_type": "promo", "genre": "movie",
                               "series": "Season 2", "source_name": "streamex"})
        self.assertEqual((e["content_type"], e["genre"], e["series"], e["source_name"]),
                         ("promo", "movie", "Season 2", "streamex"))

    def test_a_source_can_pin_sites_and_accounts(self):
        e = _normalize_source({"url": "u", "routes": {
            "YouTube": "dailysync", "tiktok": "main"}})
        self.assertEqual(e["routes"], {"youtube": "dailysync", "tiktok": "main"})
        old = _normalize_source({"url": "u", "platform": "YouTube",
                                 "account": "dailysync"})
        self.assertEqual(old["routes"], {"youtube": "dailysync"})
        plain = _normalize_source("https://youtube.com/@x")
        self.assertEqual(plain["routes"], {})


class OneFilmThreeFormatsTests(unittest.TestCase):
    """A licensed film can be a teaser, a recap and a full upload at once."""

    def test_same_url_with_different_formats_yields_distinct_candidates(self):
        import sys
        import types
        from unittest import mock
        from clipforge import fetch as F

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {"id": "film1", "title": "Carnival of Souls", "duration": 4979}

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 60},
               "sources": {"whitelist": [
                   {"url": "https://archive.org/details/film1", "content_type": "promo",
                    "genre": "movie"},
                   {"url": "https://archive.org/details/film1", "content_type": "recap",
                    "genre": "movie"},
                   {"url": "https://archive.org/details/film1", "content_type": "full",
                    "genre": "movie"}]}}
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(sorted(c["id"] for c in got),
                         ["yt:film1#full", "yt:film1#promo", "yt:film1#recap"])
        self.assertEqual([c["content_type"] for c in got], ["promo", "recap", "full"])

    def test_plain_clip_keys_are_unchanged(self):
        import sys
        import types
        from unittest import mock
        from clipforge import fetch as F

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {"id": "vid1", "title": "Talk", "duration": 600}

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 60},
               "sources": {"whitelist": [{"url": "https://x.test/v"}]}}
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(got[0]["id"], "yt:vid1", "existing state keys must keep working")


class LiveSourceTests(unittest.TestCase):
    """A live stream has no end, so it must never become a source."""

    def _fetch(self, info):
        import sys
        import types
        from unittest import mock
        from clipforge import fetch as F

        class FakeYDL:
            def __init__(self, opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return info

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 60},
               "sources": {"whitelist": [{"url": "https://x.test/v"}]}}
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}), \
             mock.patch("builtins.print"):
            return F.fetch_youtube_whitelist(cfg, 5)

    def test_a_live_video_is_skipped(self):
        self.assertEqual(self._fetch({"id": "live1", "title": "radio",
                                      "duration": None, "live_status": "is_live"}), [])
        self.assertEqual(self._fetch({"id": "soon1", "title": "premiere",
                                      "duration": None, "live_status": "is_upcoming"}), [])
        self.assertEqual(self._fetch({"id": "old1", "title": "ended",
                                      "is_live": True}), [])

    def test_a_mixed_playlist_keeps_only_the_finished_videos(self):
        got = self._fetch({"id": "tab", "entries": [
            {"id": "live1", "title": "radio", "duration": None, "live_status": "is_live"},
            {"id": "vid1", "title": "talk", "duration": 600, "live_status": "not_live"},
        ]})
        self.assertEqual([c["id"] for c in got], ["yt:vid1"])

    def test_the_downloader_refuses_a_live_stream_too(self):
        from unittest import mock
        from clipforge import fetch as F

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                reason = self.opts["match_filter"]({"id": "live1",
                                                     "live_status": "is_live"})
                if download and reason:
                    raise RuntimeError(reason)
                return {"id": "live1"}

        import sys
        import types
        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(sys.modules, {"yt_dlp": fake}), \
             mock.patch("builtins.print"):
            cfg = {"_paths": {"raw": tmp}, "fetch": {}}
            got = F.download_youtube_downloadable(cfg, {"id": "yt:live1",
                                                        "url": "https://x.test/live"})
        self.assertIsNone(got)
        self.assertIsNone(F._reject_live({"id": "vid1", "live_status": "not_live"}))


class PickModeTests(unittest.TestCase):
    def test_latest_is_the_default(self):
        self.assertEqual(_normalize_source("https://x.test/c")["pick"], "latest")
        self.assertEqual(_normalize_source({"url": "u"})["pick"], "latest")

    def test_random_survives_and_nonsense_falls_back(self):
        self.assertEqual(_normalize_source({"url": "u", "pick": "Random"})["pick"], "random")
        self.assertEqual(_normalize_source({"url": "u", "pick": "shuffle"})["pick"], "latest")


class SourceFairnessTests(unittest.TestCase):
    def test_spread_takes_one_per_source_then_the_next_round(self):
        from clipforge.fetch import _spread
        a = [{"id": f"a{i}"} for i in range(3)]
        b = [{"id": "b0"}]
        c = [{"id": "c0"}, {"id": "c1"}]
        got = [x["id"] for x in _spread([a, b, c], 4)]
        self.assertEqual(got, ["a0", "b0", "c0", "a1"],
                         "one big playlist must not starve the other sources")
        self.assertEqual(len(_spread([a, b, c], 100)), 6)
        self.assertEqual(_spread([], 5), [])

    def test_random_source_skips_videos_already_in_state(self):
        import sys
        import types
        from unittest import mock
        from clipforge import state as S
        from clipforge import fetch as F

        seen_state = S.State(Path(tempfile.mkdtemp()) / "state.json")
        # episode sources key their clips with the format, so x#episode is the
        # entry a previous run would have written for this item
        seen_state.mark_fetched("yt:old1#episode", "x.mp4")
        seen_state.mark_fetched("yt:old2#episode", "x.mp4")
        entries = {
            "https://library/series": [
                {"id": "old1", "url": "u1", "title": "E1", "duration": 900},
                {"id": "old2", "url": "u2", "title": "E2", "duration": 900},
                {"id": "new3", "url": "u3", "title": "E3", "duration": 900},
            ],
        }

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, url, download=False):
                return {"entries": entries[url]}

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 60},
               "sources": {"whitelist": [{"url": "https://library/series",
                                           "content_type": "episode", "pick": "random",
                                           "series": "Corner Office"}]}}
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}):
            got = F.fetch_youtube_whitelist(cfg, 5, state=seen_state)
        self.assertEqual([c["id"] for c in got], ["yt:new3#episode"],
                         "random mode must not re-pick episodes already used")
        self.assertEqual(got[0]["content_type"], "episode")
        self.assertEqual(got[0]["series"], "Corner Office")


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(cls.tmp / "accounts.json")

    PROMO = {"content_type": "promo", "genre": "movie", "series": ""}
    CLIP = {"content_type": "clip", "genre": "sitcom", "series": "Friends"}

    def test_empty_rule_accepts_everything(self):
        self.assertTrue(accounts.accepts({}, self.PROMO))
        self.assertTrue(accounts.accepts({"accepts": {}}, self.CLIP))
        self.assertTrue(accounts.accepts({"accepts": {"types": []}}, self.CLIP))

    def test_type_genre_and_series_filters(self):
        promo_page = {"accepts": {"types": ["promo"]}}
        self.assertTrue(accounts.accepts(promo_page, self.PROMO))
        self.assertFalse(accounts.accepts(promo_page, self.CLIP))
        sitcom_page = {"accepts": {"genres": ["sitcom"], "types": ["clip"]}}
        self.assertTrue(accounts.accepts(sitcom_page, self.CLIP))
        series_page = {"accepts": {"series": ["friends"]}}  # case-insensitive
        self.assertTrue(accounts.accepts(series_page, self.CLIP))
        self.assertFalse(accounts.accepts(series_page, {"content_type": "clip", "series": "Seinfeld"}))

    def test_choose_skips_accounts_that_do_not_take_the_clip(self):
        promo = {"id": "promo", "max_per_day": 5, "accepts": {"types": ["promo"]}}
        clip = {"id": "clip", "max_per_day": 5, "accepts": {"types": ["clip"]}}
        rows = [promo, clip]
        self.assertEqual(accounts.choose(rows, {}, "k1", 5, clip=self.PROMO)["id"], "promo")
        self.assertEqual(accounts.choose(rows, {}, "k1", 5, clip=self.CLIP)["id"], "clip")
        self.assertIsNone(accounts.choose(rows, {}, "k1", 5,
                                          clip={"content_type": "recap"}))

    def test_clean_accepts_normalises_strings(self):
        rec = accounts.add("facebook", "Movies")
        accounts.update("facebook", rec["id"], accepts={"types": "promo, recap",
                                                        "genres": [" movie "]})
        stored = [a for a in accounts.accounts("facebook") if a["id"] == rec["id"]][0]
        self.assertEqual(stored["accepts"], {"types": ["promo", "recap"], "genres": ["movie"]})

    def test_page_can_be_limited_to_one_source_or_creator(self):
        speed = {"accepts": {"sources": ["iShowSpeed"]}}
        self.assertTrue(accounts.accepts(speed, {"source_name": "ishowspeed"}), "case-insensitive")
        self.assertFalse(accounts.accepts(speed, {"source_name": "Streamex"}))
        self.assertFalse(accounts.accepts(speed, {"content_type": "clip", "genre": "auto",
                                                  "source_name": ""}),
                         "a stock clip with no library cannot feed a creator-only page")
        news = {"accepts": {"genres": ["news"], "sources": ["France24"]}}
        self.assertTrue(accounts.accepts(news, {"genre": "news", "source_name": "france24"}))
        self.assertFalse(accounts.accepts(news, {"genre": "celebrity", "source_name": "france24"}))

    def test_sources_filter_persists_through_the_api_path(self):
        rec = accounts.add("tiktok", "Speed")
        accounts.update("tiktok", rec["id"], accepts={"sources": "iShowSpeed, Streamex"})
        stored = [a for a in accounts.accounts("tiktok") if a["id"] == rec["id"]][0]
        self.assertEqual(stored["accepts"], {"sources": ["iShowSpeed", "Streamex"]})

    def test_a_lane_beats_a_catch_all_page(self):
        catch_all = {"id": "any", "accepts": {}}
        trailers = {"id": "trailers", "accepts": {"types": ["promo"]}}
        rows = [catch_all, trailers]
        # the catch-all has posted less today, but the lane still owns promos
        self.assertEqual(accounts.choose(rows, {"trailers": 3}, "k", 5,
                                        clip=self.PROMO)["id"], "trailers")
        # a clip nobody specialises in falls back to the catch-all
        self.assertEqual(accounts.choose(rows, {}, "k", 5,
                                        clip={"content_type": "full"})["id"], "any")

    def test_a_full_lane_falls_back_to_the_catch_all(self):
        catch_all = {"id": "any", "accepts": {}}
        trailers = {"id": "trailers", "accepts": {"types": ["promo"]}, "max_per_day": 1}
        rows = [catch_all, trailers]
        self.assertEqual(accounts.choose(rows, {"trailers": 1}, "k", 5,
                                        clip=self.PROMO)["id"], "any")

    def test_equal_lanes_still_share_the_load(self):
        a = {"id": "a", "accepts": {"types": ["promo"]}}
        b = {"id": "b", "accepts": {"genres": ["movie"]}}
        rows = [a, b]
        picks = {accounts.choose(rows, {}, f"k{i}", 5, clip=self.PROMO)["id"] for i in range(20)}
        self.assertEqual(picks, {"a", "b"}, "same specificity: spread, do not pin one")

    def test_choose_respects_the_source_filter(self):
        speed = {"id": "speed", "accepts": {"sources": ["iShowSpeed"]}}
        trail = {"id": "trail", "accepts": {"sources": ["Streamex"]}}
        rows = [speed, trail]
        self.assertEqual(accounts.choose(rows, {}, "k", 5,
                                        clip={"source_name": "ishowspeed"})["id"], "speed")
        self.assertIsNone(accounts.choose(rows, {}, "k", 5, clip={"source_name": "Other"}))


class CreditTests(unittest.TestCase):
    CFG = {"caption": {"enabled": True}}

    def test_library_credit_appears_in_the_caption(self):
        c = caption_for("tiktok", "Blockbuster", self.CFG, key="k", credit="via streamex")
        self.assertIn("via streamex", c)
        self.assertLessEqual(len(c), 150)

    def test_no_credit_when_empty(self):
        c = caption_for("tiktok", "Blockbuster", self.CFG, key="k")
        self.assertNotIn("via", c)

    def test_disabled_engine_still_credits(self):
        c = caption_for("instagram", "Blockbuster", {"caption": {"enabled": False}},
                        key="k", credit="via streamex")
        self.assertIn("via streamex", c)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe required")
class FormatRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.src = cls.dir / "movie.mp4"
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
             "-i", "testsrc=size=480x360:rate=15:duration=40",
             "-f", "lavfi", "-i", "sine=frequency=320:duration=40",
             "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest",
             str(cls.src)], check=True, capture_output=True)

    def test_segments_are_spread_and_bounded(self):
        segs = formats.pick_segments(120, 3, 5, seed="s")
        self.assertEqual(len(segs), 3)
        self.assertTrue(all(0 <= s and s + 5 <= 120 for s, _ in segs))
        self.assertLess(segs[0][0], segs[-1][0], "a promo should span the runtime")
        self.assertEqual(segs, formats.pick_segments(120, 3, 5, seed="s"), "deterministic per seed")

    def test_promo_renders_a_vertical_teaser(self):
        out = self.dir / "promo.mp4"
        ok, err = formats.make_promo(str(self.src), str(out), title="Big Movie",
                                     hook="", cta="Coming this Monday — don't miss it")
        self.assertTrue(ok, err)
        self.assertAlmostEqual(probe_duration(str(out)), 15, delta=3)
        probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=width,height", "-of", "csv=p=0",
                                str(out)], capture_output=True, text=True)
        self.assertEqual(probe.stdout.strip(), "1080,1920")

    def test_promo_with_hook_and_no_tts_still_renders(self):
        from clipforge import hook as H
        real = H.synth
        H.synth = lambda *a, **k: None  # no network in tests
        try:
            out = self.dir / "promo_hook.mp4"
            ok, err = formats.make_promo(str(self.src), str(out), title="Big Movie",
                                         hook="You will not see this coming…")
            self.assertTrue(ok, err)
            self.assertGreater(probe_duration(str(out)), 10)
        finally:
            H.synth = real

    def test_recap_is_longer_than_the_promo(self):
        out = self.dir / "recap.mp4"
        ok, err = formats.make_recap(str(self.src), str(out), title="Big Movie", hook="")
        self.assertTrue(ok, err)
        self.assertGreater(probe_duration(str(out)), 25)

    def test_bad_source_fails_softly(self):
        ok, err = formats.make_promo(str(self.dir / "missing.mp4"), str(self.dir / "x.mp4"))
        self.assertFalse(ok)
        self.assertTrue(err)

    def test_promo_cta_rotates_from_config(self):
        cfg = {"formats": {"promo": {"ctas": ["Coming Monday", "Premieres Friday"]}}}
        values = {formats.promo_cta(cfg, key=f"clip{i}") for i in range(8)}
        self.assertTrue(values <= {"Coming Monday", "Premieres Friday"})
        self.assertGreater(len(values), 1, "different clips should vary the card")
        self.assertEqual(formats.promo_cta({}), "Coming this Monday — don't miss it")


class HookPackTests(unittest.TestCase):
    def test_news_and_celebrity_packs_exist(self):
        from clipforge import hook as H
        for genre in ("news", "celebrity"):
            self.assertIn(genre, H.PACKS)
            self.assertGreaterEqual(len(H.PACKS[genre]), 6)

    def test_celebrity_hook_names_the_person(self):
        from clipforge import hook as H
        line = H.make_hook(genre="celebrity", title="iShowSpeed reacts to the match")
        self.assertIn("iShowSpeed", line)
        self.assertTrue(line.endswith("\u2026"))

    def test_news_hook_names_the_place(self):
        from clipforge import hook as H
        line = H.make_hook(genre="news", title="What is going on in France today")
        self.assertIn("France", line)

    def test_multiword_subject_is_never_stitched_mid_sentence(self):
        from clipforge import hook as H
        title = "iShowSpeed reacts to the match"  # 4-word fallback subject
        bad = "reacts to the"
        for genre in ("celebrity", "news", "auto", "sitcom"):
            for _ in range(30):
                line = H.make_hook(genre=genre, title=title)
                self.assertNotIn(bad, line, f"{genre} produced a garbled hook: {line}")


class DoctorRoutingTests(unittest.TestCase):
    ENTRIES = [
        {"content_type": "promo", "genre": "movie", "series": "", "source_name": "Streamex"},
        {"content_type": "episode", "genre": "sitcom", "series": "Corner Office", "source_name": "Streamex"},
    ]

    def test_matching_page_has_no_gaps(self):
        from clipforge.doctor import _routing_gaps
        row = {"accepts": {"types": ["promo"], "sources": ["streamex"]}}
        self.assertEqual(_routing_gaps(row, self.ENTRIES), [])

    def test_unfed_page_is_reported(self):
        from clipforge.doctor import _routing_gaps
        gaps = _routing_gaps({"accepts": {"types": ["recap"]}}, self.ENTRIES)
        self.assertEqual(len(gaps), 1)
        self.assertIn("recap", gaps[0])
        gaps = _routing_gaps({"accepts": {"sources": ["iShowSpeed"]}}, self.ENTRIES)
        self.assertEqual(len(gaps), 1)
        self.assertIn("iShowSpeed", gaps[0])

    def test_unfiltered_page_is_never_flagged(self):
        from clipforge.doctor import _routing_gaps
        self.assertEqual(_routing_gaps({"accepts": {}}, self.ENTRIES), [])
        self.assertEqual(_routing_gaps({}, self.ENTRIES), [])


class DoctorAsrHintTests(unittest.TestCase):
    """Suggest a bigger transcript model only where a real source needs it."""

    def test_a_loud_genre_on_a_small_model_is_flagged(self):
        from clipforge.doctor import _asr_hints
        hints = _asr_hints({"model": "base"}, ["sitcom", "movie"])
        self.assertEqual(len(hints), 1)
        self.assertIn("sitcom", hints[0])
        self.assertIn("small", hints[0])

    def test_a_genre_already_on_its_model_is_quiet(self):
        from clipforge.doctor import _asr_hints
        self.assertEqual(_asr_hints({"model": "base", "by_genre": {"sitcom": "small"}},
                                    ["sitcom"]), [])
        self.assertEqual(_asr_hints({"model": "base", "sitcom_model": "small"},
                                    ["sitcom"]), [])

    def test_clean_speech_genres_need_nothing(self):
        from clipforge.doctor import _asr_hints
        self.assertEqual(_asr_hints({"model": "tiny"}, ["ted", "auto"]), [])
        self.assertEqual(_asr_hints({}, []), [])

    def test_a_pick_no_source_uses_is_reported(self):
        from clipforge.doctor import _asr_hints
        hints = _asr_hints({"model": "base", "by_genre": {"news": "small"}}, ["movie"])
        self.assertTrue(any("news→small" in h for h in hints))

    def test_a_thinking_model_is_recognised_from_the_listing(self):
        from clipforge.doctor import _thinks
        rows = [{"id": "lfm3:1.7b", "thinking": True},
                {"id": "llama3.2:1b", "thinking": False}]
        self.assertTrue(_thinks("lfm3:1.7b", rows))
        self.assertFalse(_thinks("llama3.2:1b", rows))
        self.assertFalse(_thinks("missing:1b", rows))

    def test_advice_quotes_this_machines_measurement(self):
        from clipforge.doctor import _asr_hints
        measured = {"models": {"base": {"x_realtime": 2.4},
                               "small": {"x_realtime": 0.7}}}
        hints = _asr_hints({"model": "base"}, ["sitcom"], measured)
        self.assertEqual(len(hints), 1)
        self.assertIn("0.7x realtime here", hints[0])

    def test_a_model_too_slow_for_realtime_is_traded_down(self):
        from clipforge.doctor import _asr_hints
        measured = {"models": {"tiny": {"x_realtime": 4.0},
                               "base": {"x_realtime": 0.6},
                               "small": {"x_realtime": 0.2}}}
        hints = _asr_hints({"model": "base"}, [], measured)
        self.assertEqual(len(hints), 1)
        self.assertIn("tiny", hints[0])
        self.assertIn("0.6x realtime", hints[0])


class SourceSaveTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "config.json"
        self.path.write_text(json.dumps({"post": {}, "sources": {"whitelist": []}}))

    def test_sources_save_format_series_and_library(self):
        from clipforge.webui import _save_config_updates
        res = _save_config_updates(self.path, {"whitelist": [{
            "url": "https://www.youtube.com/playlist?list=abc",
            "genre": "movie", "content_type": "promo",
            "series": "Season 2", "source_name": "streamex", "every": 24}]})
        self.assertTrue(res.get("saved"), res)
        saved = json.loads(self.path.read_text())["sources"]["whitelist"][0]
        self.assertEqual(saved["content_type"], "promo")
        self.assertEqual(saved["series"], "Season 2")
        self.assertEqual(saved["source_name"], "streamex")
        self.assertEqual(saved["genre"], "movie")

    def test_sources_save_a_site_and_account_pin(self):
        from clipforge import accounts
        from clipforge.webui import _save_config_updates
        with mock.patch.object(
                accounts, "accounts", return_value=[{"id": "dailysync"}]):
            ok = _save_config_updates(self.path, {"whitelist": [{
                "url": "https://archive.org/details/Dragnet1951",
                "routes": [{"platform": "youtube", "account": "dailysync"},
                           {"platform": "tiktok", "account": ""}]}]})
        self.assertTrue(ok.get("saved"), ok)
        saved = json.loads(self.path.read_text())["sources"]["whitelist"][0]
        self.assertEqual(saved["routes"],
                         {"youtube": "dailysync", "tiktok": ""})

    def test_a_source_account_needs_its_site_and_a_known_id(self):
        from clipforge import accounts
        from clipforge.webui import _save_config_updates
        no_site = _save_config_updates(self.path, {"whitelist": [{
            "url": "https://x.test/v", "account": "dailysync"}]})
        self.assertFalse(no_site.get("saved"))
        self.assertIn("site", no_site["error"])
        with mock.patch.object(
                accounts, "accounts", return_value=[{"id": "dailysync"}]):
            unknown = _save_config_updates(self.path, {"whitelist": [{
                "url": "https://x.test/v", "platform": "youtube",
                "account": "ghost"}]})
        self.assertFalse(unknown.get("saved"))
        self.assertIn("unknown", unknown["error"])

    def test_pick_mode_saves_and_validates(self):
        from clipforge.webui import _save_config_updates
        ok = _save_config_updates(self.path, {"whitelist": [
            {"url": "https://x.test/playlist", "content_type": "episode", "pick": "random"}]})
        self.assertTrue(ok.get("saved"), ok)
        self.assertEqual(json.loads(self.path.read_text())["sources"]["whitelist"][0]["pick"], "random")
        bad = _save_config_updates(self.path, {"whitelist": [
            {"url": "https://x.test/v", "pick": "shuffle"}]})
        self.assertFalse(bad.get("saved"))
        self.assertIn("pick", bad["error"])

    def test_a_provider_choice_sets_both_endpoint_and_model(self):
        # switching the host but keeping the old model is a 404 nobody can read
        from clipforge.webui import _save_config_updates
        ok = _save_config_updates(self.path, {"ai_provider": "ollama"})
        self.assertTrue(ok.get("saved"), ok)
        ai = json.loads(self.path.read_text())["ai"]
        self.assertEqual(ai["base_url"], "http://127.0.0.1:11434/v1")
        self.assertEqual(ai["model"], "qwen3:8b")
        bad = _save_config_updates(self.path, {"ai_provider": "nope"})
        self.assertFalse(bad.get("saved"))

    def test_transcript_model_must_be_a_real_size(self):
        from clipforge.webui import _save_config_updates
        self.assertTrue(_save_config_updates(self.path, {"whisper_model": "small"}).get("saved"))
        self.assertEqual(json.loads(self.path.read_text())["edit"]["whisper"]["model"], "small")
        self.assertFalse(_save_config_updates(self.path, {"whisper_model": "huge"}).get("saved"))

    def test_a_genre_can_pick_its_own_transcript_model(self):
        from clipforge.webui import _save_config_updates
        ok = _save_config_updates(self.path, {"whisper_genre": {"sitcom": "small",
                                                               "news": "base"}})
        self.assertTrue(ok.get("saved"), ok)
        by = json.loads(self.path.read_text())["edit"]["whisper"]["by_genre"]
        self.assertEqual(by, {"sitcom": "small", "news": "base"})
        # emptying one goes back to the default, without dropping the others
        _save_config_updates(self.path, {"whisper_genre": {"sitcom": ""}})
        wh = json.loads(self.path.read_text())["edit"]["whisper"]
        self.assertEqual(wh["by_genre"], {"news": "base"})
        _save_config_updates(self.path, {"whisper_genre": {"news": ""}})
        self.assertNotIn("by_genre", json.loads(self.path.read_text())["edit"]["whisper"])

    def test_a_genre_transcript_pick_is_validated(self):
        from clipforge.webui import _save_config_updates
        self.assertFalse(_save_config_updates(
            self.path, {"whisper_genre": {"sitcom": "huge"}}).get("saved"))
        self.assertFalse(_save_config_updates(
            self.path, {"whisper_genre": {"podcast": "small"}}).get("saved"))
        self.assertFalse(_save_config_updates(
            self.path, {"whisper_genre": ["sitcom"]}).get("saved"))

    def test_a_custom_ai_endpoint_must_be_http(self):
        from clipforge.webui import _save_config_updates
        self.assertFalse(_save_config_updates(self.path, {"ai_base": "ftp://x/v1"}).get("saved"))
        self.assertTrue(_save_config_updates(self.path, {"ai_base": "http://box:8080/v1"}).get("saved"))
        self.assertEqual(json.loads(self.path.read_text())["ai"]["base_url"], "http://box:8080/v1")

    def test_a_dashboard_save_keeps_source_notes_and_untouched_pins(self):
        from clipforge.webui import _save_config_updates
        self.path.write_text(json.dumps({"post": {}, "sources": {"whitelist": [
            {"url": "https://archive.org/details/Dragnet1951",
             "routes": {"youtube": "dailysync"},
             "_comment": "public-domain cop show, pin it to the second channel"}]}}))
        # the editor sends only what it knows about; routes are not in this body
        ok = _save_config_updates(self.path, {"whitelist": [{
            "url": "https://archive.org/details/Dragnet1951", "genre": "series"}]})
        self.assertTrue(ok.get("saved"), ok)
        saved = json.loads(self.path.read_text())["sources"]["whitelist"][0]
        self.assertEqual(saved["_comment"],
                         "public-domain cop show, pin it to the second channel")
        self.assertEqual(saved["routes"], {"youtube": "dailysync"})

    def test_unknown_format_is_rejected(self):
        from clipforge.webui import _save_config_updates
        res = _save_config_updates(self.path, {"whitelist": [
            {"url": "https://x.test/v", "content_type": "documentary"}]})
        self.assertFalse(res.get("saved"))
        self.assertIn("content_type", res["error"])


if __name__ == "__main__":
    unittest.main()
