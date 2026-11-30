"""The edits that make a clip feel intentional rather than dumped.

These cover the three failures that made an earlier cut look low-effort: a
window that spans a hole in the audio, the same narration used twice, and
captions parked at the bottom of the frame.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge.highlight import (  # noqa: E402
    _karaoke_ass, _map_time, ai_keep_sentences, find_windows, keep_intervals,
    same_story, speech_runs,
)


def sent(text, start, end):
    return {"text": text, "start": start, "end": end, "words": len(text.split())}


class SpeechRunTests(unittest.TestCase):
    def test_a_long_hole_starts_a_new_run(self):
        sents = [sent("One line.", 0.0, 3.0), sent("Two line.", 3.5, 6.0),
                 sent("Back again.", 18.0, 21.0)]
        runs = speech_runs(sents)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0][-1]["text"], "Two line.")
        self.assertEqual(runs[1][0]["text"], "Back again.")

    def test_short_beats_stay_inside_one_run(self):
        sents = [sent("One line.", 0.0, 3.0), sent("Two line.", 3.9, 6.0)]
        self.assertEqual(len(speech_runs(sents)), 1)

    def test_windows_never_span_a_hole(self):
        sents = []
        for i in range(4):
            sents.append(sent(f"First block line {i}.", i * 4.0, i * 4.0 + 3.5))
        sents.append(sent("Second block after music.", 40.0, 44.0))
        windows, _ = find_windows(sents, min_seconds=6, max_seconds=20)
        self.assertTrue(windows)
        for w in windows:
            # no window may reach across the 15.5 s -> 40 s music hole
            self.assertTrue(w[-1]["end"] <= 15.5 or w[0]["start"] >= 40.0,
                            f"window {w[0]['start']}-{w[-1]['end']} spans the hole")

    def test_short_runs_are_dropped(self):
        sents = [sent("Tiny.", 0.0, 2.0), sent("Blip.", 30.0, 33.0)]
        windows, _ = find_windows(sents, min_seconds=6, max_seconds=20)
        self.assertEqual(windows, [])


class DedupeTests(unittest.TestCase):
    def test_a_recap_repeating_itself_is_the_same_story(self):
        a = "He was tried and convicted of extortion in the city of Los Angeles."
        b = "He was tried and convicted of extortion in the city of Los Angeles today."
        self.assertTrue(same_story(a, b))

    def test_different_lines_are_kept(self):
        self.assertFalse(same_story("The suspect was convicted of extortion.",
                                    "A man walked into a bar and ordered a shine."))


class JumpCutTests(unittest.TestCase):
    def test_a_hole_between_lines_is_dropped(self):
        keep = keep_intervals([(10.0, 12.0), (20.0, 22.0)], 10.0, 22.0)
        self.assertEqual(len(keep), 2)
        self.assertAlmostEqual(sum(b - a for a, b in keep), 4.24, places=2)

    def test_a_beat_shorter_than_the_gap_stays_in(self):
        keep = keep_intervals([(10.0, 12.0), (12.3, 14.0)], 10.0, 14.0)
        self.assertEqual(len(keep), 1)

    def test_mapping_collapses_the_cut(self):
        keep = [(10.0, 12.0), (20.0, 22.0)]
        self.assertAlmostEqual(_map_time(11.0, keep), 1.0)
        self.assertAlmostEqual(_map_time(21.0, keep), 3.0)
        # a time inside the dropped hole pins to the end of the previous line
        self.assertAlmostEqual(_map_time(15.0, keep), 2.0)


class AiTrimTests(unittest.TestCase):
    def test_kept_lines_are_used_when_they_still_fill_the_clip(self):
        sents = [sent("one", 0, 20), sent("two", 20, 40), sent("three", 40, 60)]
        self.assertEqual([s["text"] for s in ai_keep_sentences(sents, [0, 2], 50)],
                         ["one", "three"])

    def test_a_trim_that_is_too_short_is_ignored(self):
        sents = [sent("one", 0, 20), sent("two", 20, 40), sent("three", 40, 60)]
        self.assertIs(ai_keep_sentences(sents, [0, 1], 50), sents)

    def test_a_single_kept_line_is_ignored(self):
        sents = [sent("one", 0, 20), sent("two", 20, 40)]
        self.assertIs(ai_keep_sentences(sents, [0], 0), sents)


class CaptionChunkTests(unittest.TestCase):
    def _pop(self, sents):
        tmp = Path(tempfile.mkdtemp()) / "c.ass"
        self.assertTrue(_karaoke_ass(sents, tmp, style={"style": "pop"}))
        return [ln for ln in tmp.read_text().splitlines() if ln.startswith("Dialogue")]

    def test_pop_captions_show_at_most_three_words(self):
        sents = [{
            "end": 4.0,
            "wts": [("one", 0.1, 0.4), ("two", 0.4, 0.7), ("three", 0.7, 1.0),
                    ("four", 1.0, 1.3), ("five", 1.3, 1.6)],
        }]
        lines = self._pop(sents)
        self.assertGreaterEqual(len(lines), 2)
        for ln in lines:
            text = ln.split(",,", 1)[-1]
            text = text.split("}", 1)[-1]
            self.assertLessEqual(len(text.split()), 3)

    def test_pop_captions_are_uppercase(self):
        sents = [{"end": 1.0, "wts": [("hello", 0.1, 0.5)]}]
        self.assertIn("HELLO", self._pop(sents)[0])


if __name__ == "__main__":
    unittest.main()
