"""Proof that the dashboard is alive, in one small file.

`serve` owns the scheduler, the auto-stop watchdog and review approvals, so a
dashboard that died is quietly a paused ClipForge. It touches
`data/heartbeat.json` every 30 s; `main.py status` reads that stamp and
`main.py healthcheck` (run by a timer) alerts when the beats stop.

No port check, no network call, no root: reading one file answers the question
whether the dashboard is in this process, in a container, or on another machine
sharing the data directory.
"""
import json
import os
import threading
import time
from pathlib import Path

STALE_S = 300.0   # three missed beats plus slack
EVERY_S = 30.0
KEEP_CHECKS = 24  # two hours of five-minute timer runs


def file(cfg: dict) -> Path:
    return Path(cfg["_paths"]["data"]) / "heartbeat.json"


def checks_file(cfg: dict) -> Path:
    return Path(cfg["_paths"]["data"]) / "health-checks.json"


def stamp(cfg: dict, port: int | None = None, pid: int | None = None) -> None:
    """Write one beat, atomically so a reader never sees half a file."""
    p = file(cfg)
    rec = {"at": time.time(), "pid": pid or os.getpid(), "port": port}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(rec, sort_keys=True))
        os.replace(tmp, p)
    except OSError:
        pass


def read(cfg: dict) -> dict:
    try:
        data = json.loads(file(cfg).read_text())
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def age(cfg: dict, now: float | None = None) -> float | None:
    """Seconds since the last beat, or None when the dashboard never ran."""
    rec = read(cfg)
    try:
        at = float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if at <= 0:
        return None
    return max(0.0, (now or time.time()) - at)


def alive(cfg: dict, now: float | None = None, stale_s: float = STALE_S) -> bool:
    a = age(cfg, now)
    return a is not None and a <= stale_s


def status(cfg: dict, now: float | None = None, stale_s: float = STALE_S) -> dict:
    """One dict for `status --json`, the rendered line, and healthcheck."""
    now = now or time.time()
    rec = read(cfg)
    a = age(cfg, now)
    try:
        pid = int(rec.get("pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    return {"alive": a is not None and a <= stale_s,
            "age_s": None if a is None else int(a),
            "pid": pid or None,
            "stale_s": int(stale_s)}


def history(cfg: dict, limit: int = 8) -> list[dict]:
    """The last finished checks, oldest first, for the dashboard."""
    try:
        data = json.loads(checks_file(cfg).read_text())
    except (OSError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [r for r in data if isinstance(r, dict)][-limit:]


def note_check(cfg: dict, info: dict, alerted: bool = False) -> None:
    """Record one `healthcheck` run so the dashboard can show its history.

    The timer and a human running the command write the same record; keeping
    the last two hours makes a flapping dashboard (up, down, restarted, down)
    visible without reading the journal.
    """
    recs = history(cfg, limit=KEEP_CHECKS)
    recs.append({"at": time.time(),
                 "alive": bool(info.get("alive")),
                 "age_s": info.get("age_s"),
                 "alerted": bool(alerted)})
    p = checks_file(cfg)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(recs[-KEEP_CHECKS:], sort_keys=True))
        os.replace(tmp, p)
    except OSError:
        pass


def beat(cfg: dict, port: int | None = None, every: float = EVERY_S):
    """Beat now, then keep beating from a daemon thread. Returns the thread."""
    stamp(cfg, port=port)

    def loop():
        while True:
            time.sleep(max(1.0, every))
            stamp(cfg, port=port)

    t = threading.Thread(target=loop, name="heartbeat", daemon=True)
    t.start()
    return t
