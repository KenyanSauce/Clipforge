"""Auto-hosting for Instagram Reels: no token = no post, retry = no re-upload.

GitHub's API is mocked (no network, no credentials), but the asset naming, the
release bootstrap and the pruning rules are exercised for real because they are
what stops a months-long run from growing a release forever.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import host  # noqa: E402

REPO = "someone/clip-hosting"
TOKEN = "ghp_example"


class FakeResponse:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self):
        return self._payload


class FakeSession:
    """Records calls; serves the assets list the test builds."""

    def __init__(self, assets=None, create_ok=True):
        self.assets = list(assets or [])
        self.create_ok = create_ok
        self.headers = {}
        self.posted = []       # (url, params)
        self.deleted = []      # asset ids
        self.created_release = False

    def get(self, url, **kw):
        if "/releases/tags/" in url:
            return FakeResponse(404)
        if url.endswith("/assets"):
            return FakeResponse(200, self.assets)
        return FakeResponse(404)

    def post(self, url, **kw):
        params = kw.get("params") or {}
        if url.endswith("/releases"):
            if not self.create_ok:
                return FakeResponse(403, text="no write access")
            self.created_release = True
            return FakeResponse(201, {"id": 77})
        if "/assets" in url:
            self.posted.append((url, params))
            name = params.get("name")
            asset = {"id": 1000 + len(self.assets), "name": name,
                     "browser_download_url": f"https://github.com/{REPO}/releases/"
                                             f"download/clips/{name}",
                     "created_at": "2026-12-03T10:00:00Z"}
            self.assets.append(asset)
            return FakeResponse(201, asset)
        return FakeResponse(404)

    def delete(self, url, **kw):
        self.deleted.append(int(str(url).rsplit("/", 1)[-1]))
        return FakeResponse(204)


class GatingTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clip = self.dir / "clip-1.mp4"
        self.clip.write_bytes(b"x" * 4096)

    def test_no_token_or_repo_means_no_hosting(self):
        with mock.patch.object(host, "get", return_value=""):
            self.assertFalse(host.configured())
            self.assertIsNone(host.upload(self.clip))

    def test_a_missing_file_is_not_uploaded(self):
        with mock.patch.object(host, "get", side_effect=lambda k: {
                "GITHUB_HOST_TOKEN": TOKEN, "GITHUB_HOST_REPO": REPO}[k]):
            self.assertIsNone(host.upload(self.dir / "nope.mp4"))

    def test_a_repo_without_owner_is_refused_with_a_message(self):
        with mock.patch.object(host, "get", side_effect=lambda k: {
                "GITHUB_HOST_TOKEN": TOKEN, "GITHUB_HOST_REPO": "clip-hosting"}[k]):
            self.assertIsNone(host.upload(self.clip))

    def test_both_credentials_mean_hosting_is_configured(self):
        with mock.patch.object(host, "get", side_effect=lambda k: {
                "GITHUB_HOST_TOKEN": TOKEN, "GITHUB_HOST_REPO": REPO}[k]):
            self.assertTrue(host.configured())


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.clip = self.dir / "Dragnet part 3.mp4"
        self.clip.write_bytes(b"video" * 1000)
        self.session = FakeSession()
        self.patches = [
            mock.patch.object(host, "get", side_effect=lambda k: {
                "GITHUB_HOST_TOKEN": TOKEN, "GITHUB_HOST_REPO": REPO}[k]),
            mock.patch.object(host.requests, "Session", return_value=self.session),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_a_new_clip_is_uploaded_and_maps_to_a_public_url(self):
        url = host.upload(self.clip)
        self.assertTrue(url.startswith("https://github.com/someone/clip-hosting/"))
        self.assertTrue(url.endswith(".mp4"))
        self.assertTrue(self.session.created_release)   # tag bootstrap
        self.assertEqual(len(self.session.posted), 1)

    def test_the_same_file_is_never_uploaded_twice(self):
        first = host.upload(self.clip)
        again = host.upload(self.clip)
        self.assertEqual(first, again)
        self.assertEqual(len(self.session.posted), 1)   # reused, not re-sent

    def test_a_rejected_release_create_returns_none(self):
        self.session.create_ok = False
        self.assertIsNone(host.upload(self.clip))

    def test_names_are_prefixed_safe_and_content_addressed(self):
        name = host.asset_name(self.clip)
        self.assertTrue(name.startswith("kclips-"))
        self.assertNotIn(" ", name)
        self.assertTrue(name.endswith(".mp4"))
        other = self.dir / "Dragnet part 3 (again).mp4"
        other.write_bytes(b"different" * 1000)
        self.assertNotEqual(host.asset_name(other), name)

    def test_old_uploads_are_pruned_but_foreign_assets_are_kept(self):
        foreign = {"id": 5, "name": "my-own-upload.mp4",
                   "browser_download_url": "https://example/x.mp4",
                   "created_at": "2020-01-01T00:00:00Z"}
        self.session.assets = [foreign] + [
            {"id": 100 + i, "name": f"{host.PREFIX}{i}-old.mp4",
             "browser_download_url": "https://example/y.mp4",
             "created_at": f"2026-01-0{i}T00:00:00Z"} for i in range(1, 5)]
        host.upload(self.clip, keep=2)
        self.assertNotIn(5, self.session.deleted)        # never touches yours
        self.assertEqual(len(self.session.deleted), 3)   # 5 ours minus 2 kept


if __name__ == "__main__":
    unittest.main()
