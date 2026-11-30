"""Stop from a terminal, dashboard heartbeat, and the health check that alerts."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import main as M
from clipforge import heartbeat, runlock, status, stops

ROOT = Path(__file__).resolve().parent.parent


def _cfg(tmp: Path) -> dict:
    data = tmp / "data"
    (data / "raw").mkdir(parents=True, exist_ok=True)
    (data / "out").mkdir(parents=True, exist_ok=True)
    return {"_paths": {"data": data, "raw": data / "raw", "out": data / "out",
                       "state": data / "state.json"},
            "alerts": {"webhook_url": "https://hooks.test/clipforge"},
            "post": {"mode": "auto"}, "sources": {}}


class StopsTests(unittest.TestCase):
    def setUp(self):
        stops.MEM.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))

    def tearDown(self):
        stops.MEM.clear()
        self.tmp.cleanup()

    def test_a_stop_reason_survives_a_dashboard_restart(self):
        stops.note(self.cfg, "once", "stopped by you")
        stops.MEM.clear()   # a fresh process reads only the file
        state = stops.state(cfg=self.cfg)
        self.assertEqual(state["once"]["reason"], "stopped by you")
        self.assertLess(state["once"]["seconds"], 60)

    def test_this_process_newest_reason_wins_over_the_file(self):
        stops.file(self.cfg).write_text(json.dumps(
            {"once": {"at": time.time(), "reason": "stopped by the dashboard"}}))
        stops.MEM["once"] = {"at": time.time() + 1, "reason": "stopped by you"}
        self.assertEqual(stops.state(cfg=self.cfg)["once"]["reason"], "stopped by you")

    def test_an_old_reason_is_forgotten(self):
        stops.note(self.cfg, "once", "stopped by you")
        stops.MEM["once"]["at"] = time.time() - stops.KEEP_S - 60
        self.assertNotIn("once", stops.state(cfg=self.cfg))
        self.assertNotIn("once", stops.MEM, "expiry must free memory too")

    def test_note_drops_expired_records_from_the_file(self):
        p = stops.file(self.cfg)
        p.write_text(json.dumps(
            {"old": {"at": time.time() - stops.KEEP_S - 60, "reason": "old"}}))
        stops.note(self.cfg, "once", "stopped by you")
        self.assertNotIn("old", json.loads(p.read_text()))


class HeartbeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_fresh_beat_says_which_process_is_alive(self):
        heartbeat.stamp(self.cfg, port=8787)
        info = heartbeat.status(self.cfg)
        self.assertTrue(info["alive"])
        self.assertEqual(info["pid"], os.getpid())
        self.assertLessEqual(info["age_s"], 2)
        self.assertEqual(heartbeat.read(self.cfg)["port"], 8787)

    def test_no_file_means_never_seen(self):
        self.assertIsNone(heartbeat.age(self.cfg))
        self.assertFalse(heartbeat.alive(self.cfg))
        self.assertIsNone(heartbeat.status(self.cfg)["age_s"])

    def test_beats_older_than_five_minutes_mean_down(self):
        heartbeat.stamp(self.cfg)
        later = time.time() + heartbeat.STALE_S + 1
        self.assertFalse(heartbeat.alive(self.cfg, later))
        self.assertFalse(heartbeat.status(self.cfg, later)["alive"])
        self.assertGreaterEqual(heartbeat.status(self.cfg, later)["age_s"],
                                int(heartbeat.STALE_S))

    def test_a_corrupt_file_is_down_not_a_crash(self):
        heartbeat.file(self.cfg).write_text("{not json")
        self.assertFalse(heartbeat.alive(self.cfg))


class HealthHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_checks_are_kept_in_order_for_the_dashboard(self):
        heartbeat.note_check(self.cfg, {"alive": True, "age_s": 3})
        heartbeat.note_check(self.cfg, {"alive": False, "age_s": 600}, alerted=True)
        got = heartbeat.history(self.cfg)
        self.assertEqual([r["alive"] for r in got], [True, False])
        self.assertTrue(got[-1]["alerted"])

    def test_only_the_last_two_hours_are_kept(self):
        for _ in range(heartbeat.KEEP_CHECKS + 6):
            heartbeat.note_check(self.cfg, {"alive": True, "age_s": 1})
        self.assertEqual(len(heartbeat.history(self.cfg, limit=100)), heartbeat.KEEP_CHECKS)

    def test_a_corrupt_history_is_empty_not_a_crash(self):
        heartbeat.checks_file(self.cfg).write_text("[]garbage")
        self.assertEqual(heartbeat.history(self.cfg), [])
        heartbeat.note_check(self.cfg, {"alive": True, "age_s": 1})  # rewrites cleanly
        self.assertEqual(len(heartbeat.history(self.cfg)), 1)


class DashboardRestartTests(unittest.TestCase):
    """A restarted dashboard must replace the old beat, not look dead."""

    SCRIPT = ("import sys\n"
              "from clipforge import webui\n"
              "cfg = {'_paths': {'data': sys.argv[1]}, 'schedule': {},\n"
              "       'post': {}, 'system': {}}\n"
              "webui.serve(cfg, port=0)\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        self.tmp.cleanup()

    def _start(self):
        p = subprocess.Popen([sys.executable, "-c", self.SCRIPT, str(self.cfg["_paths"]["data"])],
                             cwd=str(ROOT), stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        self.procs.append(p)
        deadline = time.time() + 20
        while time.time() < deadline:
            if heartbeat.read(self.cfg).get("pid") == p.pid:
                return p
            if p.poll() is not None:
                break
            time.sleep(0.1)
        self.fail(f"dashboard did not write a beat (exit {p.poll()})")

    def test_a_restarted_dashboard_beats_again_under_its_new_pid(self):
        first = self._start()
        self.assertTrue(heartbeat.alive(self.cfg))
        first.terminate()
        first.wait(timeout=10)
        second = self._start()
        self.assertNotEqual(first.pid, second.pid)
        info = heartbeat.status(self.cfg)
        self.assertTrue(info["alive"], "a restart must look alive, not stale")
        self.assertEqual(info["pid"], second.pid)
        self.assertLessEqual(info["age_s"], 5)


class HealthcheckTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_live_dashboard_exits_0_and_sends_nothing(self):
        heartbeat.stamp(self.cfg, port=8787)
        with mock.patch("clipforge.alerts.notify") as notify:
            self.assertEqual(M.cmd_healthcheck(self.cfg), 0)
        notify.assert_not_called()

    def test_a_silent_dashboard_exits_1_and_alerts_once(self):
        with mock.patch("clipforge.alerts.notify", return_value=True) as notify:
            self.assertEqual(M.cmd_healthcheck(self.cfg), 1)
        args = notify.call_args[0]
        self.assertEqual(args[2], "dashboard-down")
        self.assertIn("paused", args[4])
        self.assertIn("never seen", args[4])

    def test_no_alert_flag_only_reports(self):
        with mock.patch("clipforge.alerts.notify") as notify:
            self.assertEqual(M.cmd_healthcheck(self.cfg, alert=False), 1)
        notify.assert_not_called()

    def test_no_webhook_means_it_only_prints(self):
        self.cfg["alerts"] = {}
        buf = io.StringIO()
        with mock.patch("clipforge.alerts.notify") as notify, redirect_stdout(buf):
            self.assertEqual(M.cmd_healthcheck(self.cfg), 1)
        notify.assert_not_called()
        self.assertIn("no alerts.webhook_url", buf.getvalue())


class StatusDashboardLineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_live_dashboard_is_named_with_its_last_beat(self):
        heartbeat.stamp(self.cfg, port=8787)
        text = status.render(status.summarize(self.cfg))
        self.assertIn("dashboard    running", text)
        self.assertIn(f"pid {os.getpid()}", text)

    def test_a_missing_dashboard_is_flagged_as_nothing_auto_running(self):
        text = status.render(status.summarize(self.cfg))
        self.assertIn("dashboard    NOT RUNNING", text)
        self.assertIn("nothing auto-runs", text)

    def test_an_auto_pilot_run_is_marked_unreachable_when_down(self):
        self.cfg["schedule"] = {"every_h": 4}
        text = status.render(status.summarize(self.cfg))
        self.assertIn("but the dashboard is down, so it will not fire", text)


class StopCommandTests(unittest.TestCase):
    """`main.py stop` must reach a run started anywhere, via the shared registry."""

    def setUp(self):
        stops.MEM.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(Path(self.tmp.name))
        self.proc = None

    def tearDown(self):
        if self.proc is not None and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(10)
        stops.MEM.clear()
        self.tmp.cleanup()

    def _start_registered_run(self) -> subprocess.Popen:
        script = (
            "import json, sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "from clipforge import runlock\n"
            "runlock.register(json.loads(sys.argv[1]), 'once')\n"
            "print('registered', flush=True)\n"
            "time.sleep(120)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script,
             json.dumps({"_paths": {"data": str(self.cfg["_paths"]["data"])}})],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if proc.poll() is not None:
                self.fail(f"child exited before registering: {proc.stderr.read()}")
            if any(e["pid"] == proc.pid for e in runlock.running(self.cfg)):
                return proc
            time.sleep(0.1)
        self.fail("child never registered itself")

    def test_stop_terminates_a_registered_run_and_records_why(self):
        self.proc = self._start_registered_run()
        self.assertEqual(M.cmd_stop(self.cfg, "once"), 0)
        self.assertIsNotNone(self.proc.wait(10))
        self.assertFalse(any(e["pid"] == self.proc.pid
                             for e in runlock.running(self.cfg)),
                         "stop must also forget the registry entry")
        self.assertEqual(stops.state(cfg=self.cfg)["once"]["reason"], "stopped by you")

    def test_an_unknown_name_fails_and_touches_nothing(self):
        self.proc = self._start_registered_run()
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(M.cmd_stop(self.cfg, "post"), 1)
        self.assertIn("no running job named 'post'", buf.getvalue())
        self.assertIsNone(self.proc.poll(), "the running job must be untouched")

    def test_stop_without_a_name_lists_instead_of_killing(self):
        self.proc = self._start_registered_run()
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(M.cmd_stop(self.cfg), 0)
        self.assertIn("once", buf.getvalue())
        self.assertIsNone(self.proc.poll())

    def test_nothing_running_is_exit_1(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(M.cmd_stop(self.cfg, "once"), 1)
        self.assertIn("nothing is running", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
