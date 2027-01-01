"""Glassmorphism control room for ClipForge.

python main.py serve                # http://localhost:8787
python main.py serve --every 6      # also auto-run the pipeline every 6 h

Zero dependencies: Python's stdlib http.server serves one static dark-glass
page that reads pipeline state live, streams clip previews, deletes unwanted
clips, triggers runs, and (optionally) houses the built-in scheduler that the
system-tray app also drives. Nothing posts without poster tokens.
"""
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import config as _config
from . import heartbeat, publishing, runlock, stops

PROJECT = Path(__file__).resolve().parent.parent

# --- accounts & setup (GUI linking) ------------------------------------------
# Which credentials each platform needs; youtube is file-based (client_secret
# + OAuth token in secrets/) so it has its own connect flow.
_PLATFORMS = {
    "tiktok":    {"label": "TikTok",    "creds": ["TIKTOK_ACCESS_TOKEN"]},
    "youtube":   {"label": "YouTube",   "creds": []},
    "instagram": {"label": "Instagram", "creds": ["IG_PAGE_ID", "IG_PAGE_TOKEN",
                                                           "IG_PUBLIC_VIDEOS_BASE_URL"]},
    "facebook":  {"label": "Facebook",  "creds": ["FB_PAGE_ID", "FB_PAGE_TOKEN"]},
}


def _yt_files():
    """client_secret + primary token, resolved the same way every process does."""
    from .accounts import default_token_file
    from .creds import path_from_env
    sec = path_from_env("GOOGLE_CLIENT_SECRETS_FILE", "secrets/client_secret.json")
    return sec, default_token_file()


def _secret_paths() -> dict:
    """Exactly which files hold credentials — shown in the dashboard."""
    from .accounts import store_path as _accounts_store
    from .creds import store_path as _creds_store
    sec, _tok = _yt_files()
    return {"credentials": str(_creds_store()),
            "accounts": str(_accounts_store()),
            "client_secret": str(sec)}


def _google_client_info() -> dict:
    """Which OAuth client is actually on disk, read from the file itself.

    The pasted client_secret.json is the source of truth — naming its client id
    lets the dashboard prove a save stuck instead of asking for trust.
    """
    sec, _tok = _yt_files()
    try:
        block = json.loads(sec.read_text())
    except (OSError, ValueError):
        return {}
    block = block.get("installed") or block.get("web") or {}
    if not isinstance(block, dict):
        return {}
    return {"client_id": str(block.get("client_id") or ""),
            "project_id": str(block.get("project_id") or "")}


def _shared_files(cfg: dict | None) -> list[Path]:
    """Every file whose change both dashboards must see immediately."""
    from .accounts import default_token_file, store_path as _accounts_store
    from .creds import path_from_env, store_path as _creds_store
    cfg = cfg or {}
    paths = [Path(cfg["_config_path"])] if cfg.get("_config_path") else []
    paths += [_creds_store(), _accounts_store(),
              path_from_env("GOOGLE_CLIENT_SECRETS_FILE", "secrets/client_secret.json"),
              default_token_file()]
    if cfg.get("_paths"):
        paths.append(Path(cfg["_paths"]["state"]))
    # One token file per linked channel, plus anything else the setup card writes.
    secrets = _creds_store().parent
    try:
        paths += sorted(p for p in secrets.glob("*.json") if p.is_file())
    except OSError:
        pass
    return paths


def _file_revision(cfg: dict | None) -> str:
    """A cheap fingerprint of shared files, identical in every process."""
    parts = []
    for path in _shared_files(cfg):
        try:
            st = path.stat()
            parts.append(f"{path}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            parts.append(f"{path}:-")
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


def _path_warnings(cfg: dict) -> list[str]:
    """Settings/queue files outside the install make desktop and web diverge."""
    def outside(value) -> bool:
        try:
            Path(value).resolve().relative_to(PROJECT)
            return False
        except (ValueError, OSError):
            return True
    out = []
    cfg_path = cfg.get("_config_path")
    if cfg_path and outside(cfg_path):
        out.append(f"config {cfg_path} is outside the install — the desktop app "
                   "and web dashboard may use different settings")
    data = (cfg.get("_paths") or {}).get("data")
    if data and outside(data):
        out.append(f"data folder {data} is outside the install — the desktop app "
                   "and web dashboard may use different queues")
    return out

# --- shared run/process registry --------------------------------------------
_SCHED = {"every_h": 0.0, "paused": False, "next": 0.0, "wake": threading.Event()}
# A model test loads a local model into RAM, so a double-click must not start a
# second one while the first is still answering.
_AI_TESTING = threading.Lock()


def _start_interval(cli_every: float | None, persisted: float) -> float:
    """No `--every` flag keeps the saved schedule; `--every 0` means off.

    Treating 0 as "not given" made the documented off-switch a no-op whenever
    config.json already had an interval.
    """
    return float(persisted if cli_every is None else cli_every)


def _probe_ai(cfg: dict) -> tuple[dict, int]:
    """Run one model test, or refuse when one is already loading a model."""
    from . import scoring
    if not _AI_TESTING.acquire(blocking=False):
        return {"ok": False,
                "error": "a model test is already running — wait for it to answer"}, 409
    try:
        return scoring.probe(_config.ai_settings(cfg)), 200
    finally:
        _AI_TESTING.release()


def _ai_compare(cfg: dict, task: str) -> tuple[dict, int]:
    """Compare installed models on one task; one comparison at a time."""
    from . import scoring
    task = str(task or "rank")
    if task not in ("rank", "copy", "edit", "trends", "translate"):
        return {"error": "compare task must be rank, copy, edit, trends or translate"}, 400
    if not _AI_TESTING.acquire(blocking=False):
        return {"error": "a model test/comparison is already running"}, 409
    try:
        return scoring.compare_models(_config.ai_settings(cfg), task=task), 200
    finally:
        _AI_TESTING.release()


def _init_schedule(cfg: dict, cli_every: float | None) -> None:
    """Restore the saved interval *and* a deliberate pause across restarts.

    Pause used to live only in memory, so restarting the dashboard quietly
    resumed a schedule the user had stopped.
    """
    sched = cfg.get("schedule") or {}
    persisted = float(sched.get("every_h") or 0)
    _SCHED["every_h"] = _start_interval(cli_every, persisted)
    _SCHED["paused"] = bool(sched.get("paused", False))


def _proc_running(name: str) -> bool:
    p = Handler.procs.get(name)
    return p is not None and p.poll() is None


def _system_on(cfg: dict | None = None) -> bool:
    """The master switch, persisted in config so a restart cannot un-pause it.

    Off stops scheduled pipeline runs and automatic publishing; explicit
    buttons (post, doctor, results) still work, so a kill switch never locks
    you out of the thing that fixes the problem.
    """
    if cfg is None:
        cfg = Handler._reload_config()
    return bool((cfg.get("system") or {}).get("enabled", True))
_WAKEMUT = threading.Lock()


def _open_log(path: Path):
    """Open a run log, rotating it first if it grew past ~400 KB (keep tail)."""
    try:
        if path.exists() and path.stat().st_size > 400_000:
            tail = path.read_text(errors="replace")[-200_000:]
            path.write_text(f"\n[log rotated {time.strftime('%F %T')} — kept last 200 KB]\n{tail}")
    except OSError:
        pass
    return open(path, "a")


# name -> when the dashboard started it, so a job's age can be shown even
# though Popen itself only reports whether it is still alive.
_PROC_STARTED: dict[str, float] = {}
# name -> {"at": timestamp, "reason": ...}. Recent stops are shown in the jobs
# card so "the run vanished" always has a visible cause.
_STOPPED: dict[str, dict] = stops.MEM
# Every job the dashboard can spawn. A stop request is limited to these names
# so an endpoint call can never signal an arbitrary process.
STOPPABLE = ("once", "post", "doctor", "results", "pull", "reclip", "recut",
             "transcribe", "connect", "ytauth", "trends")


def _track(name: str, proc) -> None:
    Handler.procs[name] = proc
    _PROC_STARTED[name] = time.time()


def _job_env() -> dict:
    """Mark children this dashboard spawns, so runlock can tell a dashboard
    run from a run typed into a terminal."""
    return {**os.environ, "CLIPFORGE_DASHBOARD": "1"}


def _jobs_state(cfg: dict | None = None) -> dict:
    """Running jobs and how long they have been running.

    A pipeline run that never ends is invisible otherwise: the queue just stops
    moving. 90 minutes is the point where a once pass is treated as suspect.
    Includes CLI runs that registered in data/running.json, which the dashboard
    did not spawn but still has to be able to stop.
    """
    out: dict[str, dict] = {}
    now = time.time()
    for name, p in list(Handler.procs.items()):
        if p is None or p.poll() is not None:
            continue
        out[name] = {"seconds": max(0, int(now - _PROC_STARTED.get(name, now))),
                     "source": "dashboard", "pid": p.pid}
    owned = {v["pid"] for v in out.values()}
    for ent in _external_jobs(cfg):
        if ent["pid"] in owned:
            continue
        label = ent["name"]
        if label in out:   # a dashboard run of the same kind is already listed
            label = f"{label} (CLI)"
        out[label] = {"seconds": max(0, int(now - ent["started"])),
                      "source": "cli", "pid": ent["pid"],
                      "name": ent["name"]}
    return out


def _external_jobs(cfg: dict | None) -> list[dict]:
    """CLI runs registered by main.py, minus the ones this dashboard spawned."""
    if not cfg:
        return []
    owned = {p.pid for p in Handler.procs.values()
             if p is not None and p.poll() is None}
    return [e for e in runlock.running(cfg) if e["pid"] not in owned]


STOP_KEEP_S = stops.KEEP_S   # how long a stop reason stays in the card


def _stop_file(cfg: dict | None) -> Path | None:
    return stops.file(cfg)


def _read_stop_file(cfg: dict | None) -> dict:
    return stops.read(cfg)


def _note_stop(name: str, reason: str, cfg: dict | None = None) -> None:
    """Remember a stop in memory *and* on disk, so a dashboard restart keeps it."""
    stops.note(cfg, name, reason)


def _stopped_state(max_age: float = STOP_KEEP_S, cfg: dict | None = None) -> dict:
    """Stops from the last couple of hours, so the jobs card can explain them."""
    return stops.state(max_age, cfg)


def _log_stop(cfg: dict | None, name: str, reason: str) -> None:
    if cfg is not None:
        runlock.log_stop(cfg, name, reason)


def _stop_job(name: str, cfg: dict | None = None, pid: int | None = None,
              reason: str = "stopped by you") -> dict:
    """Stop one job *and its children* (ffmpeg, yt-dlp, whisper).

    Dashboard jobs are signalled by process group (they run in their own
    session), so a download recording behind `once` dies with it. A CLI run
    registered in data/running.json is stopped through that registry, which
    never signals the terminal's shared group.
    """
    if name not in STOPPABLE:
        return {"stopped": False, "error": "unknown job"}
    stopped_pid: int | None = None
    p = Handler.procs.get(name)
    if p is not None and p.poll() is None:
        stopped_pid = p.pid
        try:
            os.killpg(os.getpgid(stopped_pid), signal.SIGTERM)
        except OSError:
            p.terminate()
        try:
            p.wait(timeout=8)   # lets the run release its locks and close files
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(stopped_pid), signal.SIGKILL)
            except OSError:
                p.kill()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
    elif pid and cfg is not None:
        # Only a pid the registry actually names for this job: the stop endpoint
        # must never become a way to signal an arbitrary process.
        for ent in _external_jobs(cfg):
            if ent["pid"] == int(pid) and ent["name"] == name:
                if runlock.stop(cfg, ent["pid"]):
                    stopped_pid = ent["pid"]
                break
    elif cfg is not None:
        for ent in reversed(_external_jobs(cfg)):
            if ent["name"] == name and runlock.stop(cfg, ent["pid"]):
                stopped_pid = ent["pid"]
                break
    else:
        Handler.procs.pop(name, None)
        _PROC_STARTED.pop(name, None)
        return {"stopped": False, "error": f"{name} is not running"}
    if stopped_pid is None:
        Handler.procs.pop(name, None)
        _PROC_STARTED.pop(name, None)
        return {"stopped": False, "error": f"{name} is not running"}
    _PROC_STARTED.pop(name, None)
    _note_stop(name, reason, cfg)
    _log_stop(cfg, name, reason)
    return {"stopped": True, "pid": stopped_pid, "reason": reason}


def _alert_auto_stop(cfg: dict, names: list[str], limit_h: float) -> None:
    """One phone alert after the watchdog kills something, shared with the
    run's own guard so the message never diverges."""
    from . import alerts
    alerts.auto_stop(cfg, names, limit_h)


def _enforce_run_limit(cfg: dict) -> list[str]:
    """Stop jobs that have outlived system.max_run_hours.

    The kill switch alone cannot help when the thing that hung is the run
    itself: nothing is left to notice it. Covers dashboard jobs and CLI runs
    that registered in data/running.json. Returns the names that were stopped.
    """
    from .config import max_run_hours
    limit_h = max_run_hours(cfg)
    if limit_h <= 0:
        return []
    cutoff = limit_h * 3600
    now = time.time()
    reason = f"stopped automatically after {limit_h:g}h (system.max_run_hours)"
    stopped: list[str] = []
    for name in STOPPABLE:
        p = Handler.procs.get(name)
        if p is None or p.poll() is not None:
            continue
        started = _PROC_STARTED.get(name)
        if started is None or now - started < cutoff:
            continue
        if _stop_job(name, cfg, reason=reason).get("stopped"):
            stopped.append(name)
            print(f"[watchdog] stopped {name} after {limit_h:g}h — it is over "
                  f"system.max_run_hours; raise or disable that limit in config.json",
                  flush=True)
    for ent in _external_jobs(cfg):
        if now - ent["started"] < cutoff:
            continue
        if runlock.stop(cfg, ent["pid"]):
            stopped.append(ent["name"])
            _note_stop(ent["name"], reason, cfg)
            _log_stop(cfg, ent["name"], reason)
            print(f"[watchdog] stopped CLI {ent['name']} (pid {ent['pid']}) after "
                  f"{limit_h:g}h — over system.max_run_hours", flush=True)
    _alert_auto_stop(cfg, stopped, limit_h)
    return stopped


def _run_guard_loop() -> None:
    """Check the age of dashboard-started jobs once a minute."""
    while True:
        time.sleep(60)
        try:
            _enforce_run_limit(Handler._reload_config())
        except Exception as e:   # a guard must never take the dashboard down
            print(f"[watchdog] run guard skipped: {type(e).__name__}: {e}", flush=True)


def _spawn(name: str, cfg: dict) -> dict:
    """Start a background CLI run (once/doctor/post/results) with a viewable log."""
    if name not in ("once", "doctor", "post", "results", "trends"):
        return {"started": False, "error": "unknown command"}
    p = Handler.procs.get(name)
    if p is not None and p.poll() is None:
        return {"started": False, "error": f"{name} is already running"}
    logdir = Path(cfg["_paths"]["out"]).parent
    logdir.mkdir(parents=True, exist_ok=True)
    logf = _open_log(logdir / f"{name}.log")
    logf.write(f"\n===== run started {time.strftime('%F %T')} =====\n")
    logf.flush()
    cmd = [sys.executable, str(PROJECT / "main.py"), name]
    if name == "trends":
        # The reuse check is the point of the card: one CC-filtered search per
        # idea, a few seconds on top of the model call.
        cmd.append("--search")
    proc = subprocess.Popen(
        cmd,
        stdout=logf, stderr=subprocess.STDOUT,
        start_new_session=True, cwd=str(PROJECT), env=_job_env(),
    )
    logf.close()  # child inherits its own descriptor; parent must not leak
    _track(name, proc)
    if name == "once":  # scheduler marks us running right after a manual kick
        with _WAKEMUT:
            if _SCHED["every_h"] > 0:
                _SCHED["next"] = time.time() + _SCHED["every_h"] * 3600
            _SCHED["wake"].set()
    return {"started": True, "log": f"/logs/{name}.log"}


def _download_name(key: str) -> str:
    """A save-as name built from the clip key: readable, no doubled .mp4.

    'yt:Host/Dragnet (1951) - S04E02.mp4#hl01' ->
    'Dragnet (1951) - S04E02 - hl01.mp4'.
    """
    base = (key or "clip").split("/")[-1]
    stem, _sep, tag = base.partition("#")
    stem = re.sub(r"\.(mp4|mkv|webm|mov|m4v)$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"[^A-Za-z0-9._ -]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip(" ._-")[:70].strip(" ._-")
    tag = re.sub(r"[^A-Za-z0-9._-]+", "", tag)
    name = f"{stem} - {tag}".strip(" -") if tag else stem
    return f"{(name or 'clip')}.mp4"


def _due_for_auto_post(cfg: dict, st, targets: list[str]) -> list[str]:
    """Clips that may publish themselves right now.

    Past their review window, not gate-blocked, and still missing at least one
    target — the exact set the review ticker hands to a 'post' pass.
    """
    due = []
    for key, item in st.pending_posts(targets):
        if publishing.review_left(cfg, item) > 0:
            continue  # still yours to veto
        gate = item.get("gate") or {}
        if gate.get("ok") is False and not item.get("gate_override"):
            continue  # blocked on purpose: it waits for your override
        due.append(key)
    return due


def _review_loop(cfg: dict) -> None:
    """Publish a clip the moment its review window runs out.

    Automatic mode holds a fresh clip for `post.review_minutes` so you can veto
    it. Auto-pilot may be hours away, so without this tick a 5-minute window
    would really mean "until the next scheduled run". Every 30 s: is anything
    past its window, gate-passing and still unposted? Then run a plain 'post'
    pass. Nothing due (or post already running) costs one state read.
    """
    from .state import State
    last_kick = 0.0
    strikes = 0          # consecutive kicks that left the same clips unposted
    last_due = None
    while True:
        time.sleep(30)
        try:
            cfg = Handler._reload_config()
            if not _system_on(cfg) or not publishing.automatic(cfg):
                continue
            proc = Handler.procs.get("post")
            if proc is not None and proc.poll() is None:
                continue
            targets = [p for p, on in (cfg.get("post") or {}).items()
                       if isinstance(on, dict) and on.get("enabled")]
            if not targets:
                continue
            st = State(cfg["_paths"]["state"])
            due = _due_for_auto_post(cfg, st, targets)
            if not due:
                strikes, last_due = 0, None
                continue
            # A failed upload (quota, network, dead token) leaves the very same
            # clips due, so retrying flat-out just burns API calls every tick.
            # Back off while the due set is unchanged; reset once it moves.
            if tuple(due) != last_due:
                strikes, last_due = 0, tuple(due)
            wait = 0 if strikes == 0 else min(3600, 120 * (2 ** strikes))
            if time.time() - last_kick < wait:
                continue
            last_kick = time.time()
            strikes += 1
            print(f"[review] window elapsed for {len(due)} clip(s) — posting now", flush=True)
            _spawn("post", cfg)
        except Exception as e:
            print(f"[review] skipped: {type(e).__name__}: {e}", flush=True)


def _scheduler_loop(cfg: dict) -> None:
    last_watch = 0.0
    while True:
        # The other dashboard may have changed the alert webhook or paths; use
        # what is on disk now rather than the config captured at startup.
        cfg = Handler._reload_config()
        # hourly watchdog, even when auto-pilot is off: a dead queue, a full
        # disk or an expiring token must reach you without a run in between
        if time.time() - last_watch >= 3600:
            last_watch = time.time()
            try:
                from .state import State as _State
                from . import watchdog
                watchdog.check(cfg, _State(cfg["_paths"]["state"]))
            except Exception as e:
                print(f"[watchdog] skipped: {type(e).__name__}: {e}", flush=True)
        with _WAKEMUT:
            # read live so the dashboard can change the interval / off-switch
            on = _system_on(cfg)
            every_h = float(_SCHED.get("every_h") or 0)
            if on and not _SCHED["paused"] and every_h > 0:
                target = _SCHED.get("next") or time.time() + every_h * 3600
                _SCHED["next"] = target
            else:
                target = None  # paused/off: park until woken
            wake = _SCHED["wake"]
        if target is None:
            wake.wait(timeout=3600)  # parked, but wake hourly for the watchdog
            wake.clear()
            continue
        delay = max(0.0, target - time.time())
        if wake.wait(timeout=delay):
            # A manual run, pause or resume woke us. Clear the event so the
            # next wait actually times out on the timer, else we hot-spin and
            # the timer can never expire again (bug: scheduled runs died and
            # the thread burned ~30% CPU). paused/target are re-read next loop.
            wake.clear()
            continue
        # timer expired and not paused -> run
        p = Handler.procs.get("once")
        if p is not None and p.poll() is None:
            time.sleep(30)  # still running; recheck soon
            continue
        print(f"[scheduler] starting scheduled 'once' run", flush=True)
        with _WAKEMUT:
            _SCHED["next"] = time.time() + every_h * 3600
        _spawn("once", cfg)


_GLANG = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ClipForge — Control Room</title>
<style>
  :root{
    --glass: rgba(255,255,255,.06);
    --glass-hi: rgba(255,255,255,.12);
    --line: rgba(255,255,255,.14);
    --txt: #eef1ff;
    --dim: #9aa3c7;
    --good: #6cf2b1;
    --warn: #ffd166;
    --bad: #ff7a8a;
  }
  *{box-sizing:border-box;margin:0;padding:0}
  body{
    font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
    color:var(--txt); min-height:100vh; padding:28px 22px 60px;
    background:
      radial-gradient(1200px 700px at 85% -10%, #3c2a6e66, transparent 60%),
      radial-gradient(900px 600px at -10% 20%, #12325e88, transparent 55%),
      radial-gradient(800px 800px at 60% 110%, #0d4a3d66, transparent 60%),
      #0a0b14;
    background-attachment: fixed;
  }
  .wrap{max-width:1080px;margin:0 auto}
  header{display:flex;align-items:center;gap:14px;margin-bottom:26px}
  .logo{
    width:44px;height:44px;border-radius:14px;display:grid;place-items:center;
    background:linear-gradient(135deg,#8b8cff,#4cc9f0);font-size:22px;
    box-shadow:0 8px 32px #4cc9f033;
  }
  h1{font-size:22px;font-weight:650;letter-spacing:.2px}
  h1 span{color:var(--dim);font-weight:400}
  .pill{font-size:12px;color:var(--dim);border:1px solid var(--line);
    padding:5px 12px;border-radius:999px;background:var(--glass)}
  .master{margin-left:auto;display:flex;align-items:center;gap:8px;cursor:pointer;
    font:inherit;font-size:11.5px;font-weight:700;letter-spacing:.6px;text-transform:uppercase;
    color:#fca5a5;background:#1b1220;border:1px solid #7f1d1d;border-radius:999px;
    padding:8px 14px;transition:border-color .2s,background .2s,color .2s}
  .master .dot{width:9px;height:9px;border-radius:50%;background:#ef4444;
    box-shadow:0 0 10px #ef4444}
  .master.on{color:#a7f3d0;background:#0f1d19;border-color:#065f46}
  .master.on .dot{background:#34d399;box-shadow:0 0 10px #34d399}
  .master:disabled{opacity:.6;cursor:progress}
  .grid{display:grid;gap:16px}
  .card{
    background:var(--glass);border:1px solid var(--line);border-radius:20px;
    padding:20px 22px; backdrop-filter:blur(18px) saturate(140%);
    -webkit-backdrop-filter:blur(18px) saturate(140%);
    box-shadow:0 10px 40px #00000055, inset 0 1px 0 #ffffff14;
    transition:border-color .2s;
  }
  .card:hover{border-color:var(--glass-hi)}
  .card h2{font-size:13px;text-transform:uppercase;letter-spacing:1.4px;
    color:var(--dim);margin-bottom:14px;font-weight:600}
  .stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:12px}
  .stat{background:var(--glass);border:1px solid var(--line);border-radius:16px;padding:14px}
  .stat b{font-size:26px;font-weight:700;display:block}
  .stat span{font-size:11.5px;color:var(--dim)}
  table{width:100%;border-collapse:collapse;font-size:13.5px}
  th{color:var(--dim);text-align:left;font-size:11px;letter-spacing:1px;
    text-transform:uppercase;padding:8px 10px;border-bottom:1px solid var(--line)}
  td{padding:9px 10px;border-bottom:1px solid #ffffff08;vertical-align:top}
  tr:hover td{background:#ffffff06}
  .mono{font-family:ui-monospace,'SF Mono',Menlo,monospace;font-size:12px;color:var(--dim)}
  .chip{display:inline-block;font-size:10.5px;padding:3px 9px;border-radius:999px;
    margin:1px 3px 1px 0;border:1px solid var(--line)}
  .chip.return{color:var(--good);border-color:#6cf2b155;background:#6cf2b118}
  .chip.warn{color:var(--warn);border-color:#ffd16655;background:#ffd16614}
  .chip.dim{color:var(--dim)}
  .row{display:flex;gap:10px;flex-wrap:wrap;align-items:center}
  button{
    font:inherit;font-size:13.5px;font-weight:600;color:var(--txt);cursor:pointer;
    padding:10px 18px;border-radius:12px;border:1px solid var(--glass-hi);
    background:var(--glass); backdrop-filter:blur(10px);
    transition:all .15s;
  }
  button:hover{background:var(--glass-hi);transform:translateY(-1px)}
  button:active{transform:translateY(0)}
  button.icon{padding:4px 10px;font-size:14px;border-radius:9px}
  button.danger:hover{background:#ff7a8a22;border-color:#ff7a8a66;color:var(--bad)}
  button.primary{
    background:linear-gradient(135deg,#6d6dff,#4cc9f0);border:none;color:#081018;
    box-shadow:0 6px 24px #4cc9f044;
  }
  button:disabled{opacity:.45;cursor:wait;transform:none}
  .msg{font-size:12.5px;color:var(--dim);margin-top:10px;min-height:16px;flex:1}
  .ok{color:var(--good)} .err{color:var(--bad)}
  .empty{color:var(--dim);font-size:13px;padding:8px 2px}
  .gauge{height:8px;border-radius:8px;background:#ffffff12;overflow:hidden;margin-top:8px}
  .gauge i{display:block;height:100%;border-radius:8px;
    background:linear-gradient(90deg,#6cf2b1,#4cc9f0)}
  a{color:#8fb7ff;text-decoration:none} a:hover{text-decoration:underline}
  input,select{
    background:rgba(255,255,255,.07);border:1px solid var(--line);color:var(--txt);
    border-radius:10px;padding:8px 10px;font:inherit;
  }
  .strip{display:flex;gap:10px;overflow-x:auto;padding-bottom:6px}
  .strip img{height:84px;width:150px;object-fit:cover;border-radius:10px;cursor:pointer;
    border:1px solid var(--line);background:#0004}
  .strip img:hover{border-color:var(--glass-hi)}
  textarea{
    background:rgba(255,255,255,.07);border:1px solid var(--line);color:var(--txt);
    border-radius:10px;padding:8px 10px;font:inherit;font-size:12px;
    font-family:ui-monospace,Menlo,monospace;width:100%;min-height:80px;
  }
  details{
    border:1px solid var(--line);border-radius:14px;padding:2px 16px;
    margin:8px 0;background:rgba(255,255,255,.03);
  }
  details summary{cursor:pointer;display:flex;align-items:center;gap:8px;padding:9px 0;
    font-weight:600;list-style:none}
  details summary::-webkit-details-marker{display:none}
  details summary:after{content:'▸';margin-left:auto;color:var(--dim);transition:transform .15s}
  details[open] summary:after{transform:rotate(90deg)}
  .frow{display:grid;grid-template-columns:minmax(150px,230px) 1fr;gap:8px;align-items:center;margin:6px 0}
  .frow input{width:100%}
  .fieldname{font-size:12px;color:var(--dim)}
  .howto{font-size:12.5px;color:var(--dim);margin:8px 0 4px;line-height:1.55}
  .callout{border:1px solid #4cc9f055;background:rgba(76,201,240,.09);border-radius:14px;
    padding:12px 16px;font-size:13.5px;margin-bottom:12px}
  .platchips{display:flex;gap:6px;flex-wrap:wrap}
  details.acct{background:rgba(255,255,255,.02);border-radius:10px;padding:0 12px;margin:6px 0}
  details.acct summary{font-size:12.5px;padding:7px 0}
  .fctl{display:flex;flex:1;align-items:center;gap:4px;min-width:0}
  .fctl input,.fctl textarea{flex:1;min-width:0}
  .forget{font-size:10px;color:var(--dim);cursor:pointer;margin-left:7px}
  .forget:hover{color:var(--bad)}
  .srcrow{display:grid;grid-template-columns:1fr 82px 88px 105px 100px 58px 52px 28px;gap:8px;margin:6px 0;align-items:center}
  .srcrow input,.srcrow select{width:100%}
  .srcword{font-size:11px;color:var(--dim);letter-spacing:.5px}
  .srcroute{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:-2px 0 10px;padding-left:2px;font-size:11px;color:var(--dim)}
  .srcrouteline{display:inline-flex;gap:6px;align-items:center;background:rgba(255,255,255,.03);border:1px solid var(--line);border-radius:10px;padding:3px 5px}
  .srcroute select{width:auto;min-width:118px;max-width:220px;font-size:11px;padding:4px 7px}
  @media (max-width:900px){.srcrow{grid-template-columns:1fr 90px 90px;row-gap:4px}}
  .acctfilters{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:8px;margin-top:8px}
  .acctfilters input{width:100%}
  label.empty{display:flex;align-items:center;gap:7px}
  dialog{
    background:#0d0f1ce6;border:1px solid var(--line);border-radius:20px;
    color:var(--txt);padding:18px;max-width:min(92vw,480px);
    backdrop-filter:blur(20px);
  }
  dialog::backdrop{background:#000a;backdrop-filter:blur(4px)}
  dialog video{width:100%;border-radius:14px;background:#000}
  .trial-item{border:1px solid var(--line);border-radius:16px;padding:12px;margin:10px 0;background:rgba(255,255,255,.025)}
  .trial-head{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
  .trial-videos{display:grid;grid-template-columns:1fr 1fr;gap:10px}
  .trial-videos video,.trial-compare video{width:100%;max-height:360px;border-radius:12px;background:#000;border:1px solid var(--line)}
  .trial-compare{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;margin:12px 0}
  .trial-compare-col{border:1px solid var(--line);border-radius:14px;padding:10px;background:rgba(255,255,255,.025)}
  .trial-queue-row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;font-size:12.5px;padding:4px 0;color:var(--dim)}
  @media (max-width:640px){.trial-videos{grid-template-columns:1fr}}
  footer{margin-top:26px;font-size:11.5px;color:#69708f;text-align:center}
  @media (max-width:640px){td:nth-child(4),th:nth-child(4){display:none}}
</style></head>
<body><div class="wrap">
  <header>
    <div class="logo">🎬</div>
    <h1>ClipForge <span>control room</span></h1>
    <div class="pill" id="tick">live</div>
    <button class="master on" id="master" onclick="toggleSystem()" title="Master switch">
      <span class="dot"></span><span id="master-txt">system on</span></button>
  </header>

  <div id="path-banner"></div>

  <div class="grid">
    <div class="card">
      <h2>Setup &amp; accounts <span id="setup-sum" style="float:right;text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div id="setup-banner"></div>
      <div id="plat-rows"></div>
      <div id="stock-block"></div>
      <div id="ai-block"></div>
      <div class="empty" id="secret-paths" style="margin-top:10px"></div>
      <div style="margin-top:18px;border-top:1px solid var(--line);padding-top:14px">
        <h2 style="margin-bottom:8px">Sources — channels you're allowed to clip</h2>
        <div id="sources"></div>
        <div class="row" style="margin-top:10px">
          <button onclick="addSourceRow()">＋ Add source</button>
          <button class="primary" onclick="saveSources()">Save sources</button>
          <span class="msg" id="srcmsg"></span>
        </div>
      </div>
      <div style="margin-top:18px;border-top:1px solid var(--line);padding-top:14px">
        <h2 style="margin-bottom:8px">Pipeline settings</h2>
        <div class="row" id="settings-row"></div>
        <div class="row" style="margin-top:10px">
          <button class="primary" onclick="saveSettings()">Save settings</button>
          <span class="msg" id="cfgmsg"></span>
        </div>
      </div>
    </div>

    <div class="card">
      <h2>Pipeline</h2>
      <div class="row">
        <button class="primary" id="b-once" onclick="run('once')">Run once now</button>
        <button onclick="run('doctor')">Run doctor</button>
        <button id="b-post" onclick="run('post')">Post approved now</button>
        <button id="b-results" onclick="run('results')">Collect results</button>
        <button onclick="showPlan()" title="which clip goes to which page, what is held by caps, which sources are due — nothing is posted">Preview next run</button>
        <span class="msg" id="runmsg"></span>
      </div>
      <div class="row" id="jobs" style="display:none;margin-top:8px"></div>
      <div class="row" style="margin-top:12px">
        <input id="paste-url" placeholder="Paste a video URL to pull & edit right now (skips the whitelist)" style="flex:1;min-width:230px">
        <button onclick="pullUrl()">⬇ Pull & edit</button>
      </div>
      <textarea id="planout" readonly style="display:none;margin-top:10px;min-height:150px"
                title="preview of the next run — read only"></textarea>
    </div>

    <div class="card">
      <h2>Trial editing <span style="float:right;text-transform:none;letter-spacing:0;font-weight:400;color:var(--dim)">local previews · never posts</span></h2>
      <div class="howto">Use a ClipForge clip, a Blender/MiniMax render, or any local video. Drop extra files into the asset folders shown below, or paste a path. Trial renders stay outside the post queue.</div>
      <div class="row">
        <select id="trial-source" style="flex:1;min-width:240px" title="Choose an asset or a ClipForge clip"></select>
        <input id="trial-source-path" placeholder="or paste a local video path (Blender, MiniMax, any MP4)" style="flex:1;min-width:240px">
      </div>
      <div class="row" style="margin-top:8px">
        <select id="trial-platform" title="Platform template: safe text areas and default style"></select>
        <select id="trial-style" title="Look preset"></select>
        <select id="trial-model" title="AI model for the trial"></select>
        <select id="trial-size" title="Preview size"><option value="720">720p preview</option><option value="1080">1080p</option></select>
        <input id="trial-max" type="number" min="1" max="180" step="1" style="width:86px" title="Maximum preview length in seconds">
        <input id="trial-notes" placeholder="Notes for the AI: what happens in the clip" style="flex:1;min-width:220px">
      </div>
      <div class="row" style="margin-top:8px">
        <button class="primary" id="trial-run" onclick="runTrialNow()">Render preview</button>
        <button id="trial-queue-btn" onclick="queueTrial()">Add to low-priority queue</button>
        <button id="trial-compare-btn" onclick="compareTrialModels()">Compare installed models</button>
        <label class="empty"><input type="checkbox" id="trial-noai" style="width:auto"> skip AI</label>
        <span class="msg" id="trialmsg"></span>
      </div>
      <div class="fieldname" id="trial-dirs"></div>
      <div id="trial-compare"></div>
      <div style="margin-top:12px">
        <div class="fieldname" style="margin-bottom:4px">Render queue (low CPU priority, one at a time)</div>
        <div id="trial-queue"></div>
      </div>
      <div style="margin-top:14px">
        <div class="fieldname" style="margin-bottom:4px">Trial previews (original on the left, trial on the right)</div>
        <div id="trials-list"><div class="empty">Loading trial previews…</div></div>
      </div>
    </div>

    <div class="card">
      <h2>Previews</h2>
      <div class="strip" id="strip"></div>
    </div>

    <div class="card">
      <h2>Scheduler</h2>
      <div class="row" id="sched"></div>
    </div>

    <div class="card">
      <h2>Queue overview</h2>
      <div class="stats" id="stats"></div>
    </div>

    <div class="card">
      <h2>System health</h2>
      <div id="health"></div>
    </div>

    <div class="card" id="attention-card" style="display:none">
      <h2>Needs attention</h2>
      <div id="attention"></div>
    </div>

    <div class="card">
      <h2>Highlight picking <span id="impact-sum" style="float:right;text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div id="impact"></div>
    </div>

    <div class="card">
      <h2>What's working <span id="learn-sum" style="float:right;text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div id="insights"></div>
    </div>

    <div class="card">
      <h2>Growth <span id="growth-sum" style="float:right;text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div id="growth"></div>
    </div>

    <div class="card">
      <h2>Trending now <span id="trends-sum" style="float:right;text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div id="trends"></div>
    </div>

    <div class="card">
      <h2>Clips</h2>
      <div id="queue"></div>
    </div>

    <div class="card">
      <h2>Config snapshot</h2>
      <div id="cfg"></div>
    </div>
  </div>

  <dialog id="cut">
    <h3 style="margin-bottom:12px;font-size:14px">Manual re-cut — <span id="cut-key" class="mono"></span></h3>
    <div style="display:grid;gap:9px">
      <label class="empty">Trim start (seconds into the source)</label>
      <input id="cut-start" type="number" min="0" step="0.5" value="0">
      <label class="empty">Length (seconds, 5–180)</label>
      <input id="cut-dur" type="number" min="5" max="180" step="1" value="45">
      <label class="empty">Color grade</label>
      <select id="cut-grade">
        <option value="">None</option><option value="warm">Warm</option>
        <option value="cool">Cool</option><option value="pop">Pop</option>
        <option value="mono">Mono</option><option value="cinema">Cinematic</option>
      </select>
      <label class="empty"><input type="checkbox" id="cut-zoom" checked> punch-zoom motion</label>
      <div class="row" style="margin-top:6px">
        <button class="primary" id="b-cut" onclick="saveRecut()">Save re-cut</button>
        <button class="icon" onclick="document.getElementById('cut').close()">Cancel</button>
        <span class="msg" id="cutmsg" style="flex:1"></span>
      </div>
    </div>
  </dialog>

  <dialog id="copydlg">
    <h3 style="margin-bottom:12px;font-size:14px">Post copy — <span id="copy-key" class="mono"></span></h3>
    <div style="display:grid;gap:9px;min-width:min(680px,90vw)">
      <label class="empty">Variant <select id="copy-variant" onchange="selectCopyVariant(this.value)"></select></label>
      <label class="empty">Platform override <select id="copy-platform" onchange="selectCopyPlatform()"><option value="">use the selected variant</option></select></label>
      <label class="empty">Title <input id="copy-title" maxlength="90" style="width:100%"></label>
      <label class="empty">Description <textarea id="copy-desc" maxlength="240" rows="3" style="width:100%"></textarea></label>
      <label class="empty">Hashtags <input id="copy-tags" placeholder="#one #two" style="width:100%"></label>
      <div class="empty" id="copy-note"></div>
      <div class="empty" id="copy-ab" style="display:grid;gap:4px"></div>
      <div id="copy-previews" style="display:grid;gap:8px"></div>
      <div class="row" style="margin-top:6px">
        <button class="primary" id="b-copy" onclick="saveCopy()">Save copy</button>
        <button class="icon" id="b-regen" onclick="regenCopy()">↻ Regenerate</button>
        <button class="icon" id="b-clear-override" onclick="clearCopyOverride()" style="display:none">Use variant</button>
        <button class="icon" onclick="document.getElementById('copydlg').close()">Cancel</button>
        <span class="msg" id="copymsg" style="flex:1"></span>
      </div>
    </div>
  </dialog>

  <dialog id="vid">
    <div class="row" style="margin-bottom:10px">
      <b id="vid-title" style="flex:1"></b>
      <a class="icon" id="b-dl" href="#" title="download this clip — the preview copy is deleted after the retention window">⬇ Download</a>
      <button class="icon danger" onclick="delClip()" id="b-del">🗑 Delete</button>
      <button class="icon" onclick="document.getElementById('vid').close()">✕</button>
    </div>
    <video id="vid-el" controls autoplay></video>
    <div class="msg" id="viddata"></div>
  </dialog>

  <footer>ClipForge — free autopost pipeline · state: see System health · nothing here posts without tokens (doctor validates them)</footer>
</div>
<script>
const fmtChips = (posted, links={}) => Object.entries(posted||{}).map(([k,v]) => {
  const u = (links||{})[k];
  const cls = `chip ${v?'return':'warn'}`;
  const lbl = `${k} ${v?'✓':'…'}`;
  return (u && /^https?:/.test(u))
    ? `<a class="${cls}" href="${esc(u)}" target="_blank" rel="noopener" title="open the published post">${lbl} ↗</a>`
    : `<span class="${cls}">${lbl}</span>`;
}).join('');
const fmtRouteChips = r => {
  const rows = r.route_status || [];
  if(!rows.length) return '';
  const done = rows.filter(x=>x.posted).length;
  return `<span class="chip ${done===rows.length?'return':'dim'}" title="destinations this clip has reached">${done}/${rows.length} sites</span>` +
    rows.map(x=>{
      const cls = `chip ${x.posted?'return':'warn'}`;
      const lbl = `${x.label} ${x.posted?'✓':'…'}`;
      return (x.url && /^https?:/.test(x.url))
        ? `<a class="${cls}" href="${esc(x.url)}" target="_blank" rel="noopener" title="open the published post">${esc(lbl)} ↗</a>`
        : `<span class="${cls}" title="${x.posted?'posted':'not posted yet'}">${esc(lbl)}</span>`;
    }).join('');
};

let lastRev = '';
async function refresh(){
  try{
    const s = await (await fetch('/api/state')).json();
    if(s.rev) lastRev = s.rev;
    document.getElementById('tick').textContent = 'live · ' + new Date(s.time).toLocaleTimeString();
    const pw = s.path_warnings || [];
    document.getElementById('path-banner').innerHTML = pw.length
      ? `<div class="callout" style="border-color:#ffd16655;background:rgba(255,209,102,.10);margin-bottom:16px">⚠ ${pw.map(esc).join(' · ')}</div>`
      : '';
    // scheduler card (auto-pilot: on/off + interval, persisted in config)
    const sc = s.scheduler;
    const schedEl = document.getElementById('sched');
    if(!schedEl.contains(document.activeElement)){  // don't wipe a half-typed interval
      schedEl.innerHTML = sc.every_h
        ? `<span class="chip return">auto-pilot · every ${sc.every_h}h</span>
           <span class="chip ${sc.paused?'warn':'dim'}">${sc.paused?'paused':'armed'}</span>
           <span class="chip dim">next: ${sc.next_in||'—'}</span>
           <button class="icon" onclick="sched('${sc.paused?'resume':'pause'}')">${sc.paused?'Resume':'Pause'}</button>
           <label class="empty">every <input id="sched-h" type="number" min="1" max="168" step="1" value="${sc.every_h}" style="width:64px"> h</label>
           <button class="icon" onclick="schedCfg()">Apply</button>
           <button class="icon danger" onclick="schedOff()">Turn off</button>`
        : `<span class="chip dim">auto-pilot off</span>
           <label class="empty">every <input id="sched-h" type="number" min="1" max="168" step="1" value="6" style="width:64px"> h</label>
           <button class="icon" onclick="schedCfg()">Turn on</button>
           <span class="empty">runs the pipeline on a timer while this server stays open</span>`;
    }
    renderJobs(s.jobs || {}, s.jobs_stopped || {});
    // stats
    const st = s.stats;
    document.getElementById('stats').innerHTML = `
      <div class="stat"><b>${st.clips}</b><span>clips in state</span></div>
      <div class="stat"><b>${st.edited}</b><span>rendered & queued</span></div>
      <div class="stat"><b>${st.posted}</b><span>fully posted</span></div>
      <div class="stat"><b>${st.pending}</b><span>pending posts</span></div>
      <div class="stat"><b>${st.views.toLocaleString()}</b><span>views tracked</span></div>
      <div class="stat"><b>${st.with_results}</b><span>with results</span></div>
      ${s.max_per_day ? `<div class="stat"><b>${st.posted_today}/${s.max_per_day}</b><span>posted today (cap)</span></div>` : ''}`;
    // config (needed by the queue renderer below — declare first)
    const c = s.config;
    // queue table (sorted by results in the backend)
    const q = s.queue;
    allClips = q;  // preview()/editClip() look clips up here
    // manual publishing = every clip needs your ✓; auto = the quality gate reviews it
    const approveMode = c.mode === 'manual';
    // previews gallery (rendered, not-yet-expired clips)
    const avail = q.filter(r=>!r.expired);
    document.getElementById('strip').innerHTML = avail.length
      ? avail.map(r=>r.thumb
          ? `<img src="/api/thumb/${encodeURIComponent(r.key)}" loading="lazy" onclick="preview('${r.key}')" title="${esc(r.title||r.key)}">`
          : `<button class="icon" onclick="preview('${r.key}')" title="${esc(r.title||r.key)}">▶</button>`).join('')
      : `<span class="empty">No previews yet — run <b>once</b> or paste a URL above.</span>`;
    document.getElementById('queue').innerHTML = q.length ? `
      <table><tr><th></th><th>Clip</th><th>Title</th><th>Results</th><th>Platforms</th><th></th></tr>
      ${q.map(r=>`<tr>
        <td>${r.thumb&&!r.expired
          ? `<img src="/api/thumb/${encodeURIComponent(r.key)}" loading="lazy" style="width:64px;height:38px;object-fit:cover;border-radius:6px;cursor:pointer" onclick="preview('${r.key}')" title="Preview">`
          : (r.expired?'—':`<button class="icon" onclick="preview('${r.key}')" title="Preview">▶</button>`)}</td>
        <td class="mono">${st.winners&&st.winners[0]===r.key?'⭐ ':''}${r.key.replace(/^yt:/,'')}</td>
        <td>${esc(((r.ai_copy||{}).title)||r.title||'—')}${r.ai_copy?` <span class="chip return" title="AI title, description and hashtags are used at posting">AI copy</span>`:''}${r.expired?' <span class="chip dim">expired</span>':''}</td>
        <td>${r.views ? `<b>${r.views.toLocaleString()}</b> views${r.likes?` · ${r.likes} ♥`:''}`
                     : (fmtChips(r.posted).match(/✓/)?'awaiting collect':'—')}</td>
        <td>${r.held_route ? `<span class="chip warn" title="its source names a site that is switched off — turn it on to release this clip">held: ${esc(r.route_label||'no enabled site')}</span>` : (r.route_pinned ? fmtRouteChips(r) : fmtChips(r.posted, r.links))}${approveMode && !r.done ? `<span class="chip ${r.approved?'return':'warn'}">${r.approved?'approved':'needs ✓'}</span>` : ''}${r.review_in>0 ? `<span class="chip warn" title="Inside its review window — ✅ posts it now, 🗑 skips it">posts in ${r.review_in}m</span>` : ''}${r.gate_ok===false ? `<span class="chip ${r.gate_override?'dim':'warn'}" title="${esc((r.gate_reasons||[]).join(' · '))}">${r.gate_override?'gate overridden':'gate blocked'}</span>` : ''}</td>
        <td>${!r.done && !r.approved && (approveMode || r.review_in>0)
          ? `<button class="icon" onclick="approve('${r.key}');" title="${approveMode?'Approve for posting':'Post it now, without waiting out the review window'}">✅</button>` : ''}
           ${r.gate_ok===false && !r.gate_override ? `<button class="icon" onclick="gateOverride('${r.key}',true)" title="Quality gate blocked this clip — post it anyway">⚠</button>` : ''}
           ${r.views&&!r.expired ? `<button class="icon" onclick="reclip('${r.key}')" title="Winner! Cut more from this source">⏭</button>` : ''}
           ${!r.expired ? `<a class="icon" href="/api/clip/${encodeURIComponent(r.key)}?download=1" title="Download this clip so it survives the ${s.keep_hours}h cleanup">⬇</a>` : ''}
           <button class="icon" onclick="editCopy('${r.key}')" title="Edit AI copy and preview the exact platform captions">📝</button>
           ${!r.expired ? `<button class="icon" onclick="editClip('${r.key}')" title="Manual edit: trim + effects">✂</button>` : ''}
           <button class="icon danger" onclick="askDel('${r.key}')" title="Delete clip">🗑</button></td>
      </tr>`).join('')}</table>
      ${st.winners.length ? `<div class="empty">⭐ top performer${st.winners.length>1?'s':''}: ${st.winners.join(', ')} — ⏭ re-clips the source for more</div>` : ''}
      ${c.mode_fallback ? `<div class="empty">⚠ Automatic publishing is held for your ✓ because the <b>quality gate</b> is switched off — turn it back on below to let the pipeline post on its own.</div>`
        : (approveMode ? `<div class="empty">Manual publishing is ON: nothing posts until you hit ✅ on a clip, then <b>Post approved now</b>.</div>`
        : `<div class="empty">Automatic publishing is ON: the next run posts queued clips by itself after the <b>quality gate</b> passes each one${c.review_minutes>0?`, holding it ${c.review_minutes} min first so you can ✅ it early or 🗑 skip it`:', with no review window (review min = 0)'}. Anything the gate blocks waits here for your ⚠ override.</div>`)}`
      : `<div class="empty">Nothing queued yet — run <b>once</b>, or add whitelist entries to config.json.</div>`;
    // config (c already declared above)
    const wl = c.whitelist.map(w=>`<span class="chip dim">${typeof w==='string'?w:w.url}</span>`).join(' ');
    document.getElementById('cfg').innerHTML = `
      <table><tr><th>Key</th><th>Value</th></tr>
      <tr><td>whitelist</td><td>${wl||'<span class="empty">empty</span>'}</td></tr>
      <tr><td>targets</td><td>${c.targets.map(t=>`<span class="chip dim">${t}</span>`).join(' ')}</td></tr>
      <tr><td>highlights</td><td>${c.highlights.enabled ? `top ${c.highlights.max_per_video} / video, min score ${c.highlights.min_score}` : 'off'}</td></tr>
      <tr><td>hook</td><td>${c.hook.enabled ? `voice ${esc(c.hook.voice||'default')} · “${esc((c.hook.templates[0]||'').replace('{about}','…'))}”` : 'off'}</td></tr>
      <tr><td>music</td><td>${esc(c.music||'—')}</td></tr>
      <tr><td>karaoke</td><td>${c.karaoke?'on':'off'}</td></tr>
      <tr><td>captions</td><td>${c.subs_enabled?'on':'off'}</td></tr>
      <tr><td>stock clips</td><td>${c.stock_enabled?'on':'off'}</td></tr>
      <tr><td>watermark</td><td>${esc(c.watermark||'—')}</td></tr>
      <tr><td>genre mix</td><td>${c.genres}</td></tr>
      <tr><td>posting cap</td><td>${s.max_per_day} posts/day across all accounts</td></tr>
      <tr><td>per-account caps</td><td>${capsRow(s)}</td></tr>
      <tr><td>post captions</td><td>${c.caption ? 'per-platform length, tags + CTA' : 'one shared line'}</td></tr>
      <tr><td>quality gate</td><td>${c.quality ? 'on — blocks silent / black / duplicate / blocklisted clips' : 'off — everything that renders gets posted'}</td></tr>
      <tr><td>release pacing</td><td>${c.spacing_minutes>0
        ? `one batch every ${c.spacing_minutes} min · max ${c.max_per_run||'unlimited'} per auto run`
        : 'off — automatic runs release everything at once'}</td></tr>
      <tr><td>preview retention</td><td>files deleted ${s.keep_hours}h after their last post</td></tr></table>
      <div class="gauge"><i style="width:${Math.round(100*st.posted/Math.max(1,q.length))}%"></i></div>`;
    // system health: is it still posting, is it about to run out of disk, is
    // anything expiring — the three things that matter on a months-long run
    const h = s.health || {};
    const lastPost = (h.last_post_h === null || h.last_post_h === undefined) ? 'never'
              : (h.last_post_h < 1 ? 'under an hour ago' : `${h.last_post_h}h ago`);
    // liveness: the dashboard owns the scheduler and watchdog, so a dead one
    // is a paused system. Show the heartbeat plus the timer's recent checks.
    const lv = s.liveness || {};
    const lvs = lv.status || {};
    const hm = t => new Date(t * 1000).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'});
    const checks = (lv.checks || []).slice(-6).map(k=>
      `<span class="chip ${k.alive?'dim':'warn'}" title="health check ${k.alive?'— dashboard alive':'— dashboard down'}${k.alerted?' (alert sent)':''}">${k.alive?'✓':'⚠'} ${hm(k.at)}</span>`).join(' ');
    dataPaths = s.paths || {};
    document.getElementById('health').innerHTML = `
      <div class="stats">
        <div class="stat"><b>${lastPost}</b><span>since last successful post</span></div>
        <div class="stat"><b>${h.disk_free_gb ?? '—'} GB</b><span>disk free (${h.disk_free_pct ?? 0}%)</span></div>
        <div class="stat"><b>${h.pending ?? 0}</b><span>waiting to post</span></div>
        <div class="stat"><b>${Object.keys(h.failed||{}).length}</b><span>failed posts</span></div>
        <div class="stat"><b>${h.state_mb ?? 0} MB</b><span>state · ${h.raw_mb ?? 0} MB raw sources</span></div>
      </div>
      <div class="empty" style="margin-top:8px">dashboard ${lvs.alive
        ? `<b class="ok">running</b> · last beat ${ago(lvs.age_s || 0)}`
        : `<b class="err">NOT running</b> · ${lvs.age_s === null || lvs.age_s === undefined
            ? 'never seen' : `last beat ${ago(lvs.age_s)}`} — auto-pilot and the watchdog are paused`}
        <span class="chip dim" title="main.py healthcheck, run every 5 min by the install timer">checked every 5 min</span>
        ${checks}</div>
      ${(s.paths && s.paths.state) ? `<div class="empty" style="margin-top:10px">queue <span class="mono">${esc(s.paths.state)}</span> · media <span class="mono">${esc(s.paths.out||'')}</span> · data <span class="mono">${esc(s.paths.data||'')}</span>
        <button class="icon" id="copy-data-paths" onclick="copyDataPaths()" title="copy these file paths">${esc(dataCopyMsg||'📋 copy')}</button>
        <button class="icon" onclick="openFolder('data')" title="open the data folder in your file manager">📂 open</button></div>` : ''}
      <div id="health-path-warnings">${(s.path_warnings||[]).length ? `<div class="callout">⚠ ${s.path_warnings.map(esc).join(' · ')}</div>` : ''}</div>
      ${(h.token_warnings||[]).length ? `<div class="callout">⚠ ${h.token_warnings.map(esc).join(' · ')}</div>` : ''}
      ${(h.blocked||[]).length ? `<div class="empty">${h.blocked.length} clip(s) held by the quality gate — see Needs attention below.</div>` : ''}
      ${(!h.state_backup) ? `<div class="empty">No state backup yet — it is created on the next successful save.</div>` : ''}`;
    // needs attention: gate-blocked clips and failed posts, with one-click fixes
    const att = [];
    q.forEach(r=>{
      if(r.gate_ok === false && !r.gate_override)
        att.push(`<div class="row"><span class="chip warn">blocked</span><b class="mono">${esc(r.key)}</b>
          <span class="empty" style="flex:1">${esc((r.gate_reasons||[]).join(' · '))}</span>
          <button class="icon" onclick="gateOverride('${r.key}',true)">Post anyway</button></div>`);
      Object.entries(r.errors||{}).forEach(([p,m])=>att.push(
        `<div class="row"><span class="chip warn">${esc(p)} failed</span><b class="mono">${esc(r.key)}</b>
         <span class="empty" style="flex:1">${esc(m)}</span>
         <button class="icon" onclick="run('post')">Retry</button></div>`));
    });
    document.getElementById('attention-card').style.display = att.length ? '' : 'none';
    document.getElementById('attention').innerHTML = att.join('');
    // what's working: hooks ranked by views/day (the learning loop)
    const ins = s.insights || {hooks:[], samples:0, templates:0, learning:false};
    document.getElementById('learn-sum').textContent = ins.learning
      ? `learning from ${ins.samples} measured post${ins.samples===1?'':'s'}`
      : 'no hook data yet';
      // what the AI did to the pick order, and what the transcript cache saved
    renderImpact(Object.assign({transcribing: !!s.transcribing}, s.impact || {}));
    document.getElementById('insights').innerHTML = (ins.hooks && ins.hooks.length)
      ? `<table><tr><th>Hook</th><th>Measured / posted</th><th>Views/day</th></tr>
         ${ins.hooks.map(h=>`<tr><td>“${esc(h.sample)}”</td><td>${h.measured}/${h.posts}</td>
           <td>${h.measured ? h.per_day.toLocaleString() : '—'}</td></tr>`).join('')}</table>
         <div class="empty">Proven hooks are picked more often — but never to zero chance, so new lines keep getting tested.</div>`
      : `<div class="empty">Hook data builds up as clips post: each clip records the opener it used. After <b>Collect results</b> brings views back, the winners get weighted up automatically.</div>`;
    if(ins.copy_variants && ins.copy_variants.length){
      document.getElementById('insights').innerHTML +=
        `<table style="margin-top:10px"><tr><th>Copy A/B</th><th>Title</th><th>Platform</th><th>Posts</th><th>Views/day</th></tr>
         ${ins.copy_variants.map(v=>`<tr><td>variant ${v.variant+1}</td><td>${esc(v.sample || '—')}</td><td>${esc(v.platform)}</td><td>${v.posts}</td><td>${Math.round(v.per_day).toLocaleString()}</td></tr>`).join('')}</table>
         <div class="empty">Each title is measured separately, so regenerating copy starts a fresh test; once one title clearly wins on a platform, it is used there.</div>`;
    }
    // which page is actually earning views — the routing question, answered
    const pages = s.pages || [];
    if(pages.length){
      document.getElementById('insights').innerHTML +=
        `<table style="margin-top:10px"><tr><th>Page</th><th>Clips</th><th>Views</th><th>Avg</th></tr>
         ${pages.map(p=>`<tr><td>${esc(p.page)}</td><td>${p.posts}</td>
           <td>${p.views.toLocaleString()}</td><td>${p.avg.toLocaleString()}</td></tr>`).join('')}</table>
         <div class="empty">Views per page, counted from the account that actually published each clip.</div>`;
    }
    // growth: views/day per platform, follower counts + growth, next cuts
    const g = s.growth || {};
    const gp = (g.platforms || []).filter(p=>p.enabled || p.posts);
    document.getElementById('growth-sum').textContent = g.measured_posts
      ? `${g.measured_posts} measured clip${g.measured_posts===1?'':'s'}` : 'no metrics yet';
    document.getElementById('growth').innerHTML = gp.length ? `
      <table><tr><th>Platform</th><th>Clips</th><th>Views/day</th><th>Views</th><th>Followers</th><th>Gain</th></tr>
      ${gp.map(p=>`<tr><th style="text-align:left">${esc(p.platform)}${p.enabled?'':' <span class="chip dim">off</span>'}</th>
        <th style="text-align:right">${p.posts}${p.posts_7d?` <span class="chip dim">${p.posts_7d} wk</span>`:''}</th>
        <th style="text-align:right">${Math.round(p.per_day).toLocaleString()}</th><th style="text-align:right">${p.views.toLocaleString()}</th>
        <th style="text-align:right">${p.followers === null || p.followers === undefined ? '—' : p.followers.toLocaleString()}</th>
        <th style="text-align:right">${p.gain === null || p.gain === undefined ? '—' : (p.gain>0?'+':'') + p.gain.toLocaleString()}</th></tr>
        ${(p.accounts||[]).map(a=>`<tr><td style="padding-left:18px">↳ ${esc(a.label)}${a.label!==a.account?` <span class="chip dim mono">${esc(a.account)}</span>`:''}${a.enabled?'':' <span class="chip dim">off</span>'}${a.hooks&&a.hooks[0]?`<div class="empty" style="margin:2px 0 0">“${esc(a.hooks[0].sample)}” · ${Math.round(a.hooks[0].per_day).toLocaleString()}/day${a.series&&a.series[0]?` · ${esc(a.series[0].series)}`:''}</div>`:''}</td>
          <td style="text-align:right">${a.posts}${a.posts_7d?` <span class="chip dim">${a.posts_7d} wk</span>`:''}</td>
          <td style="text-align:right">${Math.round(a.per_day).toLocaleString()}</td><td style="text-align:right">${a.views.toLocaleString()}</td>
          <td style="text-align:right">${a.followers === null || a.followers === undefined ? '—' : a.followers.toLocaleString()}</td>
          <td style="text-align:right">${a.gain === null || a.gain === undefined ? '—' : (a.gain>0?'+':'') + a.gain.toLocaleString()}</td></tr>`).join('')}`).join('')}</table>
      ${gp.filter(p=>p.top[0]).map(p=>{const acct=(p.accounts||[]).find(a=>a.account===p.top[0].account);
        return `<div class="empty">${esc(p.platform)} best${acct?` · <b>${esc(acct.label)}</b>`:''}: <b class="mono">${esc(p.top[0].key)}</b>
        — ${p.top[0].views.toLocaleString()} views · ${Math.round(p.top[0].per_day).toLocaleString()}/day${p.top[0].hook?` · “${esc(p.top[0].hook)}”`:''}</div>`;}).join('')}
      ${(g.copy||[]).length ? `<div class="empty" style="margin-top:8px">copy A/B (views/day per title):</div>
        <table><tr><th>Title</th><th>Variant</th><th>Platform</th><th>Posts</th><th>Views/day</th></tr>
        ${(g.copy||[]).filter(v=>v.sample||v.title).slice(0,6).map(v=>{const w=(g.copy_winners||{})[v.platform];
          const won=w&&w.variant===v.variant;
          return `<tr><td>“${esc(v.sample||v.title||'')}”${won?` <span class="chip return" title="${esc((w.margin_pct==null?'':'+'+w.margin_pct+'% over the runner-up, ')+w.posts+' posts')}">winner</span>`:''}</td>
            <td>${v.variant+1}</td><td>${esc(v.platform)}</td><td>${v.posts}</td>
            <td style="text-align:right">${Math.round(v.per_day).toLocaleString()}</td></tr>`;}).join('')}</table>` : ''}
      ${(g.recommend||[]).length ? `<div class="empty" style="margin-top:8px">what to cut next:</div>` +
        (g.recommend||[]).map(r=>`<div class="row"><span class="chip return">→</span><span class="empty" style="flex:1">${esc(r)}</span></div>`).join('') : ''}`
      : `<div class="empty">Nothing measured yet — post a few clips, then <b>Collect results</b>. Followers are read from YouTube/TikTok on the same run.</div>`;
    renderTrends(s);
    renderMaster(s);
    renderSetup(s, c);
    lastState = s;
  }catch(e){
    // surface render/fetch failures instead of a silent "offline" pill
    const t = document.getElementById('tick');
    t.textContent = 'offline'; t.title = String(e);
    console.error('dashboard refresh failed', e);
  }
}
let curKey = null;
let allClips = [];
async function preview(key){
  const r = allClips.find(c=>c.key===key); if(!r) return;
  curKey = key;
  document.getElementById('vid-title').textContent = r.title || key;
  const el = document.getElementById('vid-el');
  el.src = '/api/clip/' + encodeURIComponent(key);
  const dl = document.getElementById('b-dl');
  if(dl) dl.href = '/api/clip/' + encodeURIComponent(key) + '?download=1';
  document.getElementById('viddata').textContent = 'pushed ' + (r.edited||'').split('/').pop();
  document.getElementById('vid').showModal();
  setTimeout(refresh, 400);
}
async function gateOverride(key, val){
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(key) + '/override',
      {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({value: val})})).json();
    if(r.error) alert(r.error);
  }catch(e){ alert(String(e)); }
  refresh();
}
async function askDel(key){ curKey = key; delClip(); }
async function delClip(){
  if(!curKey) return;
  document.getElementById('b-del').disabled = true;
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(curKey), {method:'DELETE'})).json();
    if(!r.deleted) alert(r.error || 'delete failed');
  }catch(e){ alert(String(e)); }
  document.getElementById('b-del').disabled = false;
  document.getElementById('vid-el').pause();
  document.getElementById('vid').close();
  document.getElementById('vid-el').src = '';
  refresh();
}
async function sched(what){
  await fetch('/api/sched/' + what, {method:'POST'}); refresh();
}
async function schedCfg(){
  const el = document.getElementById('sched-h');
  const h = parseFloat(el && el.value);
  if(!(h >= 1)){ alert('pick an interval in hours (1-168)'); return; }
  const r = await (await fetch('/api/sched/config', {method:'POST', headers:{'Content-Type':'application/json'},
                     body: JSON.stringify({every_h:h})})).json();
  if(r.error) alert(r.error);
  else if(r.warning) alert('auto-pilot is on for this session, but saving config failed: ' + r.warning);
  refresh();
}
async function schedOff(){
  const r = await (await fetch('/api/sched/config', {method:'POST', headers:{'Content-Type':'application/json'},
                     body: JSON.stringify({every_h:0})})).json();
  if(r.error) alert(r.error);
  refresh();
}
async function approve(key){
  const r = await (await fetch('/api/clip/' + encodeURIComponent(key) + '/approve', {method:'POST'})).json();
  if(r.error) alert(r.error); refresh();
}
async function reclip(key){
  const r = await (await fetch('/api/reclip/' + encodeURIComponent(key), {method:'POST'})).json();
  const m = document.getElementById('runmsg');
  if(r.error) m.innerHTML = '<span class="err">'+esc(r.error)+'</span>';
  else if(r.started) m.innerHTML = '<span class="ok">⏭ re-clip started</span> — <a href="/logs/reclip.log" target="_blank">watch log</a>';
  refresh();
}
const esc = s => String(s).replace(/[&<>"]/g, m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m]));
async function run(what){
  const b = what==='once'?document.getElementById('b-once'):event.target;
  const m = document.getElementById('runmsg');
  b.disabled = true; m.textContent = 'starting ' + what + '…';
  try{
    const r = await (await fetch('/api/run/'+what, {method:'POST'})).json();
    m.innerHTML = r.started
      ? `<span class="ok">✔ ${what} started in background</span> — <a href="/logs/${what}.log" target="_blank">watch log</a>`
      : `<span class="err">${esc(r.error||'failed to start')}</span>`;
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
  b.disabled = false; setTimeout(refresh, 1500);
}
function ago(secs){
  return secs>=3600 ? `${Math.floor(secs/3600)}h ${Math.floor(secs%3600/60)}m`
       : secs>=60 ? `${Math.floor(secs/60)}m ${secs%60}s` : `${secs}s`;
}
function renderJobs(jobs, stopped){
  const box = document.getElementById('jobs');
  if(!box) return;
  const names = Object.keys(jobs || {});
  const stops = Object.keys(stopped || {});
  box.style.display = (names.length || stops.length) ? '' : 'none';
  const run = names.map(n=>{
    const j = jobs[n], secs = j.seconds || 0, t = ago(secs);
    const stuck = secs > 5400;   // a once pass has no business taking 90 min
    const kind = j.source === 'cli' ? ' · CLI' : '';
    return `<span class="chip ${stuck?'warn':'ok'}">▶ ${esc(j.name || n)} running ${t}${kind}${stuck?' — looks stuck':''}</span>
      <button class="icon danger" onclick="stopJob('${esc(j.name || n)}', ${j.pid || 0})" title="stop this job and everything it started (ffmpeg, downloads)">⏹ stop</button>`;
  });
  const done = stops.map(n=>{
    const s = stopped[n];
    return `<span class="chip" title="shown for two hours">⏹ ${esc(n)} — ${esc(s.reason)} · ${ago(s.seconds || 0)} ago</span>`;
  });
  box.innerHTML = run.join(' ') + (done.length ? ' ' + done.join(' ') : '');
}
async function stopJob(name, pid){
  if(!confirm('Stop ' + name + '? Any partial download is kept.')) return;
  const m = document.getElementById('runmsg');
  try{
    const r = await post('/api/stop', {name, pid: pid || undefined});
    m.innerHTML = r.stopped
      ? `<span class="ok">⏹ ${esc(name)} stopped — ${esc(r.reason || 'stopped by you')}</span>`
      : `<span class="err">${esc(r.error || 'nothing to stop')}</span>`;
  }catch(e){ m.innerHTML = '<span class="err">' + esc(String(e)) + '</span>'; }
  refresh();
}
function renderTrends(s){
  const el = document.getElementById('trends');
  const sum = document.getElementById('trends-sum');
  if(!el) return;
  const t = s.trends || null;
  const scanning = !!(s.jobs && s.jobs.trends);
  sum.innerHTML = scanning ? '<span class="ok">scanning…</span>'
    : t ? `${esc((t.at_iso||'').replace('T',' '))}${t.stale?' <span class="chip dim">stale</span>':''}`
    : 'no scan yet';
  const head = `<div class="row" style="margin-bottom:6px;flex-wrap:wrap">
    <button class="icon" onclick="scanTrends()" ${scanning?'disabled':''}
      title="Fetch Google Trends, Reddit and YouTube's most-popular chart, then ask the local model which headlines this channel could clip. Nothing is downloaded.">${scanning?'scanning…':'Scan now'}</button>
    ${scanning ? '<a href="/logs/trends.log" target="_blank">watch log</a>' : ''}
    <span id="trendsmsg" class="empty" style="flex:1"></span></div>`;
  if(!t){
    el.innerHTML = head + `<div class="empty">No scan yet. <b>Scan now</b> reads what is trending right now (no keys needed beyond the YouTube token you already post with), drops single-word noise, and has the local model pick topics that fit the genres this pipeline posts. Nothing is downloaded or posted.</div>`;
    return;
  }
  const ideas = t.topics || [];
  // Rows that are already sources should not offer "+ source" again.
  const srcUrls = new Set(((lastState && lastState.config && lastState.config.whitelist) || [])
    .map(w=> srcKey(typeof w==='string' ? w : ((w && w.url) || ''))));
  const reuse = {};
  (t.reuse||[]).forEach(r=>{ reuse[r.topic] = r; });
  // Say where the ideas came from: a model answer reads differently from the
  // raw signals shown when it could not answer (the card must not imply a
  // judgement that never happened).
  const prov = t.note
    ? `<span class="warn">raw signals — ${esc(t.note)}</span>`
    : t.model ? `ideas from ${esc(t.model)}${t.cached?' (cached)':''}${t.auto?' (auto-picked)':''}`
    : 'ideas (no model answer)';
  // Which signals actually answered: a blocked Reddit or an expired YouTube
  // token explains why the scan looks thin, and the fix lives in config.
  const src = t.sources || {};
  const bits = ['google','reddit','youtube'].filter(n=>src[n]).map(n=>{
    const r = src[n] || {};
    return r.error ? `<span class="err" title="${esc(r.error)}">${n} ✕</span>`
                   : `${n} ${r.count||0}`;
  });
  if(t.dropped) bits.push(`${t.dropped} noise/duplicate dropped`);
  let html = head + `<div class="empty" style="margin:0 0 6px">${prov}</div>`;
  if(bits.length) html += `<div class="empty" style="margin:0 0 6px">sources: ${bits.join(' · ')}</div>`;
  html += ideas.length ? `<table><tr><th>Idea</th><th>Genre</th><th>Reusable footage</th><th></th></tr>` +
    ideas.map((i,idx)=>{
      const r = reuse[i.topic];
      const srcUrl = 'ytsearch5:' + (((i.queries || [])[0] || i.topic || '').trim());
      const isSrc = srcUrls.has(srcKey(srcUrl));
      const cc = !r ? '<span class="empty" title="this scan did not run the licence check — use Scan now">—</span>'
        : r.error ? `<span class="err" title="${esc(r.error)}">?</span>`
        : r.candidates ? `${r.candidates} CC candidate(s)`
        : '<span class="warn" title="the trend is popular, the footage is not licenced for reuse">none — not reusable</span>';
      return `<tr><td>${esc(i.topic)}${i.why?`<div class="empty" style="margin:2px 0 0">${esc(i.why)}</div>`:''}</td>
        <td><span class="chip dim">${esc(i.genre||'auto')}</span>${i.new ? ' <span class="chip return">new</span>' : ''}</td><td class="empty">${cc}</td>
        <td>${isSrc ? '<span class="chip dim" title="already one of your sources">source</span>'
          : `<button class="icon" onclick="addTrendSource(${idx})"
          title="add ytsearch5:${esc((i.queries||[i.topic])[0]||i.topic)} as a source — a search is not a licence, you are responsible for the rights">+ source</button>`}</td></tr>`;
    }).join('') + '</table>'
    : '<div class="empty">The scan found nothing usable — every source was blocked or the model returned no topics.</div>';
  const signals = (t.signals||[]).slice(0,4);
  if(signals.length) html += `<div class="empty" style="margin-top:8px">signals: ${signals.map(x=>esc(x.topic)).join(' · ')}</div>`;
  html += `<div class="empty" style="margin-top:6px">Fresh ideas also feed self-source discovery for ${t.ttl_h||12}h — discovery still checks every licence.</div>`;
  el.innerHTML = html;
}
async function scanTrends(){
  const m = document.getElementById('trendsmsg');
  if(m) m.textContent = 'starting…';
  try{
    const r = await (await fetch('/api/run/trends', {method:'POST'})).json();
    if(m) m.innerHTML = r.started
      ? `<span class="ok">✔ scan started</span> — <a href="/logs/trends.log" target="_blank">watch log</a>`
      : `<span class="err">${esc(r.error||'failed to start')}</span>`;
  }catch(e){ if(m) m.innerHTML = `<span class="err">${esc(String(e))}</span>`; }
  setTimeout(refresh, 2000);
}
async function addTrendSource(idx){
  const m = document.getElementById('trendsmsg');
  const t = (lastState && lastState.trends) || {};
  const idea = (t.topics||[])[idx];
  if(!idea) return;
  const query = ((idea.queries||[])[0] || idea.topic || '').trim();
  if(!query){ if(m) m.innerHTML = '<span class="err">that idea has no search query</span>'; return; }
  const url = 'ytsearch5:' + query;
  const rows = ((lastState.config && lastState.config.whitelist) || []).map(normEntry);
  if(rows.some(r=>srcKey(r.url) === srcKey(url))){
    if(m) m.innerHTML = `<span class="ok">already a source: ${esc(url)}</span>`;
    return;
  }
  rows.push({url, genre: idea.genre||'auto', content_type:'clip', series:'',
             source_name:'', pick:'latest', full_episode:false, every:24, routes:[]});
  if(m) m.textContent = 'adding…';
  const r = await saveConfig({whitelist: rows});
  if(m) m.innerHTML = r.saved
    ? `<span class="ok">✔ added ${esc(url)} (every 24h)</span> — run the pipeline to cut it`
    : `<span class="err">${esc(r.error||'save failed')}</span>`;
  refresh();
}
async function showPlan(){
  const out = document.getElementById('planout');
  out.style.display = '';
  out.value = 'thinking…';
  try{
    const r = await (await fetch('/api/plan')).json();
    out.value = r.text || r.error || 'no preview available';
  }catch(e){ out.value = String(e); }
}
async function pullUrl(){
  const u = document.getElementById('paste-url').value.trim();
  const m = document.getElementById('runmsg');
  if(!u){ m.innerHTML = '<span class="err">paste a URL first</span>'; return; }
  m.textContent = 'pulling…';
  try{
    const r = await (await fetch('/api/pull', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({url:u})})).json();
    m.innerHTML = r.started
      ? '<span class="ok">⬇ pull started — previews appear when done</span> — <a href="/logs/pull.log" target="_blank">watch log</a>'
      : '<span class="err">'+esc(r.error||'failed')+'</span>';
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
  setTimeout(refresh, 1500);
}
let cutKey = null;
function editClip(key){
  const r = allClips.find(c=>c.key===key); if(!r) return;
  cutKey = key;
  document.getElementById('cut-key').textContent = key;
  document.getElementById('cutmsg').textContent = '';
  document.getElementById('cut').showModal();
}
async function saveRecut(){
  if(!cutKey) return;
  const b = document.getElementById('b-cut');
  const m = document.getElementById('cutmsg');
  b.disabled = true; m.textContent = 'starting re-cut…';
  const body = {start: parseFloat(document.getElementById('cut-start').value)||0,
                dur: parseFloat(document.getElementById('cut-dur').value)||45,
                grade: document.getElementById('cut-grade').value,
                zoom: document.getElementById('cut-zoom').checked};
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(cutKey) + '/recut', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json();
    if(r.started){
      m.innerHTML = '<span class="ok">✂ re-cut started — preview updates when done</span> — <a href="/logs/recut.log" target="_blank">watch log</a>';
      setTimeout(()=>{ document.getElementById('cut').close(); refresh(); }, 1200);
    } else {
      m.innerHTML = '<span class="err">'+esc(r.error||'failed')+'</span>';
    }
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
  b.disabled = false;
}
let copyKey = null, copyData = null, copyVariantIdx = 0;
async function editCopy(key){
  copyKey = key;
  const d = document.getElementById('copydlg');
  document.getElementById('copy-key').textContent = key;
  document.getElementById('copymsg').textContent = 'loading…';
  document.getElementById('copy-previews').innerHTML = '';
  d.showModal();
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(key) + '/copy')).json();
    if(r.error){ document.getElementById('copymsg').innerHTML = '<span class="err">'+esc(r.error)+'</span>'; return; }
    copyData = r;
    const sel = document.getElementById('copy-variant');
    sel.innerHTML = (r.variants||[]).map((v,i)=>`<option value="${i}">variant ${i+1}${v.localized?' · localized':''}</option>`).join('') || '<option value="0">variant 1</option>';
    const ps = document.getElementById('copy-platform');
    ps.innerHTML = '<option value="">use the selected variant</option>' +
      (r.platforms||[]).map(p=>`<option value="${p}">override ${p}</option>`).join('');
    selectCopyVariant(0);
    document.getElementById('copymsg').textContent = r.has_context ? '' : 'No transcript stored — editing works, but regenerate needs a re-render with captions.';
  }catch(e){ document.getElementById('copymsg').innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
}
function selectCopyVariant(i){
  copyVariantIdx = Math.max(0, Number(i)||0);
  const sel = document.getElementById('copy-variant');
  if(sel) sel.value = String(copyVariantIdx);
  loadCopyFields();
}
function selectCopyPlatform(){
  loadCopyFields();
}
function loadCopyFields(){
  if(!copyData) return;
  const rows = copyData.variants || [];
  const platform = document.getElementById('copy-platform').value;
  const override = platform ? (copyData.overrides||{})[platform] : null;
  const v = override || rows[copyVariantIdx] || {};
  document.getElementById('copy-title').value = v.title || '';
  document.getElementById('copy-desc').value = v.description || '';
  document.getElementById('copy-tags').value = (v.hashtags||[]).join(' ');
  document.getElementById('copy-note').textContent = override
    ? `Saving updates only the ${platform} override; other platforms keep their variant.`
    : (v.localized
      ? `At posting this variant is localized to ${copyData.target || 'the configured language'}.`
      : (copyData.target ? `Generated variants are localized to ${copyData.target} at posting.` : ''));
  document.getElementById('b-clear-override').style.display = override ? '' : 'none';
  renderCopyAB(platform);
  document.getElementById('copy-previews').innerHTML = Object.entries(copyData.previews||{}).map(([p,c])=>`
    <div><b style="font-size:12px">${esc(p)}</b><pre style="white-space:pre-wrap;margin:3px 0 0;font:inherit;color:var(--muted)">${esc(c)}</pre></div>`).join('');
}
function renderCopyAB(platform){
  const el = document.getElementById('copy-ab');
  if(!el || !copyData) return;
  const rows = Object.entries(copyData.ab||{}).filter(([p])=>!platform || p===platform).map(([p,ev])=>{
    const vs = (ev.variants||[]).filter(v=>v.posts>0)
      .map(v=>`variant ${v.variant+1}: ${v.posts} post(s), ${Math.round(v.per_day).toLocaleString()}/day`).join(' · ');
    const state = ev.override ? 'this page gets its own override, so the variant is not used'
      : ev.winner!=null ? `variant ${ev.winner+1} leads${ev.margin_pct!=null?' by '+ev.margin_pct+'%':''} — the publisher uses it`
      : ((ev.variants||[]).length<2 ? 'one variant — A/B needs two'
         : `still splitting by hash until a variant has ${ev.min_posts}+ posts and a ${Math.round((ev.margin||0)*100)}% lead`);
    const cv = (copyData.campaign||{})[p];
    const cvs = (cv&&cv.variants||[]).map(v=>`variant ${v.variant+1}: ${v.posts} post(s), ${Math.round(v.per_day).toLocaleString()}/day`).join(' · ');
    const cstate = cv&&cv.winner!=null
      ? `variant ${cv.winner+1} leads${cv.margin_pct!=null?' by '+cv.margin_pct+'%':''} across clips`
      : cv ? `across clips, still splitting until a variant has ${cv.min_posts}+ posts and a ${Math.round((cv.margin||0)*100)}% lead` : '';
    const camp = cvs ? `<div class="empty">${esc(cvs)} · ${esc(cstate)}</div>` : '';
    return `<div><b>${esc(p)}</b>${vs?': '+esc(vs):''}<div class="empty">${esc(state)}${ev.chosen!=null&&!ev.override?` · this clip publishes variant ${ev.chosen+1} here`:''}</div>${camp}</div>`;
  });
  el.innerHTML = rows.length ? '<b style="font-size:12px">A/B evidence</b>'+rows.join('') : '';
}
async function saveCopy(){
  if(!copyKey) return;
  const tags = document.getElementById('copy-tags').value.split(/[\\s,]+/).filter(Boolean);
  const body = {variant: Number(document.getElementById('copy-variant').value)||0,
                platform: document.getElementById('copy-platform').value,
                copy: {title: document.getElementById('copy-title').value,
                       description: document.getElementById('copy-desc').value,
                       hashtags: tags}};
  const m = document.getElementById('copymsg');
  m.textContent = 'saving…';
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(copyKey) + '/copy', {
      method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)})).json();
    if(r.error){ m.innerHTML = '<span class="err">'+esc(r.error)+'</span>'; return; }
    copyData = r; loadCopyFields(); m.innerHTML = '<span class="ok">saved ✓</span>'; refresh();
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
}
async function regenCopy(){
  if(!copyKey) return;
  const b = document.getElementById('b-regen'), m = document.getElementById('copymsg');
  b.disabled = true; m.textContent = 'asking the model…';
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(copyKey) + '/copy/regenerate', {method:'POST'})).json();
    if(r.error){ m.innerHTML = '<span class="err">'+esc(r.error)+'</span>'; return; }
    copyData = r; selectCopyVariant(0); m.innerHTML = '<span class="ok">regenerated ✓</span>'; refresh();
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
  finally{ b.disabled = false; }
}
async function clearCopyOverride(){
  if(!copyKey) return;
  const platform = document.getElementById('copy-platform').value;
  if(!platform) return;
  const m = document.getElementById('copymsg');
  try{
    const r = await (await fetch('/api/clip/' + encodeURIComponent(copyKey) + '/copy', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({platform, clear:true})})).json();
    if(r.error){ m.innerHTML = '<span class="err">'+esc(r.error)+'</span>'; return; }
    copyData = r; loadCopyFields(); m.innerHTML = '<span class="ok">override removed ✓</span>'; refresh();
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
}
// ==================== Setup & accounts (GUI linking) ====================
const HOWTO = {
  tiktok: [
    'One free app at <a href="https://developers.tiktok.com" target="_blank">developers.tiktok.com</a> serves every account — add the <b>Content Posting API</b> product with the <b>video.publish</b> scope.',
    'In that app, register the redirect URI <code>http://127.0.0.1:8790/callback</code>, then save <b>app key</b> + <b>app secret</b> at the bottom of this card.',
    'Press <b>Connect →</b> on an account: TikTok’s own login opens (email code, phone, 2FA — whatever that account uses). No password is stored here, and the token renews itself for 365 days.',
    'TikTok only allows <b>public</b> posts from an audited app — until your app passes the content-posting audit, posts land privately.'],
  youtube: [
    'Free Google Cloud project → <a href="https://console.cloud.google.com/apis/library/youtube.googleapis.com" target="_blank">enable YouTube Data API v3</a>.',
    'OAuth consent screen → <b>External</b> → add your own Google account as a test user. If Google shows <b>403: org_internal</b>, the screen is still Internal — switch the audience to External, or sign in with an account inside that Workspace.',
    'Credentials → create an <b>OAuth client ID of type “Desktop app”</b> → download the JSON.',
    'Paste that JSON below, <b>Save secret</b>, then hit <b>Connect YouTube</b> — a browser window opens to authorize. Free quota ≈ 6 uploads/day.'],
  ai: [
    'Pick a <b>provider</b>: OpenAI, Groq, OpenRouter, Gemini, or <b>Local (Ollama)</b> — a local model needs no key and nothing leaves this computer. Any other OpenAI-compatible endpoint goes in <b>endpoint</b> + <b>model</b>.',
    'For a local model, install <a href="https://ollama.com" target="_blank">Ollama</a> and pull one (<code>ollama pull qwen3:8b</code>); it serves itself on port 11434.',
    'The model only re-ranks the moments Whisper and the heuristics already found — it never adds clips, and if the key is wrong or the API is down the order is unchanged.',
    'Leave it off and everything works exactly as before.'],
  instagram: [
    'Your IG account must be <b>Creator/Business</b> and linked to a Facebook Page (Meta Business Suite → Settings → Linked accounts).',
    'Free app at <a href="https://developers.facebook.com" target="_blank">developers.facebook.com</a> → add <b>Facebook Login</b> + the <b>Instagram Graph API</b> product, and register the redirect URI <code>http://127.0.0.1:8790/callback</code>.',
    'Save <b>META_APP_ID</b> + <b>META_APP_SECRET</b> at the bottom of this card, then press <b>Connect →</b> — the app reads <b>/me/accounts</b> itself and files the page id + token.',
    'Reels need the finished video at a public HTTPS URL — host on any free static host (Cloudflare R2, Netlify Drop) and set the base URL.'],
  facebook: [
    'Free app at <a href="https://developers.facebook.com" target="_blank">developers.facebook.com</a> (type: Business) with <b>Facebook Login</b>, redirect URI <code>http://127.0.0.1:8790/callback</code>.',
    'Save <b>META_APP_ID</b> + <b>META_APP_SECRET</b> at the bottom of this card.',
    'Press <b>Connect →</b>: sign in once, and the app lists your pages, takes that page’s numeric id and token, and keeps the token renewed from the 60-day user token.'],
  stock: [
    'Free keys: <a href="https://www.pexels.com/api/" target="_blank">pexels.com/api</a> and <a href="https://pixabay.com/api/docs/" target="_blank">pixabay.com/api</a>.',
    'Free-license stock video — safe to post, no copyright risk. Works even with an empty sources list.'],
};
const CREDF = {
  tiktok: [['TIKTOK_ACCESS_TOKEN','TikTok access token','password'],
           ['TIKTOK_REFRESH_TOKEN','Refresh token (optional — keeps the 24h login alive)','password']],
  instagram: [
    ['IG_PAGE_ID','Page / account ID (numeric, same as the FB page)','text'],
    ['IG_PAGE_TOKEN','Instagram long-lived Page token','password'],
    ['IG_PUBLIC_VIDEOS_BASE_URL','Public base URL that hosts finished clips','text']],
  facebook: [
    ['FB_PAGE_ID','Facebook Page ID (numeric)','text'],
    ['FB_PAGE_TOKEN','Facebook long-lived Page token','password']],
};
const STOCKF = [
  ['PEXELS_API_KEY','Pexels API key','password'],
  ['PIXABAY_API_KEY','Pixabay API key (optional)','password']];
const AIF = [
  ['AI_API_KEY','AI provider key (OpenAI, Groq, OpenRouter… leave empty for a local model)','password']];
const AIPROV = [['openai','OpenAI'],['groq','Groq'],['openrouter','OpenRouter'],
  ['gemini','Google Gemini'],['ollama','Local (Ollama)'],['custom','Custom endpoint']];
const ASRMODELS = ['tiny','base','small','medium','large-v3'];
// genres whose audio is loud enough to need their own (bigger) transcript model
const WGENRES = ['sitcom','comedy','movie','series','ted','action','sports','news','celebrity'];
const PLICON = {tiktok:'🎵',youtube:'▶️',instagram:'📸',facebook:'👥'};
const PLLBL = {tiktok:'TikTok',youtube:'YouTube Shorts',instagram:'Instagram Reels',facebook:'Facebook Page'};
let lastState = null;
let secretPaths = {}, secretCopyMsg = '', dataPaths = {}, dataCopyMsg = '';
const drafts = {}, platOn = {}, checkDraft = {};
let credsSig = '', aiSig = '', settingsSig = '', srcRows = null, srcServerJson = null, srcDirty = false;

const dv = n => drafts[n] === undefined ? '' : drafts[n];
const post = async (u, b) => (await fetch(u, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(b||{})})).json();

function credField(c, name, label, type){
  const info = (c.creds||{})[name]||{};
  const fromEnv = !!info.from_env;
  const note = name==='IG_PUBLIC_VIDEOS_BASE_URL' ? '<br><span style="font-size:10px">needed for real IG Reels</span>' : '';
  const ph = fromEnv
    ? 'set by an environment variable (it wins over anything saved here)'
    : (info.set&&info.hint ? 'saved '+esc(info.hint)+' — leave empty to keep' : 'not set');
  const tail = fromEnv
    ? '<span class="chip dim" title="an env var supplies this value — the dashboard cannot change it">env</span>'
    : (info.set ? `<a class="forget" onclick="forgetCred('${name}')" title="remove the saved value">forget</a>` : '');
  return `<div class="frow">
    <span class="fieldname">${esc(label)}${note}</span>
    <span class="fctl">
      <input type="${type}" autocomplete="off" placeholder="${ph}"
             oninput="drafts['${name}']=this.value" value="${esc(dv(name))}">
      ${tail}
    </span></div>`;
}
function platChips(key, p, connectedText){
  const chips = [];
  chips.push(p.connected ? `<span class="chip return">${connectedText||'credentials saved'}</span>`
                          : '<span class="chip warn">not connected</span>');
  chips.push(p.enabled ? '<span class="chip return">in pipeline</span>' : '<span class="chip dim">off</span>');
  if((p.account_count||1) > 1) chips.push(`<span class="chip dim">${p.account_count} accounts</span>`);
  if(p.missing.length) chips.push(`<span class="chip warn">missing: ${esc(p.missing.join(', '))}</span>`);
  return `<span class="platchips">${chips.join('')}</span>`;
}
const platMsg = {};  // key -> {html, cls}; survives the card re-render after a save
function msgHTML(key){
  const m = platMsg[key];
  return m ? `<span class="${m.cls||''}">${m.html}</span>` : '';
}
function setMsg(key, html, cls=''){
  platMsg[key] = {html, cls};
  const el = document.getElementById('val-' + key);
  if(el) el.innerHTML = msgHTML(key);
}
function saveBtns(key, extra=''){
  return `<div class="row" style="margin-top:10px">
    ${extra}
    <button onclick="savePlatform('${key}')">Save account</button>
    <button onclick="validatePlat('${key}')">Validate</button>
    <span class="msg" id="val-${key}">${msgHTML(key)}</span></div>`;
}
const adk = (id, name) => `acct:${id}:${name}`;
const acctMsg = {};
const amk = (key, id) => `${key}:${id}`;  // account ids repeat across platforms
function acctMsgHTML(key, id){ const m = acctMsg[amk(key, id)]; return m ? `<span class="${m.cls||''}">${m.html}</span>` : ''; }
function setAcctMsg(key, id, html, cls=''){
  acctMsg[amk(key, id)] = {html, cls};
  const el = document.getElementById(`amsg-${key}-${id}`);
  if(el) el.innerHTML = acctMsgHTML(key, id);
}
function acctCredField(key, a, name, label, type){
  const k = adk(a.id, name);
  const missing = (a.missing||[]).includes(name);
  const ph = missing ? 'not set' : 'saved — leave empty to keep';
  return `<div class="frow">
    <span class="fieldname">${esc(label)}</span>
    <span class="fctl">
      <input type="${type}" autocomplete="off" placeholder="${ph}" value="${esc(dv(k))}" oninput="drafts['${k}']=this.value">
    </span></div>`;
}
function tokenChip(a){
  const t = a.token || {};
  if(!t.can_refresh && t.expires_in_h === null && t.age_h !== null && t.age_h !== undefined){
    const age = t.age_h < 1 ? 'just saved'
              : (t.age_h < 48 ? `${Math.round(t.age_h)}h old` : `${Math.round(t.age_h/24)}d old`);
    const cls = t.old ? 'warn' : 'dim';
    const tip = t.old ? ' title="older than 30 days — re-authorize this channel if posts start failing"' : '';
    return `<span class="chip ${cls}"${tip}>token ${age}</span>`;
  }
  if(!t.can_refresh && t.expires_in_h === null) return '<span class="chip dim">token age unknown</span>';
  if(t.can_refresh){
    const left = t.expires_in_h === null ? 'renews automatically'
               : (t.unit === 'days' ? `token ${Math.max(0, Math.round(t.expires_in_days))}d left`
                                    : `token ${Math.max(0, Math.round(t.expires_in_h))}h left`);
    return `<span class="chip ${t.stale?'warn':'return'}">${left}</span>`;
  }
  return '';
}
function appKeyRow(s, names, psk, hint, buttonLabel){
  return `<div class="row" style="margin-top:8px">
    ${names.map(n=>`<label class="empty">${esc(n.replace(/_/g,' ').toLowerCase())}
      <input style="width:150px" value="${esc(dv(n))}" placeholder="${(s.creds[n]||{}).set?'saved — leave empty to keep':'not set'}" oninput="drafts['${n}']=this.value"></label>`).join('')}
    <button onclick="saveAppKeys(${JSON.stringify(names).replace(/"/g,'&quot;')}, '${psk}')">${esc(buttonLabel)}</button>
    <span class="empty">${hint}</span>
    <span class="msg" id="amsg-${psk}-${names[0]}">${acctMsgHTML(psk, names[0])}</span>
  </div>`;
}
function acctChips(a){
  const chips = [a.ready ? '<span class="chip return">ready</span>'
                         : `<span class="chip warn">missing: ${esc(a.missing.join(', '))}</span>`];
  chips.push(`<span class="chip ${a.max_per_day && a.posted_today>=a.max_per_day ? 'warn':'dim'}">${a.posted_today}/${a.max_per_day||'∞'} today</span>`);
  chips.push(tokenChip(a));
  if(a.token && a.token.old) chips.push(`<a class="forget" onclick="event.stopPropagation();ytConnect('${a.id}',true)" title="this token is over 30 days old — open Google sign-in to renew it">re-authorize</a>`);
  if(!a.enabled) chips.push('<span class="chip dim">off</span>');
  if(a.is_default) chips.push('<span class="chip dim">primary</span>');
  return `<span class="platchips">${chips.join('')}</span>`;
}
function acctBlock(key, a, s){
  const fields = (CREDF[key]||[]).map(f=>acctCredField(key, a, f[0], f[1], f[2])).join('');
  const oldToken = !!(a.token && a.token.old);
  const chLine = a.channel
    ? `<div class="empty" style="margin-top:4px">channel <span class="mono">${esc(a.channel)}</span>${a.channel_id?` · <span class="mono">${esc(a.channel_id)}</span>`:''} — this is where this account's clips go</div>`
    : (a.ready ? '<div class="empty" style="margin-top:4px">channel not identified yet — click Validate to read it back from Google</div>' : '');
  const yt = key === 'youtube'
    ? `${chLine}<div class="row" style="margin-top:8px">
         <button class="primary" onclick="ytConnect('${a.id}',${oldToken?'true':'false'})">${oldToken?'Re-authorize this channel →':'Connect this channel →'}</button>
         <span class="empty">${oldToken?'this token is over 30 days old — sign in again to renew it':'opens Google sign-in and saves a token for <b>'+esc(a.label)+'</b>'}</span>
       </div>
       <div class="row" style="margin-top:6px">
         <button onclick="validateAcct('${key}','${a.id}')">Validate</button>
         ${a.is_default?'':`<button class="icon danger" onclick="delAcct('${key}','${a.id}')">Remove</button>`}
         <span class="msg" id="amsg-${key}-${a.id}">${acctMsgHTML(key, a.id)}</span>
       </div>` : '';
  return `<details class="acct"><summary>👤 ${esc(a.label)} ${acctChips(a)}</summary>
    ${fields}${yt}
    <div class="row" style="margin-top:10px">
      <label class="empty">posts/day
        <input style="width:56px" type="number" min="0" max="10" value="${a.max_per_day}"
               onchange="acctSet('${key}','${a.id}',{max_per_day:this.value})"
               title="max clips this account publishes per day (0 = no limit)"></label>
      <label class="empty"><input type="checkbox" ${a.enabled?'checked':''} onchange="acctSet('${key}','${a.id}',{enabled:this.checked})"> use in pipeline</label>
      ${a.token && a.token.can_refresh ? `<button onclick="refreshAcct('${key}','${a.id}')" title="mint a new access token now">Refresh token</button>` : ''}
      ${key === 'youtube' ? '' : `<button class="primary" onclick="connectAcct('${key}','${a.id}')" title="opens TikTok's / Meta's own login page — nothing is typed into or stored by this app">Connect →</button>
      <button onclick="saveAcct('${key}','${a.id}')">Save account</button>
      <button onclick="validateAcct('${key}','${a.id}')">Validate</button>
      ${a.is_default?'':`<button class="icon danger" onclick="delAcct('${key}','${a.id}')">Remove</button>`}
      <span class="msg" id="amsg-${key}-${a.id}">${acctMsgHTML(key, a.id)}</span>`}
    </div>
    <div class="acctfilters">
      <label class="empty">only genres
        <input value="${esc((((a.accepts||{}).genres)||[]).join(', '))}" placeholder="any"
               onchange="acctAccepts('${key}','${a.id}','genres',this.value)"></label>
      <label class="empty">only formats
        <input value="${esc((((a.accepts||{}).types)||[]).join(', '))}" placeholder="any"
               onchange="acctAccepts('${key}','${a.id}','types',this.value)"></label>
      <label class="empty">only series
        <input value="${esc((((a.accepts||{}).series)||[]).join(', '))}" placeholder="any"
               onchange="acctAccepts('${key}','${a.id}','series',this.value)"></label>
      <label class="empty">only from
        <input value="${esc((((a.accepts||{}).sources)||[]).join(', '))}" placeholder="any source / library"
               title="match the source's library name (source_name) — e.g. Streamex, iShowSpeed"
               onchange="acctAccepts('${key}','${a.id}','sources',this.value)"></label>
    </div>
    <div class="empty" style="margin-top:4px">Empty = accepts everything. Set these to give each page its own lane — e.g. a page for movie promos from one studio, another for sitcom clips, another for news.</div>
  </details>`;
}
function platBlock(s,key){
  const p = s.platforms[key];
  const n = p.account_count || 1;
  return `<details><summary>${PLICON[key]} ${PLLBL[key]} ${platChips(key,p)}</summary>
    <div class="howto"><ol>${HOWTO[key].map(x=>`<li>${x}</li>`).join('')}</ol></div>
    <div class="empty" style="margin:6px 0">Each account publishes a <b>different</b> clip — the same video is never posted twice on one platform. New clips go to the account with the fewest posts today.</div>
    ${(p.accounts||[]).map(a=>acctBlock(key, a, s)).join('')}
    ${key === 'tiktok' ? appKeyRow(s, ['TIKTOK_CLIENT_KEY','TIKTOK_CLIENT_SECRET'], 'tiktok',
        'shared by all accounts — lets the 24h access token renew itself', 'Save app keys') : ''}
    ${(key === 'facebook' || key === 'instagram') ? appKeyRow(s,
        ['META_APP_ID','META_APP_SECRET','META_USER_TOKEN'], key,
        'shared Meta app + a user token — renews page tokens before their 60-day expiry', 'Save Meta keys') : ''}
    <div class="row" style="margin-top:10px">
      <label class="empty"><input type="checkbox" ${(key in platOn)?(platOn[key]?'checked':''):(p.enabled?'checked':'')} onchange="chgPlat('${key}',this.checked)"> include in pipeline runs</label>
      <button onclick="addAcct('${key}')" ${n>=10?'disabled':''}>+ Add account (${n}/10)</button>
    </div>
  </details>`;
}
function ytSavedLine(s, hasSecret){
  // The textarea is cleared on purpose after a save, so prove what is on disk:
  // a save the user cannot see is a save the user will not believe.
  const sp = Object.assign({}, s.secret_paths || {}, s.google_client || {});
  if(!hasSecret) return '';
  const cid = sp.client_id || '';
  const head = cid ? cid.slice(0, 24) : '';
  return `<div class="empty" style="margin-top:2px">
    saved: ${head ? `OAuth client <span class="mono">${esc(head)}…</span>`
                  : `<span class="mono">${esc(sp.client_secret||'client_secret.json')}</span>`}${sp.project_id ? ` · project <span class="mono">${esc(sp.project_id)}</span>` : ''}${sp.client_secret ? ` · <span class="mono">${esc(sp.client_secret)}</span>` : ''}
    <button class="icon" onclick="ytForgetSecret()" title="delete the saved client_secret.json so you can paste a different one">forget</button></div>`;
}
function ytBlock(s){
  const p = s.platforms.youtube;
  const hasSecret = !p.missing.includes('client_secret.json');
  const linked = (p.accounts||[]).filter(a=>a.ready).length;
  const old = (p.accounts||[]).filter(a=>((a.token||{}).old)).length;
  return `<details><summary>${PLICON.youtube} ${PLLBL.youtube} ${platChips('youtube',p,'channel connected')}
    <span class="chip ${hasSecret?'return':'warn'}">${hasSecret?'client_secret saved':'client_secret missing'}</span>
    ${linked>1?`<span class="chip dim">${linked} channels linked</span>`:''}
    ${old?`<span class="chip warn" title="Google tokens older than 30 days may need re-authorizing">${old} token${old===1?'':'s'} older than 30d</span>`:''}</summary>
    <div class="howto"><ol>${HOWTO.youtube.map(x=>`<li>${x}</li>`).join('')}</ol></div>
    <div class="frow">
      <span class="fieldname">client_secret.json — one OAuth Desktop client shared by all your channels</span>
      <span class="fctl">
        <textarea id="yt-secret" data-saved="${hasSecret?1:0}" placeholder="${hasSecret ? '✓ already saved — leave empty to keep it' : 'e.g. { "installed": { "client_id": … } }'}" oninput="drafts['_ytsecret']=this.value">${esc(dv('_ytsecret'))}</textarea>
      </span></div>
    ${ytSavedLine(s, hasSecret)}
    <div class="row" style="margin-top:10px">
      <button onclick="saveYtSecret()">Save secret</button>
      <span class="empty">then use <b>Connect this channel</b> inside each account below — one token per channel</span>
      <span class="msg" id="amsg-youtube-ytsecret">${acctMsgHTML('youtube', 'ytsecret')}</span>
    </div>
    ${(p.accounts||[]).map(a=>acctBlock('youtube', a, s)).join('')}
    <div class="row" style="margin-top:10px">
      <label class="empty"><input type="checkbox" ${('youtube' in platOn)?(platOn['youtube']?'checked':''):(p.enabled?'checked':'')} onchange="chgPlat('youtube',this.checked)"> include in pipeline runs</label>
      <button onclick="addAcct('youtube')" ${(p.account_count||1)>=10?'disabled':''}>+ Add channel (${p.account_count||1}/10)</button>
      <a class="forget" href="/logs/ytauth.log" target="_blank">auth log</a>
    </div>
  </details>`;
}
function stockBlock(s){
  const conn = ['PEXELS_API_KEY','PIXABAY_API_KEY'].some(n=>(s.creds[n]||{}).set);
  return `<details><summary>🎞 Free stock library (Pexels / Pixabay) ${platChips('stock',{connected:conn,enabled:s.config.stock_enabled,missing:[]})}</summary>
    <div class="howto"><ol>${HOWTO.stock.map(x=>`<li>${x}</li>`).join('')}</ol></div>
    ${STOCKF.map(f=>credField(s, f[0], f[1], f[2])).join('')}
    <div class="row" style="margin-top:10px">
      <label class="empty"><input type="checkbox" ${checkbox('stock_enabled', s.config.stock_enabled)} onchange="chg('stock_enabled',this.checked)"> use stock clips when sources are quiet</label>
      ${saveBtns('stock')}
    </div>
  </details>`;
}
let AIM = null;          // models the endpoint last reported (null = not asked yet)
setTimeout(()=>loadAIModels(), 800);   // the saved endpoint, without blocking first paint
async function loadAIModels(){
  try{ AIM = await (await fetch('/api/ai/models')).json(); }
  catch(e){ AIM = {models:[], error:String(e)}; }
  refresh();
}
function aiModelPick(c){
  const cur = (c.ai_model || '').trim();
  const again = `<button class="icon" onclick="loadAIModels()" title="ask again which models are installed">↻</button>`;
  if(!AIM) return `<span class="empty">asking which models are installed… ${again}</span>`;
  if(c.ai_auto){
    // One line per task, because "best" depends on what the model is asked
    // to do: ranking needs JSON, not a thinking model's hidden monologue.
    const picks = Object.values(AIM.auto || {});
    if(!picks.length){
      return `<span class="empty" title="${esc(AIM.auto_note||'this endpoint cannot auto-pick')}">auto-pick: ${esc(AIM.auto_note||'no local models to choose from')} ${again}</span>`;
    }
    return picks.map(p=>p.model
      ? `<span class="chip return" title="${esc(p.reason||'')}">${esc(p.label||p.task)} → ${esc(p.model)}</span>`
      : `<span class="chip warn" title="${esc(p.error||'')}">${esc(p.label||p.task)}: ${esc(p.error||'no suitable model')}</span>`).join(' ')
      + ` ${again} <span class="empty">auto-pick is on — turn it off to choose a model by hand</span>`;
  }
  const rows = AIM.models || [];
  if(!rows.length){
    return `<input style="width:190px" value="${esc(cur)}" placeholder="type the model name"
        onchange="chgModel(this.value)">
      <span class="empty" title="${esc(AIM.error||'')}">${esc((AIM.error||'nothing found').slice(0,70))} ${again}</span>`;
  }
  const known = rows.some(m=>m.id===cur);
  // Non-thinking models first: a thinking model spends its budget reasoning
  // and comes back with no scores, which is exactly the trap this picker is
  // meant to avoid. They stay selectable, clearly labelled.
  const ordered = rows.slice().sort((a,b)=>((a.thinking?1:0)-(b.thinking?1:0)) || a.id.localeCompare(b.id));
  const ctx = n => !n ? '' : n >= 1024 ? ` · ${Math.round(n/1024)}k ctx` : ` · ${n} ctx`;
  return `<select onchange="chgModel(this.value)" title="models installed on this machine / offered by this endpoint — no names to remember">
      ${cur && !known ? `<option value="${esc(cur)}" selected>${esc(cur)} (not listed)</option>` : ''}
      ${!cur ? `<option value="" selected>${rows.length} available — pick one</option>` : ''}
      ${ordered.map(m=>`<option value="${esc(m.id)}" ${m.id===cur?'selected':''}>${esc(m.id)}${m.size?' · '+(m.size/1e9).toFixed(1)+' GB':''}${ctx(m.ctx)}${m.thinking?' · thinks':''}</option>`).join('')}</select> ${again}
    ${AIM.note ? `<span class="empty" title="${esc(AIM.note)}">installed on this PC</span>` : ''}
    ${rows.some(m=>m.thinking) ? `<span class="empty" title="Thinking models (qwen3, deepseek-r1, lfm3…) spend the answer budget on hidden reasoning and often return no scores. Fine for chat; for ranking pick one without the label.">‘thinks’ models rarely rank well</span>` : ''}`;
}
function aiTaskPins(c){
  // A pin is a deliberate per-task choice: it beats the global auto toggle, so
  // one task can be fixed while everything else keeps choosing for itself.
  const tasks = AIM.tasks || [];
  if(!tasks.length) return '';
  const rows = AIM.models || [];
  return `<span class="empty" style="margin-right:4px">pin per task</span>` + tasks.map(t=>{
    const cur = String((c.ai_tasks||{})[t.id] || '');
    const known = rows.some(m=>m.id===cur);
    const opts = rows.map(m=>`<option value="${esc(m.id)}" ${m.id===cur?'selected':''}>${esc(m.id)}${m.thinking?' · thinks':''}</option>`).join('');
    return `<label class="empty" title="Pin this task to one model. A pin always wins over the auto toggle; leave it on the first option to inherit the configured/auto choice.">${esc(t.label)}
      <select onchange="chgTask('${esc(t.id)}',this.value)">
        <option value="" ${!cur?'selected':''}>${c.ai_auto?'auto (global)':'configured model'}</option>
        ${c.ai_local?`<option value="auto" ${cur==='auto'?'selected':''}>best installed fit</option>`:''}
        ${cur && cur!=='auto' && !known?`<option value="${esc(cur)}" selected>${esc(cur)} (not listed)</option>`:''}
        ${opts}
      </select></label>`;
  }).join(' ');
}
function aiBlock(s){
  const c = s.config;
  const local = !!c.ai_local;
  const conn = local || (s.creds['AI_API_KEY']||{}).set;
  const prov = c.ai_provider || 'custom';
  return `<details><summary>🤖 AI moment ranking (optional) ${platChips('ai',{connected:conn,enabled:c.ai_enabled,missing:[]})}</summary>
    <div class="howto"><ol>${HOWTO.ai.map(x=>`<li>${x}</li>`).join('')}</ol></div>
    <div class="row">
      <label class="empty" title="Where the ranking call goes. Local runs Ollama on this machine — no account, no key, nothing leaves the computer, but a big source takes longer to rank.">provider
        <select onchange="chg('ai_provider',this.value)">${AIPROV.map(([v,l])=>`<option value="${v}" ${prov===v?'selected':''}>${l}</option>`).join('')}</select></label>
      <label class="empty" title="Pick from what the endpoint actually serves — a local Ollama lists the models installed on this machine (even when its server is stopped), a cloud provider lists what your key can reach.">model
        ${aiModelPick(c)}
        <button class="icon" id="aitest" onclick="testModel()" title="send two throwaway lines to this model and time the answer — proves it works before a run depends on it">test</button>
        <button class="icon" onclick="compareModels('rank')" title="run a fixed ranking prompt on every installed model">cmp rank</button>
        <button class="icon" onclick="compareModels('copy')" title="write one fixed clip's copy with every installed model">cmp copy</button>
        <button class="icon" onclick="compareModels('edit')" title="make one fixed edit plan with every installed model">cmp edit</button>
        <button class="icon" onclick="compareModels('trends')" title="pick topics from one fixed headline set with every installed model">cmp trends</button>
        <button class="icon" onclick="compareModels('translate')" title="translate one fixed piece of copy into Spanish with every installed model">cmp translate</button>
        <span class="msg" id="aimsg"></span></label>
      <label class="empty" title="Only needed for a custom endpoint; the preset providers fill this in.">endpoint
        <input style="width:230px" value="${esc(c.ai_base||'')}" placeholder="https://…/v1"
               onchange="chg('ai_base',this.value)"></label>
    </div>
    ${local ? '<div class="empty" style="margin-top:6px">Local model: no key needed. Install <b>Ollama</b> and pull any model (<code>ollama pull phi4-mini</code> ranks well); it serves http://127.0.0.1:11434/v1 by itself. auto-pick uses whichever models are installed.</div>'
            : AIF.map(f=>credField(s, f[0], f[1], f[2])).join('')}
    <div class="row" style="margin-top:10px">
      <label class="empty"><input type="checkbox" ${checkbox('ai_enabled', c.ai_enabled)} onchange="chg('ai_enabled',this.checked)"> let the model re-rank candidate moments</label>
      ${local ? `<label class="empty" title="Pick the best installed model for each task automatically: ranking skips thinking models and prefers one with enough context. Turn this off to use the model you choose above. Cloud endpoints keep the model you picked."><input type="checkbox" ${checkbox('ai_auto', c.ai_auto)} onchange="chg('ai_auto',this.checked)"> auto-pick for each task</label>` : ''}
      ${local ? `<label class="empty" title="After the moments are chosen, ask the local model to write a clearer caption and hook and drop filler sentences. Invalid answers leave the deterministic cut unchanged; it adds one model call per clip."><input type="checkbox" ${checkbox('ai_edit_enabled', c.ai_edit_enabled)} onchange="chg('ai_edit_enabled',this.checked)"> AI edit pass (caption/hook + trim filler)</label>` : ''}
      ${local ? `<label class="empty" title="Ask the local model for a clip-specific title, short description and hashtags. Highlights always have a transcript; short clips use theirs when captions are on. Invalid answers keep the existing caption; it adds one call per clip and is cached."><input type="checkbox" ${checkbox('ai_copy_enabled', c.ai_copy_enabled)} onchange="chg('ai_copy_enabled',this.checked)"> AI post copy (title/description/hashtags)</label>` : ''}
      ${local ? `<label class="empty" title="Two variants are generated and assigned per platform, so one clip can test both titles. Results appear under copy A/B after Collect results.">A/B copy <select onchange="chg('copy_variants',Number(this.value))">${[1,2].map(n=>`<option value="${n}" ${Number(c.ai_copy_variants||1)===n?'selected':''}>${n}</option>`).join('')}</select></label>` : ''}
      <label class="empty" title="Optional: translate generated title/description into this language at posting. Hashtags stay as written. On-screen captions remain in the source language.">translate copy to <input style="width:110px" placeholder="e.g. Spanish" value="${esc(c.ai_translate_to||'')}" onchange="chg('translate_to',this.value)"></label>
      ${local ? '' : saveBtns('ai')}
    </div>
    <div class="row" style="margin-top:6px">${aiTaskPins(c)}</div>
    <div class="row" style="margin-top:6px">${aiCacheLine()}</div>
  </details>`;
}
function aiCacheLine(){
  if(!AIM) return '<span class="empty">AI cache: checking…</span>';
  const cc = AIM.cache || {};
  const n = Number(cc.entries || 0);
  if(!n) return '<span class="empty" title="Successful ranking, edit and copy answers are cached here; failed answers are not.">AI cache empty</span>';
  const kb = Math.max(1, Math.round(Number(cc.bytes || 0) / 1024));
  return `<span class="empty" title="Successful AI answers, keyed by task, endpoint, model and inputs. Clearing makes the next run ask the model again.">AI cache: ${n} answer${n===1?'':'s'} · ${kb} KB</span>
    <button class="icon" onclick="clearAiCache()" title="Delete every cached AI answer">clear</button>`;
}
 function checkbox(k, serverVal){ return ((k in checkDraft) ? checkDraft[k] : !!serverVal) ? 'checked':''; }
// don't re-render the setup card while a field is being typed into, or the
// half-typed value (and the open <details>) disappears under the user
function setupBusy(){
  const el = document.activeElement;
  const busy = node => !!(el && node && node.contains(el) &&
    ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName));
  return busy(document.getElementById('plat-rows')) || busy(document.getElementById('ai-block'));
}
function keepOpen(el){
  const state = Array.from(el.querySelectorAll('details')).map(d=>d.open);
  return () => el.querySelectorAll('details').forEach((d,i)=>{ if(state[i] !== undefined) d.open = state[i]; });
}
function capsRow(s){
  const parts = [];
  ['tiktok','youtube','instagram','facebook'].forEach(k=>{
    if(!s.platforms[k].enabled) return;
    (s.platforms[k].accounts||[]).forEach(a=>{
      if(!a.enabled) return;
      parts.push(`${PLLBL[k]} · ${a.label} ${a.posted_today}/${a.max_per_day||'∞'}`);
    });
  });
  return parts.length ? parts.join(' &middot; ') : '<span class="empty">none enabled</span>';
}
function renderMaster(s){
  const on = s.system_on !== false;
  const btn = document.getElementById('master');
  if(!btn) return;
  btn.classList.toggle('on', on);
  btn.title = on
    ? 'Everything is live. Press to stop scheduled runs and automatic publishing.'
    : 'System is OFF: no scheduled pipeline runs and no publishing. Press to turn it back on.';
  const label = document.getElementById('master-txt');
  if(label) label.textContent = on ? 'system on' : 'system off';
  ['b-once', 'b-post'].forEach(id=>{
    const b = document.getElementById(id);
    if(!b) return;
    b.disabled = !on;
    b.title = on ? '' : 'System is OFF — turn it on (top right) to run or post';
  });
}
function chgModel(v){
  const msg = document.getElementById('aimsg');
  if(msg) msg.textContent = '';   // an old model's result must not label a new pick
  chg('ai_model', v);
}
async function testModel(){
  const msg = document.getElementById('aimsg');
  const btn = document.getElementById('aitest');
  if(msg) msg.textContent = 'asking the model (a local one can take a few seconds to load)…';
  if(btn) btn.disabled = true;
  try{
    const r = await post('/api/ai/test', {});
    if(msg) msg.innerHTML = r.ok
      ? `<span class="ok">✔ ${esc(r.model)}${r.auto?' (auto-picked)':''} answered in ${r.seconds}s — scores ${r.scores.join(', ')}</span>`
      : `<span class="err">${esc(r.error || 'no answer')}</span>`;
  }catch(e){
    if(msg) msg.innerHTML = `<span class="err">${esc(String(e))}</span>`;
  }finally{
    if(btn) btn.disabled = false;
  }
}
async function clearAiCache(){
  if(!confirm('Delete every cached AI answer? The next run will ask the model again.')) return;
  const r = await post('/api/ai/cache/clear', {});
  if(r.error){ alert(r.error); return; }
  await loadAIModels();
}
async function compareModels(task){
  const msg = document.getElementById('aimsg');
  if(msg) msg.textContent = `comparing models on ${task} — a local one can take minutes…`;
  try{
    const r = await post('/api/ai/compare', {task});
    if(msg) msg.innerHTML = r.error ? `<span class="err">${esc(r.error)}</span>`
      : (r.models||[]).map(m=>`<span class="chip ${m.ok?'return':'warn'}" title="${esc(m.error||'')}">${esc(m.model)} · ${m.seconds}s${task==='copy'&&m.title?' · '+esc(m.title):''}${task==='edit'&&m.keep?' · keep '+m.keep.length:''}${task==='trends'&&m.topics?' · '+esc(m.topics.join(', ')):''}${task==='translate'&&m.title?' · '+esc(m.title):''}</span>`).join(' ') || '<span class="err">no model answered</span>';
  }catch(e){ if(msg) msg.innerHTML = `<span class="err">${esc(String(e))}</span>`; }
}
async function toggleSystem(){
  const btn = document.getElementById('master');
  const on = !(btn && btn.classList.contains('on'));
  if(btn) btn.disabled = true;
  const r = await post('/api/system', {enabled: on});
  if(btn) btn.disabled = false;
  if(r.error) alert(r.error);
  refresh();
}
function renderSetup(s, c){
  const keys = ['tiktok','youtube','instagram','facebook'];
  const on = keys.filter(k=>s.platforms[k].enabled).length;
  const ready = keys.reduce((n,k)=>n + (s.platforms[k].accounts||[]).filter(a=>a.ready).length, 0);
  document.getElementById('setup-sum').textContent =
    `${ready} account${ready===1?'':'s'} ready · ${on}/4 platforms in pipeline`;
  // banner: now = new Date(); not needed here
  renderBanner(s);
  const sp = s.secret_paths || {};
  secretPaths = sp;
  const spEl = document.getElementById('secret-paths');
  if(spEl) spEl.innerHTML = sp.credentials
    ? `Credentials are stored at <span class="mono">${esc(sp.credentials)}</span> · accounts <span class="mono">${esc(sp.accounts||'')}</span> · Google client <span class="mono">${esc(sp.client_secret||'')}</span>
       <button class="icon" id="copy-secret-paths" onclick="copySecretPaths()" title="copy these file paths">${esc(secretCopyMsg||'📋 copy')}</button>
       <button class="icon" onclick="openFolder('secrets')" title="open the secrets folder in your file manager">📂 open</button>`
    : '';
  const sig = JSON.stringify([s.creds, s.platforms]);
  if(sig !== credsSig && !setupBusy()){
    credsSig = sig;
    const rows = document.getElementById('plat-rows');
    const restore = keepOpen(rows);
    rows.innerHTML =
      ['tiktok','instagram','facebook'].map(k=>platBlock(s,k)).join('') + ytBlock(s);
    restore();
    document.getElementById('stock-block').innerHTML = stockBlock(s);
  }
  // AIM loads after first paint, and clearing the cache changes only its stats.
  // Give the AI card its own signature so those updates do not require a
  // credential change, while keeping an open card and its focused field intact.
  const aiNow = JSON.stringify([
    c.ai_enabled, c.ai_model, c.ai_base, c.ai_provider, c.ai_local, c.ai_auto,
    c.ai_edit_enabled, c.ai_copy_enabled, c.ai_tasks || {},
    AIM ? [AIM.models, AIM.auto, AIM.error, AIM.note, AIM.auto_note, AIM.cache] : null
  ]);
  if(aiNow !== aiSig && !setupBusy()){
    aiSig = aiNow;
    const aiEl = document.getElementById('ai-block');
    const restore = keepOpen(aiEl);
    aiEl.innerHTML = aiBlock(s);
    restore();
  }
  const sig2 = JSON.stringify([c.watermark, s.max_per_day, c.clips_per_run, c.mode, c.mode_fallback, c.review_minutes, c.youtube_privacy, c.discover, c.stock_enabled, c.subs_enabled, c.karaoke, c.hook.enabled, c.spacing_minutes, c.max_per_run, c.quality, c.alerts_webhook, c.motion_enabled, c.scene_enabled, c.whisper_model, c.whisper_by_genre, c.ai_enabled, c.ai_model, c.ai_base, c.ai_provider, c.ai_local,
                         c.ai_auto, c.ai_edit_enabled, c.ai_copy_enabled, c.ai_copy_variants, c.ai_translate_to, JSON.stringify(c.ai_tasks||{}),
                         AIM ? ((AIM.models||[]).map(m=>m.id).join('|') + (AIM.error||'') + JSON.stringify(AIM.auto||{})) : '']);
  if(sig2 !== settingsSig){
    settingsSig = sig2;
    document.getElementById('settings-row').innerHTML = `
      <label class="empty">watermark <input style="width:130px" value="${esc(dv('set_watermark')===''?(c.watermark||''):dv('set_watermark'))}" oninput="drafts['set_watermark']=this.value"></label>
      <label class="empty">posts/day cap <input style="width:64px" type="number" min="0" max="100" value="${dv('set_maxpd')===''?s.max_per_day:dv('set_maxpd')}" oninput="drafts['set_maxpd']=this.value"></label>
      <label class="empty">clips/run <input style="width:58px" type="number" min="1" max="10" value="${dv('set_cpr')===''?c.clips_per_run:dv('set_cpr')}" oninput="drafts['set_cpr']=this.value"></label>
      <label class="empty">min gap <input style="width:64px" type="number" min="0" max="1440" value="${dv('set_spacing')===''?c.spacing_minutes:dv('set_spacing')}" oninput="drafts['set_spacing']=this.value"></label>
      <label class="empty">max/run <input style="width:58px" type="number" min="0" max="20" value="${dv('set_maxrun')===''?c.max_per_run:dv('set_maxrun')}" oninput="drafts['set_maxrun']=this.value"></label>
      <label class="empty" title="manual = nothing posts until you hit ✅ on a clip (recommended while an account is new) · auto = the pipeline posts on its own, but every clip must pass the quality gate first">publishing <select onchange="chg('mode',this.value)">${['manual','auto'].map(m=>`<option value="${m}" ${((('mode' in checkDraft) ? checkDraft['mode'] : c.mode)===m)?'selected':''}>${m==='manual'?'manual (you press ✅)':'automatic'}</option>`).join('')}</select></label>
      <label class="empty"><input type="checkbox" ${checkbox('hook_enabled', c.hook.enabled)} onchange="chg('hook_enabled',this.checked)"> hook voice</label>
      <label class="empty"><input type="checkbox" ${checkbox('subs_enabled', c.subs_enabled)} onchange="chg('subs_enabled',this.checked)"> captions</label>
      <label class="empty"><input type="checkbox" ${checkbox('karaoke_enabled', c.karaoke)} onchange="chg('karaoke_enabled',this.checked)"> karaoke</label>
      <label class="empty" title="Start and end each clip on a shot change instead of mid-shot (edges only move outward, so no word is lost)."><input type="checkbox" ${checkbox('scene_enabled', c.scene_enabled)} onchange="chg('scene_enabled',this.checked)"> cut on shots</label>
      <label class="empty" title="Prefer windows where the picture moves, not only where the words land. Costs one extra decode per source."><input type="checkbox" ${checkbox('motion_enabled', c.motion_enabled)} onchange="chg('motion_enabled',this.checked)"> motion picks</label>
      <label class="empty" title="Whisper model used to find the words the clips are cut from. Bigger hears a laugh track and music far better, but runs slower (roughly 2x realtime at base, much slower at small on 4 cores). The transcript is cached, so a re-run costs nothing.">transcripts <select onchange="chg('whisper_model',this.value)">${ASRMODELS.map(m=>`<option value="${m}" ${(c.whisper_model||'base')===m?'selected':''}>${m}</option>`).join('')}</select></label>
      ${wgenreBlock(c)}
      <label class="empty" title="Automatic mode only: how long a fresh clip waits before it posts itself, so you can veto it. 0 = no review window, post as soon as the gate passes.">review min <input style="width:56px" type="number" min="0" max="1440" value="${dv('set_review')===''?c.review_minutes:dv('set_review')}" oninput="drafts['set_review']=this.value"></label>
      <label class="empty" title="YouTube upload visibility. 'private' = a draft only you can see: an automatic run uploads it, you publish it by hand in Studio.">yt <select onchange="chg('youtube_privacy',this.value)">${['public','unlisted','private'].map(p=>`<option value="${p}" ${(c.youtube_privacy||'public')===p?'selected':''}>${p}</option>`).join('')}</select></label>
      <label class="empty" title="Find footage by itself each run: searches the genres below and accepts only Creative Commons / public-domain videos, credited in the caption. Leave it off if you only want the sources you listed."><input type="checkbox" ${checkbox('discover', c.discover)} onchange="chg('discover',this.checked)"> self-source</label>
      <label class="empty" title="Blocks silent, black, duplicate or blocklisted clips before they publish (override per clip in the queue)"><input type="checkbox" ${checkbox('quality_enabled', c.quality)} onchange="chg('quality_enabled',this.checked)"> quality gate</label>
      <label class="empty" title="Where failures and stalled runs are reported: any endpoint that takes a JSON body (Discord/Slack get {text}), or an ntfy topic like https://ntfy.sh/clipforge-yourname — no account or key needed, subscribe to that topic in the ntfy app">alerts <input style="width:240px" placeholder="https://ntfy.sh/your-topic" value="${esc(dv('set_alerts')===''?(c.alerts_webhook||''):dv('set_alerts'))}" oninput="drafts['set_alerts']=this.value"></label>
      <button class="ghost" onclick="testAlert()">send test</button>`;
  }
  syncSources(s);
}
// A laugh track, a crowd or a score buries the words, so those genres can
// spend a bigger model while clean speech keeps the cheap one.
function wgenreBlock(c){
  const by = c.whisper_by_genre || {};
  const set = Object.keys(by).length;
  const dflt = c.whisper_model || 'base';
  return `<details class="empty" title="Pick a bigger model only for the genres where the mix is loud — those download and run slower, but hear the jokes.">
    <summary>per-genre${set ? ` (${Object.entries(by).map(([g,m])=>g+'→'+m).join(', ')})` : ''}</summary>
    <div class="howto">Genres left on <b>${esc(dflt)}</b> cost nothing extra. A bigger model is only worth it where something other than speech is loud.</div>
    ${WGENRES.map(g=>`<label class="empty" style="display:inline-block;margin:0 10px 6px 0">${g}
      <select onchange="chgGenre('${g}',this.value)">
        <option value="" ${by[g]?'':'selected'}>default (${esc(dflt)})</option>
        ${ASRMODELS.map(m=>`<option value="${m}" ${by[g]===m?'selected':''}>${m}</option>`).join('')}
      </select></label>`).join('')}
  </details>`;
}
let impactSig = null;
function renderImpact(im){
  const runs = im.runs || [], trend = im.trend || [], sources = im.sources || [];
  const cached = im.asr_cached || 0;
  const sum = document.getElementById('impact-sum');
  if(sum) sum.textContent = cached
    ? `${cached} transcript${cached===1?'':'s'} cached` : 'no transcript cached yet';
  const el = document.getElementById('impact');
  if(!el) return;
  const busy = !!im.transcribing;
  const sig = JSON.stringify([runs, trend, cached, sources, busy]);
  if(sig === impactSig) return;   // a 5 s refresh must not reset the picker mid-choice
  impactSig = sig;
  let html = impactTrend(trend);
  if(!runs.length){
    html += `<div class="empty">Nothing yet — the first run records how many moments the model reordered and whether the transcript came from the cache. Each run costs a line here, not a re-read of the log.</div>`;
  } else {
    html += `<table><tr><th>When</th><th>Source</th><th>Transcript</th><th>Ranking</th></tr>
      ${runs.map(r=>{
        const a = r.asr || {}, ai = r.ai;
        const asr = `<b>${esc(a.model||'?')}</b> · ${a.cached?'cached':'new'} · ${a.lines||0} lines`;
        const rank = ai
          ? `<b>${esc(ai.model)}</b> · ${ai.moved} of ${ai.scored} moved${ai.new_best>1?` · <span class="chip">new best (was #${ai.new_best})</span>`:''}`
          : '<span class="empty">heuristics only (AI off or no answer)</span>';
        return `<tr><td class="mono">${esc((r.at||'').replace('T',' '))}</td>
          <td>${esc(r.source||'')}${r.genre&&r.genre!=='auto'?` <span class="empty">${esc(r.genre)}</span>`:''}</td>
          <td>${asr}</td><td>${rank}</td></tr>`;
      }).join('')}</table>
      <div class="empty">“Moved” counts candidate moments whose position the model changed. A high number means the words beat the heuristics; zero means it agreed with them.</div>`;
  }
  html += `<div class="empty" style="margin-top:10px;display:flex;gap:6px;align-items:center;flex-wrap:wrap">
    <span title="Re-hear one downloaded source with another transcript model. The new transcript replaces the cached one, so the next run uses it without paying again.">re-transcribe</span>`;
  if(sources.length){
    html += `<select id="rt-src" ${busy?'disabled':''} title="downloaded sources on this machine">${sources.map(s=>
        `<option value="${esc(s.name)}" data-genre="${esc(s.genre||'auto')}">${esc(s.name)}${s.genre&&s.genre!=='auto'?' · '+esc(s.genre):''}</option>`).join('')}</select>
      <select id="rt-model" ${busy?'disabled':''} title="the model to re-hear it with; the genre's model is used when left alone">
        <option value="">genre's model</option>${ASRMODELS.map(m=>`<option value="${m}">${m}</option>`).join('')}</select>
      <button class="icon" onclick="retranscribe()" ${busy?'disabled':''}>re-transcribe</button>
      <span id="rtmsg">${busy ? '<span class="ok">re-transcribing…</span> <a href="/logs/transcribe.log" target="_blank">watch log</a>' : ''}</span>`;
  } else {
    html += `<span class="empty">no downloaded source yet — run the pipeline once so one lands in data/raw</span>`;
  }
  el.innerHTML = html + `</div>`;
}
function impactTrend(trend){
  const pts = (trend||[]).filter(t=>t && t.scored > 0);
  if(pts.length < 2) return '';
  const avg = pts.reduce((s,t)=>s + (t.moved/t.scored), 0) / pts.length;
  const w = 7, gap = 3, h = 34;
  const bars = pts.map((t,i)=>{
    const bh = Math.max(2, Math.round((t.moved/t.scored) * h));
    const label = `${t.at||''} · ${t.source||'source'} · ${t.moved}/${t.scored} moved · ${t.cached?'cached':'new'} ${t.model||'transcript'}`;
    return `<rect x="${i*(w+gap)}" y="${h-bh}" width="${w}" height="${bh}" rx="1.5" fill="currentColor" opacity="${t.cached?'.35':'.8'}"><title>${esc(label)}</title></rect>`;
  }).join('');
  return `<div class="empty" style="margin-bottom:2px">Ranking trend — ${pts.length} runs, ${Math.round(avg*100)}% of moments reordered on average · solid = new transcript, faint = cached</div>
    <svg width="${pts.length*(w+gap)-gap}" height="${h+2}" role="img" aria-label="moments reordered per run" style="display:block;margin:2px 0 8px">${bars}</svg>`;
}
async function retranscribe(){
  const s = document.getElementById('rt-src'), m = document.getElementById('rt-model');
  const msg = document.getElementById('rtmsg');
  if(!s || !s.value){ if(msg) msg.textContent = 'pick a source first'; return; }
  if(msg) msg.textContent = 'starting…';
  try{
    const genre = (s.options[s.selectedIndex].dataset.genre || 'auto');
    const r = await (await fetch('/api/retranscribe', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({source: s.value, model: (m&&m.value)||'', genre})})).json();
    if(msg) msg.innerHTML = r.started
      ? `<span class="ok">✔ re-transcribing ${esc(r.source)} (${esc(r.model)})</span> — <a href="/logs/transcribe.log" target="_blank">watch log</a>`
      : `<span class="err">${esc(r.error||'failed to start')}</span>`;
  }catch(e){ if(msg) msg.innerHTML = `<span class="err">${esc(String(e))}</span>`; }
  setTimeout(refresh, 2000);
}
function renderBanner(s){
  const keys = ['tiktok','youtube','instagram','facebook'];
  const anyOn = keys.some(k=>s.platforms[k].enabled);
  const conn = keys.filter(k=>s.platforms[k].connected);
  const sources = (s.config.whitelist||[]).length;
  let msg = '';
  if(s.system_on === false) msg = '⏸ <b>System is OFF</b> — no scheduled pipeline runs and no publishing. The switch at the top right turns it back on.';
  else if(!anyOn) msg = conn.length
    ? `✅ ${conn.map(k=>PLLBL[k]).join(', ')} connected — flip <b>include in pipeline runs</b> on for at least one platform below, then press <b>Run once now</b>. Nothing posts until a platform is switched on.`
    : '🚀 <b>Three-step setup:</b> ① connect an account below · ② add at least one <b>source</b> that lets you clip it · ③ press <b>Run once now</b>. Nothing posts until a platform is switched on below.';
  else if(!sources) msg = 'Almost there — add a clip-friendly source below (a channel that allows clipping), then hit <b>Run once now</b>.';
  else {
    const notReady = ['tiktok','youtube','instagram','facebook'].filter(k=>s.platforms[k].enabled && !s.platforms[k].ready);
    if(notReady.length) msg = 'Enabled but missing credentials: <b>' + notReady.map(k=>PLLBL[k]).join(', ') + '</b> — finish the fields below or turn those off.';
  }
  document.getElementById('setup-banner').innerHTML = msg ? `<div class="callout">${msg}</div>` : '';
}

// -------- handlers --------
async function chg(k, val){
  checkDraft[k] = val;
  const r = await saveConfig({[k]: val});
  if(r.error) alert(r.error);
  delete checkDraft[k];
  if(k === 'ai_provider' || k === 'ai_base'){   // a different endpoint has different models
    AIM = null;
    loadAIModels();
    return;
  }
  refresh();
}
async function chgTask(task, val){
  const r = await saveConfig({ai_tasks: {[task]: val}});
  if(r.error) alert(r.error);
  refresh();
}
async function chgGenre(g, val){
  const r = await saveConfig({whisper_genre: {[g]: val}});
  if(r.error) alert(r.error);
  refresh();
}
async function chgPlat(key, val){
  platOn[key] = val;
  const r = await saveConfig({platforms: {[key]: val}});
  if(r.error) alert(r.error);
  delete platOn[key];
  refresh();
}
async function saveConfig(body){
  try{ return await post('/api/setup/config', body); }
  catch(e){ return {error: String(e)}; }
}
async function savePlatform(key){
  const fields = (CREDF[key] || (key === 'ai' ? AIF : STOCKF)).map(f=>f[0]);  // stock/ai use their own lists
  const values = {};
  fields.forEach(n=>{ if(dv(n)!=='') values[n] = dv(n); });
  setMsg(key, 'saving…');
  const r = await post('/api/setup/creds', {values});
  if(r.saved){ setMsg(key, 'saved ✓ hit Validate, then toggle “include in pipeline runs”', 'ok'); fields.forEach(n=>delete drafts[n]); }
  else setMsg(key, esc(r.error||'save failed'), 'err');
  refresh();
}
async function saveYtSecret(){
  const val = (dv('_ytsecret')||'').trim();
  const ta = document.getElementById('yt-secret');
  const already = !!(ta && ta.dataset.saved === '1');
  if(val===''){
    // Clicking Save on the intentionally-empty box is not an error: the
    // placeholder already says the file is saved. Only a first-time save needs one.
    if(already) setAcctMsg('youtube', 'ytsecret',
      'client_secret already saved ✓ — paste the JSON only when replacing it', 'ok');
    else setAcctMsg('youtube', 'ytsecret', 'paste the client_secret.json contents first', 'err');
    return;
  }
  const btn = [...document.querySelectorAll('button')].find(b=>b.getAttribute('onclick')==='saveYtSecret()');
  if(btn) btn.disabled = true;  // a slow write must not queue up twice
  setAcctMsg('youtube', 'ytsecret', 'saving…');
  try{
    const r = await post('/api/setup/creds', {values: {GOOGLE_CLIENT_SECRETS_DATA: val}});
    if(r.saved && r.verified !== false){
      delete drafts['_ytsecret'];
      const box = document.getElementById('yt-secret'); if(box) box.value = '';
      setAcctMsg('youtube', 'ytsecret', 'client_secret saved ✓ now open an account below and click <b>Connect this channel</b>', 'ok');
      await refresh();  // pick up the new “already saved” state immediately
    } else {
      setAcctMsg('youtube', 'ytsecret', esc(r.error||'save failed — the server did not confirm it'), 'err');
      refresh();
    }
  }catch(e){ setAcctMsg('youtube', 'ytsecret', esc(String(e)), 'err'); }
  if(btn) btn.disabled = false;
}
async function ytForgetSecret(){
  if(!confirm('Delete the saved client_secret.json? You will have to paste it again before connecting a channel.')) return;
  setAcctMsg('youtube', 'ytsecret', 'removing…');
  try{
    const r = await post('/api/setup/creds', {clear: ['GOOGLE_CLIENT_SECRETS_DATA']});
    delete drafts['_ytsecret'];
    setAcctMsg('youtube', 'ytsecret', r.saved ? 'saved client removed — paste a new client_secret.json'
                                              : esc(r.error||'could not remove it'), r.saved?'ok':'err');
    await refresh();
  }catch(e){ setAcctMsg('youtube', 'ytsecret', esc(String(e)), 'err'); }
}
async function writeClipboard(text){
  let ok = false;
  // execCommand first: the desktop window's WebKit supports it without a
  // clipboard permission prompt. The Clipboard API is the fallback.
  const ta = document.createElement('textarea');
  ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
  document.body.appendChild(ta); ta.select();
  try{ ok = document.execCommand('copy'); }catch(e){ ok = false; }
  ta.remove();
  if(!ok && navigator.clipboard && navigator.clipboard.writeText){
    try{
      await Promise.race([
        navigator.clipboard.writeText(text),
        new Promise((_, reject)=>setTimeout(()=>reject(new Error('clipboard timeout')), 1200))
      ]);
      ok = true;
    }catch(e){ ok = false; }
  }
  return ok;
}
async function copyPaths(kind, btnId){
  const p = kind === 'data' ? (dataPaths||{}) : (secretPaths||{});
  const pairs = kind === 'data'
    ? [['queue', p.state], ['media', p.out], ['data', p.data]]
    : [['credentials', p.credentials], ['accounts', p.accounts], ['client_secret', p.client_secret]];
  const text = pairs.map(([k,v])=>`${k}: ${v||''}`).join('\\n');
  const ok = await writeClipboard(text);
  if(kind === 'data') dataCopyMsg = ok ? '✓ copied' : 'copy failed';
  else secretCopyMsg = ok ? '✓ copied' : 'copy failed';
  const btn = document.getElementById(btnId);
  if(btn) btn.textContent = kind === 'data' ? dataCopyMsg : secretCopyMsg;
  setTimeout(()=>{
    if(kind === 'data') dataCopyMsg = ''; else secretCopyMsg = '';
    const b = document.getElementById(btnId); if(b) b.textContent = '📋 copy';
  }, 1600);
}
async function copySecretPaths(){ await copyPaths('secret', 'copy-secret-paths'); }
async function copyDataPaths(){ await copyPaths('data', 'copy-data-paths'); }
async function openFolder(which){
  try{
    const r = await post('/api/open', {which});
    if(!r.opened) alert(r.error || 'could not open the folder');
  }catch(e){ alert(String(e)); }
}
async function ytConnect(id, force){
  const who = id || 'default';
  setAcctMsg('youtube', who, force ? 'opening Google authorization to renew this token…' : 'opening Google authorization…');
  const r = await post('/api/setup/youtube/connect', Object.assign(id ? {account:id} : {}, force ? {reauthorize:true} : {}));
  if(r.started) setAcctMsg('youtube', who, `browser window should open — pick that channel — <a href="${r.log}" target="_blank">auth log</a>`, 'ok');
  else setAcctMsg('youtube', who, esc(r.error||'failed'), 'err');
  refresh();
}
// -------- multi-account management --------
async function connectAcct(key, id){
  setAcctMsg(key, id, 'opening the sign-in page…');
  try{
    const r = await post('/api/setup/connect', {platform:key, account:id});
    if(r.started) setAcctMsg(key, id, `browser opening — approve there and this account fills itself in · <a href="${r.log}" target="_blank">auth log</a>`, 'ok');
    else setAcctMsg(key, id, esc(r.error||'could not start'), 'err');
  }catch(e){ setAcctMsg(key, id, esc(String(e)), 'err'); }
  refresh();
}
async function addAcct(key){
  const label = prompt(`Name this ${PLLBL[key]} account (e.g. "Main", "Sports clips")`);
  if(label === null) return;
  const r = await post('/api/accounts/add', {platform:key, label});
  if(!r.ok) alert(r.error || 'could not add the account');
  refresh();
}
async function delAcct(key, id){
  if(!confirm('Remove this account and its saved credentials? Clips it already posted stay in your history.')) return;
  const r = await post('/api/accounts/delete', {platform:key, id});
  if(!r.ok) alert(r.error || 'could not remove it');
  refresh();
}
async function acctSet(key, id, fields){
  const r = await post('/api/accounts/update', {platform:key, id, ...fields});
  if(!r.ok) alert(r.error || 'could not save that');
  refresh();
}
async function saveAcct(key, id){
  const values = {};
  (CREDF[key]||[]).forEach(f=>{ const v = dv(adk(id, f[0])); if(v !== '') values[f[0]] = v; });
  if(!Object.keys(values).length){ setAcctMsg(key, id, 'type a value first', 'err'); return; }
  setAcctMsg(key, id, 'saving…');
  try{
    const r = await post('/api/accounts/creds', {platform:key, id, values});
    if(r.ok){
      setAcctMsg(key, id, r.missing.length ? 'saved ✓ still missing: ' + esc(r.missing.join(', ')) : 'saved ✓ ready to post',
                 r.missing.length ? '' : 'ok');
      (CREDF[key]||[]).forEach(f=>delete drafts[adk(id, f[0])]);
    } else setAcctMsg(key, id, esc(r.error||'failed'), 'err');
  }catch(e){ setAcctMsg(key, id, esc(String(e)), 'err'); }
  refresh();
}
async function acctAccepts(key, id, field, value){
  const a = ((lastState.platforms[key]||{}).accounts||[]).find(x=>x.id===id) || {};
  const accepts = Object.assign({}, a.accepts||{});
  const list = (value||'').split(',').map(s=>s.trim()).filter(Boolean);
  if(list.length) accepts[field] = list; else delete accepts[field];
  const r = await post('/api/accounts/update', {platform:key, id, accepts});
  if(!r.ok) alert(r.error || 'could not save the routing filter');
  refresh();
}
async function refreshAcct(key, id){
  setAcctMsg(key, id, 'refreshing…');
  try{
    const r = await post('/api/accounts/refresh', {platform:key, id});
    setAcctMsg(key, id, (r.ok?'✓ ':'✗ ') + esc(r.msg||''), r.ok?'ok':'err');
  }catch(e){ setAcctMsg(key, id, esc(String(e)), 'err'); }
  refresh();
}
async function saveAppKeys(names, psk){
  const values = {};
  const id = (names||[])[0] || 'appkeys';
  (names||[]).forEach(n=>{ if(dv(n)!=='') values[n]=dv(n); });
  if(!Object.keys(values).length){ setAcctMsg(psk, id, 'type the keys first', 'err'); return; }
  try{
    const r = await post('/api/setup/creds', {values});
    if(r.saved){ setAcctMsg(psk, id, 'app keys saved ✓ tokens can now renew themselves', 'ok');
      Object.keys(values).forEach(n=>delete drafts[n]); }
    else setAcctMsg(psk, id, esc(r.error||'save failed'), 'err');
  }catch(e){ setAcctMsg(psk, id, esc(String(e)), 'err'); }
  refresh();
}
async function validateAcct(key, id){
  setAcctMsg(key, id, 'checking…');
  try{
    const r = await post('/api/setup/validate', {platform:key, account:id});
    setAcctMsg(key, id, esc(r.msg||'') + (r.ok===true?' ✓':''), r.ok===true?'ok':(r.ok===false?'err':''));
  }catch(e){ setAcctMsg(key, id, esc(String(e)), 'err'); }
  refresh();
}
async function validatePlat(key){
  setMsg(key, 'checking…');
  try{
    const r = await post('/api/setup/validate', {platform: key});
    setMsg(key, esc(r.msg||'') + (r.ok===true?' ✓':''), r.ok===true?'ok':(r.ok===false?'err':''));
  }catch(e){ setMsg(key, esc(String(e)), 'err'); }
  refresh();
}
async function forgetCred(name){
  await post('/api/setup/creds', {clear: [name]});
  delete drafts[name]; refresh();
}
async function testAlert(){
  const m = document.getElementById('cfgmsg');
  m.textContent = 'sending…';
  try{
    // the test posts to the *saved* webhook, so a URL typed but not yet saved
    // would silently test the old one (or nothing) — save the draft first
    if(dv('set_alerts') !== ''){
      const sv = await saveConfig({alerts_webhook: dv('set_alerts')});
      if(sv.error){ m.innerHTML = '<span class="err">'+esc(sv.error)+'</span>'; return; }
      delete drafts['set_alerts'];
      await refresh();
      m.textContent = 'sending…';
    }
    const r = await post('/api/alerts/test', {});
    m.innerHTML = r.sent ? '<span class="ok">sent — check your phone ✓</span>'
                         : '<span class="err">'+esc(r.error||'not sent — save a webhook first')+'</span>';
  }catch(e){ m.innerHTML = '<span class="err">'+esc(String(e))+'</span>'; }
}
async function saveSettings(){
  const m = document.getElementById('cfgmsg');
  const body = {};
  const txt = [['set_watermark','watermark'],['set_maxpd','max_per_day'],['set_cpr','clips_per_run'],
               ['set_spacing','spacing_minutes'],['set_maxrun','max_per_run'],['set_alerts','alerts_webhook'],
               ['set_review','review_minutes']];
  txt.forEach(([d,k])=>{ if(dv(d)!==''){ body[k] = (d==='set_watermark'||d==='set_alerts')?dv(d):Number(dv(d)); delete drafts[d]; } });
  m.textContent = 'saving…';
  const r = await saveConfig(body);
  if(r.saved) m.innerHTML = '<span class="ok">saved ✓</span>';
  else m.innerHTML = '<span class="err">'+esc(r.error||'save failed')+'</span>';
  refresh();
}
const GENRES = ['auto','movie','series','ted','sitcom','action','comedy','sports','news','celebrity'];
const CTYPES = ['clip','promo','recap','full','episode'];
const PICKS = ['latest','random'];
function srcKey(u){ return String(u||'').trim().toLowerCase().replace(/\\s+/g,' '); }
function normEntry(w){
  return typeof w==='string'
    ? {url:w.trim(), genre:'auto', content_type:'clip', series:'', source_name:'', pick:'latest', full_episode:false, every:0, routes:[]}
    : {url:(w.url||'').trim(), genre:w.genre||'auto',
       content_type:w.content_type||((w.full_episode)?'full':'clip'),
       series:w.series||'', source_name:w.source_name||'', pick:w.pick||'latest',
       full_episode:!!w.full_episode, every:+w.every||0,
       routes:routeList(w)};
}
function routeList(w){
  if(Array.isArray(w.routes)) return w.routes.map(x=>({platform:(x&&x.platform)||'',account:(x&&x.account)||''})).filter(x=>x.platform);
  if(w.routes && typeof w.routes==='object')
    return Object.entries(w.routes).map(([platform,account])=>({platform,account:account||''})).filter(x=>x.platform);
  return w.platform ? [{platform:w.platform,account:w.account||''}] : [];
}
const PLATNAMES={youtube:'YouTube',tiktok:'TikTok',instagram:'Instagram',facebook:'Facebook'};
function siteOptions(sel){
  const ps=(lastState&&lastState.platforms)||{};
  return Object.entries(ps).map(([k,p])=>`<option value="${esc(k)}" ${sel===k?'selected':''}>${esc(p.label||PLATNAMES[k]||k)}${p.enabled?'':' (off)'}</option>`).join('');
}
function accountOptions(site, sel){
  if(!site) return '<option value="">auto</option>';
  const p=((lastState&&lastState.platforms)||{})[site];
  const rows=(p&&p.accounts)||[];
  const opts=rows.map(a=>`<option value="${esc(a.id)}" ${sel===a.id?'selected':''}>${esc(a.label||a.id)}${a.channel?' · '+esc(a.channel):''}${a.ready?'':' (not ready)'}</option>`).join('');
  const stale=(sel&&!rows.some(a=>a.id===sel))?`<option value="${esc(sel)}" selected>${esc(sel)} (missing)</option>`:'';
  return '<option value="">auto — best ready account</option>'+opts+stale;
}
function firstSite(){
  const ps=(lastState&&lastState.platforms)||{};
  return Object.keys(ps).find(k=>ps[k].enabled) || Object.keys(ps)[0] || 'youtube';
}
function srcAddRoute(i){
  const r=srcRows[i];
  r.routes=r.routes||[];
  const site=firstSite();
  if(r.routes.some(x=>x.platform===site)) return;
  r.routes.push({platform:site,account:''});
  srcDirty=true; renderSources();
}
function srcSetRoute(i,j,site){
  const r=srcRows[i];
  const rt=r.routes[j];
  rt.platform=site;
  const rows=(((lastState&&lastState.platforms)||{})[site]||{}).accounts||[];
  if(!rows.some(a=>a.id===rt.account)) rt.account='';
  // one destination per site: a clip carries a single posted flag per platform
  r.routes=r.routes.filter((x,k)=>k===j || x.platform!==site);
  srcDirty=true; renderSources();
}
function srcSetAccount(i,j,acct){ srcRows[i].routes[j].account=acct; srcDirty=true; }
function srcDelRoute(i,j){ srcRows[i].routes.splice(j,1); srcDirty=true; renderSources(); }
function renderRoutes(r,i){
  const list=r.routes||[];
  if(!list.length) return '<span class="empty">every enabled site · auto account</span>';
  return list.map((rt,j)=>`<span class="srcrouteline">
    <select onchange="srcSetRoute(${i},${j},this.value)" title="site/app for this destination">${siteOptions(rt.platform)}</select>
    <select onchange="srcSetAccount(${i},${j},this.value)" title="account for this destination">${accountOptions(rt.platform, rt.account||'')}</select>
    <button class="icon danger" onclick="srcDelRoute(${i},${j})" title="remove this destination">✕</button>
  </span>`).join('');
}
function syncSources(s){
  const sj = JSON.stringify(s.config.whitelist);
  if(srcRows===null || (!srcDirty && sj!==srcServerJson)){
    srcServerJson = sj;
    srcRows = (s.config.whitelist||[]).map(normEntry);
    renderSources();
  }
}
function renderSources(){
  const el = document.getElementById('sources');
  if(!srcRows.length){
    el.innerHTML = '<span class="empty">No sources yet. Add a channel that invites clipping, a studio/library playlist, or a single movie/episode URL (any yt-dlp link, or <b>ytsearch3:topic</b>).</span>';
    return;
  }
  el.innerHTML = `<div class="srcrow srcword"><span>URL (yt-dlp link or ytsearchN:query)</span><span>genre</span><span>format</span><span>series</span><span>library</span><span>pick</span><span>poll h</span><span></span></div>` +
    srcRows.map((r,i)=>`<div class="srcrow">
      <input placeholder="https://www.youtube.com/@Creator" value="${esc(r.url)}" oninput="srcRows[${i}].url=this.value;srcDirty=true">
      <select onchange="srcRows[${i}].genre=this.value;srcDirty=true" title="content genre — accounts can filter by it">${GENRES.map(g=>`<option ${r.genre===g?'selected':''}>${g}</option>`).join('')}</select>
      <select onchange="srcRows[${i}].content_type=this.value;srcDirty=true" title="clip = best moments · promo = coming-soon teaser · recap = montage · full = whole upload · episode = one episode">${CTYPES.map(c=>`<option ${r.content_type===c?'selected':''}>${c}</option>`).join('')}</select>
      <input placeholder="e.g. Season 2" value="${esc(r.series)}" oninput="srcRows[${i}].series=this.value;srcDirty=true" title="series label (accounts can target it)">
      <input placeholder="e.g. streamex" value="${esc(r.source_name)}" oninput="srcRows[${i}].source_name=this.value;srcDirty=true" title="library/studio this footage comes from — credited in captions">
      <select onchange="srcRows[${i}].pick=this.value;srcDirty=true" title="latest = newest upload (creator channels) · random = a different unseen video each run (back catalogues)">${PICKS.map(p=>`<option ${r.pick===p?'selected':''}>${p}</option>`).join('')}</select>
      <input type="number" min="0" step="1" value="${r.every||0}" oninput="srcRows[${i}].every=parseFloat(this.value)||0;srcDirty=true" title="min hours between polls of this source">
      <button class="icon danger" onclick="delSourceRow(${i})">✕</button>
    </div>
    <div class="srcroute">
      ↳ post to ${renderRoutes(r,i)}
      <button class="icon" onclick="srcAddRoute(${i})" title="add another destination site">＋ destination</button>
    </div>`).join('');
}
function addSourceRow(){ srcRows.push({url:'',genre:'auto',content_type:'clip',series:'',source_name:'',pick:'latest',full_episode:false,every:0,routes:[]}); srcDirty=true; renderSources(); }
function delSourceRow(i){ srcRows.splice(i,1); srcDirty=true; renderSources(); }
async function saveSources(){
  const m = document.getElementById('srcmsg');
  m.textContent = 'saving…';
  const r = await saveConfig({whitelist: srcRows});
  if(r.saved){ m.innerHTML = '<span class="ok">sources saved ✓</span>'; srcDirty=false; srcRows=null; if(lastState) syncSources(lastState); }
  else m.innerHTML = '<span class="err">'+esc(r.error||'save failed')+'</span>';
  refresh();
}

// Both the desktop window and every browser tab listen for file changes shared
// by the server(s). A save in one — account, page, secret, app key, source,
// queue action — wakes the others immediately instead of on the 5 s poll.
let watching = false;
async function watchChanges(){
  if(watching) return;
  watching = true;
  while(true){
    try{
      const r = await fetch('/api/changes?rev=' + encodeURIComponent(lastRev), {cache:'no-store'});
      if(!r.ok) throw new Error('HTTP ' + r.status);
      const j = await r.json();
      lastRev = j.rev || lastRev;
      if(j.changed) await refresh();
    }catch(e){
      await new Promise(res => setTimeout(res, 2000));
    }
  }
}
// --- Trials: local previews, compare, queue, approve/delete -----------------
let TRIAL_DATA = null;
let TRIAL_FORM_SIG = '';
let TRIAL_FORM_INIT = false;
let TRIAL_LIST_SIG = '';
let TRIAL_QUEUE_SIG = '';
let TRIAL_BUSY = false;

function trialMsg(html, cls){
  const el = document.getElementById('trialmsg');
  if(el) el.innerHTML = html || '';
}
function setTrialBusy(on, msg){
  TRIAL_BUSY = !!on;
  ['trial-run','trial-queue-btn','trial-compare-btn'].forEach(id=>{
    const b = document.getElementById(id);
    if(b) b.disabled = !!on;
  });
  if(msg !== undefined) trialMsg(msg);
}
function trialSourceValue(){
  const typed = (document.getElementById('trial-source-path')?.value || '').trim();
  return typed || document.getElementById('trial-source')?.value || '';
}
function trialBody(){
  const d = TRIAL_DATA || {};
  const max = parseFloat(document.getElementById('trial-max')?.value || '');
  return {
    source: trialSourceValue(),
    platform: document.getElementById('trial-platform')?.value || d.default_platform || 'youtube_shorts',
    style: document.getElementById('trial-style')?.value || '',
    model: document.getElementById('trial-model')?.value || 'auto',
    max_seconds: Number.isFinite(max) ? max : null,
    size: parseInt(document.getElementById('trial-size')?.value || '720', 10),
    notes: document.getElementById('trial-notes')?.value || '',
    no_ai: !!document.getElementById('trial-noai')?.checked,
  };
}
function syncTrialForm(d){
  const srcEl = document.getElementById('trial-source');
  const platEl = document.getElementById('trial-platform');
  const styleEl = document.getElementById('trial-style');
  const modelEl = document.getElementById('trial-model');
  if(!srcEl || !platEl || !styleEl || !modelEl) return;
  const srcs = d.sources || [];
  const sig = JSON.stringify(srcs.map(x=>[x.path,x.label])) + '|' +
    JSON.stringify((d.models||[]).map(m=>m.id)) + '|' +
    JSON.stringify((d.platforms||[]).map(p=>p.id));
  if(sig !== TRIAL_FORM_SIG){
    const keepSrc = srcEl.value, keepPlat = platEl.value, keepStyle = styleEl.value, keepModel = modelEl.value;
    srcEl.innerHTML = srcs.length
      ? srcs.map(x=>`<option value="${esc(x.path)}">${esc(x.label)}</option>`).join('')
      : '<option value="">No library clips yet — paste a local path below</option>';
    if(keepSrc && srcs.some(x=>x.path===keepSrc)) srcEl.value = keepSrc;
    platEl.innerHTML = (d.platforms||[]).map(p=>`<option value="${esc(p.id)}">${esc(p.label)} · ${p.vertical?'vertical':'wide'}</option>`).join('');
    if(keepPlat && (d.platforms||[]).some(p=>p.id===keepPlat)) platEl.value = keepPlat;
    else if(d.default_platform) platEl.value = d.default_platform;
    styleEl.innerHTML = '<option value="">Platform default look</option>' +
      (d.styles||[]).map(s=>`<option value="${esc(s)}">${esc(s)}</option>`).join('');
    if(keepStyle) styleEl.value = keepStyle;
    modelEl.innerHTML = '<option value="auto">auto (smart pick)</option>' +
      (d.models||[]).map(m=>`<option value="${esc(m.id)}">${esc(m.label||m.id)}</option>`).join('');
    if(keepModel) modelEl.value = keepModel;
    TRIAL_FORM_SIG = sig;
  }
  if(!TRIAL_FORM_INIT){
    const maxEl = document.getElementById('trial-max');
    const sizeEl = document.getElementById('trial-size');
    if(maxEl) maxEl.value = String(Math.round(d.default_max_seconds || 25));
    if(sizeEl) sizeEl.value = String(d.default_size || 720);
    TRIAL_FORM_INIT = true;
  }
  const dirsEl = document.getElementById('trial-dirs');
  if(dirsEl){
    const dirs = (d.asset_dirs || []).map(p=>`<span class="mono">${esc(p)}</span>`).join(' · ');
    dirsEl.innerHTML = dirs ? `Asset library folders: ${dirs}` : '';
  }
}
function renderQueue(d){
  const el = document.getElementById('trial-queue');
  if(!el) return;
  const rows = d.queue || [];
  const html = rows.length ? rows.map(q=>{
    const chip = q.status === 'done' ? 'return' : (q.status === 'error' ? 'warn' : 'dim');
    const extra = (q.status === 'running' ? ' · rendering…' : (q.status === 'queued' ? ' · waiting' : '')) +
      (q.error ? ` · <span class="err">${esc(q.error)}</span>` : '') +
      (q.seconds ? ` · ${Number(q.seconds).toFixed(1)}s` : '');
    return `<div class="trial-queue-row"><span class="chip ${chip}">${esc(q.status||'queued')}</span>` +
      `<span>${esc(String(q.source||'').split('/').pop())}</span>` +
      `<span>${esc(q.platform||'')}${q.style?' · '+esc(q.style):''}${extra}</span></div>`;
  }).join('') : '<div class="empty">Queue is empty. Add a clip to render later at lower CPU priority.</div>';
  if(html !== TRIAL_QUEUE_SIG){ el.innerHTML = html; TRIAL_QUEUE_SIG = html; }
}
function renderTrialsList(d){
  const el = document.getElementById('trials-list');
  if(!el) return;
  const rows = d.trials || [];
  const html = rows.length ? rows.map(t=>{
    const tx = t.text || {};
    const ed = t.edit || {};
    const ai = t.ai_status || {};
    const aiBad = Object.keys(ai).some(k=>ai[k] && ai[k].ok === false && !ai[k].skipped);
    const bits = [];
    if(t.platform) bits.push(`<span class="chip dim">${esc(t.platform)}</span>`);
    if(t.style) bits.push(`<span class="chip dim">${esc(t.style)}</span>`);
    if(t.model) bits.push(`<span class="chip dim">model ${esc(t.model)}</span>`);
    if(t.duration) bits.push(`<span class="chip dim">${Number(t.duration).toFixed(1)}s</span>`);
    if(t.seconds) bits.push(`<span class="chip dim">took ${Number(t.seconds).toFixed(1)}s</span>`);
    if(t.transcript_source && t.transcript_source !== 'none') bits.push(`<span class="chip return">transcript ${t.transcript_lines} lines</span>`);
    else bits.push('<span class="chip dim">no transcript</span>');
    if(t.approved) bits.push('<span class="chip return">✓ approved (not posted)</span>');
    if(t.compare_group) bits.push(`<span class="chip warn">compare ${esc(t.compare_group)}</span>`);
    if(t.ok === false || t.error) bits.push('<span class="chip warn">error</span>');
    if(aiBad) bits.push('<span class="chip warn">AI fallback</span>');
    const cutBits = [];
    if(ed.removed_seconds) cutBits.push(`cut ${Number(ed.removed_seconds).toFixed(1)}s silence/filler`);
    if(ed.scene_snapped) cutBits.push('scene-snapped trim');
    if(ed.framing) cutBits.push('framing: ' + ed.framing);
    if(ed.scene_cuts) cutBits.push(`${ed.scene_cuts} scene cut${ed.scene_cuts===1?'':'s'} seen`);
    const videos = `<div class="trial-videos">` +
      `<div><div class="fieldname">Original</div>` +
      (t.source_exists ? `<video controls preload="metadata" playsinline src="${esc(t.source_url)}"></video>` : '<div class="empty">source file is missing</div>') + `</div>` +
      `<div><div class="fieldname">Trial preview</div>` +
      (t.output_exists ? `<video controls preload="metadata" playsinline src="${esc(t.output_url)}"></video>` : '<div class="empty">preview file is missing</div>') + `</div>` +
      `</div>`;
    const textLine = [tx.hook ? 'Hook: ' + tx.hook : '', tx.caption ? 'Caption: ' + tx.caption : ''].filter(Boolean).map(esc).join(' · ');
    return `<div class="trial-item">` +
      `<div class="trial-head"><b>${esc(t.source_name || t.id)}</b>` +
      `<span class="chip ${t.approved?'return':'dim'}">${t.approved?'✓ keep':'review'}</span>` +
      `<span class="fieldname">${esc(t.id)}</span></div>` +
      `<div class="row" style="margin-bottom:8px">${bits.join('')}</div>` +
      videos +
      (cutBits.length ? `<div class="fieldname" style="margin-top:6px">${esc(cutBits.join(' · '))}</div>` : '') +
      (textLine ? `<div class="msg" style="margin-top:6px">${textLine}</div>` : '') +
      (t.error ? `<div class="msg"><span class="err">${esc(t.error)}</span></div>` : '') +
      `<div class="row" style="margin-top:8px">` +
      `<button class="icon" data-id="${esc(t.id)}" onclick="trialApprove(this.dataset.id, ${t.approved?'false':'true'})">${t.approved?'↩ Unapprove':'✓ Approve'}</button>` +
      `<button class="icon danger" data-id="${esc(t.id)}" onclick="trialDelete(this.dataset.id)">🗑 Delete preview</button>` +
      `</div></div>`;
  }).join('') : '<div class="empty">No trial previews yet. Choose a source above and render one.</div>';
  if(html !== TRIAL_LIST_SIG){ el.innerHTML = html; TRIAL_LIST_SIG = html; }
}
async function loadTrials(){
  try{
    const r = await fetch('/api/trials', {cache:'no-store'});
    const d = await r.json();
    if(!r.ok || d.error) throw new Error(d.error || ('HTTP ' + r.status));
    TRIAL_DATA = d;
    syncTrialForm(d);
    renderQueue(d);
    renderTrialsList(d);
  }catch(e){
    const el = document.getElementById('trials-list');
    if(el && !TRIAL_LIST_SIG) el.innerHTML = `<div class="msg"><span class="err">${esc(String(e))}</span></div>`;
  }
}
async function runTrialNow(){
  if(TRIAL_BUSY) return;
  const body = trialBody();
  if(!body.source){ trialMsg('<span class="err">choose a source video or paste a local path</span>'); return; }
  setTrialBusy(true, 'rendering trial preview… local transcription, AI, and FFmpeg can take a minute');
  try{
    const r = await fetch('/api/trials/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const j = await r.json();
    if(j.ok) trialMsg(`<span class="ok">preview ready — see Trial previews below (${Number((j.trial||{}).seconds||0).toFixed(1)}s)</span>`);
    else trialMsg(`<span class="err">${esc(j.error || 'render failed')}</span>`);
  }catch(e){ trialMsg(`<span class="err">${esc(String(e))}</span>`); }
  finally{ setTrialBusy(false); await loadTrials(); }
}
async function queueTrial(){
  if(TRIAL_BUSY) return;
  const body = trialBody();
  if(!body.source){ trialMsg('<span class="err">choose a source video or paste a local path</span>'); return; }
  setTrialBusy(true, 'adding trial to the low-priority queue…');
  try{
    const r = await fetch('/api/trials/queue', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const j = await r.json();
    if(j.ok) trialMsg('<span class="ok">queued — the low-priority worker will render it one at a time</span>');
    else trialMsg(`<span class="err">${esc(j.error || 'queue failed')}</span>`);
  }catch(e){ trialMsg(`<span class="err">${esc(String(e))}</span>`); }
  finally{ setTrialBusy(false); await loadTrials(); }
}
function renderCompare(j){
  const el = document.getElementById('trial-compare');
  if(!el) return;
  if(!j || j.error || !j.results){
    el.innerHTML = (j && j.error) ? `<div class="msg"><span class="err">${esc(j.error)}</span></div>` : '';
    return;
  }
  el.innerHTML = `<div class="fieldname" style="margin-top:10px">Model comparison · ${esc(j.source_name || 'same clip')} · up to ${Number(j.max_seconds||8).toFixed(0)}s per preview · time includes AI and render</div>` +
    `<div class="trial-compare">` + j.results.map(r=>{
      const tx = r.text || {};
      return `<div class="trial-compare-col">` +
        `<div class="trial-head"><b>${esc(r.model)}</b><span class="chip ${r.ok?'return':'warn'}">${r.ok?'ok':'error'}</span><span class="chip dim">${Number(r.seconds||0).toFixed(1)}s</span></div>` +
        (r.output_url ? `<video controls preload="metadata" playsinline src="${esc(r.output_url)}"></video>` : '') +
        (r.error ? `<div class="msg"><span class="err">${esc(r.error)}</span></div>` : '') +
        (tx.hook || tx.caption ? `<div class="msg">${esc([tx.hook?'Hook: '+tx.hook:'', tx.caption?'Caption: '+tx.caption:''].filter(Boolean).join(' · '))}</div>` : '') +
        `</div>`;
    }).join('') + `</div>`;
}
async function compareTrialModels(){
  if(TRIAL_BUSY) return;
  const body = trialBody();
  if(!body.source){ trialMsg('<span class="err">choose a source video or paste a local path</span>'); return; }
  let secs = Number(body.max_seconds) || 8;
  body.max_seconds = Math.max(2, Math.min(10, secs));
  body.transcribe = true;
  setTrialBusy(true, 'comparing installed models on the same clip… this can take a minute');
  const cmp = document.getElementById('trial-compare');
  if(cmp) cmp.innerHTML = '<div class="msg">Running each installed model on the same clip…</div>';
  try{
    const r = await fetch('/api/trials/compare', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const j = await r.json();
    renderCompare(j);
    if(j.ok) trialMsg('<span class="ok">compare finished — both previews are shown above and below</span>');
    else trialMsg(`<span class="err">${esc(j.error || 'compare failed')}</span>`);
  }catch(e){
    if(cmp) cmp.innerHTML = '';
    trialMsg(`<span class="err">${esc(String(e))}</span>`);
  }
  finally{ setTrialBusy(false); await loadTrials(); }
}
async function trialApprove(id, value){
  try{
    const r = await fetch('/api/trials/' + encodeURIComponent(id) + '/approve', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({value:!!value})});
    const j = await r.json();
    if(j.error) alert(j.error);
  }catch(e){ alert(String(e)); }
  await loadTrials();
}
async function trialDelete(id){
  if(!confirm('Delete this trial preview? The original source file is not touched.')) return;
  try{
    const r = await fetch('/api/trials/' + encodeURIComponent(id), {method:'DELETE'});
    const j = await r.json();
    if(j.error) alert(j.error);
  }catch(e){ alert(String(e)); }
  await loadTrials();
}
loadTrials();
setInterval(loadTrials, 5000);

refresh().then(watchChanges);
setInterval(refresh, 5000);  // fallback if a proxy buffers the long-poll
</script></body></html>"""


def _plan_text(cfg: dict) -> str:
    """`main.py plan` as text for the dashboard's Preview button (read-only)."""
    from .plan import run as run_plan
    lines: list[str] = []
    try:
        run_plan(cfg, out=lines.append)
    except Exception as e:  # a preview must never take the dashboard down
        lines.append(f"could not build the preview: {type(e).__name__}: {e}")
    return "\n".join(lines)


_YT_ID_CACHE: dict[str, tuple[float, dict]] = {}


def _yt_channel_identity(account_id: str, token_path: Path, force: bool = False) -> dict:
    """Which channel one account's token actually belongs to.

    Cached per token file mtime and written back into accounts.json, so the
    dashboard names the channel without spending a quota unit on every poll.
    A token can be for any channel on any login — naming it is the difference
    between "DailySync" the label and DailySync the channel.
    """
    try:
        mtime = token_path.stat().st_mtime
    except OSError:
        return {}
    hit = _YT_ID_CACHE.get(str(token_path))
    if not force and hit and hit[0] >= mtime:
        return hit[1]
    info: dict = {}
    try:
        from .posters import youtube as _yt
        items = (_yt._service(str(token_path)).channels()
                 .list(part="snippet", mine=True).execute().get("items") or [])
        if items:
            info = {"channel": items[0]["snippet"]["title"],
                    "channel_id": items[0]["id"]}
    except Exception:  # a state read must never fail because Google hiccupped
        info = {}
    _YT_ID_CACHE[str(token_path)] = (mtime, info)
    if info and account_id:
        try:
            from . import accounts as _acc
            _acc.update("youtube", account_id, **info)
        except Exception:
            pass
    return info


def _platform_status(cfg: dict, posted_today: dict | None = None) -> dict:
    """Per-platform readiness plus every account on that platform.

    `posted_today` is {platform: {account_id: posts today}} so each account row
    can show 2/3 used. Platform-level fields describe the primary account, which
    is what the old single-account dashboard used.
    """
    from . import accounts
    out = {}
    for plat in _PLATFORMS:
        pc = (cfg.get("post", {}) or {}).get(plat)
        pc = pc if isinstance(pc, dict) else {}
        enabled = bool(pc.get("enabled"))
        default_cap = max(0, int(pc.get("max_per_day", 0) or 0))
        rows = accounts.status(plat, (posted_today or {}).get(plat), default_cap)
        if plat == "youtube":
            sec, _tok = _yt_files()
            if not sec.exists():
                for r in rows:
                    if "client_secret.json" not in r["missing"]:
                        r["missing"].append("client_secret.json")
                    r["ready"] = False
            for r in rows:
                tok = accounts.token_file_for(r["id"])
                if tok.exists() and not r.get("channel"):
                    r.update(_yt_channel_identity(r["id"], tok))
        ready_rows = [r for r in rows if r["ready"]]
        shown = ready_rows[0] if ready_rows else (rows[0] if rows
                                                  else {"missing": ["no account configured"]})
        # connected = some account can actually post, independent of the
        # pipeline toggle — so the card can show "saved, switched off".
        out[plat] = {"enabled": enabled,
                     "label": _PLATFORMS[plat]["label"],
                     "missing": shown["missing"],
                     "connected": bool(ready_rows),
                     "ready": enabled and any(r["ready"] and r["enabled"] for r in rows),
                     "max_per_day": default_cap,
                     "posted_today": sum(r["posted_today"] for r in rows),
                     "account_count": len(rows),
                     "accounts": rows}
    return out


def _validate_platform(plat: str, account_id: str | None = None) -> dict:
    """Live-check saved credentials (same checks as doctor).

    `account_id` validates one specific account on a multi-account platform;
    without it the primary account is checked, as before.
    """
    import requests
    from . import accounts as _accounts
    from .creds import get as _base_cred

    def _cred(name: str):
        if account_id:
            return _accounts.resolved(plat, {"id": account_id}).get(name) or None
        return _base_cred(name)

    def _err(msg):
        return {"ok": False, "msg": msg}
    if plat == "tiktok":
        tok = _cred("TIKTOK_ACCESS_TOKEN")
        if not tok:
            return _err("no TikTok token saved yet")
        r = requests.get("https://open.tiktokapis.com/v2/user/info/?fields=open_id",
                         headers={"Authorization": f"Bearer {tok}"}, timeout=20)
        return {"ok": r.ok, "msg": "token VALID" if r.ok else f"token REJECTED (HTTP {r.status_code})"}
    if plat in ("instagram", "facebook"):
        id_env = "IG_PAGE_ID" if plat == "instagram" else "FB_PAGE_ID"
        tok_env = "IG_PAGE_TOKEN" if plat == "instagram" else "FB_PAGE_TOKEN"
        pid, t = _cred(id_env), _cred(tok_env)
        if not (pid and t):
            return _err(f"missing {' / '.join(m for m in (id_env, tok_env) if not _cred(m))}")
        r = requests.get(f"https://graph.facebook.com/v21.0/{pid}",
                         params={"fields": "id", "access_token": t}, timeout=20)
        return {"ok": r.ok, "msg": "token VALID" if r.ok else f"token REJECTED (HTTP {r.status_code})"}
    if plat == "stock":
        reports = []
        pk = _cred("PEXELS_API_KEY")
        if pk:
            r = requests.get("https://api.pexels.com/videos/search",
                             params={"query": "nature", "per_page": 1},
                             headers={"Authorization": pk}, timeout=20)
            reports.append("pexels VALID" if r.ok else f"pexels REJECTED ({r.status_code})")
        xk = _cred("PIXABAY_API_KEY")
        if xk:
            r = requests.get("https://pixabay.com/api/videos/",
                             params={"key": xk, "q": "nature", "per_page": 1}, timeout=20)
            reports.append("pixabay VALID" if r.ok else f"pixabay REJECTED ({r.status_code})")
        if not reports:
            return _err("no stock API keys saved yet")
        return {"ok": all("VALID" in x for x in reports), "msg": ", ".join(reports)}
    if plat == "youtube":
        sec, tok = _yt_files()
        if account_id:
            tok = _accounts.token_file_for(account_id)
        if not sec.exists():
            return _err("save your client_secret.json first (paste it above)")
        if not tok.exists():
            return {"ok": None, "msg": "client_secret saved — click Connect YouTube to authorize"}
        try:
            data = json.loads(tok.read_text())
        except Exception:
            return _err("token file unreadable — connect again")
        if not (data.get("refresh_token") or data.get("token")):
            return _err("token file has no token — connect again")
        try:  # real live check, one quota unit — same call doctor makes
            from .posters import youtube as _yt
            _yt._service(str(tok)).videos().list(part="id", chart="mostPopular",
                                                 maxResults=1).execute()
            info = _yt_channel_identity(account_id or "", tok, force=True)
            if info:
                return {"ok": True, "msg": f"token VALID — channel {info['channel']} "
                                            f"({info['channel_id']})"}
            return {"ok": True, "msg": "OAuth token VALID (1 quota unit used)"}
        except ImportError:
            return {"ok": None, "msg": "token saved — install the Google client to live-check: pip install -r requirements-posters.txt"}
        except Exception as e:
            return _err(f"token REJECTED ({type(e).__name__}) — connect again")
    return _err(f"unknown platform {plat}")


def _folder_targets(cfg: dict) -> dict:
    """Folders the dashboard may reveal in the OS file manager (allowlist)."""
    return {"secrets": Path(_secret_paths()["credentials"]).parent,
            "data": Path(cfg["_paths"]["data"]),
            "out": Path(cfg["_paths"]["out"])}


def _open_folder(path: Path) -> tuple[bool, str]:
    """Open a folder in the desktop file manager (browser or desktop app)."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True, ""
    except (OSError, AttributeError) as e:
        return False, f"could not open {path}: {e}"


def _youtube_auth_cmd(account_id: str = "", force: bool = False) -> list[str]:
    cmd = [sys.executable, str(PROJECT / "main.py"), "youtube-auth"]
    if force:
        cmd.append("--force")
    if account_id:
        from . import accounts as _accounts
        cmd += ["--token-file", str(_accounts.token_file_for(account_id))]
    return cmd


def _save_credentials(body: dict) -> dict:
    """GUI account linking: save one or many named credentials.

    GOOGLE_CLIENT_SECRETS_DATA is special: the pasted client_secret.json is
    validated and written to secrets/client_secret.json, not stored raw."""
    from .creds import KNOWN, set_many, stored
    values = body.get("values") or {}
    if not isinstance(values, dict):
        return {"saved": False, "error": "values must be an object of credential name → value"}
    clear = [str(n) for n in (body.get("clear") or []) if n]
    if not values and not clear:
        return {"saved": False, "error": "nothing to save — type at least one value first"}
    # The pasted Google client lives in its own file, so "forget" has to delete
    # it — clearing a key in the credential store would leave the old client in
    # place and the next Connect would silently use it.
    if "GOOGLE_CLIENT_SECRETS_DATA" in clear:
        sec, _ = _yt_files()
        try:
            sec.unlink(missing_ok=True)
        except OSError as e:
            return {"saved": False, "error": f"could not remove {sec}: {e}"}
        if sec.exists():
            return {"saved": False, "error": f"the saved client is still on disk at {sec}"}
        clear = [n for n in clear if n != "GOOGLE_CLIENT_SECRETS_DATA"]
    data: dict = {}
    for name, value in values.items():
        if name not in KNOWN:
            return {"saved": False, "error": f"unknown credential {name}"}
        value = str(value or "").strip()
        if not value:
            continue
        if name == "GOOGLE_CLIENT_SECRETS_DATA":
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError:
                return {"saved": False, "error": "that is not the client_secret.json file — paste the whole "
                               "downloaded JSON (it starts with { \"installed\": … }), not just the \"client_secret\" value"}
            if "installed" not in parsed and "web" not in parsed:
                return {"saved": False, "error": "not a Google OAuth client file (needs 'installed' section)"}
            sec, _ = _yt_files()
            try:
                sec.parent.mkdir(parents=True, exist_ok=True)
                sec.write_text(json.dumps(parsed, indent=2, ensure_ascii=False))
                try:
                    os.chmod(sec, 0o600)
                except OSError:
                    pass
            except OSError as e:
                return {"saved": False, "error": f"could not write {sec}: {e}"}
            if not sec.exists():  # never claim success the disk did not confirm
                return {"saved": False, "error": f"the save did not stick — {sec} is missing"}
            continue
        data[name] = value
    try:
        set_many(data, clear_empty=False)  # empty field = keep what's saved; clear button removes
        if clear:
            set_many({name: "" for name in clear}, clear_empty=True)
    except OSError as e:
        return {"saved": False, "error": f"could not write the credential store: {e}"}
    # Confirm against the file itself (not the env-overlaid view): a save that
    # silently did not stick must be reported, never shown as a green checkmark.
    not_stuck = [name for name, value in data.items()
                 if name not in clear and stored(name) != value]
    still_there = [name for name in clear if stored(name)]
    if not_stuck or still_there:
        return {"saved": False,
                "error": f"the save did not stick for {', '.join(not_stuck + still_there)}"}
    return {"saved": True, "verified": True, "names": sorted(data)}


# One choice in the dashboard sets both halves of a provider's config, so a
# half-switched endpoint (new host, old model) cannot happen.
AI_PROVIDERS = {
    "openai": ("https://api.openai.com/v1", "gpt-4o-mini"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    "openrouter": ("https://openrouter.ai/api/v1",
                   "meta-llama/llama-3.3-70b-instruct"),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai",
               "gemini-2.5-flash"),
    "ollama": ("http://127.0.0.1:11434/v1", "qwen3:8b"),
}
WHISPER_MODELS = ("tiny", "base", "small", "medium", "large-v3")
# Only the genres worth a separate transcript model: the ones where something
# other than speech is loud in the mix.
WHISPER_GENRES = ("sitcom", "comedy", "movie", "series", "ted", "action",
                  "sports", "news", "celebrity")


IMPACT_RUNS = 6          # rows in the table
IMPACT_TREND = 24        # points in the trend, oldest first


def _recent_impact(out_dir, cfg: dict | None = None) -> dict:
    """Latest ranking/caching outcomes, their trend, and re-transcribable sources."""
    out = Path(out_dir)
    try:
        with open(out / "impact.jsonl", encoding="utf-8") as f:
            rows = f.read().splitlines()[-IMPACT_TREND:]
    except OSError:
        rows = []
    records: list[dict] = []
    for line in rows:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict):
            records.append(rec)
    runs = list(reversed(records))[:IMPACT_RUNS]   # newest first, as it is read
    trend = [{"at": rec.get("at") or "", "source": rec.get("source") or "",
              "moved": int((rec.get("ai") or {}).get("moved") or 0),
              "scored": int((rec.get("ai") or {}).get("scored") or 0),
              "cached": bool((rec.get("asr") or {}).get("cached")),
              "model": str((rec.get("asr") or {}).get("model") or "")}
             for rec in records]
    cached = 0
    asr_dir = out / "asr_cache"
    try:
        cached = sum(1 for p in asr_dir.iterdir() if p.suffix == ".json")
    except OSError:
        pass
    result = {"runs": runs, "trend": trend, "asr_cached": cached}
    if cfg is not None:
        # Sources already on disk are what a re-transcription can target; the
        # genre comes from the last run that mentioned the same file.
        from . import bench
        genres: dict[str, str] = {}
        for rec in records:
            if rec.get("source"):
                genres.setdefault(str(rec["source"]), str(rec.get("genre") or "auto"))
        sources, seen = [], set()
        for p in bench.local_media(cfg):
            if p.name in seen:
                continue
            seen.add(p.name)
            sources.append({"name": p.name, "genre": genres.get(p.name) or "auto"})
        result["sources"] = sources
    return result


def _ai_is_local(cfg: dict) -> bool:
    from . import scoring
    return scoring.is_local(cfg.get("ai"))


def _ai_provider(cfg: dict) -> str:
    """Which preset the current endpoint matches, for the picker's highlight."""
    base = str((cfg.get("ai") or {}).get("base_url") or "").rstrip("/")
    for name, (url, _model) in AI_PROVIDERS.items():
        if base == url.rstrip("/"):
            return name
    return "custom"


def _save_config_updates(path: Path, body: dict) -> dict:
    """GUI settings: write setup changes back into config.json (comments kept)."""
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError:
        return {"saved": False, "error": f"config file missing: {path}"}
    try:
        if "watermark" in body:
            raw.setdefault("edit", {})["watermark"] = str(body["watermark"]).strip()
        if "alerts_webhook" in body:
            url = str(body["alerts_webhook"] or "").strip()
            if url and not url.startswith("http"):
                return {"saved": False, "error": "the alert webhook must be an http(s) URL"}
            raw.setdefault("alerts", {})["webhook_url"] = url
        if "mode" in body:
            m = str(body["mode"] or "").strip().lower()
            if m not in ("manual", "auto"):
                return {"saved": False, "error": "publishing mode must be 'manual' or 'auto'"}
            post = raw.setdefault("post", {})
            post["mode"] = m
            post.pop("approve", None)  # one switch, not two that can disagree
        if "approve" in body:  # legacy dashboard/builds: approve:true means manual
            post = raw.setdefault("post", {})
            post["mode"] = "manual" if body["approve"] else "auto"
            post.pop("approve", None)
        if "max_per_day" in body:
            v = int(body["max_per_day"])
            if not 0 <= v <= 100:
                return {"saved": False, "error": "daily cap must be 0-100 (0 = uncapped)"}
            raw.setdefault("post", {})["max_per_day"] = v
        if "clips_per_run" in body:
            v = int(body["clips_per_run"])
            if not 1 <= v <= 10:
                return {"saved": False, "error": "clips per run must be 1-10"}
            raw.setdefault("fetch", {})["clips_per_run"] = v
        if "schedule_every_h" in body:
            v = float(body["schedule_every_h"])
            if not 0 <= v <= 168:
                return {"saved": False, "error": "auto-pilot interval must be 0-168 hours"}
            raw.setdefault("schedule", {})["every_h"] = v
        if "system_enabled" in body:
            v = body["system_enabled"]
            if not isinstance(v, bool):
                v = str(v).strip().lower() not in ("", "0", "false", "off", "no")
            raw.setdefault("system", {})["enabled"] = v
        if "schedule_paused" in body:
            raw.setdefault("schedule", {})["paused"] = bool(body["schedule_paused"])
        if "spacing_minutes" in body:
            v = float(body["spacing_minutes"])
            if not 0 <= v <= 1440:
                return {"saved": False, "error": "min gap must be 0-1440 minutes"}
            raw.setdefault("post", {})["spacing_minutes"] = v
        if "max_per_run" in body:
            v = int(body["max_per_run"])
            if not 0 <= v <= 20:
                return {"saved": False, "error": "max per run must be 0-20 (0 = no cap)"}
            raw.setdefault("post", {})["max_per_run"] = v
        if "review_minutes" in body:
            v = float(body["review_minutes"])
            if not 0 <= v <= 1440:
                return {"saved": False, "error": "review window must be 0-1440 minutes (0 = post without review)"}
            raw.setdefault("post", {})["review_minutes"] = v
        if "discover" in body:
            src = raw.setdefault("sources", {}).setdefault("discover", {})
            src["enabled"] = bool(body["discover"])
            src.setdefault("require_cc", True)  # the UI may not soften the licence guard
        if "youtube_privacy" in body:
            v = str(body["youtube_privacy"] or "").strip().lower()
            if v not in ("public", "unlisted", "private"):
                return {"saved": False, "error": "YouTube visibility must be public, unlisted or private"}
            raw.setdefault("post", {}).setdefault("youtube", {})["privacy"] = v
        if "quality_enabled" in body:
            raw.setdefault("quality", {})["enabled"] = bool(body["quality_enabled"])
        if "stock_enabled" in body:
            raw.setdefault("sources", {}).setdefault("stock", {})["enabled"] = bool(body["stock_enabled"])
        if "ai_enabled" in body:
            raw.setdefault("ai", {})["enabled"] = bool(body["ai_enabled"])
        if "ai_auto" in body:
            raw.setdefault("ai", {})["auto_model"] = bool(body["ai_auto"])
        if "ai_tasks" in body:
            picks = body["ai_tasks"]
            if not isinstance(picks, dict):
                return {"saved": False, "error": "ai_tasks must be a {task: model} map"}
            from . import scoring as _scoring
            ai = raw.setdefault("ai", {})
            tasks = ai.setdefault("tasks", {})
            for task, model in picks.items():
                task = str(task or "").strip()
                if task not in _scoring.TASKS:
                    return {"saved": False, "error": f"unknown AI task '{task}'"}
                model = str(model or "").strip()
                if model:
                    tasks[task] = model
                else:
                    tasks.pop(task, None)
            if not tasks:
                ai.pop("tasks", None)
        if "ai_edit_enabled" in body:
            raw.setdefault("edit", {}).setdefault("ai_edit", {})["enabled"] = bool(body["ai_edit_enabled"])
        if "ai_copy_enabled" in body:
            raw.setdefault("ai", {})["copy_enabled"] = bool(body["ai_copy_enabled"])
        if "ai_copy_variants" in body:
            try:
                n = int(body["ai_copy_variants"])
            except (TypeError, ValueError):
                return {"saved": False, "error": "copy variants must be 1 or 2"}
            if n not in (1, 2):
                return {"saved": False, "error": "copy variants must be 1 or 2"}
            raw.setdefault("ai", {})["copy_variants"] = n
        if "translate_to" in body:
            raw.setdefault("ai", {})["translate_to"] = str(body["translate_to"] or "").strip()[:40]
        if "motion_enabled" in body:
            raw.setdefault("edit", {}).setdefault("motion", {})["enabled"] = bool(body["motion_enabled"])
        if "scene_enabled" in body:
            raw.setdefault("edit", {}).setdefault("scene_snap", {})["enabled"] = bool(body["scene_enabled"])
        if "ai_model" in body:
            v = str(body["ai_model"] or "").strip()
            if v:
                raw.setdefault("ai", {})["model"] = v
        if "ai_base" in body:
            v = str(body["ai_base"] or "").strip()
            if v:
                if not v.startswith(("http://", "https://")):
                    return {"saved": False, "error": "the AI endpoint must be an http(s) URL"}
                raw.setdefault("ai", {})["base_url"] = v.rstrip("/")
        if "ai_provider" in body:
            v = str(body["ai_provider"] or "").strip().lower()
            preset = AI_PROVIDERS.get(v)
            ai = raw.setdefault("ai", {})
            if v == "custom":
                pass                      # keep whatever endpoint/model is set
            elif preset is None:
                return {"saved": False, "error": f"unknown AI provider '{v}'"}
            else:
                ai["base_url"], ai["model"] = preset
        if "whisper_model" in body:
            v = str(body["whisper_model"] or "").strip()
            if v not in WHISPER_MODELS:
                return {"saved": False, "error": f"transcript model must be one of {', '.join(WHISPER_MODELS)}"}
            raw.setdefault("edit", {}).setdefault("whisper", {})["model"] = v
        if "whisper_genre" in body:      # {sitcom: "small", news: ""} — "" = default
            picks = body["whisper_genre"]
            if not isinstance(picks, dict):
                return {"saved": False, "error": "whisper_genre must be a {genre: model} map"}
            wh = raw.setdefault("edit", {}).setdefault("whisper", {})
            by = wh.setdefault("by_genre", {})
            for g, m in picks.items():
                g = str(g or "").strip().lower()
                m = str(m or "").strip()
                if g not in WHISPER_GENRES:
                    return {"saved": False, "error": f"unknown genre '{g}' for a transcript model"}
                if not m:
                    by.pop(g, None)         # inherit the default again
                elif m not in WHISPER_MODELS:
                    return {"saved": False, "error": f"{g} transcript model must be one of {', '.join(WHISPER_MODELS)}"}
                else:
                    by[g] = m
            if not by:
                wh.pop("by_genre", None)
        for flag, where in (("hook_enabled", raw.setdefault("hook", {})),
                            ("subs_enabled", raw.setdefault("edit", {}).setdefault("subtitles", {})),
                            ("karaoke_enabled", raw.setdefault("edit", {}).setdefault("karaoke", {}))):
            if flag in body:
                where["enabled"] = bool(body[flag])
        if "platforms" in body:  # {tiktok: true} or {tiktok: {max_per_day: 4}}
            post = raw.setdefault("post", {})
            for plat, val in (body["platforms"] or {}).items():
                if plat not in _PLATFORMS or not isinstance(post.get(plat), dict):
                    continue
                if isinstance(val, dict):
                    if "enabled" in val:
                        post[plat]["enabled"] = bool(val["enabled"])
                    if "max_per_day" in val:
                        n = int(val["max_per_day"])
                        if not 0 <= n <= 10:
                            return {"saved": False,
                                    "error": "posts per day must be 0-10 (0 = no limit for that account)"}
                        post[plat]["max_per_day"] = n
                else:
                    post[plat]["enabled"] = bool(val)
        if "whitelist" in body:
            # Match incoming rows to the entries already on disk, so a dashboard
            # save edits a source instead of rebuilding it: hand-written
            # `_comment` notes and a pin the editor never showed must survive.
            previous: dict[str, dict] = {}
            for prev in (raw.get("sources", {}).get("whitelist") or []):
                prev = prev if isinstance(prev, dict) else {"url": str(prev)}
                pkey = str(prev.get("url") or "").strip().lower()
                if pkey:
                    previous[pkey] = prev
            entries = []
            for item in body["whitelist"] or []:
                if isinstance(item, str):
                    item = {"url": item.strip()}
                url = (item.get("url") or "").strip()
                if not url:
                    continue
                if not (url.startswith("http") or url.startswith("ytsearch")):
                    return {"saved": False, "error": f"source must be an http(s) URL or ytsearch — got {url}"}
                prev = previous.get(url.lower()) or {}
                e: dict = {"url": url}
                for k, v in prev.items():
                    if str(k).startswith("_"):
                        e[k] = v
                if item.get("genre") and item["genre"] != "auto":
                    e["genre"] = str(item["genre"]).strip()
                ctype = str(item.get("content_type") or "").strip().lower()
                if ctype and ctype not in ("clip", "promo", "recap", "full", "episode"):
                    return {"saved": False, "error": f"unknown content_type {ctype} (use clip/promo/recap/full/episode)"}
                if ctype and ctype != "clip":
                    e["content_type"] = ctype
                for field in ("series", "source_name"):
                    v = str(item.get(field) or "").strip()
                    if v:
                        e[field] = v[:60]
                pick = str(item.get("pick") or "").strip().lower()
                if pick and pick not in ("latest", "random"):
                    return {"saved": False, "error": f"unknown pick {pick} (use latest or random)"}
                if pick == "random":
                    e["pick"] = "random"
                if item.get("full_episode"):
                    e["full_episode"] = True
                # Optional per-source destinations. Every site must be one this
                # build posts to, and every named account must still be linked.
                from . import routing as _routing
                from . import accounts as _accounts
                raw_routes = item.get("routes")
                if raw_routes is not None and not isinstance(raw_routes, (dict, list, tuple)):
                    return {"saved": False, "error": "routes must be a site → account map"}
                if isinstance(raw_routes, dict):
                    raw_sites = list(raw_routes)
                elif isinstance(raw_routes, (list, tuple)):
                    raw_sites = [r.get("platform") for r in raw_routes
                                 if isinstance(r, dict)]
                else:
                    raw_sites = []
                if item.get("platform"):
                    raw_sites.append(item["platform"])
                for raw_site in raw_sites:
                    if str(raw_site or "").strip() and not _routing.normalize(raw_site)[0]:
                        return {"saved": False, "error": f"unknown site {raw_site}"}
                if item.get("account") and not item.get("platform"):
                    return {"saved": False,
                            "error": "choose a site before pinning a source to an account"}
                routes = _routing.normalize_routes(raw_routes, item.get("platform"),
                                                  item.get("account"))
                for site, acct in routes.items():
                    if acct and acct not in {a["id"] for a in _accounts.accounts(site)}:
                        return {"saved": False,
                                "error": f"unknown {site} account {acct}"}
                if routes:
                    e["routes"] = routes
                elif ("routes" not in item and not item.get("platform")
                      and prev.get("routes")):
                    # this caller never touched destinations: keep the pin
                    e["routes"] = prev["routes"]
                try:
                    every = float(item.get("every") or 0)
                except (TypeError, ValueError):
                    every = 0
                if every > 0:
                    e["every"] = every
                entries.append(e)
            raw.setdefault("sources", {})["whitelist"] = entries
        # ensure_ascii=False keeps “…”, “—” and accents readable in config.json:
        # the file is committed to git, and \u2026 escapes made every save a diff
        path.write_text(json.dumps(raw, indent=2, ensure_ascii=False))
    except (KeyError, TypeError, ValueError) as e:
        return {"saved": False, "error": f"could not apply: {e}"}
    return {"saved": True}


def _cfg_signature(path: Path | None) -> tuple[int, int] | None:
    """Cheap change detector for config.json (mtime + size)."""
    try:
        st = path.stat() if path else None
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size) if st else None


def _config_file(cfg: dict | None, config_path: str | None = None) -> Path:
    """The config file this process should actually read and write.

    `serve` may be launched from any directory, so never fall back to a bare
    relative "config.json" (that would edit a file next to the shell instead of
    the one the dashboard loaded). An explicit --config wins, then the resolved
    path recorded by load_config(), then the project default.
    """
    chosen = config_path or (cfg or {}).get("_config_path") or os.environ.get("CLIPFORGE_CONFIG")
    return Path(chosen) if chosen else PROJECT / "config.json"


def _apply_config(handler, body: dict) -> dict:
    """Persist GUI settings via _save_config_updates, then hot-reload Handler.cfg."""
    path = handler.config_path or _config_file(handler.cfg)
    res = _save_config_updates(path, body)
    if res.get("saved"):
        try:
            from .config import load_config
            Handler.cfg = load_config(str(path))
            Handler._cfg_sig = _cfg_signature(Path(path))
        except Exception as e:
            res["reload"] = f"config reloaded with error: {e}"
    return res


def _copy_targets(cfg: dict) -> list[str]:
    return [p for p, on in (cfg.get("post") or {}).items()
            if isinstance(on, dict) and on.get("enabled")]


def _copy_view(cfg: dict, key: str):
    """Everything the copy editor needs, including exact platform captions."""
    from .state import State
    from . import copytools, learn
    st = State(cfg["_paths"]["state"])
    item = st.d.get(key)
    if not item:
        return {"error": "unknown clip"}, 404
    targets = _copy_targets(cfg)
    platforms = targets or list(copytools.PLATFORMS)
    variants = copytools.variants(item)
    overrides = (item.get("ai_copy_platform")
                 if isinstance(item.get("ai_copy_platform"), dict) else {})
    perf = learn.copy_variant_report(st)
    titles = copytools.variant_titles(variants)
    # The editor shows the same evidence the publisher acts on, so "which
    # variant is winning" is visible before the title has already changed.
    ab, campaign = {}, {}
    for platform in platforms:
        ev = copytools.variant_evidence(perf, platform, len(variants), titles=titles)
        ev["chosen"] = copytools.variant_index(item, key, platform, perf=perf)
        ev["override"] = isinstance(overrides.get(platform), dict)
        ab[platform] = ev
        # One clip publishes one variant per platform, so its own evidence can
        # never reach the 3-post threshold. The cross-clip view is the test the
        # picker can actually learn from; show it beside the per-clip row.
        rows = [r for r in perf
                if r.get("platform") == platform and r.get("title")]
        count = max([2] + [int(r.get("variant") or 0) + 1 for r in rows])
        campaign[platform] = copytools.variant_evidence(rows, platform, count)
    return {
        "key": key, "title": item.get("title", ""),
        "variants": variants,
        "previews": copytools.preview_captions(
            cfg, item, key, platforms, perf=perf),
        "targets": platforms,
        "platforms": list(copytools.PLATFORMS),
        "overrides": overrides,
        "ab": ab,
        "campaign": campaign,
        "has_context": bool(item.get("ai_copy_context")),
        "target": str((cfg.get("ai") or {}).get("translate_to") or ""),
    }, 200


def _copy_save(cfg: dict, key: str, body: dict):
    from .state import State
    from . import copytools, copywriter
    st = State(cfg["_paths"]["state"])
    item = st.d.get(key)
    if not item:
        return {"error": "unknown clip"}, 404
    rows = list(copytools.variants(item))
    try:
        idx = int(body.get("variant") or 0)
    except (TypeError, ValueError):
        return {"error": "variant must be a number"}, 400
    if not 0 <= idx < len(rows):
        return {"error": "unknown copy variant"}, 400
    platform = str(body.get("platform") or "").strip().lower()
    raw = body.get("copy") if isinstance(body.get("copy"), dict) else body
    if platform:
        from . import copytools as _ct
        if platform not in _ct.PLATFORMS:
            return {"error": "unknown platform override"}, 400
        overrides = dict(item.get("ai_copy_platform") or {})
        if body.get("clear"):
            overrides.pop(platform, None)
        else:
            got = copywriter.clean(raw)
            if got is None:
                return {"error": "title must be 4-90 characters; hashtags start with #"}, 400
            got.update(model="manual", task="copy", platform=platform, edited=True)
            overrides[platform] = got
        st.set_meta(key, ai_copy_platform=overrides)
        return _copy_view(cfg, key)
    got = copywriter.clean(raw)
    if got is None:
        return {"error": "title must be 4-90 characters; hashtags start with #"}, 400
    got.update(model="manual", task="copy", variant=idx, edited=True)
    rows[idx] = got
    st.set_meta(key, ai_copy=rows[0], ai_copy_variants=rows)
    return _copy_view(cfg, key)


def _copy_regen(cfg: dict, key: str):
    from .state import State
    from . import copytools, copywriter
    st = State(cfg["_paths"]["state"])
    item = st.d.get(key)
    if not item:
        return {"error": "unknown clip"}, 404
    context = str(item.get("ai_copy_context") or "").strip()
    if not context:
        return {"error": "no transcript is stored for this clip — re-render it with captions/AI copy enabled"}, 409
    rows = list(copytools.variants(item))
    ai = _config.ai_settings(cfg)
    count = max(len(rows), int(ai.get("copy_variants") or 1))
    variants = copywriter.write_variants(
        ai, context, title=item.get("title", ""),
        genre=str(item.get("genre") or "auto"),
        cache_path=str(Path(cfg["_paths"]["data"]) / "ai_cache.json"),
        count=count, refresh=True,
        angle=str(item.get("trend_angle") or ""))
    if not variants:
        return {"error": "the model did not return usable copy"}, 502
    st.set_meta(key, ai_copy=variants[0], ai_copy_variants=variants,
                ai_copy_context=context)
    return _copy_view(cfg, key)


def _state_payload(cfg: dict) -> dict:
    from .state import State
    from . import routing as _routing
    st = State(cfg["_paths"]["state"])
    targets = [p for p, on in cfg.get("post", {}).items()
               if isinstance(on, dict) and on.get("enabled")]
    today = time.strftime("%Y-%m-%d", time.gmtime())
    posted_today: dict[str, int] = {}
    posted_today_acct: dict[str, dict[str, int]] = {}
    for v in st.d.values():
        who = v.get("posted_account") or {}
        for plat, stamp in (v.get("posted_at") or {}).items():
            if not str(stamp).startswith(today):
                continue
            posted_today[plat] = posted_today.get(plat, 0) + 1
            per = posted_today_acct.setdefault(plat, {})
            aid = who.get(plat) or "default"
            per[aid] = per.get(aid, 0) + 1
    keys = list(st.d.keys())
    queue = []
    global ALLCLIPS
    for k in keys:
        if k.startswith("_"):  # _poll:* / bookkeeping entries are not clips
            continue
        v = st.d[k]
        if not v.get("edited"):
            continue
        posted = v.get("posted", {})
        route = _routing.routes(cfg, v, targets)
        pinned = _routing.pinned(v)
        shown_targets = list(route) if route else targets
        metrics = v.get("metrics") or {}
        views = sum(int(m.get("views", 0) or 0) for m in metrics.values())
        likes = sum(int(m.get("likes", 0) or 0) for m in metrics.values())
        queue.append({
            "key": k, "title": v.get("title", ""), "edited": v.get("edited", ""),
            "posted": {t: posted.get(t) for t in shown_targets} if shown_targets else posted,
            "done": bool(route) and all(posted.get(t) for t in route),
            "route": list(route), "held_route": not route,
            "route_label": ", ".join(_routing.label(p, a)
                                      for p, a in (route or pinned).items()),
            "route_pinned": bool(pinned),
            "route_status": [
                {"platform": p, "account": a, "label": _routing.label(p, a),
                 "posted": bool(posted.get(p)),
                 "url": str((v.get("links") or {}).get(p) or "")}
                for p, a in route.items()] if pinned else [],
            "views": views, "likes": likes,
            "links": v.get("links") or {},
            "metrics_at": v.get("metrics_at", ""),
            "approved": bool(v.get("approved")),
            "thumb": bool(v.get("thumb")),
            "expired": not Path(v.get("edited", "")).exists(),
            "review_in": publishing.review_minutes_left(cfg, v),
            "gate_ok": (v.get("gate") or {}).get("ok"),
            "gate_reasons": (v.get("gate") or {}).get("reasons") or [],
            "gate_override": bool(v.get("gate_override")),
            "errors": v.get("post_errors") or {},
            "ai_copy": v.get("ai_copy") if isinstance(v.get("ai_copy"), dict) else None,
        })
    queue.sort(key=lambda r: -r["views"])
    ALLCLIPS = queue
    with _WAKEMUT:
        sched = {
            "every_h": _SCHED["every_h"],
            "paused": _SCHED["paused"],
            "next_in": ("" if not _SCHED["next"] or _SCHED["paused"] else
                        f"{max(0, int((_SCHED['next'] - time.time()) // 60))} min"),
        }
    system_on = _system_on(cfg)
    cfgpub = {
        "whitelist": cfg.get("sources", {}).get("whitelist", []),
        "targets": targets,
        "highlights": cfg.get("long_video_highlights", {}),
        "hook": cfg.get("hook", {}),
        "music": cfg.get("edit", {}).get("music", {}).get("path") if cfg.get("edit", {}).get("music") else None,
        "karaoke": cfg.get("edit", {}).get("karaoke", {}).get("enabled", False),
        "mode": publishing.effective(cfg),
        "mode_fallback": publishing.gate_off_fallback(cfg),
        "review_minutes": float((cfg.get("post") or {}).get("review_minutes", 30) or 0),
        "discover": bool(((cfg.get("sources") or {}).get("discover") or {}).get("enabled")),
        "youtube_privacy": str(((cfg.get("post") or {}).get("youtube") or {})
                               .get("privacy") or "public"),
        "watermark": cfg.get("edit", {}).get("watermark"),
        "alerts_webhook": (cfg.get("alerts") or {}).get("webhook_url", ""),
        "genres": _genre_mix(cfg),
        "clips_per_run": cfg.get("fetch", {}).get("clips_per_run", 2),
        "stock_enabled": bool(cfg.get("sources", {}).get("stock", {}).get("enabled", False)),
        "ai_enabled": bool((cfg.get("ai") or {}).get("enabled")),
        "ai_model": str((cfg.get("ai") or {}).get("model") or ""),
        "ai_auto": bool((cfg.get("ai") or {}).get("auto_model")),
        "ai_tasks": {str(k): str(v) for k, v in
                     ((cfg.get("ai") or {}).get("tasks") or {}).items()},
        "ai_edit_enabled": bool((((cfg.get("edit") or {}).get("ai_edit") or {}).get("enabled"))),
        "ai_copy_enabled": bool((cfg.get("ai") or {}).get("copy_enabled")),
        "ai_copy_variants": int((cfg.get("ai") or {}).get("copy_variants") or 1),
        "ai_translate_to": str((cfg.get("ai") or {}).get("translate_to") or ""),
        "ai_base": str((cfg.get("ai") or {}).get("base_url") or ""),
        "ai_local": _ai_is_local(cfg),
        "ai_provider": _ai_provider(cfg),
        "motion_enabled": bool((cfg.get("edit", {}).get("motion") or {}).get("enabled", True)),
        "scene_enabled": bool((cfg.get("edit", {}).get("scene_snap") or {}).get("enabled", True)),
        "whisper_model": str((cfg.get("edit", {}).get("whisper") or {}).get("model") or "tiny"),
        "whisper_by_genre": {str(k): str(v) for k, v in
                             ((cfg.get("edit", {}).get("whisper") or {}).get("by_genre") or {}).items()},
        "subs_enabled": bool(cfg.get("edit", {}).get("subtitles", {}).get("enabled", False)),
        "spacing_minutes": float((cfg.get("post") or {}).get("spacing_minutes", 0) or 0),
        "max_per_run": int((cfg.get("post") or {}).get("max_per_run", 0) or 0),
        "caption": bool((cfg.get("caption") or {}).get("enabled", True)),
        "quality": bool((cfg.get("quality") or {}).get("enabled", True)),
    }
    payload = {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "stats": {
            "clips": sum(1 for k2 in st.d if not k2.startswith("_")),
            "edited": len(queue),
            "posted": sum(1 for q in queue if q["done"]),
            "pending": sum(1 for q in queue if not q["done"] and not q["held_route"]),
            "held_route": sum(1 for q in queue if q["held_route"]),
            "views": sum(q["views"] for q in queue),
            "with_results": sum(1 for q in queue if q["views"]),
            "winners": [q["key"] for q in queue[:3] if q["views"]],
            "posted_today": sum(posted_today.values()),
            "posted_today_platforms": posted_today,
            "posted_today_accounts": posted_today_acct,
        },
        "system_on": system_on,
        "transcribing": _proc_running("transcribe"),
        "jobs": _jobs_state(cfg),
        "jobs_stopped": _stopped_state(cfg=cfg),
        "queue": queue,
        "scheduler": sched,
        "config": cfgpub,
        "max_per_day": int(cfg.get("post", {}).get("max_per_day", 8)),
        "keep_hours": float((cfg.get("storage") or {}).get("keep_hours", 24)),
    }
    from .creds import masked_snapshot
    from . import learn
    payload["creds"] = masked_snapshot()
    payload["platforms"] = _platform_status(cfg, posted_today_acct)
    payload["secret_paths"] = _secret_paths()
    payload["google_client"] = _google_client_info()
    payload["paths"] = {"data": str(cfg["_paths"]["data"]),
                        "state": str(cfg["_paths"]["state"]),
                        "out": str(cfg["_paths"]["out"])}
    payload["path_warnings"] = _path_warnings(cfg)
    payload["insights"] = learn.summary(st)  # which hooks are earning views
    payload["impact"] = _recent_impact(cfg["_paths"]["out"], cfg)
    from . import metrics as _metrics
    payload["pages"] = _metrics.page_summary(st)  # which page earns the views
    from . import health
    payload["health"] = health.snapshot(cfg, st, targets)
    from . import heartbeat as _heartbeat
    payload["liveness"] = {"status": _heartbeat.status(cfg),
                           "checks": _heartbeat.history(cfg)}
    from . import growth
    payload["growth"] = growth.report(cfg, st)  # views/day, followers, next cuts
    from . import trends as _trends
    payload["trends"] = _trends.load(cfg)  # last scan (None until one is run)
    return payload


ALLCLIPS: list = []
_TRIALS_LOCK = threading.Lock()


def _trial_urls(trial: dict) -> dict:
    from urllib.parse import quote
    tid = quote(str(trial.get("id") or ""), safe="")
    trial["output_url"] = f"/api/trial-video/{tid}?kind=output"
    trial["source_url"] = f"/api/trial-video/{tid}?kind=source"
    return trial


def _trials_payload(cfg: dict) -> dict:
    from urllib.parse import quote
    from . import trial_edit as te
    trials = [_trial_urls(t) for t in te.list_trials(cfg)]
    queue = sorted(te.load_queue(cfg), key=lambda x: x.get("created") or "", reverse=True)[:60]
    inv = te.inventory(cfg)
    models = [{"id": m["id"],
               "label": f"{m['id']} ({m.get('size', 0) / 1e9:.1f} GB, {m.get('tier')})"
               if m.get("size") else m["id"],
               "size": m.get("size") or 0, "tier": m.get("tier") or "",
               "thinking": bool(m.get("thinking")),
               "coder": bool(m.get("coder"))}
              for m in (inv.get("models") or []) if m.get("completion")]
    assets = te.asset_library(cfg)
    sources = []
    seen = set()
    for row in assets.get("files") or []:
        if row["path"] in seen:
            continue
        seen.add(row["path"])
        sources.append({"kind": "asset", "path": row["path"],
                        "label": f"Asset · {row['name']} · {row['mtime']}"})
    try:
        from .state import State
        st = State(cfg["_paths"]["state"])
        for key, v in st.d.items():
            if key.startswith("_") or not isinstance(v, dict):
                continue
            p = str(v.get("edited") or "")
            if not p or p in seen or not Path(p).is_file():
                continue
            seen.add(p)
            label = str(v.get("title") or "clip")[:45]
            sources.append({"kind": "clip", "path": p,
                            "label": f"Clip · {label} · {Path(p).name}"})
    except Exception:
        pass
    templates = te.platform_templates(cfg)
    platforms = [{"id": k, "label": v.get("label") or k,
                  "style": v.get("style") or "clean",
                  "vertical": bool(v.get("vertical", True)),
                  "max_seconds": v.get("max_seconds") or 30}
                 for k, v in templates.items()]
    tcfg = cfg.get("trial_edit") or {}
    return {"trials": trials, "queue": queue, "assets": assets,
            "sources": sources, "models": models, "platforms": platforms,
            "styles": list(te.STYLES), "default_platform": te.platform_default(cfg),
            "default_style": "", "default_size": int(tcfg.get("size", 720) or 720),
            "default_max_seconds": float(tcfg.get("max_seconds", 25) or 25),
            "active_job": _proc_running("trialqueue"),
            "trial_root": str(te.trial_root(cfg)),
            "asset_dirs": assets.get("dirs") or []}


def _trial_num(value, default=None):
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _trial_run_api(cfg: dict, body: dict) -> tuple[dict, int]:
    from urllib.parse import quote
    from . import trial_edit as te
    source = str(body.get("source") or "").strip()
    if not source:
        return {"ok": False, "error": "choose a source video or paste a local path"}, 400
    if not _TRIALS_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "a trial render or model compare is already running — wait"}, 409
    try:
        size = int(body.get("size")) if str(body.get("size") or "") in ("720", "1080") else None
        platform = str(body.get("platform") or "").strip() or None
        style = str(body.get("style") or "").strip() or None
        model = str(body.get("model") or "").strip() or None
        if model == "auto":
            model = None
        res = te.render_trial(
            cfg, source, platform=platform, style=style, model=model, size=size,
            max_seconds=_trial_num(body.get("max_seconds")),
            notes=str(body.get("notes") or "")[:500],
            no_ai=bool(body.get("no_ai")), no_text=bool(body.get("no_text")),
            transcribe=not bool(body.get("no_transcribe")))
    finally:
        _TRIALS_LOCK.release()
    if res.get("id"):
        tid = quote(str(res["id"]), safe="")
        res["output_url"] = f"/api/trial-video/{tid}?kind=output"
        res["source_url"] = f"/api/trial-video/{tid}?kind=source"
    return {"ok": bool(res.get("ok")), "trial": res,
            "id": res.get("id") or "", "error": res.get("error") or ""}, (200 if res.get("id") else 400)


def _trial_compare_api(cfg: dict, body: dict) -> tuple[dict, int]:
    from urllib.parse import quote
    from . import trial_edit as te
    source = str(body.get("source") or "").strip()
    if not source:
        return {"ok": False, "error": "choose a source video or paste a local path"}, 400
    if not _TRIALS_LOCK.acquire(blocking=False):
        return {"ok": False, "error": "a trial render or model compare is already running — wait"}, 409
    try:
        size = int(body.get("size")) if str(body.get("size") or "") in ("720", "1080") else None
        payload = te.compare_models(
            cfg, source,
            platform=str(body.get("platform") or "").strip() or None,
            style=str(body.get("style") or "").strip() or None,
            notes=str(body.get("notes") or "")[:500], size=size,
            max_seconds=_trial_num(body.get("max_seconds"), 8.0))
    finally:
        _TRIALS_LOCK.release()
    for row in payload.get("results") or []:
        if row.get("trial_id"):
            tid = quote(str(row["trial_id"]), safe="")
            row["output_url"] = f"/api/trial-video/{tid}?kind=output"
            row["source_url"] = f"/api/trial-video/{tid}?kind=source"
    return payload, (200 if payload.get("ok") else 400)


def _trial_queue_api(cfg: dict, body: dict) -> tuple[dict, int]:
    from . import trial_edit as te
    source = str(body.get("source") or "").strip()
    size = int(body.get("size")) if str(body.get("size") or "") in ("720", "1080") else None
    payload, code = te.enqueue_trial(
        cfg, source, platform=str(body.get("platform") or "").strip() or None,
        style=str(body.get("style") or "").strip() or None,
        model=str(body.get("model") or "").strip() or None,
        notes=str(body.get("notes") or "")[:500],
        max_seconds=_trial_num(body.get("max_seconds")), size=size,
        no_ai=bool(body.get("no_ai")), no_text=bool(body.get("no_text")),
        transcribe=not bool(body.get("no_transcribe")))
    if code != 200 or not payload.get("ok"):
        return payload, code
    proc = Handler.procs.get("trialqueue")
    started = False
    if proc is None or proc.poll() is not None:
        logf = _open_log(Path(cfg["_paths"]["out"]).parent / "trialqueue.log")
        logf.write(f"\n===== trial queue {time.strftime('%F %T')} =====\n")
        logf.flush()
        cmd = [sys.executable, str(PROJECT / "main.py"), "edit-trial-queue"]
        if Handler.config_path is not None:
            cmd += ["--config", str(Handler.config_path)]
        p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                             start_new_session=True, cwd=str(PROJECT), env=_job_env())
        _track("trialqueue", p)
        logf.close()
        started = True
    payload["worker_started"] = started
    return payload, 200


def _genre_mix(cfg: dict) -> str:
    from .state import State
    from collections import Counter
    st = State(cfg["_paths"]["state"])
    counts = Counter(v.get("genre", "auto") for k, v in st.d.items() if not k.startswith("_"))
    return ", ".join(f"{g}×{n}" for g, n in counts.most_common()) or "none yet"


class Handler(BaseHTTPRequestHandler):
    cfg: dict = {}
    procs: dict = {}
    _cfg_sig: tuple[int, int] | None = None
    _cfg_lock = threading.Lock()

    def log_message(self, *a):  # silence request spam
        pass

    @classmethod
    def _reload_config(cls) -> dict:
        """Pick up a config.json another process (or the user) just wrote.

        Each dashboard process caches its config. Without this, a source or
        account setting saved in the web dashboard stayed invisible to a
        desktop server until restart, even though the window refreshed.
        """
        path = cls.config_path
        if path is None:
            return cls.cfg
        sig = _cfg_signature(path)
        if sig is None:
            return cls.cfg
        with cls._cfg_lock:
            if cls._cfg_sig != sig:
                try:
                    from .config import load_config
                    cls.cfg = load_config(str(path))
                    cls._cfg_sig = sig
                except Exception as e:
                    print(f"[dashboard] config reload skipped: {e}", flush=True)
        return cls.cfg

    def _send(self, code: int, body: str, ctype: str, extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")  # dashboard must always be current
        self.send_header("Content-Length", str(len(body.encode())))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body.encode())

    def _json(self, payload: dict, code: int = 200) -> None:
        self._send(code, json.dumps(payload), "application/json")

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            return self._send(200, _GLANG, "text/html; charset=utf-8")
        cfg = self._reload_config()
        if self.path == "/api/plan":
            return self._json({"text": _plan_text(cfg)})
        if self.path == "/api/ai/models":
            from . import scoring
            ai = _config.ai_settings(cfg)
            got = scoring.list_models(ai, detail=True)
            local = scoring.is_local(ai)
            got["auto_on"] = bool(ai.get("auto_model"))
            got["local"] = local
            got["tasks"] = [{"id": k, "label": str(v.get("label") or k)}
                            for k, v in scoring.TASKS.items()]
            from . import aicache
            got["cache"] = aicache.stats(Path(cfg["_paths"]["data"]) / "ai_cache.json")
            # Always compute the picks for a local endpoint (not only while the
            # toggle is on), so flipping the toggle shows the choice without
            # another round-trip to Ollama.
            if local:
                got["auto"] = scoring.auto_picks(ai, listing=got)
            elif got["auto_on"]:
                got["auto_note"] = "automatic picking applies to a local endpoint only"
            return self._json(got)
        if self.path == "/api/trials":
            try:
                return self._json(_trials_payload(cfg))
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        if self.path.startswith("/api/trial-video/"):
            return self._stream_trial()
        if self.path == "/api/state":
            try:
                payload = _state_payload(cfg)
                payload["rev"] = _file_revision(cfg)
                return self._json(payload)
            except Exception as e:
                return self._json({"error": str(e)}, 500)
        if self.path.startswith("/api/changes"):
            # Long-poll: both dashboards wait here instead of only looking every
            # 5 s. The files are shared between the desktop and web servers, so
            # a save in either process wakes every open window.
            from urllib.parse import parse_qs, urlparse
            since = (parse_qs(urlparse(self.path).query).get("rev") or [""])[0]
            deadline = time.time() + 20.0
            now_rev = _file_revision(cfg)
            while now_rev == since and time.time() < deadline:
                time.sleep(0.35)
                now_rev = _file_revision(self._reload_config())
            try:
                return self._json({"rev": now_rev, "changed": now_rev != since})
            except (BrokenPipeError, ConnectionResetError):
                return
        if self.path.startswith("/api/thumb/"):
            return self._stream_small("thumb", "image/jpeg")
        if self.path.startswith("/api/clip/") and self.path.endswith("/copy"):
            from urllib.parse import unquote
            key = unquote(self.path[len("/api/clip/"):-len("/copy")])
            payload, code = _copy_view(self.cfg, key)
            return self._json(payload, code)
        if self.path.startswith("/api/clip/"):
            return self._stream_clip()
        if self.path.startswith("/logs/"):
            name = Path(self.path).name  # no traversal
            if name.rsplit(".", 1)[-1] != "log" or not name[:-4].isalnum():
                return self._json({"error": "log not found"}, 404)  # only our own *.log files
            p = Path(self.cfg["_paths"]["out"]).parent / f"{name}"
            body = p.read_text(errors="replace")[-20000:] if p.exists() else "log not created yet"
            return self._send(200, f"<pre style='white-space:pre-wrap;background:#0a0b14;color:#cfe;padding:20px'>{body}</pre>", "text/html; charset=utf-8")
        return self._json({"error": "not found"}, 404)

    def _stream_small(self, field: str, ctype: str):
        """Serve a small state-referenced file (thumb, ...) without Range logic."""
        from urllib.parse import unquote
        from .state import State
        key = unquote(self.path[len("/api/" + field + "/"):])
        st = State(self.cfg["_paths"]["state"])
        f = st.d.get(key, {}).get(field)
        if not f or not Path(f).exists():
            return self._send(404, "no " + field, "text/plain")
        body = Path(f).read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "max-age=300")
        self.end_headers()
        self.wfile.write(body)

    # --- clip streaming with Range support (video seeking) -------------------
    def _stream_clip(self):
        from urllib.parse import unquote
        from .state import State
        raw = unquote(self.path[len("/api/clip/"):])
        key, _sep, query = raw.partition("?")
        # ?download=1 turns the same stream into a save-as, so a clip can be
        # kept after the preview window deletes it from disk.
        download = "download=1" in query
        st = State(self.cfg["_paths"]["state"])
        item = st.d.get(key, {})
        f = item.get("edited") or item.get("path")
        if not f or not Path(f).exists():
            return self._json({"error": "clip file not found"}, 404)
        path, size = Path(f), Path(f).stat().st_size
        rng = self.headers.get("Range", "")
        start, end = 0, size - 1
        code = 200
        if rng.startswith("bytes="):
            try:
                s, e = rng[6:].split("-", 1)
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                end = min(end, size - 1)
                code = 206
            except ValueError:
                return self._json({"error": "bad range"}, 400)
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")  # re-cuts replace files in place
        self.send_header("Content-Length", str(length))
        if download:
            self.send_header("Content-Disposition",
                             f'attachment; filename="{_download_name(key)}"')

        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def _stream_trial(self):
        from urllib.parse import parse_qs, unquote, urlparse
        from . import trial_edit as te
        parsed = urlparse(self.path)
        tid = unquote(parsed.path[len("/api/trial-video/"):])
        kind = (parse_qs(parsed.query).get("kind") or ["output"])[0]
        run_dir = te.trial_run_dir(self._reload_config(), tid)
        if not run_dir:
            return self._json({"error": "trial preview not found"}, 404)
        plan = te._read_run_plan(run_dir)
        if kind == "source":
            raw = str(plan.get("source") or "")
            path = Path(raw) if raw else None
            if path is None:
                return self._json({"error": "source file not recorded"}, 404)
        else:
            raw = str(plan.get("output") or (run_dir / "trial.mp4"))
            path = Path(raw)
            try:
                path.resolve().relative_to(run_dir.resolve())
            except ValueError:
                return self._json({"error": "invalid trial output path"}, 403)
        if not path or not path.is_file():
            return self._json({"error": "video file not found"}, 404)
        size = path.stat().st_size
        rng = self.headers.get("Range", "")
        start, end, code = 0, max(0, size - 1), 200
        if rng.startswith("bytes="):
            try:
                s, e = rng[6:].split("-", 1)
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                end = min(end, size - 1)
                code = 206
            except ValueError:
                return self._json({"error": "bad range"}, 400)
        if start < 0 or start > end or start >= size:
            return self._json({"error": "bad range"}, 416)
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4" if path.suffix.lower() == ".mp4" else "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with path.open("rb") as fh:
            fh.seek(start)
            left = length
            while left > 0:
                chunk = fh.read(min(65536, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    config_path: Path | None = None

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return {}

    def do_DELETE(self):
        if self.path.startswith("/api/trials/"):
            from urllib.parse import unquote
            from . import trial_edit as te
            tid = unquote(self.path[len("/api/trials/"):])
            payload, code = te.delete_trial(self._reload_config(), tid)
            return self._json(payload, code)
        if not self.path.startswith("/api/clip/"):
            return self._json({"error": "not found"}, 404)
        from urllib.parse import unquote
        from .state import State
        key = unquote(self.path[len("/api/clip/"):])
        st = State(self.cfg["_paths"]["state"])
        item = st.d.get(key)
        if not item:
            return self._json({"error": "unknown clip"}, 404)
        removed = 0
        for fkey in ("edited", "path"):
            f = item.get(fkey)
            if f and Path(f).exists():
                Path(f).unlink()
                removed += 1
        st.d.pop(key, None)
        st._save()
        return self._json({"deleted": True, "files": removed, "key": key})

    def do_POST(self):
        # A save made in the other dashboard must be visible to this action too,
        # not just to the next /api/state read (e.g. "send test" after saving
        # the alert webhook in a different process).
        self._reload_config()
        if self.path == "/api/trials/run":
            payload, code = _trial_run_api(self.cfg, self._read_json())
            return self._json(payload, code)
        if self.path == "/api/trials/compare":
            payload, code = _trial_compare_api(self.cfg, self._read_json())
            return self._json(payload, code)
        if self.path == "/api/trials/queue":
            payload, code = _trial_queue_api(self.cfg, self._read_json())
            return self._json(payload, code)
        if self.path.startswith("/api/trials/") and self.path.endswith("/approve"):
            from urllib.parse import unquote
            from . import trial_edit as te
            tid = unquote(self.path[len("/api/trials/"):-len("/approve")])
            body = self._read_json()
            payload, code = te.set_trial_approval(self.cfg, tid, bool(body.get("value", True)))
            return self._json(payload, code)
        if self.path == "/api/ai/test":
            payload, code = _probe_ai(self.cfg)
            return self._json(payload, code)
        if self.path == "/api/ai/cache/clear":
            from . import aicache
            path = Path(self.cfg["_paths"]["data"]) / "ai_cache.json"
            return self._json({"cleared": aicache.clear(path),
                               "cache": aicache.stats(path)})
        if self.path == "/api/ai/compare":
            task = str(self._read_json().get("task") or "rank")
            payload, code = _ai_compare(self.cfg, task)
            return self._json(payload, code)
        if self.path.startswith("/api/clip/") and self.path.endswith("/copy/regenerate"):
            from urllib.parse import unquote
            key = unquote(self.path[len("/api/clip/"):-len("/copy/regenerate")])
            payload, code = _copy_regen(self.cfg, key)
            return self._json(payload, code)
        if self.path.startswith("/api/clip/") and self.path.endswith("/copy"):
            from urllib.parse import unquote
            key = unquote(self.path[len("/api/clip/"):-len("/copy")])
            payload, code = _copy_save(self.cfg, key, self._read_json())
            return self._json(payload, code)
        if self.path.startswith("/api/clip/") and self.path.endswith("/approve"):
            from urllib.parse import unquote
            from .state import State
            key = unquote(self.path[len("/api/clip/"):-len("/approve")])
            st = State(self.cfg["_paths"]["state"])
            if key not in st.d:
                return self._json({"error": "unknown clip"}, 404)
            st.set_approved(key, True)
            return self._json({"approved": True, "key": key})
        if self.path.startswith("/api/reclip/"):
            from urllib.parse import unquote
            key = unquote(self.path[len("/api/reclip/"):])
            from .state import State
            st = State(self.cfg["_paths"]["state"])
            base = key.split("#", 1)[0]
            if base not in st.d or not st.d[base].get("source_url"):
                return self._json({"error": "no source_url recorded; cannot re-clip"}, 404)
            proc = Handler.procs.get("reclip")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False, "error": "a reclip is already running"})
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "reclip.log")
            logf.write(f"\n===== reclip {key} {time.strftime('%F %T')} =====\n")
            logf.flush()
            p = subprocess.Popen(
                [sys.executable, str(PROJECT / "main.py"), "reclip", key],
                stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("reclip", p)
            logf.close()
            return self._json({"started": True, "key": key, "log": "/logs/reclip.log"})
        if self.path == "/api/pull":
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            url = (body.get("url") or "").strip()
            if not url.startswith("http"):
                return self._json({"started": False, "error": "paste a video URL"}, 400)
            proc = Handler.procs.get("pull")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False, "error": "a pull is already running"})
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "pull.log")
            logf.write(f"\n===== pull {time.strftime('%F %T')} {url} =====\n")
            logf.flush()
            p = subprocess.Popen([sys.executable, str(PROJECT / "main.py"), "pull", url],
                                 stdout=logf, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("pull", p)
            logf.close()
            return self._json({"started": True, "log": "/logs/pull.log"})
        if self.path == "/api/retranscribe":
            body = self._read_json()
            name = str(body.get("source") or "").strip()
            model = str(body.get("model") or "").strip()
            genre = str(body.get("genre") or "auto").strip().lower()
            if model and model not in WHISPER_MODELS:
                return self._json({"started": False,
                                   "error": f"transcript model must be one of {', '.join(WHISPER_MODELS)}"}, 400)
            if genre not in WHISPER_GENRES:
                genre = "auto"
            from . import bench
            src = bench.find_source(self.cfg, name)
            if src is None:
                return self._json({"started": False,
                                   "error": f"no downloaded source named {Path(name).name} — run the pipeline once so it lands in data/raw"}, 404)
            proc = Handler.procs.get("transcribe")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False, "error": "a re-transcription is already running"})
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "transcribe.log")
            logf.write(f"\n===== transcribe {src.name} as {model or genre} "
                       f"{time.strftime('%F %T')} =====\n")
            logf.flush()
            cmd = [sys.executable, str(PROJECT / "main.py"), "transcribe", str(src),
                   "--genre", genre]
            if model:
                cmd += ["--model", model]
            if self.config_path is not None:   # this dashboard's config, not the default
                cmd += ["--config", str(self.config_path)]
            p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("transcribe", p)
            logf.close()
            return self._json({"started": True, "source": src.name,
                               "model": model or "genre pick",
                               "log": "/logs/transcribe.log"})
        if self.path.startswith("/api/clip/") and self.path.endswith("/override"):
            from urllib.parse import unquote
            from .state import State
            key = unquote(self.path[len("/api/clip/"):-len("/override")])
            body = self._read_json()
            st = State(self.cfg["_paths"]["state"])
            if key not in st.d:
                return self._json({"error": f"unknown clip {key}"}, 404)
            allow = bool(body.get("value", True))
            st.set_meta(key, gate_override=allow)
            if not allow:  # re-run the checks from scratch on the next post
                st.d[key].pop("gate", None)
                st._save()
            return self._json({"ok": True, "key": key, "override": allow})
        if self.path.startswith("/api/clip/") and self.path.endswith("/recut"):
            from urllib.parse import unquote
            from .state import State
            key = unquote(self.path[len("/api/clip/"):-len("/recut")])
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            try:
                start = float(body.get("start") or 0.0)
                dur = float(body.get("dur") or 45.0)
            except (TypeError, ValueError):
                return self._json({"started": False, "error": "start/length must be numbers"}, 400)
            grade = str(body.get("grade") or "")
            zoom = bool(body.get("zoom", True))
            if start < 0 or not 5 <= dur <= 180:
                return self._json({"started": False, "error": "pick a trim: start ≥ 0, length 5–180s"}, 400)
            if grade not in ("", "warm", "cool", "pop", "mono", "cinema"):
                return self._json({"started": False, "error": "unknown grade"}, 400)
            st = State(self.cfg["_paths"]["state"])
            if key not in st.d:
                return self._json({"error": "unknown clip"}, 404)
            proc = Handler.procs.get("recut")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False, "error": "a re-cut is already running"})
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "recut.log")
            logf.write(f"\n===== recut {key} start={start} dur={dur} grade={grade} =====\n")
            logf.flush()
            cmd = [sys.executable, str(PROJECT / "main.py"), "recut", key,
                   "--start", str(start), "--dur", str(dur)]
            if grade:
                cmd += ["--grade", grade]
            if not zoom:
                cmd.append("--no-zoom")
            p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("recut", p)
            logf.close()
            return self._json({"started": True, "key": key, "log": "/logs/recut.log"})
        if self.path == "/api/setup/creds":
            return self._json(_save_credentials(self._read_json()))
        if self.path == "/api/open":
            body = self._read_json()
            which = (body.get("which") or "").strip().lower()
            target = _folder_targets(self.cfg).get(which)
            if target is None:
                return self._json({"opened": False, "error": "unknown folder"}, 400)
            ok, err = _open_folder(target)
            return self._json({"opened": ok, "path": str(target),
                               **({"error": err} if err else {})})
        if self.path == "/api/setup/validate":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            if plat not in (*_PLATFORMS, "stock"):
                return self._json({"ok": False, "msg": f"unknown platform {plat}"}, 400)
            try:
                return self._json(_validate_platform(plat, (body.get("account") or "").strip() or None))
            except Exception as e:
                return self._json({"ok": False, "msg": f"{type(e).__name__}: {e}"}, 200)
        if self.path == "/api/accounts/add":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            if plat not in _PLATFORMS:
                return self._json({"ok": False, "error": f"unknown platform {plat}"}, 400)
            try:
                from . import accounts as _accounts
                rec = _accounts.add(plat, (body.get("label") or "").strip())
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True, "account": rec})
        if self.path == "/api/accounts/update":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            aid = (body.get("id") or "").strip()
            fields = {k: body[k] for k in ("label", "enabled", "max_per_day", "accepts")
                      if k in body}
            try:
                from . import accounts as _accounts
                rec = _accounts.update(plat, aid, **fields)
            except (ValueError, TypeError) as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True, "account": rec})
        if self.path == "/api/accounts/delete":
            body = self._read_json()
            try:
                from . import accounts as _accounts
                _accounts.remove((body.get("platform") or "").strip(), (body.get("id") or "").strip())
            except ValueError as e:
                return self._json({"ok": False, "error": str(e)}, 400)
            return self._json({"ok": True})
        if self.path == "/api/accounts/creds":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            aid = (body.get("id") or "").strip()
            if plat not in _PLATFORMS or not aid:
                return self._json({"ok": False, "error": "platform and account id are required"}, 400)
            from . import accounts as _accounts
            if _accounts.missing(plat, {"id": aid}) and not body.get("values"):
                return self._json({"ok": False, "error": "nothing to save"}, 400)
            _accounts.set_creds(plat, aid, body.get("values") or {})
            if body.get("clear"):
                _accounts.clear_creds(plat, aid, [n for n in body["clear"] if n])
            return self._json({"ok": True, "missing": _accounts.missing(plat, {"id": aid})})
        if self.path == "/api/accounts/refresh":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            aid = (body.get("id") or "").strip() or None
            from . import tokens
            ok, msg = tokens.refresh(plat, aid)
            return self._json({"ok": ok, "msg": msg})
        if self.path == "/api/setup/connect":
            body = self._read_json()
            plat = (body.get("platform") or "").strip()
            if plat not in ("tiktok", "instagram", "facebook"):
                return self._json({"started": False,
                                   "error": "connect works for tiktok, instagram and facebook"}, 400)
            proc = Handler.procs.get("connect")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False,
                                   "error": "a sign-in window is already open — finish it first"})
            aid = (body.get("account") or "").strip()
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "connect.log")
            logf.write(f"\n===== connect {plat} {aid or 'primary'} {time.strftime('%F %T')} =====\n")
            logf.flush()
            cmd = [sys.executable, str(PROJECT / "main.py"), "connect", plat]
            if aid:
                cmd += ["--account", aid]
            p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                 start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("connect", p)
            logf.close()
            return self._json({"started": True, "log": "/logs/connect.log",
                               "note": "your browser is opening the provider's sign-in page"})
        if self.path == "/api/setup/youtube/connect":
            sec, tok = _yt_files()
            if not sec.exists():
                return self._json({"started": False,
                                   "error": "paste your client_secret.json above and save first"}, 400)
            try:
                import google_auth_oauthlib  # noqa: F401
                import googleapiclient  # noqa: F401
            except ImportError:
                return self._json({"started": False, "error": "YouTube needs the Google client — "
                                   "pip install -r requirements-posters.txt, then try again"}, 400)
            proc = Handler.procs.get("ytauth")
            if proc is not None and proc.poll() is None:
                return self._json({"started": False, "error": "an authorization window is already open"})
            body = self._read_json()
            aid = (body.get("account") or "").strip()
            force = bool(body.get("reauthorize"))
            logf = _open_log(Path(self.cfg["_paths"]["out"]).parent / "ytauth.log")
            logf.write(f"\n===== youtube {'re-authorize' if force else 'connect'} {aid or 'primary'} {time.strftime('%F %T')} =====\n")
            logf.flush()
            cmd = _youtube_auth_cmd(aid, force)
            p = subprocess.Popen(
                cmd, stdout=logf, stderr=subprocess.STDOUT,
                start_new_session=True, cwd=str(PROJECT), env=_job_env())
            _track("ytauth", p)
            logf.close()
            return self._json({"started": True, "log": "/logs/ytauth.log",
                               "note": "a browser window should open to authorize — pick your YouTube account"})
        if self.path == "/api/setup/config":
            return self._json(_apply_config(self, self._read_json()))
        if self.path == "/api/alerts/test":
            url = ((self.cfg.get("alerts") or {}).get("webhook_url") or "").strip()
            if not url:
                return self._json({"sent": False, "error": "no webhook saved yet"}, 400)
            from . import alerts as _alerts
            from .state import State as _St
            ok = _alerts.notify(self.cfg, _St(self.cfg["_paths"]["state"]),
                                f"test:{time.time()}", "ClipForge test alert",
                                "If you can read this on your phone, alerts work.",
                                min_interval=0)
            if not ok:
                return self._json({"sent": False,
                                   "error": "the endpoint did not accept it — check the URL "
                                            "(the service log has the exact error)"}, 502)
            return self._json({"sent": True})
        if self.path == "/api/sched/config":
            body = self._read_json()
            try:
                every = float(body.get("every_h"))
            except (TypeError, ValueError):
                return self._json({"error": "every_h must be a number of hours"}, 400)
            if not 0 <= every <= 168:
                return self._json({"error": "interval must be 0-168 hours (0 = off)"}, 400)
            res = _apply_config(self, {"schedule_every_h": every,
                                       "schedule_paused": False})
            with _WAKEMUT:
                _SCHED["every_h"] = every
                _SCHED["paused"] = False
                _SCHED["next"] = time.time() + every * 3600 if every else 0.0
                _SCHED["wake"].set()
            return self._json({"every_h": every, "paused": False,
                               "saved": bool(res.get("saved")),
                               "warning": None if res.get("saved") else res.get("error")})
        if self.path == "/api/stop":
            body = self._read_json()
            try:
                pid = int(body.get("pid") or 0)
            except (TypeError, ValueError):
                pid = None
            return self._json(_stop_job(str(body.get("name") or ""), self.cfg,
                                        pid=pid))
        if self.path == "/api/system":
            body = self._read_json()
            on = body.get("enabled")
            if not isinstance(on, bool):
                on = str(on).strip().lower() not in ("", "0", "false", "off", "no")
            res = _apply_config(self, {"system_enabled": on})
            with _WAKEMUT:
                if on and _SCHED["every_h"] and not _SCHED["paused"]:
                    # resume the timer from now instead of firing a catch-up run;
                    # a deliberate scheduler Pause is a separate switch and stays
                    _SCHED["next"] = time.time() + _SCHED["every_h"] * 3600
                _SCHED["wake"].set()
            return self._json({"saved": bool(res.get("saved")), "enabled": on,
                               "error": res.get("error") if not res.get("saved") else None})
        if self.path == "/api/sched/pause":
            res = _apply_config(self, {"schedule_paused": True})
            with _WAKEMUT:
                _SCHED["paused"] = True
                _SCHED["wake"].set()
            return self._json({"paused": True, "saved": bool(res.get("saved"))})
        if self.path == "/api/sched/resume":
            res = _apply_config(self, {"schedule_paused": False})
            with _WAKEMUT:
                _SCHED["paused"] = False
                if _SCHED["every_h"]:
                    # re-arm the timer instead of firing an instant catch-up run
                    _SCHED["next"] = time.time() + _SCHED["every_h"] * 3600
                _SCHED["wake"].set()
            return self._json({"paused": False, "next_in": _SCHED["every_h"],
                               "saved": bool(res.get("saved"))})
        if not self.path.startswith("/api/run/"):
            return self._json({"error": "not found"}, 404)
        what = self.path.rsplit("/", 1)[-1]
        if what in ("once", "post") and not _system_on(self.cfg):
            return self._json({"started": False,
                               "error": "the system is OFF — turn it on (top right) to run or post"})
        return self._json(_spawn(what, self.cfg))


def _retention_loop(cfg: dict) -> None:
    """Keep posted videos previewable for storage.keep_hours, then delete files.

    Runs housekeeping on its own — runs/posts do it too, but this catches clips
    even if the pipeline is idle for days."""
    from .state import State, sweep_retention
    while True:
        time.sleep(1800)
        try:
            cfg = Handler._reload_config()  # keep_hours can change in either dashboard
            removed = sweep_retention(cfg, State(cfg["_paths"]["state"]))
            if removed:
                print(f"[retention] removed {removed} file(s) past the preview window", flush=True)
        except Exception as e:
            print(f"[retention] sweep skipped: {e}", flush=True)


def serve(cfg: dict, host: str = "127.0.0.1", port: int = 8787,
          every_h: float | None = None, config_path: str | None = None) -> None:
    Handler.cfg = cfg
    Handler.config_path = _config_file(cfg, config_path)
    # One beat now and one every 30 s: status and healthcheck use it to tell
    # "the dashboard is up" from "the scheduler quietly died" without a port.
    heartbeat.beat(cfg, port=port)
    threading.Thread(target=_retention_loop, args=(cfg,), daemon=True).start()
    # Auto-pilot setting persists in config["schedule"]["every_h"] so a
    # dashboard toggle survives a restart; --every still wins when given.
    _init_schedule(cfg, every_h)
    threading.Thread(target=_scheduler_loop, args=(cfg,), daemon=True).start()
    threading.Thread(target=_review_loop, args=(cfg,), daemon=True).start()
    threading.Thread(target=_run_guard_loop, daemon=True).start()
    if _SCHED["every_h"]:
        print(f"auto-pilot armed: 'once' every {_SCHED['every_h']:g} h "
              "(pause/change it in the dashboard)", flush=True)
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"ClipForge dashboard → http://{host}:{port}  (Ctrl+C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
