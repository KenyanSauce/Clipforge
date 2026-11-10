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
