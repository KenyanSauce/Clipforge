"""Multi-account registry: creation, limits, credential isolation, assignment."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from clipforge import accounts, creds


class AccountTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE", "FB_PAGE_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ.pop("FB_PAGE_TOKEN", None)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _ready(self, n: int, platform: str = "facebook") -> list[dict]:
        """n accounts with a page id + token each, capped at 2/day."""
        ids = []
        for i in range(n):
            rec = accounts.add(platform, f"Brand {i}")
            accounts.set_creds(platform, rec["id"], {"FB_PAGE_ID": f"page{i}", "FB_PAGE_TOKEN": f"tok{i}"})
            accounts.update(platform, rec["id"], max_per_day=2)
            ids.append(rec["id"])
        return ids

    def test_primary_account_exists_without_migration(self):
        rows = accounts.accounts("facebook")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "default")
        self.assertTrue(rows[0]["enabled"])

    def test_add_up_to_ten_then_refuse(self):
        accounts.add("facebook")  # default is implicit, so 9 more = 10
        for i in range(8):
            accounts.add("facebook", f"extra {i}")
        self.assertEqual(len(accounts.accounts("facebook")), 10)
        with self.assertRaises(ValueError):
            accounts.add("facebook", "one too many")

    def test_primary_cannot_be_removed(self):
        with self.assertRaises(ValueError):
            accounts.remove("facebook", "default")

    def test_credentials_are_per_account(self):
        ids = self._ready(2)
        vals = [accounts.resolved("facebook", {"id": i}) for i in ids]
        self.assertEqual({v["FB_PAGE_TOKEN"] for v in vals}, {"tok0", "tok1"})
        self.assertEqual(accounts.missing("facebook", {"id": ids[1]}), [])

    def test_quota_inherits_platform_default(self):
        rec = accounts.add("facebook", "inherit")
        stored = [a for a in accounts.accounts("facebook") if a["id"] == rec["id"]][0]
        self.assertEqual(accounts.quota(stored, 4), 4, "no override means inherit")
        accounts.update("facebook", rec["id"], max_per_day=0)  # explicit "no limit"
        stored = [a for a in accounts.accounts("facebook") if a["id"] == rec["id"]][0]
        self.assertEqual(accounts.quota(stored, 4), 0)

    def test_limit_above_ten_is_rejected(self):
        rec = accounts.add("facebook", "capped")
        with self.assertRaises(ValueError):
            accounts.update("facebook", rec["id"], max_per_day=11)

    def test_assignment_spreads_load_and_respects_quota(self):
        ids = self._ready(3)
        rows = accounts.usable("facebook", accounts.accounts("facebook"))
        self.assertEqual(len(rows), 3, "the primary has no creds here, so it is not usable")
        used: dict[str, int] = {}
        picks = []
        for i in range(6):
            acct = accounts.choose(rows, used, f"clip{i}", default_cap=2)
            self.assertIsNotNone(acct)
            picks.append(acct["id"])
            used[acct["id"]] = used.get(acct["id"], 0) + 1
        self.assertEqual(sorted(used.values()), [2, 2, 2])
        self.assertIsNone(accounts.choose(rows, used, "clipX", default_cap=2),
                          "all accounts are at their daily limit")
        self.assertEqual(len(set(picks)), 3, "clips should fan out across accounts")

    def test_disabled_account_is_skipped(self):
        ids = self._ready(1)
        accounts.update("facebook", ids[0], enabled=False)
        self.assertFalse(accounts.usable("facebook", accounts.accounts("facebook")))
        self.assertIsNone(accounts.choose([], {}, "clip", default_cap=0))

    def test_youtube_uses_one_token_file_per_channel(self):
        tok_a = accounts.token_file_for("default")
        tok_b = accounts.token_file_for("second")
        self.assertNotEqual(tok_a, tok_b)
        Path(tok_b).write_text(json.dumps({"refresh_token": "x"}))
        try:
            self.assertEqual(accounts.missing("youtube", {"id": "second"}), [])
        finally:
            Path(tok_b).unlink()

    def test_removing_an_account_clears_its_credentials(self):
        ids = self._ready(1)
        self.assertTrue(creds.get(f"FB_PAGE_TOKEN__{ids[0]}"))
        accounts.remove("facebook", ids[0])
        self.assertIsNone(creds.get(f"FB_PAGE_TOKEN__{ids[0]}"))


if __name__ == "__main__":
    unittest.main()
