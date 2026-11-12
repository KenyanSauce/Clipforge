"""The dashboard credential path: enter -> save -> verify -> actually use."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge import accounts, creds, webui


class CredentialFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._patch = mock.patch.dict(os.environ, {
            "CLIPFORGE_CREDS_FILE": str(self.tmp / "credentials.json"),
            "CLIPFORGE_ACCOUNTS_FILE": str(self.tmp / "accounts.json"),
            "CLIPFORGE_TOKEN_META": str(self.tmp / "token_meta.json"),
            "GOOGLE_CLIENT_SECRETS_FILE": str(self.tmp / "client_secret.json"),
            "YOUTUBE_TOKEN_FILE": str(self.tmp / "token_youtube.json"),
        })
        self._patch.start()
        self._removed = {name: os.environ.pop(name, None) for name in creds.KNOWN}

    def tearDown(self):
        self._patch.stop()
        for name, value in self._removed.items():
            if value is not None:
                os.environ[name] = value

    def test_save_confirms_the_value_is_in_the_store(self):
        res = webui._save_credentials({"values": {"TIKTOK_ACCESS_TOKEN": "tok-saved"}})
        self.assertTrue(res["saved"], res)
        self.assertTrue(res["verified"], res)
        self.assertEqual(creds.get("TIKTOK_ACCESS_TOKEN"), "tok-saved")
        self.assertEqual(creds.stored("TIKTOK_ACCESS_TOKEN"), "tok-saved")
        self.assertTrue(creds.masked_snapshot()["TIKTOK_ACCESS_TOKEN"]["set"])
        self.assertFalse((self.tmp / "credentials.json.tmp").exists())
        if os.name == "posix":
            mode = stat.S_IMODE(os.stat(self.tmp / "credentials.json").st_mode)
            self.assertEqual(mode, 0o600)

    def test_clear_is_verified_too(self):
        webui._save_credentials({"values": {"TIKTOK_ACCESS_TOKEN": "tok-saved"}})
        res = webui._save_credentials({"clear": ["TIKTOK_ACCESS_TOKEN"]})
        self.assertTrue(res["saved"], res)
        self.assertIsNone(creds.stored("TIKTOK_ACCESS_TOKEN"))

    def test_a_real_env_var_wins_at_use_time_but_not_in_the_store(self):
        webui._save_credentials({"values": {"TIKTOK_ACCESS_TOKEN": "tok-store"}})
        os.environ["TIKTOK_ACCESS_TOKEN"] = "tok-env"
        self.assertEqual(creds.get("TIKTOK_ACCESS_TOKEN"), "tok-env")
        self.assertEqual(creds.stored("TIKTOK_ACCESS_TOKEN"), "tok-store")

    def test_unknown_names_and_bad_payloads_are_refused(self):
        res = webui._save_credentials({"values": {"NOT_A_CRED": "x"}})
        self.assertFalse(res["saved"])
        self.assertIn("unknown credential", res["error"])
        res = webui._save_credentials({"values": ["TIKTOK_ACCESS_TOKEN"]})
        self.assertFalse(res["saved"])
        self.assertIn("object", res["error"])

    def test_client_secret_is_written_and_reported_verified(self):
        payload = {"installed": {"client_id": "id", "client_secret": "sec"}}
        res = webui._save_credentials(
            {"values": {"GOOGLE_CLIENT_SECRETS_DATA": json.dumps(payload)}})
        self.assertTrue(res["saved"], res)
        self.assertTrue(res["verified"], res)
        saved = json.loads((self.tmp / "client_secret.json").read_text())
        self.assertEqual(saved["installed"]["client_id"], "id")

    def test_forgetting_the_client_deletes_the_file_and_is_reported(self):
        """"forget" must remove the pasted client, not just a key in the store."""
        payload = {"installed": {"client_id": "315944006489-abc.apps", "client_secret": "sec"}}
        webui._save_credentials({"values": {"GOOGLE_CLIENT_SECRETS_DATA": json.dumps(payload)}})
        self.assertTrue((self.tmp / "client_secret.json").exists())
        res = webui._save_credentials({"clear": ["GOOGLE_CLIENT_SECRETS_DATA"]})
        self.assertTrue(res["saved"], res)
        self.assertFalse((self.tmp / "client_secret.json").exists())
        self.assertEqual(webui._google_client_info(), {})

    def test_the_dashboard_can_name_the_saved_oauth_client(self):
        payload = {"installed": {"client_id": "315944006489-abc.apps",
                                "client_secret": "sec", "project_id": "proj-1"}}
        webui._save_credentials({"values": {"GOOGLE_CLIENT_SECRETS_DATA": json.dumps(payload)}})
        info = webui._google_client_info()
        self.assertEqual(info["client_id"], "315944006489-abc.apps")
        self.assertEqual(info["project_id"], "proj-1")
        self.assertEqual(set(webui._secret_paths()),
                         {"credentials", "accounts", "client_secret"})

    def test_validation_uses_the_saved_token(self):
        webui._save_credentials({"values": {"TIKTOK_ACCESS_TOKEN": "tok-validate"}})
        with mock.patch("requests.get") as get:
            get.return_value.ok = True
            get.return_value.status_code = 200
            res = webui._validate_platform("tiktok")
        self.assertTrue(res["ok"], res)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],
                         "Bearer tok-validate")

    def test_concurrent_dashboard_processes_do_not_lose_credential_saves(self):
        """Two servers may save at once; each write must keep the other's keys."""
        code = (
            "import sys\n"
            "from clipforge import creds\n"
            "for i in range(20):\n"
            "    creds.set_many({f'TIKTOK_ACCESS_TOKEN__{sys.argv[1]}-{i}': 'tok'})\n"
        )
        env = os.environ.copy()
        procs = [subprocess.Popen([sys.executable, "-c", code, f"p{n}"], env=env,
                                  cwd=str(Path(__file__).resolve().parent.parent))
                 for n in range(4)]
        for proc in procs:
            self.assertEqual(proc.wait(timeout=30), 0)
        saved = json.loads((self.tmp / "credentials.json").read_text())
        keys = [k for k in saved if k.startswith("TIKTOK_ACCESS_TOKEN__p")]
        self.assertEqual(len(keys), 80, "a concurrent save overwrote another process's keys")

    def test_account_credentials_are_saved_per_account_and_resolved(self):
        acct = accounts.add("tiktok", "Second")
        accounts.set_creds("tiktok", acct["id"], {"TIKTOK_ACCESS_TOKEN": "tok-second"})
        resolved = accounts.resolved("tiktok", {"id": acct["id"]})
        self.assertEqual(resolved["TIKTOK_ACCESS_TOKEN"], "tok-second")
        self.assertEqual(accounts.missing("tiktok", {"id": acct["id"]}), [])
        self.assertIsNone(
            accounts.resolved("tiktok", {"id": "default"})["TIKTOK_ACCESS_TOKEN"])


if __name__ == "__main__":
    unittest.main()
