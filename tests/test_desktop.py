"""Desktop app + alert delivery: the parts a user touches outside a terminal."""
import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from clipforge import alerts, desktop


class AlertPayloadTests(unittest.TestCase):
    def test_ntfy_topic_url_becomes_a_publish_payload(self):
        url, body = alerts._payload("https://ntfy.sh/clipforge-abc123",
                                    "Clip failed", "401 from tiktok")
        self.assertEqual(url, "https://ntfy.sh/")     # topic comes from the body
        self.assertEqual(body["topic"], "clipforge-abc123")
        self.assertEqual(body["title"], "Clip failed")
        self.assertIn("401", body["message"])

    def test_generic_webhook_still_gets_text(self):
        url, body = alerts._payload("https://discord.com/api/webhooks/1/x", "T", "M")
        self.assertEqual(url, "https://discord.com/api/webhooks/1/x")
        self.assertEqual(set(body), {"text"})
        self.assertIn("T", body["text"])

    def test_ntfy_shaped_url_is_not_mistaken_for_generic(self):
        _url, body = alerts._payload("https://ntfy.sh/my-topic", "T", "M")
        self.assertIn("topic", body)
        self.assertNotIn("text", body)


class DashboardProbeTests(unittest.TestCase):
    def test_detects_a_live_dashboard(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/api/state" else 404)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            self.assertTrue(desktop.dashboard_up(f"http://127.0.0.1:{srv.server_port}"))
        finally:
            srv.shutdown()

    def test_nothing_listening_is_false_not_an_exception(self):
        self.assertFalse(desktop.dashboard_up("http://127.0.0.1:9", timeout=1))


class LauncherTests(unittest.TestCase):
    def test_launcher_entry_opens_the_desktop_window(self):
        text = desktop.launcher_entry()
        self.assertIn("main.py", text)
        self.assertIn(" desktop", text)
        self.assertIn("Terminal=false", text)
        self.assertIn("StartupWMClass=ClipForge", text)

    def test_entry_sets_a_working_directory(self):
        # without Path= the launcher runs in $HOME, where config.json is not
        self.assertIn("\nPath=", desktop.launcher_entry())

    def test_install_writes_entry_and_icon(self):
        home = Path(tempfile.mkdtemp())
        self.assertEqual(desktop.install_launcher(home=home), 0)
        entry = home / "applications/clipforge.desktop"
        icon = home / "icons/hicolor/256x256/apps/clipforge.png"
        self.assertTrue(entry.exists())
        self.assertIn("ClipForge", entry.read_text())
        self.assertTrue(icon.exists())
        with open(icon, "rb") as f:
            self.assertEqual(f.read(8), b"\x89PNG\r\n\x1a\n", "icon must be a real PNG")


class LaunchFromAnywhereTests(unittest.TestCase):
    """A menu click starts the app in $HOME: it must still find its own install."""

    def test_desktop_and_tray_move_into_the_project_first(self):
        import os
        import sys
        from unittest import mock
        import main as M
        start = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        seen = {}
        try:
            for cmd in ("desktop", "tray"):
                os.chdir(start)
                with mock.patch.object(sys, "argv", ["main.py", cmd]), \
                     mock.patch.object(M, "load_config",
                                       side_effect=lambda *a, **k: (_ for _ in ()).throw(SystemExit(0))):
                    try:
                        M.main()
                    except SystemExit:
                        pass
                    seen[cmd] = Path(os.getcwd())
        finally:
            os.chdir(cwd)
        for cmd, where in seen.items():
            self.assertEqual(where, Path(M.__file__).resolve().parent,
                             f"{cmd} must chdir into the project, got {where}")

    def test_secret_store_is_shared_by_desktop_and_web(self):
        # `desktop` chdirs into the project but `serve` keeps the caller's
        # directory. A relative secrets/ path would then save a secret in one
        # place while the desktop window and pipeline runs read another.
        import os
        from unittest import mock
        from clipforge import accounts, creds, webui
        from clipforge.posters import youtube
        start = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        keys = ("CLIPFORGE_CREDS_FILE", "CLIPFORGE_ACCOUNTS_FILE",
                "GOOGLE_CLIENT_SECRETS_FILE", "YOUTUBE_TOKEN_FILE")
        env = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            os.chdir(start)
            project = Path(__file__).resolve().parent.parent
            self.assertEqual(creds.store_path(), project / "secrets/credentials.json")
            self.assertEqual(accounts.store_path(), project / "secrets/accounts.json")
            sec, tok = webui._yt_files()
            self.assertEqual(sec, project / "secrets/client_secret.json")
            self.assertEqual(tok, project / "secrets/token_youtube.json")
            with mock.patch.object(youtube, "CLIENT_SECRETS", "secrets/client_secret.json"), \
                 mock.patch.object(youtube, "TOKEN_FILE", "secrets/token_youtube.json"):
                self.assertEqual(youtube._client_secrets_path(), sec)
                self.assertEqual(youtube._token_path(), tok)
            override = start / "elsewhere.json"
            with mock.patch.dict(os.environ, {"CLIPFORGE_CREDS_FILE": str(override)}):
                self.assertEqual(creds.store_path(), override)
        finally:
            os.chdir(cwd)
            for k, v in env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_config_and_data_paths_follow_the_install(self):
        # `serve` keeps the caller's directory: the default config and a
        # relative data_dir must still resolve inside the install, so every
        # launch mode reads the same queue/state files.
        import os
        from clipforge.config import load_config
        start = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        saved = os.environ.get("CLIPFORGE_CONFIG")
        try:
            os.environ.pop("CLIPFORGE_CONFIG", None)
            os.chdir(start)
            project = Path(__file__).resolve().parent.parent
            raw = json.loads((project / "config.json").read_text()).get("data_dir", "data")
            expected = Path(raw) if Path(raw).is_absolute() else project / raw
            cfg = load_config()
            self.assertTrue(Path(cfg["_paths"]["data"]).is_absolute())
            self.assertEqual(Path(cfg["_paths"]["data"]), expected)
            self.assertEqual(Path(cfg["_paths"]["state"]), expected / "state.json")
            self.assertEqual(Path(cfg["_config_path"]), project / "config.json")

            cfg_file = start / "custom.json"
            cfg_file.write_text(json.dumps({"data_dir": "queue"}))
            custom = load_config(str(cfg_file))
            self.assertEqual(Path(custom["_paths"]["data"]), start / "queue")
            self.assertEqual(Path(custom["_config_path"]), cfg_file)
        finally:
            os.chdir(cwd)
            if saved is None:
                os.environ.pop("CLIPFORGE_CONFIG", None)
            else:
                os.environ["CLIPFORGE_CONFIG"] = saved

    def test_path_warnings_flag_settings_outside_the_install(self):
        from clipforge.webui import _path_warnings
        project = Path(__file__).resolve().parent.parent
        inside = {"_config_path": project / "config.json",
                  "_paths": {"data": project / "data"}}
        self.assertEqual(_path_warnings(inside), [])
        outside = {"_config_path": Path(tempfile.mkdtemp()) / "config.json",
                   "_paths": {"data": Path(tempfile.mkdtemp()) / "data"}}
        warnings = _path_warnings(outside)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(all("outside the install" in w for w in warnings))

    def test_dashboard_reports_data_and_state_paths(self):
        from clipforge.webui import _state_payload
        tmp = Path(tempfile.mkdtemp())
        cfg = {"data_dir": str(tmp), "post": {}, "sources": {"whitelist": []},
               "_paths": {"data": tmp, "raw": tmp / "raw", "out": tmp / "out",
                          "state": tmp / "state.json"}}
        payload = _state_payload(cfg)
        self.assertEqual(Path(payload["paths"]["data"]), tmp)
        self.assertEqual(Path(payload["paths"]["state"]), tmp / "state.json")
        self.assertTrue(Path(payload["paths"]["state"]).is_absolute())

    def test_queue_reports_a_pinned_destination(self):
        from clipforge.state import State
        from clipforge.webui import _state_payload
        tmp = Path(tempfile.mkdtemp())
        (tmp / "out").mkdir()
        (tmp / "out" / "x.mp4").write_bytes(b"x")
        cfg = {"data_dir": str(tmp),
               "post": {"youtube": {"enabled": True}},
               "sources": {"whitelist": []},
               "_paths": {"data": tmp, "raw": tmp / "raw", "out": tmp / "out",
                          "state": tmp / "state.json"}}
        st = State(cfg["_paths"]["state"])
        st.d["yt:x#hl01"] = {"edited": str(tmp / "out" / "x.mp4"),
                             "title": "x", "posted": {}, "posted_at": {},
                             "routes": {"youtube": "dailysync"}}
        st._save()
        row = _state_payload(cfg)["queue"][0]
        self.assertEqual(row["route"], ["youtube"])
        self.assertTrue(row["route_pinned"])
        self.assertTrue(row["route_label"].startswith("YouTube/"))
        self.assertIn("dailysync", row["route_label"].lower())
        self.assertEqual([(x["platform"], x["posted"]) for x in row["route_status"]],
                         [("youtube", False)])
        self.assertIn("dailysync", row["route_status"][0]["label"].lower())

    def test_dashboard_reports_the_secret_file_locations(self):
        from clipforge import webui
        paths = webui._secret_paths()
        self.assertEqual(set(paths), {"credentials", "accounts", "client_secret"})
        for name, path in paths.items():
            self.assertTrue(Path(path).is_absolute(), f"{name} must be absolute: {path}")

    def test_plain_commands_keep_the_callers_directory(self):
        import os
        import sys
        from unittest import mock
        import main as M
        start = Path(tempfile.mkdtemp())
        cwd = os.getcwd()
        try:
            os.chdir(start)
            with mock.patch.object(sys, "argv", ["main.py", "plan"]), \
                 mock.patch.object(M, "load_config",
                                   side_effect=lambda *a, **k: (_ for _ in ()).throw(SystemExit(0))):
                try:
                    M.main()
                except SystemExit:
                    pass
            self.assertEqual(Path(os.getcwd()), start,
                             "a CLI command must not silently relocate relative arguments")
        finally:
            os.chdir(cwd)


if __name__ == "__main__":
    unittest.main()
