"""Posting with several accounts per platform: no duplicates, quotas, fan-out."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import main as M
from clipforge import accounts
from clipforge.state import State


class Recorder:
    """Fake poster that records which account got which clip."""

    def __init__(self, fail=False):
        self.calls: list[tuple[str, str, str]] = []  # (path, account_id, token)
        self.fail = fail

    def post(self, path, caption="", account=None):
        acct = account or {}
        token = acct.get("TIKTOK_ACCESS_TOKEN") or ""
        aid = token[len("tok-"):] if token.startswith("tok-") else (token or "?")
        self.calls.append((Path(path).name, aid, token))
        return "fail(boom)" if self.fail else f"ok(id-{Path(path).stem})"


class AccountPostingTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE", "TIKTOK_ACCESS_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)  # only the accounts below count
        self.cfg = {
            "_paths": {"data": self.dir, "state": self.dir / "state.json", "out": self.dir / "out"},
            "post": {"approve": False, "max_per_day": 0, "spacing_minutes": 0,
                     "max_per_run": 0, "tiktok": {"enabled": True, "max_per_day": 2}},
            "caption": {"enabled": True},
        }
        self.st = State(self.cfg["_paths"]["state"])
        self.rec = Recorder()
        self._old = M.POSTERS.get("tiktok")
        M.POSTERS["tiktok"] = self.rec

    def tearDown(self):
        if self._old is not None:
            M.POSTERS["tiktok"] = self._old
        else:
            M.POSTERS.pop("tiktok", None)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _accounts(self, n: int, cap: int) -> list[str]:
        ids = []
        for i in range(n):
            rec = accounts.add("tiktok", f"Channel {i}")
            accounts.set_creds("tiktok", rec["id"], {"TIKTOK_ACCESS_TOKEN": f"tok-{rec['id']}"})
            accounts.update("tiktok", rec["id"], max_per_day=cap)
            ids.append(rec["id"])
        return ids

    def _clip(self, key: str) -> None:
        self.st.d[key] = {"edited": f"{key}.mp4", "title": key, "posted": {}, "posted_at": {}}

    def test_clips_are_spread_across_accounts(self):
        ids = self._accounts(2, cap=2)
        for i in range(4):
            self._clip(f"clip{i}")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(len(self.rec.calls), 4)
        per_account = {}
        for _name, aid, _tok in self.rec.calls:
            per_account[aid] = per_account.get(aid, 0) + 1
        self.assertEqual(sorted(per_account), sorted(ids))
        self.assertEqual(sorted(per_account.values()), [2, 2])

    def test_account_filters_hold_clips_they_do_not_take(self):
        promo = accounts.add("tiktok", "Movie promos")
        accounts.set_creds("tiktok", promo["id"], {"TIKTOK_ACCESS_TOKEN": "tok-promo"})
        accounts.update("tiktok", promo["id"], accepts={"types": ["promo"], "genres": ["movie"]})
        self._clip("promo1")
        self._clip("sitcom1")
        self.st.set_meta("promo1", content_type="promo", genre="movie")
        self.st.set_meta("sitcom1", content_type="clip", genre="sitcom")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual([c[0] for c in self.rec.calls], ["promo1.mp4"])
        self.assertFalse(self.st.d["sitcom1"].get("posted", {}).get("tiktok"))

    def test_a_source_route_pins_the_account(self):
        ids = self._accounts(2, cap=3)
        self._clip("routed")
        self.st.set_meta("routed", route_platform="tiktok",
                         route_account=ids[1])
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual([c[1] for c in self.rec.calls], [ids[1]])
        self.assertTrue(self.st.d["routed"]["posted"]["tiktok"])

    def test_a_source_route_to_a_switched_off_site_holds_the_clip(self):
        self._accounts(1, cap=3)
        self._clip("held")
        # the fixture enables tiktok only; a pin to youtube must not fall back
        self.st.set_meta("held", route_platform="youtube")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [])
        self.assertFalse(self.st.d["held"].get("posted", {}).get("tiktok"))

    def test_a_route_to_a_missing_account_never_falls_back(self):
        self._accounts(2, cap=3)
        self._clip("pin")
        self.st.set_meta("pin", route_platform="tiktok", route_account="gone")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [])
        self.assertFalse(self.st.d["pin"].get("posted", {}).get("tiktok"))

    def test_same_clip_is_never_posted_twice_on_a_platform(self):
        self._accounts(3, cap=3)
        self._clip("only-one")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)   # first account gets it
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)   # nothing left to do
        self.assertEqual(len(self.rec.calls), 1)
        self.assertTrue(self.st.d["only-one"]["posted"]["tiktok"])
        self.assertEqual(len(self.st.d["only-one"]["posted_account"]), 1)

    def test_daily_quota_holds_the_rest_until_tomorrow(self):
        self._accounts(1, cap=1)
        for i in range(3):
            self._clip(f"clip{i}")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(len(self.rec.calls), 1, "one account, one post per day")
        self.assertEqual(sum(1 for k in self.st.d if self.st.d[k]["posted"].get("tiktok")), 1)

    def test_quota_is_per_account_not_per_platform(self):
        self._accounts(3, cap=1)
        for i in range(3):
            self._clip(f"clip{i}")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(len(self.rec.calls), 3, "each account contributes one post")

    def test_failed_posts_do_not_consume_quota(self):
        self._accounts(1, cap=1)
        self.rec.fail = True
        self._clip("bad")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertFalse(self.st.d["bad"]["posted"]["tiktok"])
        self.assertNotIn("bad", self.st.d.get("posted_account", {}) or {})
        # tomorrow's budget is untouched: the same clip can be retried
        self.rec.fail = False
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertTrue(self.st.d["bad"]["posted"]["tiktok"])

    def test_no_ready_account_leaves_clips_queued(self):
        accounts.add("tiktok", "unconfigured")  # exists, no credentials
        self._clip("waiting")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [])
        self.assertFalse(self.st.d["waiting"]["posted"].get("tiktok"))

    def test_quality_gate_blocks_until_overridden(self):
        self._accounts(1, cap=3)
        self._clip("risky")
        self.cfg["quality"] = {"enabled": True}

        real = M.quality.check
        M.quality.check = lambda *a, **k: {"ok": False, "reasons": ["mostly black"],
                                           "hash": "beef", "stamp": "1:1"}
        try:
            M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
            self.assertEqual(self.rec.calls, [], "a blocked clip must not be published")
            self.assertIn("mostly black", self.st.d["risky"]["gate"]["reasons"])

            self.st.set_meta("risky", gate_override=True)  # dashboard 'Post anyway'
            M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
            self.assertEqual(len(self.rec.calls), 1)
        finally:
            M.quality.check = real

    def test_failed_post_is_remembered_and_cleared_on_success(self):
        self._accounts(1, cap=3)
        self._clip("flaky")
        self.rec.fail = True
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertIn("tiktok", self.st.d["flaky"]["post_errors"])
        self.assertTrue(self.st.d["flaky"]["post_errors"]["tiktok"].startswith("fail"))

        self.rec.fail = False
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertTrue(self.st.d["flaky"]["posted"]["tiktok"])
        self.assertNotIn("tiktok", self.st.d["flaky"].get("post_errors") or {})

    def test_platform_default_cap_applies_when_account_has_none(self):
        self.cfg["post"]["tiktok"]["max_per_day"] = 0  # no cap anywhere
        self._accounts(2, cap=0)
        for i in range(5):
            self._clip(f"clip{i}")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(len(self.rec.calls), 5)


class PostedTodayCounterTests(unittest.TestCase):
    def test_counts_only_today_and_attributes_the_account(self):
        st = State(Path(tempfile.mkdtemp()) / "state.json")
        today = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        st.d["a"] = {"posted": {"tiktok": True}, "posted_at": {"tiktok": today},
                     "posted_account": {"tiktok": "brand-a"}}
        st.d["b"] = {"posted": {"tiktok": True}, "posted_at": {"tiktok": "2020-01-01T00:00:00Z"},
                     "posted_account": {"tiktok": "brand-b"}}
        st.d["c"] = {"posted": {"youtube": True}, "posted_at": {"youtube": today}}  # legacy, no account
        counts = M._posted_today_by_account(st)
        self.assertEqual(counts["tiktok"], {"brand-a": 1})
        self.assertEqual(counts["youtube"], {"default": 1})
        self.assertEqual(M._posted_today(st), {"tiktok": 1, "youtube": 1})


if __name__ == "__main__":
    unittest.main()
