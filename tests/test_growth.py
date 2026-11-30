"""Follower tracking and the growth report built on top of state."""
import io
import json
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import main as M
from clipforge import growth, metrics
from clipforge.state import State


def _cfg(tmp: Path) -> dict:
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    return {"_paths": {"data": data, "state": data / "state.json", "out": data / "out",
                       "raw": data / "raw"},
            "post": {"youtube": {"enabled": True, "max_per_day": 3},
                     "tiktok": {"enabled": True, "max_per_day": 3},
                     "instagram": {"enabled": False}},
            "alerts": {}}


def _stamp(days_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))


def _clip(key: str, views: int, likes: int = 0, age_days: float = 10,
          platform: str = "youtube", series: str = "Dragnet",
          hook: str = "Wait for it…", hour: int | None = None) -> dict:
    """One state item with metrics; `hour` places its post time (UTC)."""
    if hour is None:
        at = _stamp(age_days)
    else:
        g = time.gmtime(time.time() - age_days * 86400)
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.struct_time(
            (g.tm_year, g.tm_mon, g.tm_mday, hour, 0, 0, g.tm_wday, g.tm_yday, 0)))
    return {key: {
        "title": f"{key} title", "edited": "/tmp/x.mp4", "series": series,
        "source_name": series, "hook": hook, "hook_template": hook,
        "posted": {platform: True}, "posted_at": {platform: at},
        "posted_account": {platform: "default"},
        "metrics": {platform: {"views": views, "likes": likes, "comments": 0}},
    }}


class FollowerTrackingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))
        self.st = State(self.cfg["_paths"]["state"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_changed_count_becomes_a_new_sample_and_duplicates_do_not(self):
        metrics._note_follower(self.st, "youtube", "default", 100)
        metrics._note_follower(self.st, "youtube", "default", 100)
        self.assertEqual(len(self.st.d["_followers"]["youtube"]["default"]["samples"]), 1)
        metrics._note_follower(self.st, "youtube", "default", 104)
        rec = self.st.d["_followers"]["youtube"]["default"]
        self.assertEqual(rec["count"], 104)
        self.assertEqual([s[1] for s in rec["samples"]], [100, 104])

    def test_gain_needs_two_samples_inside_the_window(self):
        metrics._note_follower(self.st, "youtube", "default", 100)
        self.assertIsNone(metrics.follower_rows(self.st, days=7)[0]["gain"])
        rec = self.st.d["_followers"]["youtube"]["default"]
        now = time.time()
        rec["samples"] = [[now - 3 * 86400, 100], [now, 120]]
        rec["count"] = 120
        row = metrics.follower_rows(self.st, days=7)[0]
        self.assertEqual(row["count"], 120)
        self.assertEqual(row["gain"], 20)
        # an old baseline outside the window is not "this week's" growth
        rec["samples"] = [[now - 30 * 86400, 40], [now, 120]]
        self.assertIsNone(metrics.follower_rows(self.st, days=7)[0]["gain"])

    def test_youtube_subscribers_are_read_per_channel(self):
        token = Path(self.tmp.name) / "token.json"
        token.write_text("{}")

        class Req:
            def execute(self):
                return {"items": [{"statistics": {"subscriberCount": "1234"}}]}

        class Channels:
            def list(self, **kw):
                return Req()

        class Svc:
            def channels(self):
                return Channels()

        with mock.patch("clipforge.accounts.accounts",
                        return_value=[{"id": "default", "enabled": True}] * 1), \
             mock.patch("clipforge.accounts.token_file_for", return_value=token), \
             mock.patch("clipforge.posters.youtube._service", return_value=Svc()):
            self.assertEqual(metrics.yt_followers(self.cfg), {"default": 1234})

    def test_tiktok_followers_use_that_pages_token(self):
        resp = mock.Mock()
        resp.json.return_value = {"data": {"user": {"follower_count": 891}}}
        resp.raise_for_status.return_value = None
        with mock.patch("clipforge.accounts.accounts",
                        return_value=[{"id": "speed", "enabled": True}]), \
             mock.patch("clipforge.accounts.resolved",
                        return_value={"TIKTOK_ACCESS_TOKEN": "tok"}), \
             mock.patch("requests.get", return_value=resp) as get:
            self.assertEqual(metrics.tiktok_followers(self.cfg), {"speed": 891})
        self.assertIn("Authorization", get.call_args[1]["headers"])

    def test_collect_followers_persists_to_state(self):
        with mock.patch("clipforge.metrics.yt_followers", return_value={"default": 10}), \
             mock.patch("clipforge.metrics.tiktok_followers", return_value={}):
            rows = metrics.collect_followers(self.cfg, self.st)
        self.assertEqual(rows[0]["count"], 10)
        self.assertEqual(State(self.cfg["_paths"]["state"]).d["_followers"]["youtube"]
                         ["default"]["count"], 10)


class GrowthReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))
        self.st = State(self.cfg["_paths"]["state"])
        # tests must not read the machine's real accounts file
        self._accounts = mock.patch(
            "clipforge.accounts.accounts",
            return_value=[{"id": "default", "label": "Primary", "enabled": True}])
        self._accounts.start()

    def tearDown(self):
        self._accounts.stop()
        self.tmp.cleanup()

    def _add(self, *items):
        for item in items:
            self.st.d.update(item)
        self.st._save()

    def test_platforms_rank_views_per_day_and_keep_follower_growth(self):
        self._add(_clip("yt:aa#hl01", 1000, 10), _clip("yt:bb#hl01", 100))
        now = time.time()
        self.st.d["_followers"] = {"youtube": {"default": {
            "count": 250, "at": round(now),
            "samples": [[round(now - 2 * 86400), 200], [round(now), 250]]}}}
        rep = growth.report(self.cfg, self.st)
        yt = next(p for p in rep["platforms"] if p["platform"] == "youtube")
        self.assertEqual(yt["posts"], 2)
        self.assertEqual(yt["views"], 1100)
        self.assertEqual(yt["per_day"], 110.0)   # 100/day + 10/day
        self.assertEqual(yt["followers"], 250)
        self.assertEqual(yt["gain"], 50)
        self.assertEqual(yt["top"][0]["key"], "yt:aa#hl01")
        tt = next(p for p in rep["platforms"] if p["platform"] == "tiktok")
        self.assertTrue(tt["enabled"])
        self.assertEqual(tt["posts"], 0)

    def test_each_account_is_named_and_kept_separate(self):
        a = _clip("yt:aa#hl01", 1000, hour=None)
        b = _clip("yt:bb#hl01", 200, hour=None, hook="Speed opener")
        b["yt:bb#hl01"]["posted_account"] = {"youtube": "speed"}
        self._add(a, b)
        now = time.time()
        self.st.d["_followers"] = {
            "youtube": {
                "default": {"count": 500, "at": round(now),
                            "samples": [[round(now - 86400), 450], [round(now), 500]]},
                "speed": {"count": 30, "at": round(now),
                          "samples": [[round(now), 30]]},
            }}
        pages = [{"id": "default", "label": "Daily Sync", "enabled": True},
                 {"id": "speed", "label": "Speed Clips", "enabled": True}]
        with mock.patch("clipforge.accounts.accounts", return_value=pages):
            rep = growth.report(self.cfg, self.st)
        yt = next(p for p in rep["platforms"] if p["platform"] == "youtube")
        by_acct = {x["account"]: x for x in yt["accounts"]}
        self.assertEqual(set(by_acct), {"default", "speed"})
        self.assertEqual(by_acct["default"]["label"], "Daily Sync")
        self.assertEqual(by_acct["default"]["followers"], 500)
        self.assertEqual(by_acct["default"]["gain"], 50)
        self.assertEqual(by_acct["speed"]["label"], "Speed Clips")
        self.assertEqual(by_acct["speed"]["followers"], 30)
        self.assertIsNone(by_acct["speed"]["gain"])
        # each page keeps its own opener/source evidence
        self.assertEqual(by_acct["speed"]["hooks"][0]["sample"], "Speed opener")
        self.assertIn("Speed opener", growth.render(rep))
        # platform row is the sum; gain is unknown because one page has no baseline
        self.assertEqual(yt["followers"], 530)
        self.assertIsNone(yt["gain"])
        self.assertIn("Daily Sync", growth.render(rep))
        self.assertIn("Speed Clips", growth.render(rep))
        self.assertTrue(any("YouTube/Speed Clips" in r for r in rep["recommend"]))

    def test_an_account_on_a_switched_off_platform_is_marked_off(self):
        self.cfg["post"]["tiktok"]["enabled"] = False
        self._add(_clip("tt:aa#hl01", 500, platform="tiktok"))
        rep = growth.report(self.cfg, self.st)
        tt = next(p for p in rep["platforms"] if p["platform"] == "tiktok")
        self.assertFalse(tt["enabled"])
        self.assertTrue(tt["accounts"])
        self.assertFalse(tt["accounts"][0]["enabled"])
        # no pacing/follower advice for a platform that is turned off
        self.assertFalse(any(r.startswith("TikTok/") for r in rep["recommend"]))

    def test_recommendations_are_backed_by_the_numbers(self):
        self._add(_clip("yt:aa#hl01", 400, series="Dragnet"),
                  _clip("yt:bb#hl01", 300, series="Dragnet"),
                  _clip("yt:cc#hl01", 10, series="Other"))
        rep = growth.report(self.cfg, self.st)
        joined = " ".join(rep["recommend"])
        self.assertIn("Dragnet", joined)
        self.assertIn("views/day", joined)
        # two clips at most: no bogus "best time" claim
        self.assertIsNone(rep["best_hour"])

    def test_best_hour_needs_enough_distinct_posts(self):
        # six strong clips at 18:00, two weak ones at 09:00/12:00 so the hour
        # has three distinct buckets and the top quartile clearly points at 18
        self._add(*[_clip(f"yt:{i}#hl01", 500 + i if i < 6 else 10,
                          age_days=5, hour=18 if i < 6 else (9 if i == 6 else 12))
                    for i in range(8)])
        hour = growth._best_hour(growth._clip_rows(self.st))
        self.assertIsNotNone(hour)
        self.assertEqual(hour["hour"], 18)

    def test_a_platform_with_no_posts_is_told_to_post(self):
        rep = growth.report(self.cfg, self.st)
        self.assertTrue(any("got 0 post(s)" in r for r in rep["recommend"]))

    def test_render_is_readable_and_includes_followers(self):
        self._add(_clip("yt:aa#hl01", 1000))
        self.st.d["_followers"] = {"youtube": {"default": {
            "count": 120, "at": round(time.time()),
            "samples": [[round(time.time() - 86400), 100], [round(time.time()), 120]]}}}
        text = growth.render(growth.report(self.cfg, self.st))
        self.assertIn("views/day", text)
        self.assertIn("120 subs (+20/7d)", text)
        self.assertNotIn("((", text)
        self.assertIn("what to cut next", text)

    def test_the_cli_prints_json_and_can_refresh(self):
        self._add(_clip("yt:aa#hl01", 1000))
        buf = io.StringIO()
        with mock.patch("clipforge.metrics.collect",
                        return_value=[]) as collect, redirect_stdout(buf):
            self.assertEqual(M.cmd_growth(self.cfg, as_json=True, refresh=True), 0)
        collect.assert_called_once()
        rep = json.loads(buf.getvalue())
        self.assertIn("platforms", rep)
        self.assertEqual(rep["measured_posts"], 1)


if __name__ == "__main__":
    unittest.main()
