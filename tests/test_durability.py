"""Unattended-for-months safety: idle guard, hard post cap, watchdog alerts."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import main as M
from clipforge import accounts, watchdog
from clipforge.state import State

OLD_STAMP = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 100 * 3600))


class Recorder:
    def __init__(self):
        self.calls = []

    def post(self, path, caption="", account=None):
        self.calls.append(Path(path).name)
        return f"ok(id-{Path(path).stem})"


class _Env(unittest.TestCase):
    """Temp account/cred stores so no test touches the real secrets/."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE", "TIKTOK_ACCESS_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)
        self.cfg = M.load_config()
        self.cfg["_paths"] = {"data": self.dir, "raw": self.dir / "raw", "out": self.dir / "out",
                              "state": self.dir / "state.json", "secrets": self.dir}
        self.cfg["post"] = {"approve": False, "max_per_day": 0, "spacing_minutes": 0,
                            "max_per_run": 0, "tiktok": {"enabled": True, "max_per_day": 9}}
        self.cfg["fetch"]["clips_per_run"] = 1

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _ready_account(self):
        rec = accounts.add("tiktok", "Phone page")
        accounts.set_creds("tiktok", rec["id"], {"TIKTOK_ACCESS_TOKEN": "tok-x"})
        return rec


class IdleGuardTests(_Env):
    def _run(self, **kw):
        with mock.patch.object(M.F, "fetch_youtube_whitelist", return_value=[]) as wl, \
             mock.patch.object(M.F, "fetch_stock", return_value=[]) as stock, \
             mock.patch.object(M, "_post_pending") as posting:
            rc = M.cmd_once(self.cfg, 5, True, **kw)
        return rc, wl, stock, posting

    def test_nothing_is_downloaded_when_no_page_can_post(self):
        rc, wl, stock, posting = self._run()
        self.assertEqual(rc, 0)
        wl.assert_not_called()
        stock.assert_not_called()
        posting.assert_not_called()

    def test_a_ready_page_starts_the_pipeline(self):
        self._ready_account()
        rc, wl, _stock, posting = self._run()
        self.assertEqual(rc, 0)
        wl.assert_called_once()
        posting.assert_called_once()

    def test_force_builds_the_queue_without_credentials(self):
        rc, wl, _stock, _posting = self._run(force=True)
        self.assertEqual(rc, 0)
        wl.assert_called_once()


class StockConfigTests(_Env):
    def test_missing_stock_section_does_not_crash_the_run(self):
        from clipforge import fetch
        cfg = dict(self.cfg)
        cfg.pop("sources", None)
        self.assertEqual(fetch.fetch_stock(cfg, 5), [])
        self.assertEqual(fetch._fetch_pixabay(cfg, 5), [])

    def test_stock_disabled_returns_nothing(self):
        from clipforge import fetch
        cfg = dict(self.cfg)
        cfg["sources"] = {"stock": {"enabled": False, "queries": ["action"]}}
        self.assertEqual(fetch.fetch_stock(cfg, 5), [])


class HardCapTests(_Env):
    def setUp(self):
        super().setUp()
        self.st = State(self.cfg["_paths"]["state"])
        self.rec = Recorder()
        self._old = M.POSTERS.get("tiktok")
        M.POSTERS["tiktok"] = self.rec
        self._ready_account()

    def tearDown(self):
        if self._old is None:
            M.POSTERS.pop("tiktok", None)
        else:
            M.POSTERS["tiktok"] = self._old
        super().tearDown()

    def test_cap_limits_this_run_and_leaves_the_rest_queued(self):
        for i in range(3):
            self.st.d[f"c{i}"] = {"edited": f"c{i}.mp4", "title": f"c{i}",
                                  "posted": {}, "posted_at": {}}
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False, hard_cap=1)
        self.assertEqual(len(self.rec.calls), 1)
        left = [k for k, v in self.st.d.items() if not v.get("posted", {}).get("tiktok")]
        self.assertEqual(len(left), 2, "the rest must stay queued for the next run")

    def test_zero_means_no_cap(self):
        for i in range(3):
            self.st.d[f"c{i}"] = {"edited": f"c{i}.mp4", "title": f"c{i}",
                                  "posted": {}, "posted_at": {}}
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False, hard_cap=0)
        self.assertEqual(len(self.rec.calls), 3)


class WatchdogTests(_Env):
    def _snap(self, **kw):
        base = {"pending": 3, "last_post_h": 100.0, "disk_free_gb": 20.0,
                "disk_free_pct": 40.0, "token_warnings": []}
        base.update(kw)
        return base

    def _keys(self, snap, ready=True, age=None):
        return [a["key"] for a in watchdog.evaluate(snap, ready, age)]

    def test_stalled_queue_is_reported(self):
        self.assertEqual(self._keys(self._snap()), ["stalled"])

    def test_no_alert_while_posting_normally(self):
        self.assertEqual(self._keys(self._snap(last_post_h=2.0)), [])

    def test_never_posted_but_queue_is_old(self):
        self.assertEqual(self._keys(self._snap(last_post_h=None), age=60), ["stalled"])
        self.assertEqual(self._keys(self._snap(last_post_h=None), age=1), [])

    def test_no_pages_means_nothing_to_stall(self):
        self.assertEqual(self._keys(self._snap(), ready=False), [])

    def test_empty_queue_is_not_a_stall(self):
        self.assertEqual(self._keys(self._snap(pending=0)), [])

    def test_disk_alerts_on_bytes_or_percent(self):
        self.assertEqual(self._keys(self._snap(last_post_h=1.0, disk_free_gb=1.0)), ["disk"])
        self.assertEqual(self._keys(self._snap(last_post_h=1.0, disk_free_pct=2.0)), ["disk"])

    def test_expiring_token_is_reported(self):
        snap = self._snap(last_post_h=1.0, token_warnings=["tiktok: token expires in 12h"])
        self.assertEqual(self._keys(snap), ["tokens"])

    def test_check_delivers_and_prints(self):
        f = self.dir / "old.mp4"
        f.write_bytes(b"x")
        old = time.time() - 100 * 3600
        os.utime(f, (old, old))
        self._ready_account()
        st = State(self.cfg["_paths"]["state"])
        st.d["old"] = {"edited": str(f), "title": "old", "posted": {}, "posted_at": {"tiktok": OLD_STAMP}}
        sent = []
        with mock.patch.object(watchdog.alerts, "notify",
                               side_effect=lambda *a, **k: sent.append(a[2]) or True):
            keys = watchdog.check(self.cfg, st, ["tiktok"])
        self.assertIn("stalled", keys)
        self.assertIn("stalled", sent)

    def test_check_never_raises(self):
        with mock.patch.object(watchdog.health, "snapshot", side_effect=RuntimeError("boom")):
            self.assertEqual(watchdog.check(self.cfg, State(self.cfg["_paths"]["state"]), ["tiktok"]), [])


if __name__ == "__main__":
    unittest.main()
