"""A tiny shared registry of long-running commands.

The dashboard knows the jobs it spawned through its Popen map, but a
`main.py once` typed into a terminal has nobody watching it. Every long command
announces itself in `data/running.json` (atomically rewritten), so the
dashboard's auto-stop can see and stop either kind. A dead pid is ignored, so a
crash or `kill -9` never leaves a zombie entry that blocks a later run.

Signals are sent to the job's whole process tree: its process group when it
leads one (dashboard spawns use `start_new_session`), otherwise just its
descendants — never the terminal's shared process group.
"""
import atexit
import json
import os
import signal
import threading
import time
from pathlib import Path

# Commands that can outlive a person's attention. `serve` is deliberately not
# here: the dashboard's own watchdog would then treat itself as a stuck job.
WATCHED = ("once", "post", "results", "doctor", "pull", "reclip", "recut",
           "transcribe", "bench", "trends")


def path(cfg: dict) -> Path:
    return Path(cfg["_paths"]["data"]) / "running.json"


def _read(cfg: dict) -> dict:
    try:
        raw = path(cfg).read_text()
    except (OSError, KeyError, TypeError):
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _write(cfg: dict, data: dict) -> None:
    try:
        p = path(cfg)
        if not data:   # nothing running: do not leave an empty file behind
            p.unlink(missing_ok=True)
            return
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, p)
    except (OSError, KeyError, TypeError):
        pass


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True   # somebody else's process; still running
    except OSError:
        return False
    # A zombie still answers signal 0 but is already gone; waiting on it
    # would burn the whole grace period.
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
        if state == "Z":
            return False
    except (OSError, IndexError):
        pass
    return True


def _rec(k: str, v) -> tuple[int, dict] | None:
    try:
        pid = int(k)
    except (TypeError, ValueError):
        return None
    if pid <= 0 or not isinstance(v, dict):
        return None
    return pid, v


def running(cfg: dict) -> list[dict]:
    """Live entries, oldest first. Stale pids are filtered, not deleted."""
    out: list[dict] = []
    for k, v in _read(cfg).items():
        rec = _rec(k, v)
        if rec is None:
            continue
        pid, v = rec
        if not _alive(pid):
            continue
        try:
            started = float(v.get("started") or 0)
        except (TypeError, ValueError):
            started = 0.0
        out.append({"pid": pid, "name": str(v.get("name") or "run"),
                    "started": started,
                    "source": str(v.get("source") or "cli")})
    return sorted(out, key=lambda e: e["started"])


def _on_term(signum, frame):
    raise SystemExit(128 + signum)


def _install_sigterm() -> None:
    """Exit through normal teardown so locks/files are released on stop."""
    try:
        if signal.getsignal(signal.SIGTERM) in (signal.SIG_DFL, None):
            signal.signal(signal.SIGTERM, _on_term)
    except (ValueError, OSError):   # not the main thread
        pass


def register(cfg: dict, name: str) -> int:
    """Announce this process; idempotent, and cleans up on normal exit."""
    pid = os.getpid()
    data = {}
    for k, v in _read(cfg).items():
        rec = _rec(k, v)
        if rec is not None and _alive(rec[0]):
            data[k] = v
    data[str(pid)] = {
        "name": name, "started": time.time(), "cwd": os.getcwd(),
        # set by webui for jobs it spawns; a terminal launch has no marker
        "source": "dashboard" if os.environ.get("CLIPFORGE_DASHBOARD") == "1" else "cli",
    }
    _write(cfg, data)
    atexit.register(unregister, cfg)
    _install_sigterm()
    return pid


def unregister(cfg: dict) -> None:
    data = _read(cfg)
    if data.pop(str(os.getpid()), None) is not None:
        _write(cfg, data)


def _forget(cfg: dict, pid: int) -> None:
    data = _read(cfg)
    if data.pop(str(pid), None) is not None:
        _write(cfg, data)


def _descendants(pid: int) -> list[int]:
    """Child pids of `pid`, deepest last, from /proc (Linux)."""
    kids: dict[int, list[int]] = {}
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return []
    for ent in entries:
        if not ent.name.isdigit():
            continue
        try:
            raw = (ent / "stat").read_text()
            ppid = int(raw.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        kids.setdefault(ppid, []).append(int(ent.name))
    out: list[int] = []
    stack = [pid]
    while stack:
        for child in kids.get(stack.pop(), []):
            out.append(child)
            stack.append(child)
    return out


def _signal(pid: int, sig: int) -> None:
    try:
        pgid = os.getpgid(pid)
    except OSError:
        pgid = None
    if pgid == pid:   # the job leads its own group: take the whole group
        try:
            os.killpg(pgid, sig)
            return
        except OSError:
            pass
    # A terminal run shares its shell's process group — never signal that.
    for child in reversed(_descendants(pid)):
        try:
            os.kill(child, sig)
        except OSError:
            pass
    try:
        os.kill(pid, sig)
    except OSError:
        pass


def log_stop(cfg: dict, name: str, reason: str) -> None:
    """Append the stop reason to the job's log, whichever guard stopped it."""
    try:
        log = Path(cfg["_paths"]["out"]).parent / f"{name}.log"
        with open(log, "a") as fh:
            fh.write(f"\n[stopped at {time.strftime('%F %T')} — {reason}]\n")
    except (OSError, KeyError, TypeError):
        pass


def watch_self(cfg: dict, name: str, tick: float = 60.0):
    """Stop this process when it outlives system.max_run_hours.

    The dashboard watchdog enforces the limit for everything it can see, but a
    run on a CI box or an SSH session has no dashboard behind it. This guard
    lives inside the run, so the same limit holds with or without one.
    Returns the daemon thread, or None when the limit is disabled.
    """
    from .config import max_run_hours
    limit_h = max_run_hours(cfg)
    if limit_h <= 0:
        return None
    limit_s = limit_h * 3600
    started = time.time()
    _install_sigterm()

    def loop():
        while True:
            time.sleep(max(0.05, tick))
            if time.time() - started < limit_s:
                continue
            reason = f"stopped automatically after {limit_h:g}h (system.max_run_hours)"
            print(f"[guard] {name}: {reason}", flush=True)
            log_stop(cfg, name, reason)
            try:
                from . import alerts
                alerts.auto_stop(cfg, [name], limit_h)
            except Exception as e:
                print(f"[guard] alert skipped: {type(e).__name__}: {e}", flush=True)
            stop(cfg, os.getpid(), grace=5)
            return

    t = threading.Thread(target=loop, name=f"run-guard:{name}", daemon=True)
    t.start()
    return t


def stop(cfg: dict, pid: int, grace: float = 8.0) -> bool:
    """Stop one registered run (and its children). True if it was running."""
    if pid <= 0 or not _alive(pid):
        _forget(cfg, pid)
        return False
    _signal(pid, signal.SIGTERM)
    deadline = time.time() + grace
    while time.time() < deadline and _alive(pid):
        time.sleep(0.2)
    if _alive(pid):
        _signal(pid, signal.SIGKILL)
        for _ in range(25):
            if not _alive(pid):
                break
            time.sleep(0.2)
    _forget(cfg, pid)
    return True
