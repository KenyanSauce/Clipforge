"""Month-scale behaviour: raw pruning, state compaction, health, alerts."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from clipforge import alerts, health, housekeeping, tokens
from clipforge.state import State


class HousekeepingTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.raw = self.dir / "raw"
        self.raw.mkdir()
        self.state_path = self.dir / "state.json"
        self.st = State(self.state_path)
        self.cfg = {
            "_paths": {"data": self.dir, "raw": self.raw,
                       "state": self.state_path, "out": self.dir / "out"},
            "post": {"tiktok": {"enabled": True}},
            "storage": {"raw_keep_hours": 1},
        }

    def _file(self, name: str, age_h: float) -> Path:
        p = self.raw / name
        p.write_bytes(b"x" * 1024)
        ts = time.time() - age_h * 3600
        os.utime(p, (ts, ts))
        return p

    def _clip(self, key: str, raw: Path | None, posted: bool, edited: str):
        self.st.d[key] = {"edited": edited, "posted": {"tiktok": posted},
                          "posted_at": {"tiktok": time.strftime("%Y-%m-%dT%H:%M:%SZ")} if posted else {}}
        if raw:
            self.st.d[key]["path"] = str(raw)

    def test_old_unused_sources_are_deleted(self):
        dead = self._file("old-unused.mp4", 5)
        self.assertEqual(housekeeping.prune_raw(self.cfg, self.st)["removed"], 1)
        self.assertFalse(dead.exists())

    def test_source_still_needed_by_a_queued_clip_is_kept(self):
        live = self._file("still-needed.mp4", 10)
        self._clip("queued", live, posted=False, edited=str(live))
        housekeeping.prune_raw(self.cfg, self.st)
        self.assertTrue(live.exists(), "a clip waiting to post must keep its source")

    def test_recent_downloads_survive(self):
        young = self._file("just-downloaded.mp4", 0.1)
        housekeeping.prune_raw(self.cfg, self.st)
        self.assertTrue(young.exists())

    def test_stale_transcript_caches_are_swept(self):
        cache = self.dir / "out" / "asr_cache"
        cache.mkdir(parents=True)
        old = cache / "old.json"
        new = cache / "new.json"
        for p in (old, new):
            p.write_text('{"sents": []}')
        ts = time.time() - 40 * 86400
        os.utime(old, (ts, ts))
        self.assertEqual(housekeeping.prune_asr_cache(self.cfg), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists(), "a transcript used this month stays")

    def test_compaction_strips_dead_fields_only(self):
        self._clip("done", None, posted=True, edited=str(self.dir / "gone.mp4"))
        self.st.d["done"].update({"path": "/old/raw.mp4",
                                  "gate": {"ok": True, "reasons": [], "hash": "abc",
                                           "metrics": {"duration": 30}, "stamp": "1:1"}})
        self.st.d["failing"] = {"edited": str(self.dir / "gone2.mp4"),
                                "posted": {"tiktok": False}, "path": "/old/raw2.mp4",
                                "gate": {"ok": True, "reasons": [], "hash": "def"}}
        changed = housekeeping.compact_state(self.st)
        self.assertGreaterEqual(changed, 2)
        self.assertNotIn("path", self.st.d["done"])
        self.assertEqual(set(self.st.d["done"]["gate"]), {"ok", "reasons"})
        self.assertEqual(self.st.d["failing"]["gate"]["hash"], "def",
                         "a clip that still has to post keeps its full verdict")

    def test_run_reports_both_passes(self):
        self._file("dead.mp4", 5)
        self._clip("done", None, posted=True, edited=str(self.dir / "gone.mp4"))
        out = housekeeping.run(self.cfg, self.st)
        self.assertEqual(out["raw_removed"], 1)
        self.assertIn("mb_freed", out)


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        (self.dir / "raw").mkdir()
        (self.dir / "raw" / "a.mp4").write_bytes(b"y" * 2048)
        self.st = State(self.dir / "state.json")
        self.cfg = {"_paths": {"data": self.dir, "raw": self.dir / "raw",
                               "state": self.dir / "state.json"},
                    "post": {"tiktok": {"enabled": True}}}

    def test_snapshot_counts_the_things_that_matter(self):
        today = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.st.d["a"] = {"edited": "/x/a.mp4", "posted": {}, "posted_at": {}}
        self.st.d["b"] = {"edited": "/x/b.mp4", "posted": {"tiktok": True},
                          "posted_at": {"tiktok": today}}
        self.st.d["c"] = {"edited": "/x/c.mp4", "posted": {"tiktok": False},
                          "post_errors": {"tiktok": "boom"}, "posted_at": {}}
        self.st.d["d"] = {"edited": "/x/d.mp4", "posted": {},
                          "gate": {"ok": False, "reasons": ["mostly black"]}}
        snap = health.snapshot(self.cfg, self.st)
        self.assertEqual(snap["pending"], 2, "a and c still need a post")
        self.assertEqual(snap["blocked"], ["d"])
        self.assertEqual(snap["failed"], {"tiktok": "c"})
        self.assertLess(snap["last_post_h"], 1)
        self.assertGreaterEqual(snap["disk_free_pct"], 0)
        self.assertIn("raw_mb", snap)
        self.assertFalse(snap["ok"])

    def test_empty_state_is_healthy(self):
        snap = health.snapshot(self.cfg, self.st)
        self.assertIsNone(snap["last_post_h"])
        self.assertEqual(snap["pending"], 0)
        self.assertTrue(snap["ok"])


class AlertTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.st = State(self.dir / "state.json")
        self.sent = []

    def _fake(self, fail=False):
        def post(url, json=None, timeout=15):
            self.sent.append((url, json))
            if fail:
                raise RuntimeError("no route")
            class R:
                def raise_for_status(self):
                    return None
            return R()
        import requests
        self._real = requests.post
        requests.post = post
        self.addCleanup(lambda: setattr(requests, "post", self._real))

    def test_no_webhook_means_no_request(self):
        self._fake()
        self.assertFalse(alerts.notify({"alerts": {}}, self.st, "k", "t", "m"))
        self.assertEqual(self.sent, [])

    def test_alert_is_sent_once_then_rate_limited(self):
        self._fake()
        cfg = {"alerts": {"webhook_url": "https://example.invalid/hook"}}
        self.assertTrue(alerts.notify(cfg, self.st, "post:tiktok", "Post failed", "401"))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Post failed", self.sent[0][1]["text"])
        self.assertFalse(alerts.notify(cfg, self.st, "post:tiktok", "Post failed", "401"))
        self.assertEqual(len(self.sent), 1, "the same alert must not spam")

    def test_delivery_failure_is_swallowed(self):
        self._fake(fail=True)
        cfg = {"alerts": {"webhook_url": "https://example.invalid/hook"}}
        self.assertFalse(alerts.notify(cfg, self.st, "post:tiktok", "Post failed", "401"))


if __name__ == "__main__":
    unittest.main()
