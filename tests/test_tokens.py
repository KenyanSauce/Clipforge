"""Access-token health: age tracking, automatic TikTok refresh, failure safety."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import main as M
from clipforge import accounts, creds, tokens
from clipforge.state import State


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE",
                      "CLIPFORGE_TOKEN_META", "TIKTOK_ACCESS_TOKEN", "TIKTOK_REFRESH_TOKEN",
                      "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "YOUTUBE_TOKEN_FILE")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ["CLIPFORGE_TOKEN_META"] = str(self.dir / "token_meta.json")
        for k in ("TIKTOK_ACCESS_TOKEN", "TIKTOK_REFRESH_TOKEN",
                  "TIKTOK_CLIENT_KEY", "TIKTOK_CLIENT_SECRET", "YOUTUBE_TOKEN_FILE"):
            os.environ.pop(k, None)
        self.calls = []
        self._real_post = tokens._http_post

    def tearDown(self):
        tokens._http_post = self._real_post
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _account(self, refresh=True, app_keys=True, access="old-token") -> str:
        rec = accounts.add("tiktok", "Main")
        vals = {"TIKTOK_ACCESS_TOKEN": access}
        if refresh:
            vals["TIKTOK_REFRESH_TOKEN"] = "rt-old"
        accounts.set_creds("tiktok", rec["id"], vals)
        if app_keys:
            creds.set_many({"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs"})
        return rec["id"]

    def _fake_http(self, payload=None, exc=None):
        def fake(url, form, timeout=30):
            self.calls.append((url, form))
            if exc:
                raise exc
            return payload or {"access_token": "new-token", "refresh_token": "rt-new",
                               "expires_in": 86400}
        tokens._http_post = fake

    def test_age_starts_when_credentials_are_saved(self):
        aid = self._account()
        age = tokens.age_hours("tiktok", aid)
        self.assertIsNotNone(age)
        self.assertLess(age, 0.1)
        self.assertFalse(tokens.stale("tiktok", aid), "a fresh token is not stale")

    def test_unknown_age_counts_as_stale_when_refresh_is_possible(self):
        aid = self._account()
        tokens._write({})  # no record: saved before this feature existed
        self.assertTrue(tokens.stale("tiktok", aid))

    def test_old_token_is_stale(self):
        aid = self._account()
        tokens._write({f"tiktok:{aid}": {"saved_at": time.time() - 20 * 3600}})
        self.assertTrue(tokens.stale("tiktok", aid))

    def test_cannot_refresh_without_every_piece(self):
        no_refresh = self._account(refresh=False)
        self.assertFalse(tokens.can_refresh("tiktok", no_refresh), "needs a refresh token")
        creds.set_many({"TIKTOK_CLIENT_KEY": "", "TIKTOK_CLIENT_SECRET": ""}, clear_empty=True)
        no_keys = self._account(app_keys=False)
        self.assertFalse(tokens.can_refresh("tiktok", no_keys), "needs the app key + secret")
        self.assertFalse(tokens.can_refresh("facebook", "default"))

    def test_refresh_replaces_access_and_rotated_refresh_token(self):
        aid = self._account()
        self._fake_http()
        ok, msg = tokens.refresh("tiktok", aid)
        self.assertTrue(ok, msg)
        vals = accounts.resolved("tiktok", {"id": aid})
        self.assertEqual(vals["TIKTOK_ACCESS_TOKEN"], "new-token")
        self.assertEqual(vals["TIKTOK_REFRESH_TOKEN"], "rt-new", "rotated token must be stored")
        self.assertFalse(tokens.stale("tiktok", aid), "refreshing resets the clock")
        self.assertEqual(tokens.health("tiktok", aid)["expires_in_h"], 24.0)
        self.assertEqual(self.calls[0][1]["grant_type"], "refresh_token")

    def test_refresh_failure_keeps_the_old_token(self):
        aid = self._account()
        self._fake_http(exc=RuntimeError("network down"))
        ok, msg = tokens.refresh("tiktok", aid)
        self.assertFalse(ok)
        self.assertIn("network down", msg)
        self.assertEqual(accounts.resolved("tiktok", {"id": aid})["TIKTOK_ACCESS_TOKEN"], "old-token")

    def test_rejected_refresh_explains_why(self):
        aid = self._account()
        self._fake_http(payload={"error": "invalid_grant", "error_description": "refresh token expired"})
        ok, msg = tokens.refresh("tiktok", aid)
        self.assertFalse(ok)
        self.assertIn("refresh token expired", msg)

    def test_ensure_does_nothing_when_fresh(self):
        aid = self._account()
        self._fake_http()
        ok, msg = tokens.ensure("tiktok", aid)
        self.assertTrue(ok)
        self.assertEqual(msg, "fresh")
        self.assertEqual(self.calls, [], "a fresh token must not hit the network")

    def test_ensure_refreshes_when_stale(self):
        aid = self._account()
        tokens._write({f"tiktok:{aid}": {"saved_at": time.time() - 23 * 3600}})
        self._fake_http()
        ok, msg = tokens.ensure("tiktok", aid)
        self.assertTrue(ok)
        self.assertNotEqual(msg, "fresh")
        self.assertEqual(len(self.calls), 1)

    def test_youtube_token_age_comes_from_the_token_file(self):
        tok = self.dir / "youtube.json"
        tok.write_text('{"token": "t", "refresh_token": "r"}')
        os.environ["YOUTUBE_TOKEN_FILE"] = str(tok)
        h = tokens.health("youtube", "default")
        self.assertFalse(h["can_refresh"])   # Google tokens renew themselves
        self.assertIsNotNone(h["age_h"])
        self.assertLess(h["age_h"], 0.1)
        self.assertIsNone(h["expires_in_h"])
        self.assertFalse(h["old"])
        old = time.time() - 40 * 24 * 3600
        os.utime(tok, (old, old))
        self.assertTrue(tokens.health("youtube", "default")["old"])
        os.environ["YOUTUBE_TOKEN_FILE"] = str(self.dir / "missing.json")
        self.assertIsNone(tokens.health("youtube", "default")["age_h"])


class MetaRefreshTests(unittest.TestCase):
    """Facebook/Instagram page tokens expire after ~60 days unless renewed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE",
                      "CLIPFORGE_TOKEN_META", "FB_PAGE_TOKEN", "IG_PAGE_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ["CLIPFORGE_TOKEN_META"] = str(self.dir / "token_meta.json")
        for k in ("FB_PAGE_TOKEN", "IG_PAGE_TOKEN"):
            os.environ.pop(k, None)
        self.pages = [
            {"id": "page-1", "name": "Page One", "access_token": "page-token-1",
             "instagram_business_account": {"id": "ig-1"}},
            {"id": "page-2", "name": "Page Two", "access_token": "page-token-2",
             "instagram_business_account": {"id": "ig-2"}},
        ]
        self._real_get = tokens._http_get

    def tearDown(self):
        tokens._http_get = self._real_get
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _stub(self, long_token="long-user", pages=None, exchange_ok=True):
        calls = []

        def fake(url, params, timeout=30):
            calls.append((url, params))
            if "oauth/access_token" in url:
                return {"access_token": long_token} if exchange_ok else {"error": {"message": "bad token"}}
            return {"data": self.pages if pages is None else pages}
        tokens._http_get = fake
        return calls

    def _fb_account(self, page_id="page-1"):
        rec = accounts.add("facebook", "Movies")
        accounts.set_creds("facebook", rec["id"],
                           {"FB_PAGE_ID": page_id, "FB_PAGE_TOKEN": "old-page-token"})
        creds.set_many({"META_APP_ID": "app", "META_APP_SECRET": "secret",
                        "META_USER_TOKEN": "short-user"})
        return rec["id"]

    def test_can_refresh_needs_app_credentials(self):
        aid = self._fb_account()
        self.assertTrue(tokens.can_refresh("facebook", aid))
        creds.set_many({"META_USER_TOKEN": ""}, clear_empty=True)
        self.assertFalse(tokens.can_refresh("facebook", aid))

    def test_facebook_page_token_is_renewed_from_the_user_token(self):
        aid = self._fb_account("page-2")
        calls = self._stub()
        ok, msg = tokens.refresh("facebook", aid)
        self.assertTrue(ok, msg)
        self.assertEqual(accounts.resolved("facebook", {"id": aid})["FB_PAGE_TOKEN"], "page-token-2")
        self.assertEqual(creds.get("META_USER_TOKEN"), "long-user", "user token is now long-lived")
        self.assertTrue(any("me/accounts" in url for url, _ in calls))
        self.assertFalse(tokens.stale("facebook", aid), "renewing resets the 60-day clock")

    def test_instagram_matches_the_page_linked_to_the_ig_account(self):
        rec = accounts.add("instagram", "Reels")
        accounts.set_creds("instagram", rec["id"], {
            "IG_PAGE_ID": "ig-2", "IG_PAGE_TOKEN": "old-ig-token",
            "IG_PUBLIC_VIDEOS_BASE_URL": "https://cdn.example/clips"})
        creds.set_many({"META_APP_ID": "app", "META_APP_SECRET": "secret",
                        "META_USER_TOKEN": "short-user"})
        self._stub()
        ok, msg = tokens.refresh("instagram", rec["id"])
        self.assertTrue(ok, msg)
        self.assertEqual(accounts.resolved("instagram", {"id": rec["id"]})["IG_PAGE_TOKEN"],
                         "page-token-2")

    def test_missing_page_is_explained_not_crashed(self):
        aid = self._fb_account("page-unknown")
        self._stub()
        ok, msg = tokens.refresh("facebook", aid)
        self.assertFalse(ok)
        self.assertIn("no page token found", msg)
        self.assertEqual(accounts.resolved("facebook", {"id": aid})["FB_PAGE_TOKEN"],
                         "old-page-token")

    def test_rejected_exchange_is_explained(self):
        aid = self._fb_account()
        self._stub(exchange_ok=False)
        ok, msg = tokens.refresh("facebook", aid)
        self.assertFalse(ok)
        self.assertIn("bad token", msg)

    def test_meta_tokens_report_in_days(self):
        aid = self._fb_account()
        h = tokens.health("facebook", aid)
        self.assertEqual(h["unit"], "days")
        self.assertGreater(h["expires_in_days"], 50)


class PostingRefreshTests(unittest.TestCase):
    """The posting pass refreshes before it posts, and still posts on failure."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE",
                      "CLIPFORGE_TOKEN_META", "TIKTOK_ACCESS_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ["CLIPFORGE_TOKEN_META"] = str(self.dir / "token_meta.json")
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)
        self.cfg = {
            "_paths": {"data": self.dir, "state": self.dir / "state.json", "out": self.dir / "out"},
            "post": {"approve": False, "max_per_day": 0, "spacing_minutes": 0, "max_per_run": 0,
                     "tiktok": {"enabled": True, "max_per_day": 2}},
            "caption": {"enabled": True},
            # the gate must stay ON for automatic publishing (publishing.py
            # refuses an unreviewed auto pass); the clip file is absent, so the
            # gate passes it without probing — these tests are about tokens
            "quality": {"enabled": True},
        }
        self.st = State(self.cfg["_paths"]["state"])
        self.seen_tokens = []
        self._old = M.POSTERS.get("tiktok")

        class Rec:
            def post(inner, path, caption="", account=None):
                self.seen_tokens.append((account or {}).get("TIKTOK_ACCESS_TOKEN"))
                return "ok(id-1)"
        M.POSTERS["tiktok"] = Rec()
        self._real_post = tokens._http_post

    def tearDown(self):
        tokens._http_post = self._real_post
        if self._old is not None:
            M.POSTERS["tiktok"] = self._old
        else:
            M.POSTERS.pop("tiktok", None)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_stale_token_is_refreshed_before_posting(self):
        rec = accounts.add("tiktok", "Main")
        accounts.set_creds("tiktok", rec["id"],
                           {"TIKTOK_ACCESS_TOKEN": "old", "TIKTOK_REFRESH_TOKEN": "rt"})
        creds.set_many({"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs"})
        tokens._write({f"tiktok:{rec['id']}": {"saved_at": time.time() - 23 * 3600}})
        tokens._http_post = lambda url, form, timeout=30: {
            "access_token": "fresh-token", "refresh_token": "rt2", "expires_in": 86400}
        self.st.d["clip"] = {"edited": "/tmp/clip.mp4", "title": "clip",
                             "posted": {}, "posted_at": {}}
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.seen_tokens, ["fresh-token"], "the poster must get the new token")
        self.assertTrue(self.st.d["clip"]["posted"]["tiktok"])

    def test_refresh_failure_still_posts_with_the_saved_token(self):
        rec = accounts.add("tiktok", "Main")
        accounts.set_creds("tiktok", rec["id"],
                           {"TIKTOK_ACCESS_TOKEN": "old", "TIKTOK_REFRESH_TOKEN": "rt"})
        creds.set_many({"TIKTOK_CLIENT_KEY": "ck", "TIKTOK_CLIENT_SECRET": "cs"})
        tokens._write({f"tiktok:{rec['id']}": {"saved_at": time.time() - 23 * 3600}})

        def boom(url, form, timeout=30):
            raise RuntimeError("dns fail")
        tokens._http_post = boom
        self.st.d["clip"] = {"edited": "/tmp/clip.mp4", "title": "clip",
                             "posted": {}, "posted_at": {}}
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.seen_tokens, ["old"])
        self.assertTrue(self.st.d["clip"]["posted"]["tiktok"])


if __name__ == "__main__":
    unittest.main()
