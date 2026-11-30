"""check-source, and the channel-tab trap it uncovered."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from clipforge import sourcecheck
from clipforge.fetch import fetch_youtube_whitelist, resolve_channel_tabs

CHANNEL = "https://www.youtube.com/@TED"
VIDEOS = [
    {"id": "aaaaaaaaaaa", "title": "Why We Should Design Cities Like Disney",
     "duration": 987, "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa"},
    {"id": "bbbbbbbbbbb", "title": "How to Stop Homelessness Before It Starts",
     "duration": 545, "url": "https://www.youtube.com/watch?v=bbbbbbbbbbb"},
]
TABS = [{"_type": "playlist", "title": "TED - Videos", "url": CHANNEL + "/videos"},
        {"_type": "playlist", "title": "TED - Live", "url": CHANNEL + "/streams"},
        {"_type": "playlist", "title": "TED - Shorts", "url": CHANNEL + "/shorts"}]


class FakeYDL:
    """Channel URL -> tabs; the Videos tab -> actual videos."""

    def __init__(self, opts=None):
        self.opts = opts or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        if url == CHANNEL:
            return {"_type": "playlist", "title": "TED", "channel": "TED", "entries": TABS}
        if url.endswith("/videos"):
            return {"_type": "playlist", "entries": VIDEOS}
        if url.endswith("/streams"):
            return {"_type": "playlist", "entries": []}
        return {"id": "single", "title": "One video", "duration": 600}


def fake_module(ydl=FakeYDL):
    mod = types.ModuleType("yt_dlp")
    mod.YoutubeDL = ydl
    return mod


class ChannelTabTests(unittest.TestCase):
    def test_tabs_are_not_treated_as_videos(self):
        with mock.patch.dict(sys.modules, {"yt_dlp": fake_module()}):
            cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 60},
                   "sources": {"whitelist": [{"url": CHANNEL, "genre": "ted"}]}}
            got = fetch_youtube_whitelist(cfg, 5)
        ids = [c["id"] for c in got]
        self.assertEqual(ids, ["yt:aaaaaaaaaaa", "yt:bbbbbbbbbbb"])
        self.assertNotIn("yt:None", ids, "a tab placeholder must never become a candidate")
        self.assertTrue(all(c["title"] for c in got))

    def test_resolve_prefers_a_tab_that_has_videos(self):
        tabs_only = {"entries": TABS}
        self.assertEqual(resolve_channel_tabs(FakeYDL(), tabs_only)["entries"], VIDEOS)
        # a normal playlist is returned untouched
        plain = {"entries": VIDEOS}
        self.assertIs(resolve_channel_tabs(FakeYDL(), plain), plain)

    def test_empty_channel_yields_nothing_rather_than_tabs(self):
        class EmptyYTDL(FakeYDL):
            def extract_info(self, url, download=False):
                return {"entries": []}

        self.assertEqual(resolve_channel_tabs(EmptyYTDL(), {"entries": TABS}), {"entries": []})


class CheckSourceOutputTests(unittest.TestCase):
    def setUp(self):
        self.lines: list[str] = []
        self.env = mock.patch.dict("os.environ",
                                   {"CLIPFORGE_ACCOUNTS_FILE": str(Path(tempfile.mkdtemp()) / "a.json")})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def _check(self, url, **kw):
        with mock.patch.dict(sys.modules, {"yt_dlp": fake_module()}):
            return sourcecheck.check({"fetch": {}}, url, out=self.lines.append, **kw)

    def test_reports_a_channel_and_prints_a_pasteable_entry(self):
        self.assertEqual(self._check(CHANNEL, genre="ted", content_type="clip"), 0)
        text = "\n".join(self.lines)
        self.assertIn("checked the Videos tab", text)
        self.assertIn("TED", text, "the channel name should survive the tab hop")
        self.assertIn("2 item(s) visible", text)
        entry = [ln for ln in self.lines if ln.strip().startswith("{")][0].strip()
        parsed = json.loads(entry)
        self.assertEqual(parsed, {"url": CHANNEL, "genre": "ted", "content_type": "clip"})

    def test_unreadable_url_says_why_and_fails(self):
        class BrokenYDL(FakeYDL):
            def extract_info(self, url, download=False):
                raise RuntimeError("HTTP Error 404")

        with mock.patch.dict(sys.modules, {"yt_dlp": fake_module(BrokenYDL)}):
            code = sourcecheck.check({"fetch": {}}, "https://nope.test/x", out=self.lines.append)
        self.assertEqual(code, 1)
        self.assertIn("NO — the downloader cannot read this URL", "\n".join(self.lines))
        self.assertIn("HTTP Error 404", "\n".join(self.lines))

    def test_rejects_a_non_url(self):
        self.assertEqual(sourcecheck.check({}, "/home/me/video.mp4", out=self.lines.append), 1)

    def test_a_search_query_is_a_checkable_source(self):
        self.assertEqual(self._check("ytsearch5:gta 6 reaction", genre="celebrity"), 0)
        text = "\n".join(self.lines)
        self.assertIn("YES — the downloader can read it", text)
        entry = [ln for ln in self.lines if ln.strip().startswith("{")][0].strip()
        self.assertEqual(json.loads(entry), {"url": "ytsearch5:gta 6 reaction",
                                             "genre": "celebrity",
                                             "content_type": "clip"})


if __name__ == "__main__":
    unittest.main()
