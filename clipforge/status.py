"""`main.py status` — one screenful for a terminal, cron mail or a script.

The dashboard answers "what is happening" when a browser is open; this is the
same question from an SSH session or a cron job. It reads state and config only:
no network, no pipeline, nothing changed. `--json` gives the same numbers in a
form another program can parse.
"""
import time
from pathlib import Path

from . import heartbeat, runlock
from .config import max_run_hours
from .state import State


def _bytes(path: Path) -> int:
    total = 0
    try:
        for f in path.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except OSError:
                    continue
    except OSError:
        pass
    return total


def _age_h(epoch: float | None, now: float) -> float | None:
    return None if not epoch else round(max(0.0, now - epoch) / 3600, 1)


def summarize(cfg: dict, now: float | None = None) -> dict:
    now = now or time.time()
    st = State(cfg["_paths"]["state"])
    targets = [p for p, pc in (cfg.get("post") or {}).items()
               if isinstance(pc, dict) and pc.get("enabled")]
    clips = [v for k, v in st.d.items() if not k.startswith("_")]
    rendered = [v for v in clips if v.get("edited")]

    def _done(v: dict) -> bool:
        return bool(targets) and all((v.get("posted") or {}).get(t) for t in targets)

    pending = [v for v in rendered if not _done(v)]
    approved = [v for v in pending if v.get("approved")]
    blocked = [v for v in pending
               if (v.get("gate") or {}).get("ok") is False and not v.get("gate_override")]

    def _views(v: dict) -> int:
        return sum(int(m.get("views", 0) or m.get("plays", 0) or 0)
                   for m in (v.get("metrics") or {}).values())

    views = sum(_views(v) for v in clips)
    likes = sum(int(m.get("likes", 0) or 0)
                for v in clips for m in (v.get("metrics") or {}).values())
    winners = [str(v.get("title") or "untitled") for v in
               sorted(rendered, key=lambda v: -_views(v))[:3] if _views(v) > 0]

    data = Path(cfg["_paths"]["data"])
    raw = Path(cfg["_paths"]["raw"])
    out = Path(cfg["_paths"]["out"])
    part_keep_h = float((cfg.get("storage") or {}).get("partial_keep_hours", 6) or 0)
    parts = [f for f in raw.rglob("*") if f.is_file() and ".part" in f.name] if raw.is_dir() else []
    stale_parts = []
    for f in parts:
        try:
            if now - f.stat().st_mtime >= part_keep_h * 3600:
                stale_parts.append(f)
        except OSError:
            continue

    def _log_age(name: str) -> float | None:
        try:
            return _age_h((data / f"{name}.log").stat().st_mtime, now)
        except OSError:
            return None

    return {
        "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)),
        "system_on": bool((cfg.get("system") or {}).get("enabled", True)),
        "mode": str((cfg.get("post") or {}).get("mode", "auto")),
        "review_minutes": float((cfg.get("post") or {}).get("review_minutes", 0) or 0),
        "max_run_hours": max_run_hours(cfg),
        "every_h": float((cfg.get("schedule") or {}).get("every_h") or 0),
        "paused": bool((cfg.get("schedule") or {}).get("paused", False)),
        "clips": len(clips),
        "rendered": len(rendered),
        "posted": len(rendered) - len(pending),
        "pending": len(pending),
        "approved_waiting": len(approved),
        "gate_blocked": len(blocked),
        "views": views,
        "likes": likes,
        "winners": winners,
        "sources": len((cfg.get("sources") or {}).get("whitelist") or []),
        "last_run_h": _log_age("once"),
        "last_post_h": _log_age("post"),
        "dashboard": heartbeat.status(cfg, now),
        "cli_runs": [{"name": r["name"], "pid": r["pid"],
                      "seconds": max(0, int(now - r["started"]))}
                     for r in runlock.running(cfg) if r.get("source") == "cli"],
        "raw_bytes": _bytes(raw),
        "out_bytes": _bytes(out),
        "part_count": len(parts),
        "part_bytes": sum(f.stat().st_size for f in parts
                          if f.exists() and f.is_file()),
        "stale_part_count": len(stale_parts),
    }


def _gb(n: float) -> str:
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GB"
    return f"{n / 1024 ** 2:.0f} MB"


def _dur(seconds: int) -> str:
    if seconds >= 3600:
        return f"{seconds // 3600}h {seconds % 3600 // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds}s"


def _ago(hours: float | None) -> str:
    if hours is None:
        return "never"
    if hours < 1:
        return f"{round(hours * 60)}m ago"
    return f"{hours:.0f}h ago"


def render(s: dict) -> str:
    lines = [f"ClipForge status — {s['time']}"]
    lines.append(f"  system       {'ON' if s['system_on'] else 'OFF — nothing runs or posts'}"
                 f" · {s['mode']} publishing"
                 + (f" · review {s['review_minutes']:g}m" if s['review_minutes'] else ""))
    dash = s.get("dashboard") or {}
    if dash.get("alive"):
        lines.append(f"  dashboard    running (pid {dash['pid'] or '?'}, "
                     f"last beat {_dur(int(dash['age_s'] or 0))} ago)")
    else:
        seen = ("never seen" if dash.get("age_s") is None
                else f"last beat {_dur(int(dash['age_s']))} ago")
        lines.append(f"  dashboard    NOT RUNNING ({seen}) — nothing auto-runs")
    if s["every_h"]:
        lines.append(f"  auto-pilot   every {s['every_h']:g}h"
                     + (" · PAUSED" if s["paused"] else "")
                     + (" (the dashboard runs it)" if dash.get("alive")
                        else " — but the dashboard is down, so it will not fire"))
    else:
        lines.append("  auto-pilot   off (manual runs only)")
    lines.append("  auto-stop    " + (f"a job still running after {s['max_run_hours']:g}h is stopped"
                                      if s["max_run_hours"] else "off (system.max_run_hours = 0)"))
    lines.append(f"  queue        {s['rendered']} rendered · {s['pending']} pending · "
                 f"{s['posted']} posted · {s['views']:,} views · {s['likes']:,} likes")
    if s["approved_waiting"] or s["gate_blocked"]:
        lines.append(f"  waiting      {s['approved_waiting']} approved · "
                     f"{s['gate_blocked']} blocked by the quality gate")
    if s["winners"]:
        lines.append("  winners      " + " · ".join(s["winners"]))
    lines.append(f"  sources      {s['sources']} whitelisted")
    lines.append(f"  runs         last run {_ago(s['last_run_h'])} · last post {_ago(s['last_post_h'])}")
    if s.get("cli_runs"):
        lines.append("  running      " + " · ".join(
            f"{r['name']} ({_dur(r['seconds'])}, pid {r['pid']})" for r in s["cli_runs"]
        ) + " — started outside the dashboard")
    disk = f"  disk         raw {_gb(s['raw_bytes'])} · out {_gb(s['out_bytes'])}"
    if s["part_count"]:
        disk += (f" · {s['part_count']} .part ({_gb(s['part_bytes'])})"
                 + (f", {s['stale_part_count']} stale" if s["stale_part_count"] else ""))
    lines.append(disk)
    return "\n".join(lines)
