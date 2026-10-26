"""Catch the failures that only show up weeks later.

`health.py` answers "how is it doing?" for a screen someone is looking at.
This module is the part nobody is looking at: a queue that stopped moving, a
token that is about to expire, a disk that is nearly full. It runs on every
auto-pilot tick, prints to the journal (which survives reboots) and, if
`alerts.webhook_url` is set, sends one message — rate limited by alerts.py, so
a permanently broken token cannot spam you every six hours.

Nothing here raises: a watchdog must never be the reason a run fails.
"""
import time
from pathlib import Path

from . import accounts, alerts, health

STALL_HOURS = 48.0   # work waiting, nothing published for this long = broken
DISK_GB = 2.0        # below this much free space, transcoding starts to fail
DISK_PCT = 5.0


def _pending_age_h(st, targets: list[str]) -> float | None:
    """Age in hours of the oldest clip still waiting to post."""
    now = time.time()
    ages = []
    for key, item in st.d.items():
        if key.startswith("_") or not item.get("edited"):
            continue
        if all((item.get("posted") or {}).get(t) for t in targets):
            continue
        try:
            ages.append((now - Path(str(item["edited"])).stat().st_mtime) / 3600)
        except OSError:
            continue  # file already gone (retention): not a stall signal
    return max(ages) if ages else None


def evaluate(snap: dict, ready: bool, pending_age_h: float | None) -> list[dict]:
    """Turn a health snapshot into alerts. Pure, so it is cheap to test."""
    out: list[dict] = []
    if ready and (snap.get("pending") or 0) > 0:
        last = snap.get("last_post_h")
        stalled = (last is not None and last >= STALL_HOURS) or \
                  (last is None and (pending_age_h or 0) >= STALL_HOURS)
        if stalled:
            when = f"{last:.0f}h ago" if last is not None else "never"
            out.append({
                "key": "stalled",
                "title": "ClipForge: nothing has posted",
                "message": (f"{snap['pending']} clip(s) waiting, last successful post {when}. "
                            "Open the dashboard Queue card: the usual causes are an expired "
                            "token, a page that accepts nothing, or the approve gate."),
            })
    gb = snap.get("disk_free_gb")
    pct = snap.get("disk_free_pct")
    if (gb is not None and gb < DISK_GB) or (pct is not None and pct < DISK_PCT):
        out.append({
            "key": "disk",
            "title": "ClipForge: disk nearly full",
            "message": (f"{gb} GB ({pct}%) free. Rendering will start failing. Delete "
                        "data/raw and data/out, or lower storage.raw_keep_hours."),
        })
    warnings = snap.get("token_warnings") or []
    if ready and warnings:
        out.append({
            "key": "tokens",
            "title": "ClipForge: a token needs attention",
            "message": "; ".join(warnings) + ". Reconnect it in Setup & accounts.",
        })
    return out


def check(cfg: dict, st, targets: list[str] | None = None) -> list[str]:
    """Evaluate + deliver. Returns the keys of the alerts that were raised."""
    try:
        live = targets
        if live is None:
            live = [p for p, pc in (cfg.get("post") or {}).items()
                    if isinstance(pc, dict) and pc.get("enabled")]
        ready = False
        for p in live:
            try:
                if accounts.usable(p, accounts.accounts(p)):
                    ready = True
                    break
            except Exception:
                continue
        snap = health.snapshot(cfg, st, live)
        raised = evaluate(snap, ready, _pending_age_h(st, live))
        for a in raised:
            print(f"[watchdog] {a['title']} — {a['message']}", flush=True)
            alerts.notify(cfg, st, a["key"], a["title"], a["message"])
        return [a["key"] for a in raised]
    except Exception as e:  # never break the run it is watching
        print(f"[watchdog] check skipped: {type(e).__name__}: {e}", flush=True)
        return []
