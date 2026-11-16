"""Sound effects: one per moment, under the voice, never on top of each other."""
import sys
import tempfile
import unittest
from pathlib import Path
from shutil import which

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import sfx  # noqa: E402


class PlacementTests(unittest.TestCase):
    def test_a_whoosh_lands_on_every_cut(self):
        got = sfx.placements([4.0, 9.0], [], min_gap=0.1)
        self.assertEqual([n for n, _t in got], ["whoosh", "whoosh"])

    def test_a_whoosh_sits_just_before_the_cut(self):
        (_n, t), = sfx.placements([4.0], [], min_gap=0.1)
        self.assertAlmostEqual(t, 3.92, places=2)

    def test_a_pop_is_skipped_when_it_would_crowd_a_whoosh(self):
        got = sfx.placements([4.0], [4.1], min_gap=1.4)
        self.assertEqual([n for n, _t in got], ["whoosh"])

    def test_pops_keep_their_distance(self):
        got = sfx.placements([], [1.0, 1.5, 4.0], min_gap=1.4)
        times = [t for _n, t in got]
        self.assertEqual(len(times), 2)
        self.assertGreaterEqual(times[1] - times[0], 1.4)

    def test_cues_are_ordered_and_capped(self):
        got = sfx.placements(list(range(0, 40, 3)), [], min_gap=0.5, limit=5)
        self.assertLessEqual(len(got), 5)
        self.assertEqual(got, sorted(got, key=lambda x: x[1]))


@unittest.skipIf(which("ffmpeg") is None, "ffmpeg not installed")
class LibraryTests(unittest.TestCase):
    def test_the_library_is_synthesised_and_reused(self):
        d = Path(tempfile.mkdtemp()) / "sfx"
        lib = sfx.ensure_library(d)
        self.assertEqual(set(lib), {"whoosh", "pop"})
        self.assertTrue(all(p.exists() for p in lib.values()))
        before = {p: p.stat().st_mtime_ns for p in lib.values()}
        again = sfx.ensure_library(d)
        self.assertEqual(before, {p: p.stat().st_mtime_ns for p in again.values()})

    def test_a_dropped_in_file_is_used_instead_of_a_synthesised_one(self):
        d = Path(tempfile.mkdtemp())
        sfx.ensure_library(d)
        custom = d / "whoosh.wav"
        custom.write_bytes(b"not really audio")
        lib = sfx.ensure_library(d)
        self.assertEqual(lib["whoosh"], custom)

    def test_the_cue_track_is_as_long_as_the_clip(self):
        d = Path(tempfile.mkdtemp())
        lib = sfx.ensure_library(d)
        track = sfx.build_track(d / "cue.wav", 12.0, [("whoosh", 3.0), ("pop", 7.0)], lib)
        self.assertIsNotNone(track)
        from clipforge.edit import probe_duration
        self.assertAlmostEqual(probe_duration(track), 12.0, places=1)


if __name__ == "__main__":
    unittest.main()
