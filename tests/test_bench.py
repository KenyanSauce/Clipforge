"""`main.py bench` / doctor --measure: measure the box, do not guess it."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from clipforge import bench


def _cfg(root: Path) -> dict:
    return {"_paths": {"data": root / "data", "raw": root / "raw", "out": root / "out"}}


class MeasureTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.cfg = _cfg(self.dir)
        self.wav = self.dir / "sample.wav"
        self.wav.write_bytes(b"RIFF")

    def test_a_measurement_is_saved_and_read_back(self):
        class FakeModel:
            def __init__(self, size, device="cpu", compute_type="int8"):
                self.size = size

            def transcribe(self, path, **opts):
                def segments():
                    yield types.SimpleNamespace(start=0.0, end=1.0, text="hello there")
                return segments(), types.SimpleNamespace(duration=20.0)

        fake = types.SimpleNamespace(WhisperModel=FakeModel)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
             mock.patch.object(bench, "sample", return_value=self.wav), \
             mock.patch.object(bench.time, "time", side_effect=[1.0, 1.0, 1.0, 5.0]):
            rec = bench.measure(self.cfg, models=("base",), progress=lambda *_: None)
        self.assertNotIn("error", rec)
        self.assertEqual(rec["models"]["base"]["audio_s"], 20.0)
        self.assertEqual(rec["models"]["base"]["x_realtime"], 5.0)
        saved = json.loads((self.dir / "data" / bench.BENCH_NAME).read_text())
        self.assertEqual(saved["models"]["base"]["x_realtime"], 5.0)
        self.assertEqual(bench.load(self.cfg)["models"]["base"]["audio_s"], 20.0)

    def test_a_missing_dependency_is_reported_not_raised(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None}):
            rec = bench.measure(self.cfg, progress=lambda *_: None)
        self.assertIn("faster-whisper", rec["error"])

    def test_no_local_source_is_reported_not_raised(self):
        self.dir.joinpath("raw").mkdir()
        fake = types.SimpleNamespace(WhisperModel=object)
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}):
            rec = bench.measure(self.cfg, progress=lambda *_: None)
        self.assertIn("no downloaded source", rec["error"])
        self.assertFalse((self.dir / "data" / bench.BENCH_NAME).exists())

    def test_the_largest_model_that_keeps_up_wins(self):
        measured = {"models": {
            "tiny": {"x_realtime": 6.0},
            "base": {"x_realtime": 2.5},
            "small": {"x_realtime": 0.8},
        }}
        self.assertEqual(bench.pick(measured), "base")
        self.assertEqual(bench.pick(measured, floor=0.5), "small")
        self.assertEqual(bench.pick(measured, floor=10), None)
        self.assertEqual(bench.pick({}), None)

    def test_a_source_is_found_by_name_and_never_by_path(self):
        self.dir.joinpath("raw").mkdir()
        (self.dir / "raw" / "yt_abc.mp4").write_bytes(b"x")
        self.assertEqual(bench.find_source(self.cfg, "yt_abc.mp4").name, "yt_abc.mp4")
        self.assertEqual(bench.find_source(self.cfg, "/etc/../yt_abc.mp4").name, "yt_abc.mp4")
        self.assertIsNone(bench.find_source(self.cfg, "../outside.mp4"))
        self.assertIsNone(bench.find_source(self.cfg, ""))

    def test_media_listing_stays_inside_the_configured_folders(self):
        self.dir.joinpath("raw", "nested").mkdir(parents=True)
        (self.dir / "raw" / "a.mp4").write_bytes(b"x")
        (self.dir / "raw" / "nested" / "b.mkv").write_bytes(b"x")
        (self.dir / "raw" / "notes.txt").write_text("nope")
        (self.dir / "outside.mp4").write_bytes(b"x")
        names = [p.name for p in bench.local_media(self.cfg)]
        self.assertIn("a.mp4", names)
        self.assertIn("b.mkv", names)
        self.assertNotIn("notes.txt", names)
        self.assertNotIn("outside.mp4", names)


if __name__ == "__main__":
    unittest.main()
