"""`main.py status`: the numbers a cron job or an SSH session needs."""
import json
import tempfile
import time
import unittest
from pathlib import Path

from clipforge import status
from clipforge.state import State


def _cfg(tmp: Path, **cfg) -> dict:
    data = tmp / "data"
    (data / "raw").mkdir(parents=True, exist_ok=True)
    (data / "out").mkdir(parents=True, exist_ok=True)
    base = {"data_dir": "data",
            "post": {"mode": "auto", "review_minutes": 30,
                     "youtube": {"enabled": True}},
            "sources": {"whitelist": [{"url": "https://x.test/a"}]},
            "_paths": {"data": data, "raw": data / "raw", "out": data / "out",
                       "state": data / "state.json"}}
    base.update(cfg)
    return base


class StatusTests(unittest.TestCase):
    def test_counts_and_waiting_are_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            st = State(cfg["_paths"]["state"])
            st.d = {
                "yt:a#hl01": {"title": "Winner", "edited": "/x/a.mp4",
                              "posted": {"youtube": True}, "metrics": {"youtube": {"views": 900, "likes": 12}}},
                "yt:b#hl01": {"title": "Waiting", "edited": "/x/b.mp4", "posted": {},
                              "approved": True},
                "yt:c#hl01": {"title": "Blocked", "edited": "/x/c.mp4", "posted": {},
                              "gate": {"ok": False, "reasons": ["nothing happens"]}},
            }
            st._save()
            s = status.summarize(cfg)
        self.assertEqual((s["rendered"], s["pending"], s["posted"]), (3, 2, 1))
        self.assertEqual(s["approved_waiting"], 1)
        self.assertEqual(s["gate_blocked"], 1)
        self.assertEqual((s["views"], s["likes"]), (900, 12))
        self.assertEqual(s["winners"], ["Winner"])
        self.assertEqual(s["sources"], 1)
        self.assertTrue(s["system_on"])

    def test_abandoned_parts_are_counted_and_flagged(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            raw = Path(cfg["_paths"]["raw"])
            dead = raw / "yt_live.mp4.part"
            dead.write_bytes(b"x" * 2048)
            old = time.time() - 10 * 3600
            import os
            os.utime(dead, (old, old))
            (raw / "fresh.mp4.part").write_bytes(b"y" * 1024)
            s = status.summarize(cfg)
        self.assertEqual(s["part_count"], 2)
        self.assertEqual(s["part_bytes"], 3072)
        self.assertEqual(s["stale_part_count"], 1)

    def test_render_mentions_the_queue_and_the_auto_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), system={"max_run_hours": 3}, schedule={"every_h": 6, "paused": True})
            text = status.render(status.summarize(cfg))
        self.assertIn("ClipForge status", text)
        self.assertIn("queue", text)
        self.assertIn("after 3h is stopped", text)
        self.assertIn("PAUSED", text)
        self.assertNotIn("running      ", text)   # no run registered in this temp data dir

    def test_zero_disables_the_auto_stop_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp), system={"max_run_hours": 0})
            text = status.render(status.summarize(cfg))
        self.assertIn("auto-stop    off", text)

    def test_json_output_is_serialisable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            json.dumps(status.summarize(cfg))

    def test_a_terminal_run_is_listed_with_its_age(self):
        from unittest import mock
        from clipforge import runlock
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            with mock.patch.dict("os.environ", {"CLIPFORGE_DASHBOARD": "0"}):
                runlock.register(cfg, "once")
            try:
                s = status.summarize(cfg)
                text = status.render(s)
            finally:
                runlock.unregister(cfg)
        self.assertEqual(s["cli_runs"][0]["name"], "once")
        self.assertEqual(s["cli_runs"][0]["pid"], runlock.os.getpid())
        self.assertIn("once (", text)
        self.assertIn("pid", text)

    def test_dashboard_runs_are_not_called_cli_runs(self):
        from unittest import mock
        from clipforge import runlock
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            with mock.patch.dict("os.environ", {"CLIPFORGE_DASHBOARD": "1"}):
                runlock.register(cfg, "once")
            try:
                self.assertEqual(status.summarize(cfg)["cli_runs"], [])
            finally:
                runlock.unregister(cfg)


class RunLimitTests(unittest.TestCase):
    def test_default_and_overrides(self):
        from clipforge.config import max_run_hours
        self.assertEqual(max_run_hours({}), 6.0)
        self.assertEqual(max_run_hours({"system": {"max_run_hours": 2}}), 2.0)
        self.assertEqual(max_run_hours({"system": {"max_run_hours": "1.5"}}), 1.5)
        self.assertEqual(max_run_hours({"system": {"max_run_hours": "nonsense"}}), 6.0)
        self.assertEqual(max_run_hours({"system": {"max_run_hours": -3}}), 0.0)


if __name__ == "__main__":
    unittest.main()
