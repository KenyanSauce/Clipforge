"""System health for an install that runs for months.

Answers the three questions you actually have when you check in weekly:
is it still posting, is it about to run out of disk, and is anything about to
expire or fail? Everything is read from the filesystem and state — cheap enough
to call on every dashboard poll.
"""
import calendar
import shutil
import time
from pathlib import Path


def _dir_size_mb(path: Path) -> float:
    total = 0
    if not path.exists():
        return 0.0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            continue
    return round(total / (1024 * 1024), 1)


def _hours_since(stamps: list[str]) -> float | None:
    """Newest UTC stamp in hours ago, or None when there is none."""
    epochs = []
    for s in stamps:
        try:
            epochs.append(calendar.timegm(time.strptime(str(s), "%Y-%m-%dT%H:%M:%SZ")))
        except (ValueError, TypeError):
            continue
    if not epochs:
        return None
    return round(max(0.0, (time.time() - max(epochs)) / 3600), 1)


def snapshot(cfg: dict, st, targets: list[str] | None = None) -> dict:
    """One dict with everything worth watching on a long run."""
    live = targets
    if live is None:
        live = [p for p, pc in (cfg.get("post") or {}).items()
                if isinstance(pc, dict) and pc.get("enabled")]
    data_dir = Path((cfg.get("_paths") or {}).get("data") or cfg.get("data_dir", "data"))
    state_path = Path((cfg.get("_paths") or {}).get("state") or data_dir / "state.json")

    clips = {k: v for k, v in st.d.items() if not k.startswith("_")}
    blocked = [k for k, v in clips.items()
               if (v.get("gate") or {}).get("ok") is False and not v.get("gate_override")]
    # "waiting to post" means actually eligible: gate-blocked clips are counted
    # separately (they need an override, not a posting slot)
    pending = [v for k, v in clips.items() if k not in blocked
               and v.get("edited") and any(not (v.get("posted") or {}).get(t) for t in live)]
    failed = {p: k for k, v in clips.items() for p in (v.get("post_errors") or {})}
    posted_stamps = [s for v in clips.values() for s in (v.get("posted_at") or {}).values() if s]

    disk = shutil.disk_usage(str(data_dir if data_dir.exists() else Path.cwd()))
    from . import tokens
    warnings = []
    for plat in ("tiktok", "instagram", "facebook", "youtube"):
        h = tokens.health(plat, None)
        if h["stale"]:
            warnings.append(f"{plat}: token due for renewal")
        elif h["expires_in_h"] is not None and h["expires_in_h"] < 48:
            warnings.append(f"{plat}: token expires in {int(h['expires_in_h'])}h")

    return {
        "last_post_h": _hours_since(posted_stamps),
        "pending": len(pending),
        "blocked": blocked,
        "failed": failed,
        "clips": len(clips),
        "state_mb": round(state_path.stat().st_size / (1024 * 1024), 2) if state_path.exists() else 0.0,
        "raw_mb": _dir_size_mb(data_dir / "raw"),
        "disk_free_gb": round(disk.free / (1024 ** 3), 1),
        "disk_free_pct": round(100.0 * disk.free / disk.total, 1) if disk.total else 0.0,
        "state_backup": state_path.with_name(state_path.name + ".bak").exists(),
        "token_warnings": warnings,
        "ok": not blocked and not failed and (disk.free > 1024 ** 3),
    }
