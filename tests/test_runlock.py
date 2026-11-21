import json
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from clipforge import runlock


def _cfg(tmp: Path) -> dict:
    return {"_paths": {"data": str(tmp), "out": str(tmp / "out")}}


def _record(cfg: dict, pid: int, started: float, name: str = "once") -> None:
    runlock._write(cfg, {str(pid): {"name": name, "started": started}})


class RunlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = _cfg(self.tmp)
        self.procs = []

    def tearDown(self):
        runlock.unregister(self.cfg)
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)

    def spawn(self, *, session: bool = True) -> subprocess.Popen:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=session)
        self.procs.append(p)
        return p

    def test_a_registered_process_is_visible_until_it_unregisters(self):
        runlock.register(self.cfg, "once")
        me = [e for e in runlock.running(self.cfg) if e["pid"] == runlock.os.getpid()]
        self.assertEqual(me[0]["name"], "once")
        runlock.unregister(self.cfg)
        self.assertNotIn(runlock.os.getpid(), [e["pid"] for e in runlock.running(self.cfg)])

    def test_a_dead_pid_is_ignored(self):
        p = self.spawn()
        pid = p.pid
        p.kill()
        p.wait(timeout=5)
        _record(self.cfg, pid, time.time())
        self.assertEqual(runlock.running(self.cfg), [])

    def test_registry_is_written_atomically(self):
        _record(self.cfg, 99990, time.time())
        self.assertEqual(json.loads((self.tmp / "running.json").read_text())["99990"]["name"],
                         "once")
        self.assertFalse((self.tmp / "running.json.tmp").exists())

    def test_stop_kills_a_job_that_leads_its_own_group(self):
        p = self.spawn(session=True)
        _record(self.cfg, p.pid, time.time())
        self.assertTrue(runlock.stop(self.cfg, p.pid, grace=3))
        self.assertIsNotNone(p.poll())
        self.assertEqual(runlock.running(self.cfg), [])

    def test_a_run_guards_itself_when_no_dashboard_is_running(self):
        tmp = self.tmp
        data = tmp / "data"
        data.mkdir(parents=True, exist_ok=True)
        cfg = {"system": {"max_run_hours": 0.0005},   # ~1.8 s
               "_paths": {"data": str(data), "out": str(tmp / "out"),
                          "state": str(data / "state.json")}}
        script = tmp / "guarded.py"
        script.write_text(
            "import json, sys, time\n"
            "sys.path.insert(0, sys.argv[2])\n"
            "from clipforge import runlock\n"
            "cfg = json.loads(sys.argv[1])\n"
            "runlock.register(cfg, 'once')\n"
            "runlock.watch_self(cfg, 'once', tick=0.1)\n"
            "time.sleep(30)\n")
        project = str(Path(__file__).resolve().parent.parent)
        start = time.time()
        p = subprocess.run([sys.executable, str(script), json.dumps(cfg), project],
                           capture_output=True, text=True, timeout=20)
        self.assertNotEqual(p.returncode, 0)
        self.assertLess(time.time() - start, 15)
        self.assertIn("system.max_run_hours", p.stdout + p.stderr)
        self.assertIn("stopped automatically", (tmp / "once.log").read_text())

    def test_a_guard_is_not_started_when_the_limit_is_off(self):
        cfg = {"system": {"max_run_hours": 0},
               "_paths": {"data": str(self.tmp), "out": str(self.tmp / "out")}}
        self.assertIsNone(runlock.watch_self(cfg, "once", tick=0.1))

    def test_a_terminal_run_is_not_signalled_through_the_shell_group(self):
        # A CLI run shares its terminal's process group; killing that group
        # would take the user's shell down with the job.
        p = self.spawn(session=False)
        _record(self.cfg, p.pid, time.time())
        with mock.patch.object(runlock.os, "killpg") as killpg:
            self.assertTrue(runlock.stop(self.cfg, p.pid, grace=3))
        killpg.assert_not_called()
        self.assertIsNotNone(p.poll())
