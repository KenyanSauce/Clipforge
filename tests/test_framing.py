"""Scene-aware edges and laugh protection.

Two ways a clip reads as machine-made: it starts or stops in the middle of a
shot, and it cuts away the laugh that the joke was building to.
"""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import highlight as H  # noqa: E402


class SnapWindowTests(unittest.TestCase):
    def snap(self, cuts, start, end, tol=0.75):
        with mock.patch.object(H, "scene_cuts", return_value=cuts):
            return H.snap_window("unused.mp4", start, end, tol=tol)

    def test_it_opens_on_the_incoming_shot(self):
        start, end = self.snap([9.4], 10.0, 26.0)
        self.assertAlmostEqual(start, 9.4)   # 0.6 s earlier, on the cut
        self.assertAlmostEqual(end, 26.0)

    def test_it_closes_on_the_outgoing_shot(self):
        start, end = self.snap([26.5], 10.0, 26.0)
        self.assertAlmostEqual(start, 10.0)
        self.assertAlmostEqual(end, 26.5)

    def test_it_never_moves_an_edge_inward(self):
        # a cut 0.4 s *after* the speech starts would eat a word
        start, end = self.snap([10.4, 25.6], 10.0, 26.0)
        self.assertAlmostEqual(start, 10.0)
        self.assertAlmostEqual(end, 26.0)

    def test_a_distant_cut_is_ignored(self):
        start, end = self.snap([5.0, 40.0], 10.0, 26.0)
        self.assertEqual((start, end), (10.0, 26.0))

    def test_no_cuts_leaves_the_window_alone(self):
        self.assertEqual(self.snap([], 10.0, 26.0), (10.0, 26.0))


def sent(text, start, end):
    return {"text": text, "start": start, "end": end, "words": len(text.split())}


class LaughProtectionTests(unittest.TestCase):
    def test_a_laugh_inside_the_clip_is_kept(self):
        # two lines with a 3 s laugh between them: without protection the laugh
        # is a gap and gets jump-cut away
        speech = [(10.0, 13.0), (16.0, 19.0)]
        bare = H.keep_intervals(speech, 9.0, 20.0)
        self.assertEqual(len(bare), 2)                     # the pause is gone
        kept = H.keep_intervals(speech, 9.0, 20.0, protect=[(13.0, 16.0)])
        self.assertEqual(len(kept), 1)                     # the pause survives
        # one continuous span: the laugh bridges the two lines, so nothing
        # between them is dropped at all
        self.assertGreater(kept[0][1] - kept[0][0],
                           sum(b - a for a, b in bare))

    def test_a_laugh_outside_the_clip_is_ignored(self):
        kept = H.keep_intervals([(10.0, 13.0)], 9.0, 14.0, protect=[(40.0, 45.0)])
        self.assertEqual(kept, [(9.88, 13.12)])

    def test_protection_only_adds_time(self):
        speech = [(10.0, 13.0)]
        bare = H.keep_intervals(speech, 9.0, 20.0)
        kept = H.keep_intervals(speech, 9.0, 20.0, protect=[(14.0, 15.5)])
        self.assertGreater(sum(b - a for a, b in kept),
                           sum(b - a for a, b in bare))


if __name__ == "__main__":
    unittest.main()
