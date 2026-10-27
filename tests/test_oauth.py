"""The Connect flows: consent URL, local callback, token exchange, storage."""
import hashlib
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

from clipforge import accounts, creds, oauth, tokens
from clipforge.posters import tiktok


class OAuthBase(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_CREDS_FILE", "CLIPFORGE_ACCOUNTS_FILE")}
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class UrlTests(unittest.TestCase):
    def test_pkce_challenge_is_the_hex_sha256_tiktok_asks_for(self):
        verifier, challenge = oauth.pkce_pair()
        self.assertEqual(challenge, hashlib.sha256(verifier.encode()).hexdigest())
        self.assertRegex(challenge, r"^[0-9a-f]{64}$",
                         "TikTok's desktop flow wants hex, not base64url")
        self.assertGreaterEqual(len(verifier), 43)
        self.assertLessEqual(len(verifier), 128)
        self.assertNotEqual(oauth.pkce_pair()[0], verifier)

    def test_tiktok_url_asks_for_publishing_and_uses_pkce(self):
        verifier, challenge = oauth.pkce_pair()
        url = oauth.tiktok_url("key123", "http://127.0.0.1:8790/callback",
                               "st4te", challenge)
        self.assertTrue(url.startswith(oauth.TT_AUTHORIZE))
        self.assertIn("client_key=key123", url)
        self.assertIn("video.publish", urllib.parse.unquote(url))
        self.assertIn("response_type=code", url)
        self.assertIn("code_challenge_method=S256", url)
        self.assertIn(f"code_challenge={challenge}", url)
        self.assertIn("state=st4te", url)
        self.assertIn("redirect_uri=http%3A%2F%2F127.0.0.1%3A8790%2Fcallback", url)

    def test_meta_url_asks_for_pages_and_instagram(self):
        url = oauth.meta_url("app1", "http://127.0.0.1:8790/callback", "s")
        for scope in ("pages_manage_posts", "instagram_content_publish", "pages_show_list"):
            self.assertIn(scope, url)


class CallbackTests(unittest.TestCase):
    def _get(self, port, path):
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:   # pragma: no cover - not expected
            return e.code, ""

    def test_a_code_landing_is_captured_and_answered(self):
        cb = oauth._Callback(0)
        try:
            status, body = self._get(cb.port, "/callback?code=abc&state=xyz")
            self.assertEqual(status, 200)
            self.assertIn("connected", body)
            self.assertEqual(cb.wait(5), {"code": "abc", "state": "xyz"})
        finally:
            cb.srv.shutdown()

    def test_a_favicon_request_does_not_count_as_the_callback(self):
        cb = oauth._Callback(0)
        try:
            self._get(cb.port, "/favicon.ico")
            self.assertIsNone(cb.wait(0.4))
        finally:
            cb.srv.shutdown()

    def test_a_callback_that_is_not_on_this_machine_is_refused(self):
        out = oauth._await("https://x/auth", "https://example.com/cb", "s", 1, False)
        self.assertIn("not on this machine", out["error"])

    def test_denied_consent_returns_the_provider_message(self):
        cb = oauth._Callback(0)
        self._get(cb.port, "/callback?error=access_denied&error_description=user%20said%20no")
        got = cb.wait(5)
        self.assertEqual(got["error"], "access_denied")
        self.assertEqual(got["error_description"], "user said no")


class TikTokConnectTests(OAuthBase):
    def setUp(self):
        super().setUp()
        creds.set_many({"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs"})
        # connect asks TikTok what the account may post; stub it so no test
        # ever talks to the real API and a public account is the baseline.
        self.reach = mock.patch.object(tiktok, "postability", return_value={
            "privacy_options": ["PUBLIC_TO_EVERYONE", "SELF_ONLY"],
            "privacy_level": "PUBLIC_TO_EVERYONE", "public": True})
        self.postability = self.reach.start()  # the MagicMock that replaced it
        self.addCleanup(self.reach.stop)

    def _connect(self, scope="user.info.basic,video.publish,video.upload"):
        with mock.patch.object(oauth, "_await", return_value={"code": "c0de", "state": "s"}), \
             mock.patch.object(oauth, "exchange_tiktok", return_value={
                 "access_token": "act-1", "refresh_token": "rft-1",
                 "open_id": "open-1", "scope": scope}):
            return oauth.connect_tiktok()

    def test_a_connected_account_is_ready_and_renews_itself(self):
        with mock.patch.object(oauth, "_await", return_value={"code": "c0de", "state": "s"}), \
             mock.patch.object(oauth, "exchange_tiktok", return_value={
                 "access_token": "act-1", "refresh_token": "rft-1",
                 "open_id": "open-1", "scope": "user.info.basic,video.publish,video.upload"}):
            res = oauth.connect_tiktok("primary")
        self.assertTrue(res["ok"], res)
        vals = accounts.resolved("tiktok", {"id": "primary"})
        self.assertEqual(vals["TIKTOK_ACCESS_TOKEN"], "act-1")
        self.assertEqual(vals["TIKTOK_REFRESH_TOKEN"], "rft-1")
        self.assertEqual(res["account"], "primary")
        self.assertTrue(tokens.can_refresh("tiktok", "primary"))

    def test_a_token_without_the_publish_scope_warns_instead_of_pretending(self):
        res = self._connect(scope="user.info.basic")
        self.assertTrue(res["ok"])
        self.assertIn("video.publish", res["warn"])

    def test_connect_says_which_privacy_level_the_posts_will_use(self):
        res = self._connect()
        self.assertTrue(res["ok"], res)
        self.assertIn("PUBLIC_TO_EVERYONE", res["summary"])
        self.assertEqual(res["warn"], "")
        self.assertTrue(res["public"])

    def test_a_private_account_is_caught_at_connect_time_not_at_post_time(self):
        self.postability.return_value = {"privacy_options": ["SELF_ONLY"],
                                         "privacy_level": "SELF_ONLY", "public": False}
        res = self._connect()
        self.assertTrue(res["ok"])
        self.assertIn("SELF_ONLY", res["warn"])
        self.assertIn("private", res["warn"])

    def test_when_tiktok_cannot_be_asked_nothing_is_claimed(self):
        self.postability.return_value = {"privacy_options": [], "privacy_level": "",
                                         "public": None}
        res = self._connect()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["warn"], "")
        self.assertEqual(res["privacy_level"], "")

    def test_without_app_keys_it_says_which_to_save(self):
        creds.set_many({"TIKTOK_CLIENT_KEY": "", "TIKTOK_CLIENT_SECRET": ""})
        res = oauth.connect_tiktok()
        self.assertFalse(res["ok"])
        self.assertIn("TIKTOK_CLIENT_KEY", res["error"])

    def test_exchange_rejection_is_reported_not_raised(self):
        with mock.patch.object(oauth, "_await", return_value={"code": "c"}), \
             mock.patch.object(oauth, "exchange_tiktok",
                               side_effect=RuntimeError("redirect_uri mismatch")):
            res = oauth.connect_tiktok()
        self.assertFalse(res["ok"])
        self.assertIn("redirect_uri mismatch", res["error"])


class MetaConnectTests(OAuthBase):
    def setUp(self):
        super().setUp()
        creds.set_many({"META_APP_ID": "app1", "META_APP_SECRET": "sec1"})

    def _graph(self, pages):
        def fake(url, params):
            if url.endswith("/oauth/access_token"):
                if params.get("grant_type") == "fb_exchange_token":
                    return {"access_token": "long-user"}
                return {"access_token": "short-user"}
            if url.endswith("/me/accounts"):
                return {"data": pages}
            return {}
        return fake

    def test_one_page_is_picked_and_its_token_saved(self):
        pages = [{"id": "111", "name": "My Page", "access_token": "page-tok"}]
        with mock.patch.object(oauth, "_await", return_value={"code": "c"}), \
             mock.patch.object(oauth, "_get_json", side_effect=self._graph(pages)):
            res = oauth.connect_meta("facebook")
        self.assertTrue(res["ok"], res)
        vals = accounts.resolved("facebook", {"id": "default"})
        self.assertEqual(vals["FB_PAGE_ID"], "111")
        self.assertEqual(vals["FB_PAGE_TOKEN"], "page-tok")
        self.assertEqual(creds.get("META_USER_TOKEN"), "long-user")

    def test_several_pages_list_their_ids_instead_of_guessing(self):
        pages = [{"id": "1", "name": "A", "access_token": "t1"},
                 {"id": "2", "name": "B", "access_token": "t2"}]
        with mock.patch.object(oauth, "_await", return_value={"code": "c"}), \
             mock.patch.object(oauth, "_get_json", side_effect=self._graph(pages)):
            res = oauth.connect_meta("facebook")
        self.assertFalse(res["ok"])
        self.assertIn("--page", res["error"])
        self.assertIn("2", res["error"])
        self.assertIsNone(accounts.resolved("facebook", {"id": "default"})["FB_PAGE_ID"])

    def test_instagram_needs_a_page_with_a_linked_business_account(self):
        pages = [{"id": "1", "name": "A", "access_token": "t1"}]
        with mock.patch.object(oauth, "_await", return_value={"code": "c"}), \
             mock.patch.object(oauth, "_get_json", side_effect=self._graph(pages)):
            res = oauth.connect_meta("instagram")
        self.assertFalse(res["ok"])
        self.assertIn("Instagram business account", res["error"])

    def test_instagram_uses_the_page_that_owns_the_account(self):
        pages = [{"id": "1", "name": "A", "access_token": "t1"},
                 {"id": "2", "name": "B", "access_token": "t2",
                  "instagram_business_account": {"id": "178414"}}]
        with mock.patch.object(oauth, "_await", return_value={"code": "c"}), \
             mock.patch.object(oauth, "_get_json", side_effect=self._graph(pages)):
            res = oauth.connect_meta("instagram")
        self.assertTrue(res["ok"], res)
        self.assertEqual(accounts.resolved("instagram", {"id": "default"})["IG_PAGE_ID"], "2")

    def test_a_denied_login_never_reaches_the_graph(self):
        with mock.patch.object(oauth, "_await", return_value={"error": "access_denied"}), \
             mock.patch.object(oauth, "_get_json") as graph:
            res = oauth.connect_meta("facebook")
        self.assertFalse(res["ok"])
        self.assertIn("access_denied", res["error"])
        graph.assert_not_called()


if __name__ == "__main__":
    unittest.main()
