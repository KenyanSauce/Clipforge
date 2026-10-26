"""`main.py pull`: the download must land in the configured raw dir with a
per-video name, and the tags must reach the clips."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from clipforge import highlight as H
from clipforge.config import load_config
from clipforge.state import State


class PullDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps({
            "data_dir": str(self.tmp),
            "hook": {"enabled": False},
            "edit": {"music": None, "karaoke": {}},
            "long_video_highlights": {"enabled": True, "max_per_video": 2, "min_score": 0},
            "sources": {"whitelist": []},
            "post": {},
        }))
        self.cfg = load_config(str(self.cfg_path))

    def test_download_lands_in_the_raw_dir_with_a_unique_name(self):
        import main as M
        captured: dict = {}

        class Stop(Exception):
            pass

        class FakeYDL:
            def __init__(self, opts):
                captured["opts"] = opts
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {"id": "abc123", "title": "Big report"}

            def prepare_filename(self, info):
                # what yt-dlp would have written, derived from the real outtmpl
                path = Path(self.opts["outtmpl"].replace("%(ext)s", "mp4")
                            .replace("%(id)s", info["id"]))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")
                return str(path)

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL

        def stop(*a, **k):
            raise Stop

        with mock.patch.dict(sys.modules, {"yt_dlp": fake}), \
             mock.patch.object(H, "make_highlights", stop):
            with self.assertRaises(Stop):
                M.cmd_pull(self.cfg, "https://example.test/v", genre="news",
                           series="France briefing", source_name="France24")

        outtmpl = captured["opts"]["outtmpl"]
        self.assertTrue(outtmpl.startswith(str(self.cfg["_paths"]["raw"])), outtmpl)
        self.assertIn("%(id)s", outtmpl, "two pulls must not overwrite each other")
        self.assertTrue((self.cfg["_paths"]["raw"] / "_pull_abc123.mp4").exists())

    def test_rejects_a_non_url(self):
        import main as M
        self.assertEqual(M.cmd_pull(self.cfg, "/tmp/local.mp4"), 1)

    def test_tags_are_written_onto_the_clips(self):
        import main as M
        src = self.tmp / "raw" / "x.mp4"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"x")

        class FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=False):
                return {"id": "xyz", "title": "What is going on in France"}

            def prepare_filename(self, info):
                return str(src)

        fake = types.ModuleType("yt_dlp")
        fake.YoutubeDL = FakeYDL
        rows = [{"score": 1.0, "clip": str(src), "hook": "h", "hook_template": "t",
                 "voice": "v", "start": 0.0, "duration": 30.0, "text": "Police said…"}]
        with mock.patch.dict(sys.modules, {"yt_dlp": fake}), \
             mock.patch.object(H, "make_highlights", lambda *a, **k: rows), \
             mock.patch.object(H, "make_thumb", create=True):
            M.cmd_pull(self.cfg, "https://example.test/v", genre="news",
                       series="France briefing", source_name="France24")
        st = State(self.cfg["_paths"]["state"])
        keys = [k for k in st.d if str(k).startswith("yt:xyz#hl")]
        self.assertTrue(keys)
        meta = st.d[keys[0]]
        self.assertEqual((meta["genre"], meta["series"], meta["source_name"]),
                         ("news", "France briefing", "France24"))
        self.assertEqual(meta["content_type"], "clip")


if __name__ == "__main__":
    unittest.main()
