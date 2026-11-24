"""Why a run ended, remembered for a couple of hours.

The dashboard writes this history when it stops a job, and `main.py stop`
writes the same thing from a terminal, so the jobs card explains a missing run
no matter who stopped it. Memory wins over disk, and `data/stopped.json` keeps
the reasons across a dashboard restart.
"""
import json
import os
import time
from pathlib import Path

KEEP_S = 2 * 3600   # how long a stop reason stays visible

# name -> {"at": timestamp, "reason": ...}, newest first by replacement.
MEM: dict[str, dict] = {}


def file(cfg: dict | None) -> Path | None:
    try:
        return Path(cfg["_paths"]["data"]) / "stopped.json"
    except (KeyError, TypeError):
        return None


def read(cfg: dict | None) -> dict:
    p = file(cfg)
    if p is None:
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def note(cfg: dict | None, name: str, reason: str) -> None:
    """Remember a stop in memory *and* on disk, so a restart keeps it."""
    now = time.time()
    rec = {"at": now, "reason": reason}
    MEM[name] = rec
    p = file(cfg)
    if p is None:
        return
    data: dict[str, dict] = {}
    for k, v in read(cfg).items():
        if not isinstance(v, dict):
            continue
        try:
            if now - float(v.get("at") or 0) < KEEP_S:
                data[k] = v
        except (TypeError, ValueError):
            continue
    data[name] = rec
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True))
        os.replace(tmp, p)
    except OSError:
        pass


def state(max_age: float = KEEP_S, cfg: dict | None = None) -> dict:
    """Stops from the last couple of hours, ready for the dashboard payload."""
    now = time.time()
    records = read(cfg)
    records.update(MEM)   # this process's newest reasons win
    out: dict[str, dict] = {}
    for name, rec in list(records.items()):
        if not isinstance(rec, dict):
            continue
        try:
            age = now - float(rec.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if age > max_age:
            MEM.pop(name, None)
            continue
        out[name] = {"seconds": max(0, int(age)),
                     "reason": str(rec.get("reason") or "stopped")}
    return out
