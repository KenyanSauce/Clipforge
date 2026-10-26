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


if __name__ == "__main__":
    unittest.main()
