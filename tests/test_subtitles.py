"""The SRT reader that lets AI copy reuse an existing transcript."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge.subtitles import read_srt_text


class SrtTextTests(unittest.TestCase):
    def test_timestamps_and_indices_are_left_out(self):
        path = Path(tempfile.mkdtemp()) / "clip.srt"
        path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello there.\n\n"
            "2\n00:00:01,200 --> 00:00:02,500\nSecond line.\n",
            encoding="utf-8",
        )
        self.assertEqual(read_srt_text(path), "Hello there. Second line.")

    def test_a_missing_file_is_empty_not_an_error(self):
        self.assertEqual(read_srt_text("/definitely/not/here.srt"), "")

    def test_the_limit_is_respected(self):
        path = Path(tempfile.mkdtemp()) / "clip.srt"
        path.write_text("1\n00:00:00,000 --> 00:00:01,000\n0123456789\n",
                        encoding="utf-8")
        self.assertEqual(read_srt_text(path, limit=5), "01234")


if __name__ == "__main__":
    unittest.main()
