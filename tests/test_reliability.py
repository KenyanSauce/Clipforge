"""Reliability tests: atomic state, corruption recovery, the posting lock and
release pacing. Run from the project root:

    python -m unittest discover -s tests -v
"""
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import main as M
from clipforge.locking import posting_lock
from clipforge.state import State


class FakePoster:
    def __init__(self):
        self.calls = []

    def post(self, path, caption="", account=None):
        self.calls.append(path)
        return "ok(fake-id)"


def _cfg(data: Path) -> dict:
    return {
        "_paths": {"data": data, "state": data / "state.json", "out": data / "out"},
        "post": {"approve": False, "max_per_day": 0, "spacing_minutes": 0, "max_per_run": 0},
    }


def _add(st: State, key: str, posted: dict | None = None, stamps: dict | None = None):
    st.d[key] = {"edited": f"/tmp/{key}.mp4", "title": key,
                 "posted": posted or {}, "posted_at": stamps or {}}


def _now_stamp() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class StateTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "state.json"

    def test_save_is_atomic_and_keeps_backup(self):
        st = State(self.path)
        st.mark_fetched("a", "a.mp4")
        st = State(self.path)
        st.mark_fetched("b", "b.mp4")
        self.assertEqual(sorted(json.loads(self.path.read_text())), ["a", "b"])
        bak = self.path.with_name("state.json.bak")
        self.assertTrue(bak.exists())
        self.assertEqual(sorted(json.loads(bak.read_text())), ["a"])
        self.assertFalse(self.path.with_name("state.json.tmp").exists())

    def test_corrupt_file_recovers_from_backup(self):
        st = State(self.path)
        st.mark_fetched("a", "a.mp4")
        st = State(self.path)
        st.mark_fetched("b", "b.mp4")          # .bak now holds {a}
        self.path.write_text("{not json")
        recovered = State(self.path)           # must not raise
        self.assertIn("a", recovered.d)
        self.assertNotIn("b", recovered.d)
        self.assertTrue(list(self.dir.glob("state.json.corrupt-*")),
                        "the unreadable file should be quarantined, not silently lost")


class LockTests(unittest.TestCase):
    def setUp(self):
        # the default account needs credentials to be eligible for posting
        os.environ["TIKTOK_ACCESS_TOKEN"] = "test-token"

    def tearDown(self):
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)

    def test_second_acquire_fails_until_released(self):
        cfg = _cfg(Path(tempfile.mkdtemp()))
        first = posting_lock(cfg)
        second = posting_lock(cfg)
        self.assertTrue(first.acquire())
        self.assertFalse(second.acquire())
        first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_posting_pass_skips_when_locked(self):
        data = Path(tempfile.mkdtemp())
        cfg = _cfg(data)
        st = State(cfg["_paths"]["state"])
        _add(st, "clip1")
        fake = FakePoster()
        old = M.POSTERS.get("tiktok")
        M.POSTERS["tiktok"] = fake
        try:
            held = posting_lock(cfg)
            self.assertTrue(held.acquire())
            M._post_pending(cfg, st, ["tiktok"], pacing=False)
            self.assertEqual(fake.calls, [])
            held.release()
            M._post_pending(cfg, st, ["tiktok"], pacing=False)
            self.assertEqual(len(fake.calls), 1)
        finally:
            if old is not None:
                M.POSTERS["tiktok"] = old
            else:
                M.POSTERS.pop("tiktok", None)


class PacingTests(unittest.TestCase):
    def setUp(self):
        os.environ["TIKTOK_ACCESS_TOKEN"] = "test-token"
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = _cfg(self.dir)
        self.st = State(self.cfg["_paths"]["state"])
        self.fake = FakePoster()
        self._old = M.POSTERS.get("tiktok")
        M.POSTERS["tiktok"] = self.fake

    def tearDown(self):
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)
        if self._old is not None:
            M.POSTERS["tiktok"] = self._old
        else:
            M.POSTERS.pop("tiktok", None)

    def test_last_post_epoch_reads_utc_stamps(self):
        _add(self.st, "a", {"tiktok": True}, {"tiktok": "2026-01-01T00:00:00Z"})
        _add(self.st, "b", {"tiktok": True}, {"tiktok": "2026-01-02T00:00:00Z"})
        self.assertEqual(M._last_post_epoch(self.st), 1767312000)

    def test_spacing_holds_the_next_batch(self):
        self.cfg["post"].update({"spacing_minutes": 60, "max_per_run": 0})
        _add(self.st, "done", {"tiktok": True}, {"tiktok": _now_stamp()})
        _add(self.st, "next")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=True)
        self.assertEqual(self.fake.calls, [])
        self.assertFalse(self.st.d["next"]["posted"].get("tiktok"))

    def test_manual_post_ignores_spacing(self):
        self.cfg["post"].update({"spacing_minutes": 60})
        _add(self.st, "done", {"tiktok": True}, {"tiktok": _now_stamp()})
        _add(self.st, "next")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertTrue(self.st.d["next"]["posted"]["tiktok"])

    def test_max_per_run_caps_release(self):
        self.cfg["post"].update({"spacing_minutes": 0, "max_per_run": 1})
        _add(self.st, "one")
        _add(self.st, "two")
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=True)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIn("one", self.fake.calls[0])
        self.assertFalse(self.st.d["two"]["posted"].get("tiktok"))


if __name__ == "__main__":
    unittest.main()
