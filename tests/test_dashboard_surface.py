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

    # --- review window releases clips on its own ----------------------------
    def _cfg(self, minutes=5, mode="auto"):
        return {"post": {"mode": mode, "review_minutes": minutes, "youtube": {"enabled": True}}}

    class _St:
        def __init__(self, items):
            self.d = items

        def pending_posts(self, targets):
            return [(k, v) for k, v in self.d.items()
                    if any(not v.get("posted", {}).get(t) for t in targets)]

    def test_a_fresh_clip_is_held_until_its_window_runs_out(self):
        import time as _t
        fresh = {"edited": "/tmp/x.mp4", "edited_at": _t.time(), "posted": {}}
        old = {"edited": "/tmp/y.mp4", "edited_at": _t.time() - 3600, "posted": {}}
        st = self._St({"fresh": fresh, "old": old})
        self.assertEqual(webui._due_for_auto_post(self._cfg(5), st, ["youtube"]), ["old"])

    def test_a_gate_blocked_clip_waits_for_your_override(self):
        import time as _t
        blocked = {"edited": "/tmp/x.mp4", "edited_at": _t.time() - 3600,
                   "posted": {}, "gate": {"ok": False}}
        self.assertEqual(webui._due_for_auto_post(self._cfg(5), self._St({"c": blocked}), ["youtube"]), [])
        blocked["gate_override"] = True
        self.assertEqual(webui._due_for_auto_post(self._cfg(5), self._St({"c": blocked}), ["youtube"]), ["c"])

    def test_a_clip_already_posted_everywhere_is_not_due(self):
        import time as _t
        done = {"edited": "/tmp/x.mp4", "edited_at": _t.time() - 3600,
                "posted": {"youtube": "https://youtu.be/x"}}
        self.assertEqual(webui._due_for_auto_post(self._cfg(5), self._St({"c": done}), ["youtube"]), [])

    # --- the account row names its channel ----------------------------------
    def test_the_account_row_shows_the_channel_behind_its_token(self):
        with mock.patch("clipforge.accounts.accounts",
                        return_value=[{"id": "dailysync", "label": "DailySync",
                                       "enabled": True, "channel": "DailySync",
                                       "channel_id": "UCjtNjisLF34yL-rKXrgHERQ"}]), \
                mock.patch("clipforge.tokens.health", return_value={}):
            from clipforge import accounts
            rows = accounts.status("youtube")
        self.assertEqual(rows[0]["channel"], "DailySync")
        self.assertEqual(rows[0]["channel_id"], "UCjtNjisLF34yL-rKXrgHERQ")

    def test_reading_the_channel_back_records_it_on_the_account(self):
        tmp = Path(tempfile.mkdtemp()) / "token.json"
        tmp.write_text("{}")
        svc = mock.MagicMock()
        svc.channels.return_value.list.return_value.execute.return_value = {
            "items": [{"id": "UCjtNjisLF34yL-rKXrgHERQ", "snippet": {"title": "DailySync"}}]}
        with mock.patch("clipforge.posters.youtube._service", return_value=svc), \
                mock.patch.object(webui, "_YT_ID_CACHE", {}), \
                mock.patch("clipforge.accounts.update") as upd:
            info = webui._yt_channel_identity("dailysync", tmp, force=True)
        self.assertEqual(info, {"channel": "DailySync", "channel_id": "UCjtNjisLF34yL-rKXrgHERQ"})
        upd.assert_called_once_with("youtube", "dailysync", channel="DailySync",
                                    channel_id="UCjtNjisLF34yL-rKXrgHERQ")


if __name__ == "__main__":
    unittest.main()
