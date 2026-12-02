"""Fetch candidate clips: whitelisted channels (yt-dlp) + free-license stock APIs.

Every source is pulled from config["sources"], so you only ever fetch from
accounts you decided are safe (creators who ask to be clipped) or
free-license stock (Pexels/Pixabay).
"""
import random
import time
from pathlib import Path

import requests

from . import routing
from .creds import get as _cred
# ---------------------------------------------------------------- yt-dlp ---
DEFAULT_GENRE = "auto"  # auto | ted | sitcom | action | podcast


CONTENT_TYPES = ("clip", "promo", "recap", "full", "episode")
# "random" is for back catalogues: a series with 200 episodes, of which you want
# a different one each run instead of always the newest. "latest" is the old
# behaviour (what a creator channel wants).
PICK_MODES = ("latest", "random")


def _normalize_source(item) -> dict:
    """Whitelist entries can be a plain URL string or

    {"url": ..., "genre": "movie|series|auto|ted|sitcom|action",
     "content_type": "clip|promo|recap|full|episode",
     "series": "Breaking Bad",      # optional label for series/episode sources
     "source_name": "streamex",     # library/studio the footage comes from
     "pick": "latest|random",        # newest upload, or a random unseen one
     "platform": "youtube",          # optional: only this site may post it
     "account": "dailysync",         # optional: only this linked account
     "full_episode": bool, "every": hours}

    `content_type` decides how the pipeline treats the download (cut a highlight,
    build a promo teaser, build a recap montage, or post the whole upload), and
    genre/series/source_name travel with every clip so accounts can be routed by
    them and captions can credit the library.
    """
    if isinstance(item, str):
        return {"url": item, "genre": DEFAULT_GENRE, "content_type": "clip",
                "series": "", "source_name": "", "pick": "latest",
                "full_episode": False, "every": None,
                "platform": "", "account": ""}
    d = dict(item)
    d.setdefault("url", "")
    d.setdefault("genre", DEFAULT_GENRE)
    ct = str(d.get("content_type") or "").strip().lower()
    if not ct:
        ct = "full" if d.get("full_episode") else "clip"
    d["content_type"] = ct if ct in CONTENT_TYPES else "clip"
    d.setdefault("series", "")
    d.setdefault("source_name", "")
    pick = str(d.get("pick") or "latest").strip().lower()
    d["pick"] = pick if pick in PICK_MODES else "latest"
    d.setdefault("full_episode", False)
    d.setdefault("every", None)
    # Optional per-source destination. Empty means every enabled platform, as
    # before; a pin narrows both the site and (optionally) the account.
    platform, account = routing.normalize(d.get("platform"), d.get("account"))
    d["platform"] = platform
    d["account"] = account
    # Discovery from a trend scan attaches the reason the topic is hot; copy
    # uses it as the angle. A plain source simply has none.
    d.setdefault("angle", "")
    return d


CHANNEL_TABS = ("videos", "streams", "shorts")  # preferred order


LIVE_STATUS = ("is_live", "is_upcoming", "post_live")


def _is_live(info: dict) -> bool:
    """A live stream never ends, so downloading one blocks every later run."""
    return bool(info.get("is_live")) or str(info.get("live_status") or "") in LIVE_STATUS


def _reject_live(info, *, incomplete=False):
    """yt-dlp match filter: refuse a live source before bytes are pulled."""
    return "live stream (it never ends) — not a clip source" if _is_live(info) else None


def resolve_channel_tabs(ydl, info: dict) -> dict:
    """A channel URL lists its *tabs*, not its videos.

    yt-dlp answers `youtube.com/@someone` with three playlist entries —
    "someone - Videos", "- Live", "- Shorts". Treating those as clips produces
    items like "TED - Videos" with no duration that can never download, so a
    channel source silently yields nothing. Descend into the first tab that has
    videos instead.
    """
    entries = [e for e in (info.get("entries") or []) if e]
    if not entries or not all(e.get("_type") == "playlist" for e in entries):
        return info
    tabs = {(e.get("title") or "").lower(): e for e in entries}
    ordered = [tabs[t] for t in CHANNEL_TABS if t in tabs] or entries
    for tab in ordered:
        url = tab.get("url") or tab.get("webpage_url")
        if not url:
            continue
        try:
            sub = ydl.extract_info(url, download=False)
        except Exception as e:  # noqa: BLE001 - one bad tab must not kill the source
            print(f"[fetch] channel tab failed {url}: {e}")
            continue
        if sub.get("entries"):
            return sub
    return {"entries": []}


def _spread(per_source: list[list[dict]], limit: int) -> list[dict]:
    """Take one candidate from each source in turn, then the next round.

    A single big playlist would otherwise fill the whole run and the other
    sources (another genre, another series) would never be reached.
    """
    out: list[dict] = []
    depth = max((len(v) for v in per_source), default=0)
    for i in range(depth):
        for source in per_source:
            if i < len(source) and len(out) < limit:
                out.append(source[i])
    return out


def _due(state, url: str, hours: float | None) -> bool:
    """Is it time to poll this source again? hours=None/0 = every run."""
    if state is None or not hours or hours <= 0:
        return True
    last = state.d.get(f"_poll:{url}", {}).get("at", 0)
    return (time.time() - last) >= hours * 3600


def _search_query(url: str) -> str:
    """The text of a `ytsearchN:query` source, or "" for anything else."""
    raw = str(url or "")
    if not raw.startswith("ytsearch") or ":" not in raw:
        return ""
    return " ".join(raw.split(":", 1)[1].split())


def _trend_angles(cfg: dict) -> dict[str, str]:
    """query -> angle for a fresh trend scan, or {} when there is none.

    A `ytsearchN:` source added from a trend idea (the dashboard's *+ source*)
    is a trend search, so it inherits that idea's angle; the copy step uses it.
    """
    try:
        from .trends import angles
        from . import discover
        discover_cfg = discover.settings(cfg)
        # Every idea in the report, not only the top `trend_topics`: a source
        # added with the card's *+ source* can be any row, and the cap only
        # exists to bound how many searches discovery spends per run.
        return angles(cfg, max_age_h=float(discover_cfg.get("trend_max_age_h") or 12),
                      topics=None)
    except Exception:  # noqa: BLE001 - trends are optional, never a run stopper
        return {}


def fetch_youtube_whitelist(cfg: dict, limit: int, state=None) -> list[dict]:
    """Return newest eligible videos (metadata, not downloaded) for each whitelist entry.

    `state` turns on per-source poll intervals: an entry with "every": N (hours)
    is skipped if we checked it less than N hours ago (config
    fetch.poll_every_h sets the same default for all entries). Poll times are
    stored in state under _poll:<url> keys so they survive restarts.
    """
    import yt_dlp  # local import so other paths still work if yt-dlp is missing

    wcfg = cfg["fetch"]
    default_every = float(wcfg.get("poll_every_h", 0) or 0)
    out = []
    per_source: list[list[dict]] = []
    angle_by_query = _trend_angles(cfg)
    for raw in cfg["sources"]["whitelist"]:
        entry = _normalize_source(raw)
        url = entry["url"]
        if not url:
            continue
        every = entry.get("every") or default_every
        if not _due(state, url, every or None):
            continue
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "download",
            # a back catalogue needs depth: 12 entries of a 200-episode series
            # would leave "random" choosing from the same dozen every time
            "playlistend": 200 if entry["pick"] == "random" else 12,
            "noplaylist": True,
        }
        # A search is not a curated list: one age-gated hit (GTA-style uploads
        # are full of them) would otherwise raise and take the whole source
        # down, quietly leaving nothing to clip. Keep the survivors.
        if str(url).startswith("ytsearch"):
            opts["ignoreerrors"] = True
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                info = resolve_channel_tabs(ydl, info)
        except Exception as e:  # a bad offline channel should not stop the run
            print(f"[fetch] {url}: {e}")
            continue
        if state is not None:  # we polled it; remember when
            state.d.setdefault("_poll:" + url, {})["at"] = time.time()
            state._save()
        entries = info.get("entries") or [info]
        # one film can legitimately be used three ways (a teaser, a recap, the
        # whole thing). Without the format in the key, state sees them as the
        # same candidate and only the first entry ever renders.
        fmt = "" if entry["content_type"] == "clip" else "#" + entry["content_type"]
        if entry["pick"] == "random":
            # a library playlist: take an unseen episode/video at random so the
            # page does not replay the newest one forever
            fresh = [e for e in entries
                     if e and not (state and state.seen(f"yt:{e.get('id')}{fmt}"))]
            entries = random.sample(fresh, len(fresh))
        found: list[dict] = []
        for e in entries:
            if not e:
                continue
            if _is_live(e):
                print(f"[fetch] skipping live/upcoming video {e.get('id') or '?'} — "
                      f"a stream has no end, so it would hold the run open forever")
                continue
            dur = e.get("duration") or 0
            dur = dur if dur else None  # flat channel pages may omit duration
            # Only apply the floor here; videos longer than the ceiling go to
            # the long-video highlight extractor in main.cmd_once instead.
            if dur is None or dur >= wcfg["min_source_duration_seconds"]:
                item = {
                    "type": "yt",
                    "id": f"yt:{e.get('id')}{fmt}",
                    "url": e.get("url") or e.get("webpage_url") or f"https://youtu.be/{e.get('id')}",
                    "title": e.get("title", "clip"),
                    "duration": dur,
                    "genre": entry["genre"],
                    "content_type": entry["content_type"],
                    "series": entry.get("series", ""),
                    "source_name": entry.get("source_name", ""),
                    "platform": entry.get("platform", ""),
                    "account": entry.get("account", ""),
                    "angle": str(entry.get("angle") or "" or angle_by_query.get(
                        _search_query(entry["url"]).lower(), ""))[:200],
                    "full_episode": bool(entry["full_episode"] or entry["content_type"] in ("full", "episode")),
                }
                found.append(item)
        if found:
            per_source.append(found)
    return _spread(per_source, limit)


def download_youtube_downloadable(cfg: dict, item: dict) -> str | None:
    import yt_dlp

    raw_dir = Path(cfg["_paths"]["raw"])
    fmt = "bv*[height<=720]+ba/b[height<=720]/mp4[pheight<=720]/mp4"
    opts = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(raw_dir / f"{item['id'].replace(':', '_').replace('#', '_')}.%(ext)s"),
        "format": fmt,  # capped resolution keeps Actions fast and files small
        "merge_output_format": "mp4",  # ensure the container has audio
        "noplaylist": True,
        "overwrites": False,
        # Belt and braces: discovery skips live entries, but a URL pasted into
        # `pull` or a changed whitelist entry still reaches this function.
        "match_filter": _reject_live,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(item["url"], download=True)
        return ydl.prepare_filename(info)
    except Exception as e:
        print(f"[fetch] download failed {item['id']}: {e}")
        return None


# ----------------------------------------------------------------- stock ---
PEXELS_API = "https://api.pexels.com/videos/search"


def fetch_stock(cfg: dict, limit: int) -> list[dict]:
    """Free-license videos from Pexels (and Pixabay if keys are set)."""
    out = []
    # A config without a stock section (or with it removed) must not crash the
    # whole run: stock footage is optional, the whitelist is the pipeline.
    stock_cfg = (cfg.get("sources") or {}).get("stock") or {}
    if not stock_cfg.get("enabled"):
        return out
    queries = stock_cfg.get("queries") or []

    pexels_key = _cred("PEXELS_API_KEY")
    if pexels_key and queries:
        per_query = max(1, limit // max(1, len(queries)))
        for q in queries:
            try:
                r = requests.get(
                    PEXELS_API,
                    params={"query": q, "per_page": per_query, "orientation": "portrait"},
                    headers={"Authorization": pexels_key},
                    timeout=30,
                )
                r.raise_for_status()
                for v in r.json().get("videos", []):
                    fid = max(v.get("video_files", []), key=lambda f: f.get("height", 0) or 0)
                    if fid.get("file_type") != "video/mp4":
                        continue
                    dur = v.get("duration", 0)
                    if cfg["fetch"]["min_source_duration_seconds"] <= dur <= cfg["fetch"]["max_source_duration_seconds"]:
                        out.append({
                            "type": "pexels",
                            "id": f"px:{v['id']}",
                            "url": fid["link"],
                            "title": q,
                            "duration": dur,
                            "page_url": v.get("url"),
                        })
            except Exception as e:
                print(f"[stock] pexels '{q}': {e}")

    # Pixabay fallback: no key = skip silently
    if _cred("PIXABAY_API_KEY") and len(out) < limit:
        out += _fetch_pixabay(cfg, limit - len(out))
    return out[:limit]


def _fetch_pixabay(cfg: dict, limit: int) -> list[dict]:
    out = []
    queries = ((cfg.get("sources") or {}).get("stock") or {}).get("queries") or []
    for q in queries[:limit]:
        try:
            r = requests.get(
                "https://pixabay.com/api/videos/",
                params={"key": _cred("PIXABAY_API_KEY"), "q": q, "per_page": limit},
                timeout=30,
            )
            r.raise_for_status()
            for v in r.json().get("hits", []):
                if not v.get("videos"):
                    continue
                best = v["videos"].get("sd") or v["videos"].get("hd") or {}
                url = best.get("url")
                if url:
                    out.append({
                        "type": "pixabay",
                        "id": f"pb:{v['id']}",
                        "url": url,
                        "title": q,
                        "duration": v.get("duration", 0),
                        "page_url": f"https://pixabay.com/videos/{v['id']}/",
                    })
        except Exception as e:
            print(f"[stock] pixabay '{q}': {e}")
    return out


def download_stock(cfg: dict, item: dict) -> str | None:
    raw_dir = Path(cfg["_paths"]["raw"])
    path = raw_dir / f"{item['id'].replace(':', '_')}.mp4"
    if path.exists():
        return str(path)
    try:
        with requests.get(item["url"], stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(path, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
        return str(path)
    except Exception as e:
        print(f"[fetch] stock download failed {item['id']}: {e}")
        return None
