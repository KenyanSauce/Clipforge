"""Month-scale housekeeping: stop disk and state from growing forever.

Two things silently kill a pipeline that runs for months:

- `data/raw/` accumulating every downloaded source video (hundreds of MB a week),
- `state.json` accumulating every clip record with gate verdicts and metadata.

`prune_raw` deletes source downloads that no queued clip needs any more, and
`compact_state` strips the bulky fields from clips that are finished and whose
files are already gone. Neither removes anything that is still usable, and the
analytics fields (links, metrics, hook template) are kept so the learning loop
and the winners list keep working.
"""
import time
from pathlib import Path

DEFAULT_RAW_KEEP_H = 48.0
# An abandoned download is not a source: yt-dlp/ffmpeg leave .part files behind
# when a stream dies (a 2.9 GB one can sit invisible for weeks). Recent ones are
# left alone because a download in progress resumes from them.
DEFAULT_PART_KEEP_H = 6.0


def prune_partials(cfg: dict, keep_hours: float | None = None) -> dict:
    """Delete stale .part / .part-Frag* downloads from the raw folder.

    Only files whose mtime is older than storage.partial_keep_hours (default 6)
    are touched, so an active download is never interrupted. Returns
    {removed, bytes}.
    """
    raw_dir = Path((cfg.get("_paths") or {}).get("raw") or Path(cfg.get("data_dir", "data")) / "raw")
    if not raw_dir.exists():
        return {"removed": 0, "bytes": 0}
    keep_h = float(keep_hours if keep_hours is not None
                   else ((cfg.get("storage") or {}).get("partial_keep_hours", DEFAULT_PART_KEEP_H) or 0))
    cutoff = time.time() - keep_h * 3600
    removed = freed = 0
    try:
        candidates = list(raw_dir.rglob("*"))
    except OSError:
        return {"removed": 0, "bytes": 0}
    for f in candidates:
        if not f.is_file() or ".part" not in f.name:
            continue
        try:
            if f.stat().st_mtime >= cutoff:
                continue
            size = f.stat().st_size
            f.unlink()
            removed += 1
            freed += size
        except OSError:
            continue
    return {"removed": removed, "bytes": freed}


def _targets(cfg: dict, targets: list[str] | None) -> list[str]:
    if targets is not None:
        return targets
    return [p for p, pc in (cfg.get("post") or {}).items()
            if isinstance(pc, dict) and pc.get("enabled")]


def prune_raw(cfg: dict, st, targets: list[str] | None = None,
              keep_hours: float | None = None) -> dict:
    """Delete downloaded sources that nothing queued still points at.

    A source is kept while any clip cut from it is still waiting to post, or
    while it is younger than `storage.raw_keep_hours` (so a run that just
    downloaded it can finish). Returns {removed, bytes}.
    """
    raw_dir = Path((cfg.get("_paths") or {}).get("raw") or Path(cfg.get("data_dir", "data")) / "raw")
    if not raw_dir.exists():
        return {"removed": 0, "bytes": 0}
    keep_h = float(keep_hours if keep_hours is not None
                   else ((cfg.get("storage") or {}).get("raw_keep_hours", DEFAULT_RAW_KEEP_H) or 0))
    now = time.time()
    live = _targets(cfg, targets)

    needed: set[str] = set()
    for key, item in st.d.items():
        if key.startswith("_"):
            continue
        pending = bool(live) and any(not (item.get("posted") or {}).get(t) for t in live)
        if pending:
            for f in (item.get("path"), item.get("edited")):
                if f:
                    needed.add(str(Path(f).resolve()))

    removed = freed = 0
    for f in raw_dir.iterdir():
        if not f.is_file() or str(f.resolve()) in needed:
            continue
        try:
            if now - f.stat().st_mtime < keep_h * 3600:
                continue
            size = f.stat().st_size
            f.unlink()
            removed += 1
            freed += size
        except OSError:
            continue
    return {"removed": removed, "bytes": freed}


def compact_state(st) -> int:
    """Drop bulky/dead fields from finished clips whose files are gone.

    Keeps the row (and therefore the metrics, links, title and hook template)
    so results, winners and hook learning still have their history.
    """
    changed = 0
    for key, item in st.d.items():
        if key.startswith("_") or not item.get("posted"):
            continue
        if not all(v for v in (item.get("posted") or {}).values()):
            continue  # still failing on some platform: keep everything for a retry
        if not item.get("edited") or Path(item["edited"]).exists():
            continue  # files still on disk (preview window): nothing to shrink
        if item.pop("path", None) is not None:
            changed += 1
        gate = item.get("gate")
        if isinstance(gate, dict):
            slim = {k: gate[k] for k in ("ok", "reasons", "at") if k in gate}
            if slim != gate:
                item["gate"] = slim
                changed += 1
    if changed:
        st._save()
    return changed


def prune_asr_cache(cfg: dict, keep_days: float = 30.0) -> int:
    """Drop transcript caches nobody has needed for a month.

    They are tiny next to the videos, but a busy pipeline adds one per source
    and no cache is worth keeping after the source itself is long gone.
    """
    out_dir = (cfg.get("_paths") or {}).get("out")
    if not out_dir:
        return 0
    cache = Path(out_dir) / "asr_cache"
    if not cache.is_dir():
        return 0
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for f in cache.glob("*.json"):
        try:
            if f.stat().st_mtime >= cutoff:
                continue
            f.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def run(cfg: dict, st, targets: list[str] | None = None) -> dict:
    """All passes; returns what happened (for the log line)."""
    raw = prune_raw(cfg, st, targets)
    parts = prune_partials(cfg)
    compacted = compact_state(st)
    cached = prune_asr_cache(cfg)
    return {"raw_removed": raw["removed"], "mb_freed": round(raw["bytes"] / (1024 * 1024), 1),
            "partial_removed": parts["removed"],
            "partial_mb": round(parts["bytes"] / (1024 * 1024), 1),
            "compacted": compacted, "asr_pruned": cached}
