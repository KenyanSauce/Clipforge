"""Abandoned download fragments must go; active downloads must survive."""
import os
import tempfile
import time
import unittest
from pathlib import Path

from clipforge import housekeeping


def _cfg(tmp: Path) -> dict:
    raw = tmp / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    return {"_paths": {"raw": raw, "data": tmp, "out": tmp / "out", "state": tmp / "state.json"}}


def _old(path: Path, hours: float) -> None:
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))


class PartialCleanupTests(unittest.TestCase):
    def test_only_old_part_files_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            raw = Path(cfg["_paths"]["raw"])
            dead = raw / "yt_live.mp4.part"
            dead.write_bytes(b"x" * 2048)
            _old(dead, 10)
            frag = raw / "yt_show.mp4.part-Frag12"
            frag.write_bytes(b"z" * 512)
            _old(frag, 10)
            live = raw / "yt_now.mp4.part"
            live.write_bytes(b"y" * 1024)          # mtime is now: still downloading
            done = raw / "yt_done.mp4"
            done.write_bytes(b"d" * 100)
            _old(done, 10)                          # a finished source, not a fragment
            res = housekeeping.prune_partials(cfg)
            self.assertEqual(res, {"removed": 2, "bytes": 2560})
            self.assertTrue(live.exists())
            self.assertTrue(done.exists())
            self.assertFalse(dead.exists())
            self.assertFalse(frag.exists())

    def test_keep_hours_can_be_overridden(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            part = Path(cfg["_paths"]["raw"]) / "a.mp4.part"
            part.write_bytes(b"p" * 10)
            _old(part, 2)
            self.assertEqual(housekeeping.prune_partials(cfg, keep_hours=6)["removed"], 0)
            self.assertEqual(housekeeping.prune_partials(cfg, keep_hours=1)["removed"], 1)

    def test_run_reports_what_it_cleaned(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _cfg(Path(tmp))
            part = Path(cfg["_paths"]["raw"]) / "a.mp4.part"
            part.write_bytes(b"p" * 2048)
            _old(part, 12)
            from clipforge.state import State
            st = State(cfg["_paths"]["state"])
            res = housekeeping.run(cfg, st, targets=["youtube"])
            self.assertEqual(res["partial_removed"], 1)
            self.assertEqual(res["partial_mb"], 0.0)


if __name__ == "__main__":
    unittest.main()
