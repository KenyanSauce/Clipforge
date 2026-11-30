"""Small on-disk cache for model answers.

Ranking 24 moments with a local model takes minutes; re-running the same source
(or re-clipping a winner) should not pay for the exact same question twice.
Keys include the prompt version, task, endpoint, model and every input, so
changing the model, endpoint or prompt naturally misses instead of returning a
stale answer.

Best-effort only: a missing/unwritable cache must never stop a run.
"""
import hashlib
import json
import os
import time
from pathlib import Path

VERSION = 2
MAX_ENTRIES = 400


def _key(kind: str, parts) -> str:
    blob = json.dumps([VERSION, kind, parts], sort_keys=True,
                      ensure_ascii=False, default=str)
    return hashlib.sha1(blob.encode()).hexdigest()


def _read(path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def get(path, kind: str, parts):
    """The cached value for this exact question, or None."""
    if not path:
        return None
    bucket = _read(path).get(kind)
    row = bucket.get(_key(kind, parts)) if isinstance(bucket, dict) else None
    return row.get("value") if isinstance(row, dict) else None


def put(path, kind: str, parts, value) -> None:
    """Store one answer, pruning the oldest entries. Never raises."""
    if not path:
        return
    p = Path(path)
    data = _read(p)
    bucket = data.setdefault(kind, {})
    if not isinstance(bucket, dict):   # hand-edited/corrupt task bucket
        bucket = {}
        data[kind] = bucket
    bucket[_key(kind, parts)] = {"at": time.time(), "value": value}
    # Keep the cache bounded. Count across tasks, drop the oldest.
    rows = []
    for name, entries in data.items():
        if not isinstance(entries, dict):
            continue
        for key, row in entries.items():
            if isinstance(row, dict):
                at = row.get("at")
                rows.append((at if isinstance(at, (int, float)) else 0, key, name))
    if len(rows) > MAX_ENTRIES:
        for _, key, name in sorted(rows)[:len(rows) - MAX_ENTRIES]:
            data.get(name, {}).pop(key, None)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def stats(path) -> dict:
    """How many answers are cached, by task, and how big the file is."""
    out = {"entries": 0, "bytes": 0, "tasks": {}}
    if not path:
        return out
    p = Path(path)
    data = _read(p)
    for name, entries in data.items():
        if not isinstance(entries, dict):
            continue
        n = sum(1 for row in entries.values() if isinstance(row, dict))
        if n:
            out["tasks"][name] = n
            out["entries"] += n
    try:
        out["bytes"] = p.stat().st_size
    except OSError:
        pass
    return out


def clear(path) -> bool:
    """Delete the cache file. Used by the dashboard's explicit clear button."""
    if not path:
        return False
    try:
        Path(path).unlink()
        return True
    except OSError:
        return False
