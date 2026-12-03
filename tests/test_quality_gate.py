"""Pre-publish gate: silence, black renders, duplicates, blocklisted titles.

Uses ffmpeg-generated clips so the checks run against real files.
"""
import subprocess
import tempfile
import unittest
from pathlib import Path
from shutil import which

from clipforge import quality

HAVE_FFMPEG = bool(which("ffmpeg") and which("ffprobe"))
CONFIG = {"quality": {"enabled": True}}


def make_clip(path: Path, seconds: float = 6, *, colour: str = "blue",
              audio: str | None = "tone") -> Path:
    """Tiny synthetic clip. audio: 'tone' | 'silence' | None (no stream)."""
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
           "-i", f"color={colour}:size=320x240:rate=15:duration={seconds}"]
    if audio == "tone":
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}"]
    elif audio == "silence":
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [str(path)]
    subprocess.run(cmd, check=True, capture_output=True)
    return path


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg/ffprobe required")
class GateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.good = make_clip(cls.dir / "good.mp4")
        cls.silent = make_clip(cls.dir / "silent.mp4", audio="silence")
        cls.noaudio = make_clip(cls.dir / "noaudio.mp4", audio=None)
        cls.black = make_clip(cls.dir / "black.mp4", colour="black")
        cls.short = make_clip(cls.dir / "short.mp4", seconds=2)
        cls.other = make_clip(cls.dir / "other.mp4", colour="red", seconds=7)

    def test_clean_clip_passes(self):
        res = quality.check(self.good, "A nice clip", CONFIG)
        self.assertTrue(res["ok"], res["reasons"])
        self.assertTrue(res["hash"])
        self.assertGreater(res["metrics"]["mean_volume_db"], -45)

    def test_silent_audio_is_blocked(self):
        res = quality.check(self.silent, "quiet one", CONFIG)
        self.assertFalse(res["ok"])
        self.assertTrue(any("quiet" in r for r in res["reasons"]), res["reasons"])

    def test_missing_audio_track_is_blocked(self):
        res = quality.check(self.noaudio, "mute one", CONFIG)
        self.assertFalse(res["ok"])
        self.assertIn("no audio track", res["reasons"])

    def test_black_render_is_blocked(self):
        res = quality.check(self.black, "dark one", CONFIG)
        self.assertFalse(res["ok"])
        self.assertTrue(any("black" in r for r in res["reasons"]), res["reasons"])

    def test_too_short_is_blocked(self):
        res = quality.check(self.short, "tiny", CONFIG)
        self.assertFalse(res["ok"])
        self.assertTrue(any("too short" in r for r in res["reasons"]), res["reasons"])

    def test_duplicate_of_a_published_clip_is_blocked(self):
        first = quality.check(self.good, "original", CONFIG)
        again = quality.check(self.good, "re-render", CONFIG, published={"yt:old": first["hash"]})
        self.assertFalse(again["ok"])
        self.assertTrue(any("duplicate of yt:old" in r for r in again["reasons"]), again["reasons"])

    def test_different_clip_is_not_a_duplicate(self):
        first = quality.check(self.good, "original", CONFIG)
        other = quality.check(self.other, "something else", CONFIG, published={"yt:old": first["hash"]})
        self.assertTrue(other["ok"], other["reasons"])

    def test_a_render_below_the_height_floor_is_blocked(self):
        res = quality.check(self.good, "small one",
                            {"quality": {"enabled": True, "min_height": 1080}})
        self.assertFalse(res["ok"])
        self.assertTrue(any("below 1080p" in r for r in res["reasons"]), res["reasons"])
        self.assertEqual(res["metrics"]["height"], 240)

    def test_a_bitrate_floor_blocks_a_squeezed_render(self):
        res = quality.check(self.good, "mush",
                            {"quality": {"enabled": True, "min_video_kbps": 50000}})
        self.assertFalse(res["ok"])
        self.assertTrue(any("bitrate too low" in r for r in res["reasons"]), res["reasons"])

    def test_the_delivery_floors_are_off_unless_asked(self):
        res = quality.check(self.good, "small but fine", CONFIG)
        self.assertTrue(res["ok"], res["reasons"])

    def test_blocklisted_word_in_title(self):
        res = quality.check(self.good, "Leaked footage from set", CONFIG)
        self.assertFalse(res["ok"])
        self.assertTrue(any("leaked" in r for r in res["reasons"]), res["reasons"])

    def test_disabled_gate_lets_everything_through(self):
        res = quality.check(self.black, "leaked silent black", {"quality": {"enabled": False}})
        self.assertTrue(res["ok"])

    def test_missing_file_never_crashes_the_pipeline(self):
        res = quality.check(self.dir / "nope.mp4", "gone", CONFIG)
        self.assertTrue(res["ok"])
        self.assertIn("note", res)

    def test_hash_is_stable_and_comparable(self):
        a = quality.frame_hash(str(self.good))
        b = quality.frame_hash(str(self.good))
        self.assertEqual(a, b)
        self.assertEqual(quality.distance(a, b), 0)
        self.assertGreater(quality.distance(a, quality.frame_hash(str(self.other))), 6)


if __name__ == "__main__":
    unittest.main()
