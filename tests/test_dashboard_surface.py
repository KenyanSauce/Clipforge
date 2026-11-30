import json
import os
import subprocess
import sys
import tempfile
import time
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

    def test_running_jobs_report_their_age(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"once": time.time() - 130}, clear=True):
            jobs = webui._jobs_state()
        self.assertGreaterEqual(jobs["once"]["seconds"], 129)

    def test_finished_jobs_are_not_reported(self):
        fake = mock.Mock()
        fake.poll.return_value = 0
        with mock.patch.dict(webui.Handler.procs, {"post": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"post": time.time()}, clear=True):
            self.assertEqual(webui._jobs_state(), {})

    def test_an_unknown_name_cannot_stop_a_process(self):
        self.assertFalse(webui._stop_job("rm -rf /")["stopped"])
        self.assertFalse(webui._stop_job("transcribe")["stopped"])   # nothing running

    def test_stop_signals_the_whole_process_group(self):
        fake = mock.Mock()
        fake.pid = 4242
        fake.poll.return_value = None
        fake.wait.return_value = 0
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"once": time.time()}, clear=True), \
             mock.patch.object(webui.os, "getpgid", return_value=4242), \
             mock.patch.object(webui.os, "killpg") as killpg:
            res = webui._stop_job("once")
        self.assertTrue(res["stopped"])
        killpg.assert_called_once_with(4242, webui.signal.SIGTERM)

    def test_a_job_past_the_limit_is_stopped_automatically(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED,
                             {"once": time.time() - 7 * 3600}, clear=True), \
             mock.patch.object(webui, "_stop_job",
                               return_value={"stopped": True}) as stop, \
             mock.patch("builtins.print"):
            got = webui._enforce_run_limit({"system": {"max_run_hours": 6}})
        self.assertEqual(got, ["once"])
        stop.assert_called_once()

    def test_a_young_job_is_left_alone(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED,
                             {"once": time.time() - 3600}, clear=True), \
             mock.patch.object(webui, "_stop_job") as stop:
            self.assertEqual(webui._enforce_run_limit({"system": {"max_run_hours": 6}}), [])
        stop.assert_not_called()

    def test_the_limit_can_be_switched_off(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED,
                             {"once": time.time() - 99 * 3600}, clear=True), \
             mock.patch.object(webui, "_stop_job") as stop:
            self.assertEqual(webui._enforce_run_limit({"system": {"max_run_hours": 0}}), [])
        stop.assert_not_called()

    def test_a_real_job_is_stopped(self):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
        try:
            with mock.patch.dict(webui.Handler.procs, {"doctor": p}, clear=True), \
                 mock.patch.dict(webui._PROC_STARTED, {"doctor": time.time()}, clear=True):
                res = webui._stop_job("doctor")
            self.assertTrue(res["stopped"])
            self.assertIsNotNone(p.poll())
        finally:
            if p.poll() is None:
                p.kill()

    def _cli_cfg(self, tmp):
        return {"system": {"max_run_hours": 6},
                "_paths": {"data": str(tmp), "out": str(tmp / "out")}}

    def test_a_cli_run_shows_up_in_the_jobs_card(self):
        from clipforge import runlock
        tmp = Path(tempfile.mkdtemp())
        cfg = self._cli_cfg(tmp)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
        try:
            runlock._write(cfg, {str(p.pid): {"name": "once", "started": time.time()}})
            jobs = webui._jobs_state(cfg)
            self.assertEqual(jobs["once"]["source"], "cli")
            self.assertEqual(jobs["once"]["pid"], p.pid)
        finally:
            p.kill()
            p.wait(timeout=5)

    def test_a_dashboard_job_is_not_listed_twice_by_the_registry(self):
        from clipforge import runlock
        tmp = Path(tempfile.mkdtemp())
        fake = mock.Mock()
        fake.poll.return_value = None
        fake.pid = 4242
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"once": time.time()}, clear=True):
            runlock._write(self._cli_cfg(tmp),
                           {"4242": {"name": "once", "started": time.time()}})
            jobs = webui._jobs_state(self._cli_cfg(tmp))
        self.assertEqual(list(jobs), ["once"])
        self.assertEqual(jobs["once"]["source"], "dashboard")

    def test_a_cli_run_past_the_limit_is_stopped_and_explained(self):
        from clipforge import runlock
        tmp = Path(tempfile.mkdtemp())
        cfg = self._cli_cfg(tmp)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
        try:
            runlock._write(cfg, {str(p.pid): {"name": "once",
                                              "started": time.time() - 7 * 3600}})
            with mock.patch.dict(webui._STOPPED, {}, clear=True), \
                 mock.patch("builtins.print"):
                got = webui._enforce_run_limit(cfg)
                self.assertEqual(got, ["once"])
                self.assertIsNotNone(p.poll())
                self.assertIn("6h", webui._stopped_state()["once"]["reason"])
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)

    def test_a_stop_writes_its_reason_to_the_job_log(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = self._cli_cfg(tmp)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             start_new_session=True)
        try:
            from clipforge import runlock
            runlock._write(cfg, {str(p.pid): {"name": "once", "started": time.time()}})
            with mock.patch.dict(webui._STOPPED, {}, clear=True):
                res = webui._stop_job("once", cfg, pid=p.pid, reason="ran too long")
                self.assertTrue(res["stopped"])
                self.assertIsNotNone(p.poll())
                self.assertEqual(webui._stopped_state()["once"]["reason"], "ran too long")
            log = tmp / "once.log"
            self.assertIn("ran too long", log.read_text())
        finally:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=5)

    def test_a_stop_reason_survives_a_dashboard_restart(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = self._cli_cfg(tmp)
        with mock.patch.dict(webui._STOPPED, {}, clear=True):
            webui._note_stop("once", "ran past the limit", cfg)
            webui._STOPPED.clear()          # a fresh dashboard process
            got = webui._stopped_state(cfg=cfg)
        self.assertEqual(got["once"]["reason"], "ran past the limit")
        self.assertTrue((tmp / "stopped.json").exists())

    def test_an_auto_stop_alerts_once_when_a_webhook_is_set(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = {"system": {"max_run_hours": 6},
               "alerts": {"webhook_url": "https://ntfy.sh/test"},
               "_paths": {"data": str(tmp), "out": str(tmp / "out"),
                          "state": str(tmp / "state.json")}}
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"once": time.time() - 7 * 3600}, clear=True), \
             mock.patch.object(webui, "_stop_job", return_value={"stopped": True}), \
             mock.patch("clipforge.alerts.notify") as notify, \
             mock.patch("builtins.print"):
            self.assertEqual(webui._enforce_run_limit(cfg), ["once"])
        notify.assert_called_once()
        self.assertIn("stuck run", notify.call_args.args[3])
        self.assertTrue(notify.call_args.args[2].startswith("auto-stop:"))

    def test_no_alert_is_sent_without_a_webhook(self):
        fake = mock.Mock()
        fake.poll.return_value = None
        with mock.patch.dict(webui.Handler.procs, {"once": fake}, clear=True), \
             mock.patch.dict(webui._PROC_STARTED, {"once": time.time() - 7 * 3600}, clear=True), \
             mock.patch.object(webui, "_stop_job", return_value={"stopped": True}), \
             mock.patch("clipforge.alerts.notify") as notify, \
             mock.patch("builtins.print"):
            webui._enforce_run_limit({"system": {"max_run_hours": 6}})
        notify.assert_not_called()

    def test_a_second_model_test_is_refused_while_one_runs(self):
        with mock.patch.object(webui, "_AI_TESTING", mock.Mock()):
            webui._AI_TESTING.acquire.return_value = False   # already held
            payload, code = webui._probe_ai({"ai": {}})
            self.assertEqual(code, 409)
            self.assertIn("already running", payload["error"])
        payload, code = webui._probe_ai({"ai": {"base_url": "http://127.0.0.1:9/v1",
                                               "model": "gone:1b"}})
        self.assertEqual(code, 200)
        self.assertFalse(payload["ok"])
        self.assertIn("gone:1b", payload["error"])

    def test_an_explicit_every_zero_turns_autopilot_off(self):
        # 0 used to be treated as "no flag", so a saved 6 h schedule survived it
        self.assertEqual(webui._start_interval(0, 6), 0)
        self.assertEqual(webui._start_interval(None, 6), 6)
        self.assertEqual(webui._start_interval(3, 6), 3)
        self.assertEqual(webui._start_interval(None, 0), 0)

    def test_a_paused_schedule_survives_a_restart(self):
        saved = dict(webui._SCHED)
        try:
            webui._init_schedule({"schedule": {"every_h": 6, "paused": True}}, None)
            self.assertEqual(webui._SCHED["every_h"], 6)
            self.assertTrue(webui._SCHED["paused"])
            webui._init_schedule({"schedule": {"every_h": 6}}, 0)
            self.assertEqual(webui._SCHED["every_h"], 0)   # an explicit --every 0 wins
            self.assertFalse(webui._SCHED["paused"])
        finally:
            webui._SCHED.update(saved)

    def test_a_task_pin_is_saved_and_can_be_cleared(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"ai": {"model": "m"}, "data_dir": "data"}))
        res = webui._save_config_updates(path, {"ai_tasks": {"rank": "llama3.2:1b"}})
        self.assertTrue(res.get("saved", True))
        self.assertEqual(json.loads(path.read_text())["ai"]["tasks"]["rank"],
                         "llama3.2:1b")
        webui._save_config_updates(path, {"ai_tasks": {"rank": ""}})
        self.assertNotIn("tasks", json.loads(path.read_text())["ai"])

    def test_an_unknown_task_pin_is_rejected(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"ai": {"model": "m"}}))
        res = webui._save_config_updates(path, {"ai_tasks": {"make_coffee": "m"}})
        self.assertFalse(res.get("saved"))
        self.assertIn("unknown AI task", res["error"])

    def test_the_ai_copy_toggle_is_saved_to_the_config(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"ai": {"model": "m"}}))
        webui._save_config_updates(path, {"ai_copy_enabled": True})
        self.assertTrue(json.loads(path.read_text())["ai"]["copy_enabled"])

    def test_the_ai_edit_toggle_is_saved_to_the_config(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"edit": {"vertical": True}}))
        webui._save_config_updates(path, {"ai_edit_enabled": True})
        self.assertTrue(json.loads(path.read_text())["edit"]["ai_edit"]["enabled"])

    def test_pausing_is_saved_to_the_config(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"schedule": {"every_h": 6}}))
        webui._save_config_updates(path, {"schedule_paused": True})
        self.assertTrue(json.loads(path.read_text())["schedule"]["paused"])
        webui._save_config_updates(path, {"schedule_paused": False})
        self.assertFalse(json.loads(path.read_text())["schedule"]["paused"])
        self.assertEqual(json.loads(path.read_text())["schedule"]["every_h"], 6)

    def test_a_running_re_transcription_is_visible_to_the_ui(self):
        class Running:
            def poll(self):
                return None

        class Done:
            def poll(self):
                return 0

        self.assertFalse(webui._proc_running("transcribe"))
        with mock.patch.dict(webui.Handler.procs, {"transcribe": Running()}):
            self.assertTrue(webui._proc_running("transcribe"))
        with mock.patch.dict(webui.Handler.procs, {"transcribe": Done()}):
            self.assertFalse(webui._proc_running("transcribe"))

    def test_the_master_switch_defaults_on(self):
        self.assertTrue(webui._system_on({}))
        self.assertTrue(webui._system_on({"system": {}}))
        self.assertFalse(webui._system_on({"system": {"enabled": False}}))

    def test_turning_the_system_off_is_saved_to_the_config(self):
        tmp = Path(tempfile.mkdtemp())
        path = tmp / "config.json"
        path.write_text(json.dumps({"data_dir": "data"}))
        res = webui._save_config_updates(path, {"system_enabled": False})
        self.assertTrue(res.get("saved", True))
        self.assertFalse(json.loads(path.read_text())["system"]["enabled"])
        webui._save_config_updates(path, {"system_enabled": True})
        self.assertTrue(json.loads(path.read_text())["system"]["enabled"])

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
