"""The TikTok poster against a stand-in that answers exactly like TikTok.

Everything here goes over real HTTP, so the request shape is what TikTok
receives: the privacy_level enum, the error codes, and the upload headers.
"""
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from clipforge import accounts, creds
from clipforge.posters import tiktok


class FakeTikTok:
    """Records what we send and answers with configured responses."""

    def __init__(self, options=("PUBLIC_TO_EVERYONE", "SELF_ONLY"),
                 init_error=None, init_status=200):
        self.options = list(options)
        self.init_error = init_error
        self.init_status = init_status
        self.sent: dict | None = None
        self.upload_headers: dict | None = None
        self.auth_headers: list[str | None] = []
        self.creator_calls = 0
        fake = self

        class H(BaseHTTPRequestHandler):
            def _json(self, code, payload):
                raw = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                fake.auth_headers.append(self.headers.get("Authorization"))
                if "creator_info" in self.path:
                    fake.creator_calls += 1
                    return self._json(200, {"data": {"privacy_level_options": fake.options},
                                            "error": {"code": "ok", "message": ""}})
                fake.sent = body
                if fake.init_error:
                    return self._json(fake.init_status,
                                      {"error": {"code": fake.init_error,
                                                 "message": "nope", "log_id": "x"}})
                return self._json(200, {"data": {
                    "publish_id": "v_pub_file~1",
                    "upload_url": f"http://127.0.0.1:{fake.port}/upload?upload_id=1"},
                    "error": {"code": "ok", "message": ""}})

            def do_PUT(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                fake.upload_headers = dict(self.headers)
                self.send_response(201)
                self.end_headers()

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_port
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def patch(self):
        return mock.patch.multiple(
            tiktok,
            API=f"{self.base}/v2/post/publish/video/init/",
            CREATOR_INFO=f"{self.base}/v2/post/publish/creator_info/query/",
        )

    def stop(self):
        self.srv.shutdown()


class TikTokPostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.clip = self.tmp / "clip.mp4"
        self.clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 500)
        self.acct = {"TIKTOK_ACCESS_TOKEN": "tok-test"}

    def _post(self, fake):
        with fake.patch():
            try:
                return tiktok.post(str(self.clip), "hello #fyp", self.acct)
            finally:
                fake.stop()

    def test_uses_an_option_the_account_offers(self):
        fake = FakeTikTok(options=["PUBLIC_TO_EVERYONE", "SELF_ONLY"])
        out = self._post(fake)
        self.assertEqual(out, "ok(v_pub_file~1)")
        self.assertEqual(fake.sent["post_info"]["privacy_level"], "PUBLIC_TO_EVERYONE")

    def test_a_private_account_gets_self_only_not_an_invented_enum(self):
        fake = FakeTikTok(options=["SELF_ONLY"])
        self.assertEqual(self._post(fake), "ok(v_pub_file~1)")
        self.assertEqual(fake.sent["post_info"]["privacy_level"], "SELF_ONLY")
        # the value we send must be one of the four real options, always
        self.assertIn(fake.sent["post_info"]["privacy_level"], tiktok.PREFERRED)

    def test_upload_is_one_chunk_with_a_content_range(self):
        fake = FakeTikTok()
        self._post(fake)
        size = self.clip.stat().st_size
        h = {k.lower(): v for k, v in (fake.upload_headers or {}).items()}
        self.assertEqual(h.get("content-range"), f"bytes 0-{size - 1}/{size}")
        self.assertEqual(h.get("content-length"), str(size))
        self.assertEqual(fake.sent["source_info"]["total_chunk_count"], 1)

    def test_unaudited_app_failure_says_what_to_do(self):
        fake = FakeTikTok(init_error="unaudited_client_can_only_post_to_private_accounts",
                          init_status=403)
        out = self._post(fake)
        self.assertTrue(out.startswith("fail("), out)
        self.assertIn("audit", out)
        self.assertNotIn("HTTPError", out)

    def test_expired_token_is_named(self):
        fake = FakeTikTok(init_error="access_token_invalid", init_status=401)
        out = self._post(fake)
        self.assertIn("expired", out)

    def test_missing_scope_is_named(self):
        fake = FakeTikTok(init_error="scope_not_authorized", init_status=401)
        self.assertIn("video.publish", self._post(fake))

    def test_no_token_skips_instead_of_crashing(self):
        fake = FakeTikTok()
        with fake.patch():
            try:
                out = tiktok.post(str(self.clip), "x", {"TIKTOK_ACCESS_TOKEN": ""})
            finally:
                fake.stop()
        self.assertEqual(out, "skip(no TIKTOK_ACCESS_TOKEN)")

    def test_empty_file_fails_before_calling_tiktok(self):
        empty = self.tmp / "empty.mp4"
        empty.write_bytes(b"")
        fake = FakeTikTok()
        with fake.patch():
            try:
                out = tiktok.post(str(empty), "x", self.acct)
            finally:
                fake.stop()
        self.assertIn("empty", out)
        self.assertEqual(fake.creator_calls, 0)

    def test_creator_query_failure_falls_back_to_a_valid_enum(self):
        def boom(*a, **k):
            raise OSError("no network")

        with mock.patch.object(tiktok.requests, "post", side_effect=boom):
            self.assertEqual(tiktok._privacy_options("tok"), [])
        self.assertIn(tiktok._pick([]), tiktok.PREFERRED)


class PostabilityTests(unittest.TestCase):
    """The connect-time probe: real options in, no invented ones out."""

    def _with(self, options):
        with mock.patch.object(tiktok, "_privacy_options", return_value=options):
            return tiktok.postability("tok")

    def test_a_public_account_reports_the_widest_level(self):
        got = self._with(["SELF_ONLY", "PUBLIC_TO_EVERYONE"])
        self.assertTrue(got["public"])
        self.assertEqual(got["privacy_level"], "PUBLIC_TO_EVERYONE")

    def test_a_private_account_is_not_public(self):
        got = self._with(["SELF_ONLY"])
        self.assertFalse(got["public"])
        self.assertEqual(got["privacy_level"], "SELF_ONLY")

    def test_no_answer_is_reported_as_unknown_rather_than_public(self):
        got = self._with([])
        self.assertIsNone(got["public"])
        self.assertEqual(got["privacy_level"], "")

    def test_a_broken_probe_never_raises(self):
        with mock.patch.object(tiktok, "_privacy_options", side_effect=RuntimeError("boom")):
            got = tiktok.postability("tok")
        self.assertEqual(got["privacy_options"], [])
        self.assertIsNone(got["public"])

    def test_no_token_means_no_call_at_all(self):
        with mock.patch.object(tiktok, "_privacy_options") as probe:
            got = tiktok.postability("")
        probe.assert_not_called()
        self.assertEqual(got["privacy_options"], [])


class SavedCredentialTests(unittest.TestCase):
    """A token typed into the dashboard store is the token the poster sends."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._patch = mock.patch.dict(os.environ, {
            "CLIPFORGE_CREDS_FILE": str(self.tmp / "credentials.json"),
            "CLIPFORGE_ACCOUNTS_FILE": str(self.tmp / "accounts.json"),
            "CLIPFORGE_TOKEN_META": str(self.tmp / "token_meta.json"),
        })
        self._patch.start()
        self._env_token = os.environ.pop("TIKTOK_ACCESS_TOKEN", None)
        self.clip = self.tmp / "clip.mp4"
        self.clip.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 500)

    def tearDown(self):
        self._patch.stop()
        if self._env_token is not None:
            os.environ["TIKTOK_ACCESS_TOKEN"] = self._env_token
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_token_saved_in_the_store_is_the_one_used_to_post(self):
        creds.set_many({"TIKTOK_ACCESS_TOKEN": "tok-from-store"})
        self.assertEqual(accounts.missing("tiktok", {"id": "default"}), [])
        resolved = accounts.resolved("tiktok", {"id": "default"})
        self.assertEqual(resolved["TIKTOK_ACCESS_TOKEN"], "tok-from-store")
        fake = FakeTikTok()
        try:
            with fake.patch():
                out = tiktok.post(str(self.clip), "hello", resolved)
        finally:
            fake.stop()
        self.assertEqual(out, "ok(v_pub_file~1)")
        self.assertIn("Bearer tok-from-store", fake.auth_headers)


if __name__ == "__main__":
    unittest.main()
