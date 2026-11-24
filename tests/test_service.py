"""Login service + background mode: the app must run with no agent attached."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from clipforge import service


class UnitFileTests(unittest.TestCase):
    def test_systemd_unit_runs_this_interpreter_in_the_project(self):
        txt = service.systemd_unit(9000, 6)
        self.assertIn("WorkingDirectory=" + str(service.ROOT), txt)
        self.assertIn(sys.executable, txt)
        self.assertIn("main.py serve --port 9000", txt)
        self.assertIn("--every 6", txt)
        self.assertIn("Restart=always", txt)
        self.assertNotIn("--every", service.systemd_unit(9000, 0))

    def test_logs_arrive_unbuffered(self):
        # journald gets stdout as a pipe; without this, prints sit in a buffer
        self.assertIn("Environment=PYTHONUNBUFFERED=1", service.systemd_unit(8787, 0))

    def test_launchd_plist_is_valid_xml(self):
        plist = service.launchd_plist(8787, 0)
        root = ElementTree.fromstring(plist)
        self.assertEqual(root.findtext("dict/key"), "Label")
        self.assertIn("clipforge", plist)


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = mock.patch.dict(os.environ, {"HOME": str(self.tmp)})
        self.env.start()
        self.calls: list[list[str]] = []

    def tearDown(self):
        self.env.stop()

    def _fake_run(self, cmd):
        self.calls.append(cmd)
        return 0, ""

    def test_install_writes_and_enables_the_unit(self):
        with mock.patch.object(service, "_run", self._fake_run), \
             mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(service.install(8787, 6), 0)
        path = self.tmp / ".config/systemd/user/clipforge.service"
        self.assertTrue(path.exists())
        self.assertIn("--every 6", path.read_text())
        self.assertIn(["systemctl", "--user", "enable", "--now", "clipforge.service"], self.calls)
        self.assertTrue(any(c[:2] == ["loginctl", "enable-linger"] for c in self.calls),
                        "must enable linger, or the dashboard only starts after a login")

    def test_install_wires_the_health_timer(self):
        with mock.patch.object(service, "_run", self._fake_run), \
             mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(service.install(8787, 0), 0)
        svc = self.tmp / ".config/systemd/user/clipforge-health.service"
        timer = self.tmp / ".config/systemd/user/clipforge-health.timer"
        self.assertIn(" main.py healthcheck", svc.read_text())
        self.assertIn("Type=oneshot", svc.read_text())
        self.assertIn("OnUnitActiveSec=5min", timer.read_text())
        self.assertIn(["systemctl", "--user", "enable", "--now", "clipforge-health.timer"],
                      self.calls)

    def test_uninstall_removes_the_health_timer_too(self):
        with mock.patch.object(service, "_run", self._fake_run), \
             mock.patch.object(sys, "platform", "linux"):
            service.install(8787, 0)
            self.assertEqual(service.uninstall(), 0)
        self.assertFalse((self.tmp / ".config/systemd/user/clipforge-health.service").exists())
        self.assertFalse((self.tmp / ".config/systemd/user/clipforge-health.timer").exists())

    def test_status_then_uninstall_removes_it(self):
        with mock.patch.object(service, "_run", self._fake_run), \
             mock.patch.object(sys, "platform", "linux"):
            service.install(8787, 0)
            self.assertEqual(service.status(), 0)
            self.assertEqual(service.uninstall(), 0)
        self.assertFalse((self.tmp / ".config/systemd/user/clipforge.service").exists())
        self.assertEqual(service.status(), 1, "no unit left means not installed")

    def test_status_answers_will_it_still_run_after_i_close_this(self):
        import io
        from contextlib import redirect_stdout

        def run(cmd):
            self.calls.append(cmd)
            if cmd[0] == "loginctl":
                return 0, "Linger=yes"
            if cmd[-1] == "is-enabled":
                return 0, "enabled"
            return 0, "active"

        with mock.patch.object(service, "_run", run), \
             mock.patch.object(sys, "platform", "linux"):
            service.install(8787, 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(service.status(), 0)
        out = buf.getvalue()
        self.assertIn("running: active", out)
        self.assertIn("starts at login: yes", out)
        self.assertIn("starts at boot without a login: yes", out)
        self.assertIn("survives closing the terminal or agent: yes", out)

    def test_status_names_the_fix_when_linger_is_off(self):
        import io
        from contextlib import redirect_stdout

        def run(cmd):
            self.calls.append(cmd)
            if cmd[0] == "loginctl":
                return 0, "Linger=no"
            return 0, "active"

        with mock.patch.object(service, "_run", run), \
             mock.patch.object(sys, "platform", "linux"):
            service.install(8787, 0)
            buf = io.StringIO()
            with redirect_stdout(buf):
                service.status()
        self.assertIn("loginctl enable-linger", buf.getvalue())

    def test_failed_enable_is_reported_not_swallowed(self):
        with mock.patch.object(service, "_run", lambda cmd: (1, "boom")), \
             mock.patch.object(sys, "platform", "linux"):
            self.assertEqual(service.install(8787, 0), 1)
        self.assertTrue((self.tmp / ".config/systemd/user/clipforge.service").exists())


class DetachTests(unittest.TestCase):
    def test_detach_relaunches_without_the_flag(self):
        import main as M
        with tempfile.TemporaryDirectory() as d:
            cfg = {"_paths": {"data": Path(d)}}
            with mock.patch.object(M.subprocess, "Popen") as popen, \
                 mock.patch.object(M.sys, "argv", ["main.py", "serve", "--detach", "--port", "9999"]), \
                 mock.patch.object(M.time, "sleep"):
                popen.return_value.poll.return_value = None
                popen.return_value.pid = 4242
                self.assertEqual(M._detach_self(cfg), 0)
                self.assertEqual((Path(d) / "serve.pid").read_text(), "4242")
            argv = popen.call_args[0][0]
            self.assertEqual(argv[1:], ["main.py", "serve", "--port", "9999"])
            self.assertIn("start_new_session", popen.call_args[1])
            self.assertTrue(popen.call_args[1]["start_new_session"])

    def test_detach_reports_a_child_that_died(self):
        import main as M
        with tempfile.TemporaryDirectory() as d:
            cfg = {"_paths": {"data": Path(d)}}
            with mock.patch.object(M.subprocess, "Popen") as popen, \
                 mock.patch.object(M.sys, "argv", ["main.py", "serve", "--detach"]), \
                 mock.patch.object(M.time, "sleep"):
                popen.return_value.poll.return_value = 1  # exited immediately
                self.assertEqual(M._detach_self(cfg), 1)
            self.assertFalse((Path(d) / "serve.pid").exists())


class RemoteAccessTests(unittest.TestCase):
    def test_finds_the_tailnet_address(self):
        import main as M
        out = """2: wlan0    inet 192.168.1.24/24 brd 192.168.1.255 scope global wlan0
5: tailscale0    inet 100.101.7.42/32 scope global tailscale0
"""
        self.assertEqual(M._cgnat_from_ip_output(out), "100.101.7.42")

    def test_ignores_lan_and_carrier_grade_nat(self):
        import main as M
        self.assertIsNone(M._cgnat_from_ip_output("inet 192.168.1.24/24"))
        # 100.64.x is Tailscale's own range; 100.127 is still inside /10
        self.assertEqual(M._cgnat_from_ip_output("inet 100.64.0.9/32"), "100.64.0.9")
        self.assertEqual(M._cgnat_from_ip_output("inet 100.127.1.1/32"), "100.127.1.1")
        self.assertIsNone(M._cgnat_from_ip_output("inet 100.128.1.1/32"),
                          "100.128 is outside Tailscale's 100.64/10")

    def test_localhost_is_passed_through_untouched(self):
        import main as M
        self.assertEqual(M._resolve_host("127.0.0.1"), "127.0.0.1")

    def test_missing_tailscale_explains_what_to_do(self):
        import main as M
        with mock.patch.object(M, "_tailscale_ip", return_value=None):
            self.assertIsNone(M._resolve_host("tailscale"))


if __name__ == "__main__":
    unittest.main()
