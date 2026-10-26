"""Metrics belong to the account that published the clip, not the primary one."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge import accounts, metrics
from clipforge.config import load_config
from clipforge.state import State

ACCOUNTS = {"tiktok": [
    {"id": "default", "label": "Trailers", "enabled": True},
    {"id": "page2", "label": "Speed clips", "enabled": True},
]}


class _Resp:
    def __init__(self, videos):
        self._videos = videos

    def raise_for_status(self):
        return None

    def json(self):
        return {"data": {"videos": self._videos}}


class MetricsPerAccountTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "out").mkdir()
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps({"data_dir": str(self.tmp), "post": {}}))
        (self.tmp / "accounts.json").write_text(json.dumps(ACCOUNTS))
        self.env = mock.patch.dict("os.environ", {
            "CLIPFORGE_ACCOUNTS_FILE": str(self.tmp / "accounts.json")})
        self.env.start()
        self.cfg = load_config(str(self.cfg_path))
        self.st = State(self.cfg["_paths"]["state"])

    def tearDown(self):
        self.env.stop()

    def _clip(self, key, platform, link, account):
        self.st.set_meta(key, title=key, content_type="clip", genre="auto")
        self.st.mark_edited(key, str(self.tmp / "out" / "x.mp4"))
        self.st.set_posted(key, platform, True, url=link, account=account)

    def test_tiktok_queries_each_page_with_its_own_token(self):
        self._clip("yt:a#1", "tiktok", "tiktok:111", "default")
        self._clip("yt:b#1", "tiktok", "tiktok:222", "page2")
        calls = []

        def fake_post(url, json=None, headers=None, timeout=None):
            calls.append((headers["Authorization"], list(json["filters"]["video_ids"])))
            return _Resp([{"video_id": json["filters"]["video_ids"][0], "view_count": 10,
                           "like_count": 1, "comment_count": 0}])

        def fake_resolved(platform, rec):
            return {"TIKTOK_ACCESS_TOKEN": {"default": "tok-A", "page2": "tok-B"}[rec["id"]]}

        with mock.patch("requests.post", fake_post), \
             mock.patch.object(accounts, "resolved", fake_resolved):
            out = metrics.tiktok_stats(self.cfg)

        self.assertEqual(len(calls), 2, "one query per posting account")
        self.assertEqual({c[0] for c in calls}, {"Bearer tok-A", "Bearer tok-B"})
        self.assertEqual(sorted(sum((c[1] for c in calls), [])), ["111", "222"])
        self.assertEqual(out["111"]["views"], 10)

    def test_youtube_reads_each_channels_token_file(self):
        self._clip("yt:a#1", "youtube", "https://youtu.be/aaaaaaaaaaa", "default")
        self._clip("yt:b#1", "youtube", "https://youtu.be/bbbbbbbbbbb", "page2")
        used = []

        class FakeVideos:
            def list(self, part=None, id=None):
                ids = id.split(",")
                used.append((self.token, ids))
                return mock.Mock(execute=lambda: {"items": [
                    {"id": i, "statistics": {"viewCount": "7", "likeCount": "2",
                                             "commentCount": "0"},
                     "snippet": {"title": "t"}} for i in ids]})

        class FakeService:
            def __init__(self, token):
                self.token = token
                self.v = FakeVideos()

            def videos(self):
                self.v.token = self.token
                return self.v

        def fake_service(token_file=None):
            return FakeService(token_file)

        files = {}
        for aid in ("default", "page2"):
            p = self.tmp / f"token_{aid}.json"
            p.write_text("{}")
            files[aid] = p

        with mock.patch("clipforge.posters.youtube._service", fake_service), \
             mock.patch.object(accounts, "token_file_for",
                               lambda aid: files[aid or "default"]):
            out = metrics.yt_stats(self.cfg)

        self.assertEqual(len(used), 2, "one channel query per account")
        self.assertEqual({u[1][0] for u in used}, {"aaaaaaaaaaa", "bbbbbbbbbbb"})
        self.assertEqual({u[0] for u in used}, {str(files["default"]), str(files["page2"])})
        self.assertEqual(out["aaaaaaaaaaa"]["views"], 7)

    def test_page_summary_attributes_views_to_the_publishing_page(self):
        self._clip("yt:a#1", "tiktok", "tiktok:111", "default")
        self._clip("yt:b#1", "tiktok", "tiktok:222", "page2")
        self._clip("yt:c#1", "tiktok", "tiktok:333", "page2")
        self.st.set_metrics("yt:a#1", "tiktok", {"views": 100, "likes": 5})
        self.st.set_metrics("yt:b#1", "tiktok", {"views": 40, "likes": 1})
        self.st.set_metrics("yt:c#1", "tiktok", {"views": 60, "likes": 2})

        pages = metrics.page_summary(self.st)
        self.assertEqual([p["page"] for p in pages], ["tiktok/Trailers", "tiktok/Speed clips"])
        trailers, speed = pages
        self.assertEqual((trailers["posts"], trailers["views"], trailers["avg"]), (1, 100, 100))
        self.assertEqual((speed["posts"], speed["views"], speed["avg"]), (2, 100, 50))

    def test_clips_without_metrics_do_not_create_pages(self):
        self._clip("yt:a#1", "tiktok", "tiktok:111", "default")
        self.assertEqual(metrics.page_summary(self.st), [])


if __name__ == "__main__":
    unittest.main()
