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


class MotionTests(unittest.TestCase):
    def test_a_flat_source_adds_nothing(self):
        curve = [(i * 0.25, 0.1) for i in range(80)]
        self.assertEqual(H.motion_bonus(curve, 0.0, 20.0, 3.0), 0.0)

    def test_a_busy_window_beats_a_quiet_one(self):
        calm = [(i * 0.25, 0.05) for i in range(400)]
        busy = [(i * 0.25, 0.4 if 10.0 <= i * 0.25 <= 30.0 else 0.05) for i in range(400)]
        quiet_score = H.motion_bonus(calm, 0.0, 20.0, 3.0)
        busy_score = H.motion_bonus(busy, 10.0, 30.0, 3.0)
        self.assertEqual(quiet_score, 0.0)
        self.assertGreater(busy_score, 0.0)

    def test_the_bonus_is_capped(self):
        curve = [(0.0, 0.01), (1.0, 1.0), (2.0, 1.0), (3.0, 0.01)]
        self.assertLessEqual(H.motion_bonus(curve, 1.0, 2.5, 3.0), 3.0)

    def test_no_curve_is_no_bonus(self):
        self.assertEqual(H.motion_bonus([], 0.0, 10.0), 0.0)

    def test_a_window_with_one_sample_is_not_judged(self):
        curve = [(0.0, 0.01), (10.0, 0.9)]
        self.assertEqual(H.motion_bonus(curve, 9.9, 10.1), 0.0)


class TranscriptCacheTests(unittest.TestCase):
    """Transcribing costs ~2x realtime, so a re-run must not pay for it twice."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.src = self.dir / "clip.mp4"
        self.src.write_bytes(b"not really a video")
        self.opts = {"vad_filter": True, "word_timestamps": False}
        self.sents = [{"text": "one", "start": 0.0, "end": 1.0, "words": 1,
                       "wts": [("one", 0.0, 1.0)], "dur": 1.0},
                      {"text": "two", "start": 1.0, "end": 2.0, "words": 1,
                       "wts": [], "dur": 1.0},
                      {"text": "three", "start": 2.0, "end": 3.0, "words": 1,
                       "wts": [], "dur": 1.0}]

    def test_a_written_transcript_reads_back(self):
        key = H._transcript_key(str(self.src), "base", "int8", self.opts)
        H._transcript_write(self.dir, key, self.sents)
        got = H._transcript_read(self.dir, key)
        self.assertEqual([s["text"] for s in got], ["one", "two", "three"])
        self.assertEqual(got[0]["wts"], [("one", 0.0, 1.0)])   # tuples, not lists

    def test_a_different_model_is_a_different_cache_entry(self):
        a = H._transcript_key(str(self.src), "base", "int8", self.opts)
        b = H._transcript_key(str(self.src), "small", "int8", self.opts)
        self.assertNotEqual(a, b)

    def test_touching_the_source_invalidates_it(self):
        a = H._transcript_key(str(self.src), "base", "int8", self.opts)
        self.src.write_bytes(b"different bytes")      # new mtime and size
        b = H._transcript_key(str(self.src), "base", "int8", self.opts)
        self.assertNotEqual(a, b)

    def test_a_missing_or_broken_cache_is_a_miss(self):
        self.assertIsNone(H._transcript_read(self.dir, "nope"))
        (self.dir / "bad.json").write_text("{not json")
        self.assertIsNone(H._transcript_read(self.dir, "bad"))

    def test_a_failed_pass_is_not_cached(self):
        H._transcript_write(self.dir, "tiny-pass", self.sents[:1])
        self.assertIsNone(H._transcript_read(self.dir, "tiny-pass"))

    def test_a_genre_can_spend_a_bigger_model(self):
        wh = {"model": "base", "by_genre": {"sitcom": "small"}}
        self.assertEqual(H._whisper_size(wh, "sitcom"), "small")
        self.assertEqual(H._whisper_size(wh, "news"), "base")
        # the old single-genre knob still works, and per-genre wins over it
        self.assertEqual(H._whisper_size({"model": "base", "sitcom_model": "small"},
                                         "sitcom"), "small")
        self.assertEqual(H._whisper_size({"model": "base", "sitcom_model": "small",
                                          "by_genre": {"sitcom": "medium"}},
                                         "sitcom"), "medium")
        self.assertEqual(H._whisper_size({}, "auto"), "tiny")


class ImpactLogTests(unittest.TestCase):
    """The dashboard needs to say what ranking and caching did, per source."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "impact.jsonl"

    def test_a_record_reads_back_newest_first(self):
        from clipforge.webui import _recent_impact
        for i in range(3):
            H._record_impact(self.path, {"at": f"2026-11-17T10:0{i}:00",
                                         "source": f"s{i}.mp4", "genre": "auto",
                                         "asr": {"model": "base", "cached": i > 0,
                                                 "lines": 96},
                                         "ai": {"model": "m", "scored": 11,
                                                "moved": i, "new_best": 1},
                                         "clips": 2})
        im = _recent_impact(self.dir)
        self.assertEqual([r["source"] for r in im["runs"]],
                         ["s2.mp4", "s1.mp4", "s0.mp4"])
        self.assertTrue(im["runs"][0]["asr"]["cached"])
        self.assertFalse(im["runs"][2]["asr"]["cached"])

    def test_the_log_does_not_grow_without_limit(self):
        for i in range(H.IMPACT_KEEP + 10):
            H._record_impact(self.path, {"at": "now", "source": f"s{i}.mp4"})
        lines = self.path.read_text().splitlines()
        self.assertEqual(len(lines), H.IMPACT_KEEP)
        self.assertIn("s%d.mp4" % (H.IMPACT_KEEP + 9), lines[-1])

    def test_the_trend_runs_oldest_to_newest(self):
        from clipforge.webui import _recent_impact
        for i in range(3):
            H._record_impact(self.path, {"at": f"2026-11-17T10:0{i}:00",
                                         "source": f"s{i}.mp4", "genre": "auto",
                                         "asr": {"model": "base", "cached": i > 0},
                                         "ai": {"moved": i, "scored": 10}})
        im = _recent_impact(self.dir)
        self.assertEqual([t["source"] for t in im["trend"]],
                         ["s0.mp4", "s1.mp4", "s2.mp4"])
        self.assertEqual([t["cached"] for t in im["trend"]],
                         [False, True, True])
        self.assertEqual([t["moved"] for t in im["trend"]], [0, 1, 2])

    def test_local_sources_are_offered_with_their_genre(self):
        from clipforge.webui import _recent_impact
        raw = self.dir / "raw"
        raw.mkdir()
        (raw / "yt_x.mp4").write_bytes(b"x")
        (self.dir / "out").mkdir()
        H._record_impact(self.path, {"at": "now", "source": "yt_x.mp4",
                                     "genre": "sitcom"})
        cfg = {"_paths": {"data": self.dir, "raw": raw, "out": self.dir / "out"}}
        im = _recent_impact(self.dir, cfg)
        self.assertEqual(im["sources"], [{"name": "yt_x.mp4", "genre": "sitcom"}])

    def test_an_unwritable_path_does_not_break_a_render(self):
        blocker = self.dir / "file"
        blocker.write_text("x")
        H._record_impact(blocker / "impact.jsonl", {"at": "now"})   # no raise
        self.assertEqual(len(self.path.read_text() if self.path.exists() else ""), 0)


class RetranscribeTests(unittest.TestCase):
    """Re-hear one source with a chosen model, regardless of what was cached."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.src = self.dir / "episode.mp4"
        self.src.write_bytes(b"video bytes")
        self.out = self.dir / "out"
        self.out.mkdir()

    def _fake_whisper(self, transcript="first line. second line. third line."):
        class FakeModel:
            calls = []

            def __init__(self, size, device="cpu", compute_type="int8"):
                self.size = size
                FakeModel.calls.append(size)

            def transcribe(self, path, **opts):
                def segments():
                    yield mock.Mock(start=0.0, end=9.0, text=transcript, words=None)
                return segments(), mock.Mock(duration=9.0)
        return FakeModel

    def test_the_chosen_model_writes_a_cache_highlights_will_use(self):
        import sys
        fake = self._fake_whisper()
        with mock.patch.dict(sys.modules, {"faster_whisper":
                               mock.Mock(WhisperModel=fake)}):
            res = H.retranscribe(str(self.src), "small",
                                 whisper_cfg={"model": "base"},
                                 out_dir=str(self.out))
        self.assertEqual(res["model"], "small")
        self.assertFalse(res["replaced"])
        key = H._transcript_key(str(self.src), "small", "int8",
                                {"vad_filter": True, "word_timestamps": False})
        self.assertIsNotNone(H._transcript_read(self.out.parent / "asr_cache", key))

    def test_no_model_uses_the_genre_pick(self):
        import sys
        fake = self._fake_whisper()
        with mock.patch.dict(sys.modules, {"faster_whisper":
                               mock.Mock(WhisperModel=fake)}):
            res = H.retranscribe(str(self.src), None, genre="sitcom",
                                 whisper_cfg={"model": "base",
                                              "by_genre": {"sitcom": "medium"}},
                                 out_dir=str(self.out))
        self.assertEqual(res["model"], "medium")

    def test_a_second_pass_says_it_replaced_the_cache(self):
        import sys
        fake = self._fake_whisper()
        with mock.patch.dict(sys.modules, {"faster_whisper":
                               mock.Mock(WhisperModel=fake)}):
            H.retranscribe(str(self.src), "base", out_dir=str(self.out))
            again = H.retranscribe(str(self.src), "base", out_dir=str(self.out))
        self.assertTrue(again["replaced"])

    def test_a_bad_model_raises_so_the_caller_can_report_it(self):
        import sys

        class Boom:
            def __init__(self, *a, **k):
                raise ValueError("unknown model")
        with mock.patch.dict(sys.modules, {"faster_whisper":
                               mock.Mock(WhisperModel=Boom)}):
            with self.assertRaises(ValueError):
                H.retranscribe(str(self.src), "huge", out_dir=str(self.out))


if __name__ == "__main__":
    unittest.main()
