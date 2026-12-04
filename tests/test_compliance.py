"""Compliance checks, the TikTok 1-minute floor, and YouTube draft uploads."""
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import main as M
from clipforge import compliance, publishing
from clipforge.highlight import length_from_config


def base(**over):
    cfg = {
        "post": {"mode": "manual", "max_per_day": 8, "spacing_minutes": 20,
                 "max_per_run": 3, "review_minutes": 30,
                 "tiktok": {"enabled": True, "max_per_day": 3}},
        "quality": {"enabled": True, "block_words": ["leaked"]},
        "long_video_highlights": {"min_clip_seconds": 62, "max_clip_seconds": 95},
        "caption": {"credit": "via {source}"},
        "sources": {"whitelist": [{"url": "https://x.test/film", "source_name": "Streamex",
                                   "content_type": "promo"}]},
    }
    for k, v in over.items():
        cfg[k] = v
    return cfg


def find(rows, area):
    return [r for r in rows if r["area"] == area]


class ClipLengthTests(unittest.TestCase):
    def test_defaults_clear_the_tiktok_floor(self):
        lo, hi = length_from_config({})
        self.assertGreater(lo, 60, "TikTok pays nothing under a minute")
        self.assertGreater(hi, lo)

    def test_config_overrides_and_clamps(self):
        self.assertEqual(length_from_config({"min_clip_seconds": 30,
                                             "max_clip_seconds": 60}), (30.0, 60.0))
        lo, hi = length_from_config({"min_clip_seconds": 0, "max_clip_seconds": 10})
        self.assertEqual(lo, 1.0)
        self.assertGreaterEqual(hi, lo)

    def test_garbage_values_fall_back_to_the_default(self):
        lo, hi = length_from_config({"min_clip_seconds": "long",
                                     "max_clip_seconds": None})
        self.assertGreater(lo, 60)

    def _windows(self, lo, hi):
        from clipforge.highlight import find_windows
        # one sentence every 5 s, 10 minutes of speech
        sents = [{"text": f"Sentence number {i}.", "start": i * 5.0,
                  "end": (i + 1) * 5.0, "words": 18} for i in range(120)]
        windows, _pace = find_windows(sents, lo, hi)
        return [w[-1]["end"] - w[0]["start"] for w in windows]

    def test_default_windows_clear_a_minute(self):
        lo, hi = length_from_config({})
        for dur in self._windows(lo, hi)[:-1]:  # the tail window can be shorter
            self.assertGreaterEqual(dur, 60, f"a {dur}s clip would earn nothing on TikTok")
            self.assertLessEqual(dur, hi)

    def test_the_short_window_is_still_available(self):
        for dur in self._windows(30, 60)[:-1]:
            self.assertLessEqual(dur, 60)


class ComplianceTests(unittest.TestCase):
    def test_a_clean_config_has_no_risks(self):
        rows = compliance.checks(base())
        self.assertFalse([r for r in rows if r["level"] == "risk"])

    def test_short_clips_are_flagged_for_tiktok(self):
        rows = compliance.checks(base(long_video_highlights={
            "min_clip_seconds": 30, "max_clip_seconds": 60}))
        self.assertTrue(any("Creator Rewards" in r["message"]
                            for r in find(rows, "clip length")))

    def test_long_enough_clips_pass(self):
        rows = find(compliance.checks(base()), "clip length")
        self.assertEqual(rows[0]["level"], "ok")

    def test_a_ceiling_past_three_minutes_is_flagged(self):
        rows = find(compliance.checks(base(long_video_highlights={
            "min_clip_seconds": 62, "max_clip_seconds": 240})), "clip length")
        self.assertTrue(any(r["level"] == "warn" and "Shorts" in r["message"]
                            for r in rows))

    def test_one_minute_plus_clips_get_the_youtube_claim_warning(self):
        cfg = base()
        cfg["post"]["youtube"] = {"enabled": True, "max_per_day": 2, "privacy": "public"}
        rows = find(compliance.checks(cfg), "youtube")
        self.assertTrue(any("Content ID" in r["message"] for r in rows))
        short = base(long_video_highlights={"min_clip_seconds": 30,
                                            "max_clip_seconds": 55})
        short["post"]["youtube"] = {"enabled": True, "max_per_day": 2,
                                     "privacy": "public"}
        self.assertFalse(any("Content ID" in r["message"]
                             for r in find(compliance.checks(short), "youtube")))

    def test_gate_off_is_a_risk(self):
        cfg = base(quality={"enabled": False})
        cfg["post"]["mode"] = "manual"
        rows = compliance.checks(cfg)
        self.assertTrue(any(r["level"] == "risk" and r["area"] == "quality gate"
                            for r in rows))

    def test_auto_without_a_review_window_is_a_warning(self):
        cfg = base()
        cfg["post"]["mode"] = "auto"
        cfg["post"]["review_minutes"] = 0
        rows = find(compliance.checks(cfg), "review")
        self.assertEqual(rows[0]["level"], "warn")
        self.assertIn("quality gate", rows[0]["message"])

    def test_auto_with_a_window_is_ok(self):
        cfg = base()
        cfg["post"].update(mode="auto", review_minutes=45)
        rows = find(compliance.checks(cfg), "review")
        self.assertEqual(rows[0]["level"], "ok")
        self.assertIn("45 min", rows[0]["message"])

    def test_auto_with_the_gate_off_is_the_worst_case(self):
        cfg = base(quality={"enabled": False})
        cfg["post"]["mode"] = "auto"
        rows = find(compliance.checks(cfg), "review")
        self.assertEqual(rows[0]["level"], "risk")

    def test_uncapped_volume_is_flagged(self):
        cfg = base()
        cfg["post"]["max_per_day"] = 0
        cfg["post"]["tiktok"]["max_per_day"] = 0
        rows = find(compliance.checks(cfg), "volume")
        self.assertTrue(all(r["level"] == "warn" for r in rows))

    def test_youtube_upload_quota_ceiling(self):
        cfg = base()
        cfg["post"]["youtube"] = {"enabled": True, "max_per_day": 10, "privacy": "public"}
        rows = find(compliance.checks(cfg), "youtube")
        self.assertTrue(any("quota" in r["message"] for r in rows))
        cfg["post"]["youtube"]["max_per_day"] = 3
        rows = find(compliance.checks(cfg), "youtube")
        self.assertFalse(any("quota" in r["message"] for r in rows))

    def test_private_uploads_are_reported_as_drafts(self):
        cfg = base()
        cfg["post"]["youtube"] = {"enabled": True, "max_per_day": 2, "privacy": "private"}
        rows = find(compliance.checks(cfg), "youtube")
        self.assertTrue(any("private" in r["message"] for r in rows))

    def test_whole_episode_sources_are_flagged(self):
        cfg = base(sources={"whitelist": [
            {"url": "https://x.test/ep", "content_type": "episode"}]})
        rows = find(compliance.checks(cfg), "originality")
        self.assertTrue(any(r["level"] == "warn" for r in rows))

    def test_uncredited_library_footage_is_flagged(self):
        cfg = base(caption={"credit": ""})
        rows = find(compliance.checks(cfg), "attribution")
        self.assertEqual(rows[0]["level"], "warn")

    def test_originality_is_always_stated_as_beyond_config(self):
        rows = find(compliance.checks(base()), "originality")
        self.assertTrue(any("no setting can make reused footage original" in r["message"]
                            for r in rows))

    def test_risks_sort_first(self):
        cfg = base(quality={"enabled": False})
        cfg["post"]["mode"] = "auto"
        levels = [r["level"] for r in compliance.checks(cfg)]
        self.assertEqual(levels[0], "risk")
        self.assertEqual(levels[-1], "ok")

    def test_summary_counts_every_row(self):
        s = compliance.summary(base())
        self.assertEqual(s["ok"] + s["info"] + s["warn"] + s["risk"], len(s["rows"]))


class GateTitleTests(unittest.TestCase):
    def test_every_publishable_title_is_included(self):
        item = {
            "title": "source title",
            "ai_copy_variants": [
                {"title": "AI title", "localized": {"title": "AI localized"}}],
            "ai_copy_platform": {"tiktok": {"title": "TT override"}},
        }
        text = M._gate_titles(item)
        for title in ("source title", "AI title", "AI localized", "TT override"):
            self.assertIn(title, text)

    def test_a_clip_with_no_titles_is_empty(self):
        self.assertEqual(M._gate_titles({}), "")


class PublishOptsTests(unittest.TestCase):
    def test_youtube_privacy_comes_from_config(self):
        for privacy in ("public", "unlisted", "private"):
            cfg = {"post": {"youtube": {"privacy": privacy}}}
            self.assertEqual(M.publish_opts(cfg, "youtube"), {"privacy": privacy})

    def test_unknown_privacy_falls_back_to_public(self):
        cfg = {"post": {"youtube": {"privacy": "secret"}}}
        self.assertEqual(M.publish_opts(cfg, "youtube"), {"privacy": "public"})

    def test_other_platforms_get_no_opts(self):
        self.assertEqual(M.publish_opts({"post": {}}, "tiktok"), {})

    def test_opts_are_only_passed_to_posters_that_take_them(self):
        seen = {}

        class Old:
            def post(self, path, caption="", account=None):
                seen["old"] = account
                return "ok(old)"

        class New:
            def post(self, path, caption="", account=None, opts=None):
                seen["new"] = opts
                return "ok(new)"

        cfg = {"post": {"youtube": {"privacy": "private"}}}
        old, new = M.POSTERS.get("tiktok"), M.POSTERS.get("youtube")
        try:
            M.POSTERS["tiktok"] = Old()
            M.POSTERS["youtube"] = New()
            self.assertEqual(M._post_one("tiktok", "a.mp4", "cap", {}, cfg), "ok(old)")
            self.assertEqual(M._post_one("youtube", "a.mp4", "cap", {}, cfg), "ok(new)")
        finally:
            for plat, saved in (("tiktok", old), ("youtube", new)):
                if saved is None:
                    M.POSTERS.pop(plat, None)
                else:
                    M.POSTERS[plat] = saved
        self.assertEqual(seen["new"], {"privacy": "private"})


class YouTubePrivacyBodyTests(unittest.TestCase):
    """The privacy setting must reach the upload request, not just the config."""

    def _upload(self, opts):
        from clipforge.posters import youtube as Y

        seen = {}

        class MediaFileUpload:
            def __init__(self, *a, **k):
                pass

        http = types.ModuleType("googleapiclient.http")
        http.MediaFileUpload = MediaFileUpload

        class Request:
            def next_chunk(self):
                return {"id": "abc"}

        class Videos:
            def insert(self, part=None, body=None, media_body=None):
                seen["body"] = body
                return Request()

        class Service:
            def videos(self):
                return Videos()

        pkg = types.ModuleType("googleapiclient")
        pkg.http, pkg.discovery = http, types.ModuleType("googleapiclient.discovery")
        secrets_file = Path(tempfile.mkdtemp()) / "client_secret.json"
        secrets_file.write_text("{}")
        with mock.patch.dict(sys.modules, {"googleapiclient": pkg,
                                           "googleapiclient.http": http}), \
             mock.patch.object(Y, "CLIENT_SECRETS", str(secrets_file)), \
             mock.patch.object(Y, "_service", lambda *a, **k: Service()):
            result = Y.post("/tmp/clip.mp4", "caption", {}, opts=opts)
        return seen["body"], result

    def test_private_is_a_draft_upload(self):
        body, result = self._upload({"privacy": "private"})
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertIn("private", result)

    def test_unlisted_is_passed_through(self):
        body, _ = self._upload({"privacy": "unlisted"})
        self.assertEqual(body["status"]["privacyStatus"], "unlisted")

    def test_default_and_unknown_are_public(self):
        for opts in ({}, None, {"privacy": "secret"}):
            body, _ = self._upload(opts)
            self.assertEqual(body["status"]["privacyStatus"], "public")


class ModeUnchangedTests(unittest.TestCase):
    def test_manual_is_still_the_shipped_default(self):
        self.assertEqual(publishing.effective({"post": {"mode": "manual"}}), "manual")


if __name__ == "__main__":
    unittest.main()
