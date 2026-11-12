import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge import webui


class DashboardSurfaceTests(unittest.TestCase):
    def test_reauthorize_command_forces_a_new_google_signin(self):
        cmd = webui._youtube_auth_cmd("default", True)
        self.assertIn("youtube-auth", cmd)
        self.assertIn("--force", cmd)
        self.assertIn("--token-file", cmd)
        self.assertNotIn("--force", webui._youtube_auth_cmd("default", False))

    def test_config_file_follows_the_loaded_config_not_the_shell(self):
        tmp = Path(tempfile.mkdtemp())
        loaded = tmp / "config.json"
        self.assertEqual(webui._config_file({"_config_path": loaded}), loaded)
        self.assertEqual(webui._config_file({"_config_path": loaded}, str(tmp / "x.json")),
                         tmp / "x.json")
        self.assertEqual(webui._config_file({}), webui.PROJECT / "config.json")

    def test_reload_picks_up_a_config_written_by_another_dashboard(self):
        from clipforge.config import load_config
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"data_dir": "data", "edit": {"watermark": "before"}}))
        first = load_config(str(path))
        path.write_text(json.dumps({"data_dir": "data", "edit": {"watermark": "after"},
                                    "schedule": {"every_h": 3}}))
        with mock.patch.object(webui.Handler, "config_path", path), \
                mock.patch.object(webui.Handler, "cfg", first), \
                mock.patch.object(webui.Handler, "_cfg_sig", None):
            reloaded = webui.Handler._reload_config()
        self.assertEqual(reloaded["edit"]["watermark"], "after")
        self.assertEqual(reloaded["schedule"]["every_h"], 3)
        self.assertEqual(reloaded["_paths"]["state"], tmp / "data" / "state.json")

    def test_revision_changes_when_any_shared_file_changes(self):
        tmp = Path(tempfile.mkdtemp())
        secrets = tmp / "secrets"
        secrets.mkdir()
        env = {"CLIPFORGE_CREDS_FILE": str(secrets / "credentials.json"),
               "CLIPFORGE_ACCOUNTS_FILE": str(secrets / "accounts.json"),
               "GOOGLE_CLIENT_SECRETS_FILE": str(secrets / "client_secret.json")}
        cfg = {"_paths": {"state": tmp / "state.json"}}
        with mock.patch.dict(os.environ, env):
            before = webui._file_revision(cfg)
            (secrets / "credentials.json").write_text('{"TIKTOK_ACCESS_TOKEN": "tok"}')
            after_cred = webui._file_revision(cfg)
            (tmp / "state.json").write_text('{}')
            after_state = webui._file_revision(cfg)
        self.assertNotEqual(before, after_cred)
        self.assertNotEqual(after_cred, after_state)
        self.assertEqual(webui._file_revision(cfg), webui._file_revision(cfg))

    def test_folder_targets_are_the_shared_paths(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = {"_paths": {"data": tmp, "out": tmp / "out", "state": tmp / "state.json"}}
        targets = webui._folder_targets(cfg)
        self.assertEqual(set(targets), {"secrets", "data", "out"})
        self.assertEqual(targets["data"], tmp)
        self.assertEqual(targets["out"], tmp / "out")
        self.assertIsInstance(targets["secrets"], Path)

    def test_open_folder_reports_an_unavailable_opener(self):
        tmp = Path(tempfile.mkdtemp())
        with mock.patch.object(webui.sys, "platform", "linux"), \
                mock.patch.object(webui.subprocess, "Popen") as popen:
            ok, err = webui._open_folder(tmp)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        popen.assert_called_once()
        with mock.patch.object(webui.sys, "platform", "linux"), \
                mock.patch.object(webui.subprocess, "Popen", side_effect=OSError("no opener")):
            ok, err = webui._open_folder(tmp)
        self.assertFalse(ok)
        self.assertIn("no opener", err)


if __name__ == "__main__":
    unittest.main()
