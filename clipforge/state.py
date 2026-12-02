import calendar
import json
import os
import shutil
import time
from pathlib import Path


def _posted_epoch(v: str) -> float:
    """Epoch seconds of a posted_at stamp (stored as true UTC + Z suffix)."""
    return calendar.timegm(time.strptime(v, "%Y-%m-%dT%H:%M:%SZ"))


def sweep_retention(cfg: dict, st: "State", targets: list[str] | None = None) -> int:
    """Delete rendered/source files of fully-posted clips once the preview
    keep-window (config storage.keep_hours, default 24) has passed.

    State records, links and metrics history survive (rows show 'expired');
    this is the space-saving sweep: keep for preview a day, then delete.
    Returns the number of files removed."""
    keep_h = float((cfg.get("storage") or {}).get("keep_hours", 24))
    if targets is None:
        targets = [p for p, pc in (cfg.get("post") or {}).items()
                   if isinstance(pc, dict) and pc.get("enabled")]
    now = time.time()
    removed = 0
    for key, item in st.d.items():
        if key.startswith("_"):
            continue
        posted_at = item.get("posted_at") or {}
        posted = item.get("posted") or {}
        # Fully posted to the sites this clip is allowed to reach. A routed clip
        # is finished once its pinned site has it — the other platforms were
        # never a destination, so waiting for them would keep the file forever.
        from .routing import routes
        wanted = routes(cfg, item, targets)
        if not (wanted and all(posted.get(t) for t in wanted) and posted_at):
            continue
        try:
            newest = max(_posted_epoch(v) for v in posted_at.values())
        except (ValueError, TypeError):
            continue
        if now - newest < keep_h * 3600.0:
            continue
        for fkey in ("edited", "path", "thumb"):
            f = item.get(fkey)
            if f and Path(f).exists():
                try:
                    Path(f).unlink()
                    removed += 1
                except OSError:
                    pass
        item.pop("thumb", None)
    if removed:
        st._save()
    return removed


class State:
    """Persistent record of every clip we have processed/posted.

    state = {
        "<source_type>:<source_id>": {
            "added": iso, "path": str, "edited": str|None,
            "posted": {"tiktok": true, ...},
            "links": {"tiktok": "https://...", ...},
            "metrics": {"youtube": {"likes": 12, "views": 1000, ...}},
            "approved": bool,           # manual ✓ (post mode "manual", or release a clip early)
            "edited_at": epoch,         # render time: starts the auto review window
            "thumb": str|None,          # poster frame path
            "fetched_at": epoch         # last time this source was polled
        }
    }
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.d: dict = self._load()

    def _load(self) -> dict:
        """Read state, falling back to the last good backup if the file is corrupt."""
        if self.path.exists():
            try:
                return json.loads(self.path.read_text())
            except (json.JSONDecodeError, OSError):
                bad = self.path.with_name(f"{self.path.name}.corrupt-{int(time.time())}")
                try:
                    self.path.replace(bad)
                    print(f"[state] {self.path.name} was unreadable — moved it to {bad.name}")
                except OSError:
                    pass
        bak = self.path.with_name(self.path.name + ".bak")
        if bak.exists():
            try:
                data = json.loads(bak.read_text())
                print(f"[state] recovered from {bak.name}")
                return data
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def seen(self, key: str) -> bool:
        return key in self.d

    def mark_fetched(self, key: str, raw_path: str, poll_ts: float | None = None) -> None:
        e = self.d.setdefault(key, {})
        e["added"] = time.strftime("%Y-%m-%d")
        e["path"] = raw_path
        if poll_ts is not None:
            e["fetched_at"] = poll_ts
        e.setdefault("posted", {})  # never wipe an existing posting record
        self._save()

    def mark_edited(self, key: str, out_path: str) -> None:
        self.d[key]["edited"] = out_path
        # when it was rendered: the optional auto-mode review window counts from here
        self.d[key]["edited_at"] = int(time.time())
        self._save()

    def set_posted(self, key: str, platform: str, ok: bool, url: str = "",
                   account: str | None = None, error: str = "") -> None:
        self.d[key].setdefault("posted", {})[platform] = ok
        if account:
            # which of your accounts published this platform — per-account quotas
            self.d[key].setdefault("posted_account", {})[platform] = account
        errors = self.d[key].setdefault("post_errors", {})
        if ok:
            errors.pop(platform, None)
        elif error:
            errors[platform] = str(error)[:300]  # newest failure, for the dashboard
        if ok:
            if url:
                self.d[key].setdefault("links", {})[platform] = url
            # stamp success once per platform; metrics needs this for views/day
            pa = self.d[key].setdefault("posted_at", {})
            if platform not in pa:
                pa[platform] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())  # true UTC
        self._save()

    def set_link(self, key: str, platform: str, url: str) -> None:
        """Record the public link of a successful post"""
        self.d[key].setdefault("links", {})[platform] = url
        self._save()

    def set_approved(self, key: str, ok: bool) -> None:
        self.d[key]["approved"] = ok
        self._save()

    def is_approved(self, key: str) -> bool:
        return bool(self.d.get(key, {}).get("approved"))

    def set_thumb(self, key: str, thumb_path: str) -> None:
        self.d[key]["thumb"] = thumb_path
        self._save()

    def set_metrics(self, key: str, platform: str, m: dict) -> None:
        self.d[key].setdefault("metrics", {})[platform] = m
        self.d[key]["metrics_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ")
        self._save()

    def set_meta(self, key: str, **kw) -> None:
        """Attach arbitrary metadata (source_url, genre, title, ...) to an entry."""
        self.d.setdefault(key, {}).update(kw)
        self._save()

    def pending_posts(self, targets: list[str], require_approved: bool = False) -> list[tuple[str, dict]]:
        """Items with an edited video still not posted to all configured targets.

        When require_approved=True, only items manually approved via
        `set_approved` make it into the queue (hold-for-approve mode).
        """
        return [
            (k, v) for k, v in self.d.items()
            if v.get("edited")
            and (v.get("approved") or not require_approved)
            and any(not v.get("posted", {}).get(t) for t in targets)
        ]

    def winners(self, targets: list[str], top: int = 5) -> list[tuple[str, dict, int]]:
        """Clips ranked by total post engagement (views-weighted).

        'views' is the primary signal everywhere. TikTok uses plays; YouTube
        uses viewCount; IG/FB use video.views / video_insights if available.
        """
        all_pairs = []
        for k, v in self.d.items():
            if not v.get("edited"):
                continue
            total = 0
            for plat in targets:
                m = (v.get("metrics") or {}).get(plat)
                if not m:
                    continue
                total += int(m.get("views") or m.get("plays") or 0)
            all_pairs.append((k, v, total))
        all_pairs.sort(key=lambda x: -x[2])
        return all_pairs[:top]

    def _save(self) -> None:
        """Atomic write (temp + replace) with one previous-version backup, so a
        crash mid-write can never leave state.json unreadable."""
        bak = self.path.with_name(self.path.name + ".bak")
        if self.path.exists():
            try:
                shutil.copy2(self.path, bak)
            except OSError:
                pass
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.d, indent=1))
        os.replace(tmp, self.path)
