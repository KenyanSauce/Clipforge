"""Genre-driven discovery: the pipeline finds its own footage.

The whitelist is the safe core — channels that invite clipping, licensed
libraries. This is the other half of "I don't want to paste a URL every run":
with `sources.discover.enabled` on, a run searches for the genres you listed and
takes only results that are **actually licensed for reuse** (Creative Commons or
public domain), recording the uploader so captions can credit it.

A search result is not a licence. Every candidate's licence is read from the
video's own metadata and anything that is not clearly CC/public-domain is
dropped — if the licence cannot be read, the candidate is skipped. A quiet run
beats a copyright strike, and this is the one place in the pipeline where being
wrong is unrecoverable.

Manual sourcing is untouched: the dashboard's paste-a-URL box (`main.py pull`)
still cuts a specific video on demand.
"""
import time
from urllib.parse import quote_plus

# YouTube's search page with the "Creative Commons" licence filter applied.
# Passing the filter to the platform is the first guard; the licence is then
# re-checked per video below, because the filter is a hint, not a promise.
CC_FILTER = "EgIwAQ%3D%3D"

DEFAULTS = {
    "enabled": False,
    "per_run": 2,          # discovered sources to add to one run
    "per_genre": 1,
    "require_cc": True,    # never turn this off; the config check nags if you do
    # Reuse the last `main.py trends` scan as extra searches. This only adds
    # queries — the licence check below still runs on every result, so a
    # trending topic can never bypass the reuse gate.
    "use_trends": True,
    "trend_topics": 2,
    "trend_max_age_h": 12.0,
    "queries": {
        "movie": ["public domain full movie"],
        "series": ["public domain tv series episode"],
        "action": ["public domain action film"],
        "comedy": ["public domain comedy film"],
        "sitcom": ["public domain sitcom episode"],
        "ted": ["creative commons talk"],
        "news": ["creative commons news report"],
        "celebrity": ["creative commons interview"],
        "auto": ["public domain film"],
    },
}

REUSE_MARKERS = ("creative commons", "public domain", "cc-by", "cc by")


def settings(cfg: dict | None) -> dict:
    """`sources.discover` merged over the defaults (comments ignored)."""
    raw = ((cfg or {}).get("sources") or {}).get("discover") or {}
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for k, v in raw.items():
        if str(k).startswith("_"):
            continue
        out[k] = v
    return out


def enabled(cfg: dict | None) -> bool:
    return bool(settings(cfg).get("enabled"))


def search_url(query: str, cc: bool = True) -> str:
    """YouTube search for `query`, restricted to Creative Commons when asked."""
    base = "https://www.youtube.com/results?search_query=" + quote_plus(query)
    return base + ("&sp=" + CC_FILTER if cc else "")


def licence_ok(info: dict, require_cc: bool = True) -> bool:
    """Is this video explicitly reusable? Unknown licence = no."""
    if not require_cc:
        return True
    licence = str((info or {}).get("license") or "").strip().lower()
    if not licence:
        return False
    return any(marker in licence for marker in REUSE_MARKERS)


def _credit_name(info: dict) -> str:
    who = (info.get("uploader") or info.get("channel") or info.get("creator")
           or "unknown") if info else "unknown"
    return f"CC · {str(who).strip()[:40]}"


def _used(state, vid: str) -> bool:
    """Has this video been clipped (or already discovered) in an earlier run?"""
    if state is None:
        return False
    return state.seen(f"yt:{vid}") or vid in (state.d.get("_discover") or {})


def _entry_url(entry: dict, vid: str) -> str:
    """A URL a full extraction can follow.

    Flat search/playlist results often put the bare 11-character video id in
    `url` (only `webpage_url` is a link), and passing that id to yt-dlp fails.
    Prefer a real link and otherwise build the canonical watch URL.
    """
    for key in ("webpage_url", "url"):
        value = str(entry.get(key) or "").strip()
        if value.startswith(("http://", "https://")):
            return value
    return f"https://www.youtube.com/watch?v={vid}"


def _default_extract(url: str, flat: bool = True) -> dict:
    import yt_dlp  # local: discovery is optional, the rest of the pipeline is not

    opts = {"quiet": True, "no_warnings": True, "noplaylist": True}
    if flat:
        opts["extract_flat"] = "in_playlist"
    with yt_dlp.YoutubeDL(opts) as ydl:
        return ydl.extract_info(url, download=False) or {}


def find(cfg: dict, limit: int | None = None, state=None,
         extract=None) -> list[dict]:
    """Discover up to `limit` reusable videos matching the configured genres.

    Returns whitelist-shaped entries (`url`, `genre`, `content_type`,
    `source_name`), so the rest of the pipeline needs no special case. Videos
    already used are skipped, and their ids are remembered in state so a second
    run does not re-pick them.
    """
    s = settings(cfg)
    if not s.get("enabled"):
        return []
    limit = max(0, int(limit if limit is not None else s.get("per_run", 2) or 0))
    if not limit:
        return []
    extract = extract or _default_extract
    queries = s.get("queries") or {}
    if isinstance(queries, list):  # allow a flat [{"query":..., "genre":...}] form
        pairs = [(str(q.get("query") or ""), str(q.get("genre") or "auto"))
                 for q in queries if isinstance(q, dict)]
    else:
        pairs = [(q, str(genre)) for genre, qs in queries.items()
                 for q in (qs if isinstance(qs, list) else [qs]) if q]
    # search query -> why that topic is hot, so copy can lead with the angle
    angle_by_query: dict[str, str] = {}
    if s.get("use_trends", True):
        # No model call here: the pipeline reuses the report an earlier scan
        # wrote (dashboard card or `main.py trends`), so a run stays fast and
        # works offline. A stale report is ignored by discover_queries().
        try:
            from .trends import angles, discover_queries
            max_age = float(s.get("trend_max_age_h") or 12)
            wanted = int(s.get("trend_topics") or 2)
            extra = discover_queries(cfg, max_age_h=max_age, topics=wanted)
            angle_by_query = angles(cfg, max_age_h=max_age, topics=wanted)
        except Exception as e:  # noqa: BLE001 - trends must never sink a run
            print(f"[discover] trend queries skipped: {e}")
            extra = []
        fresh = [pair for pair in extra if pair not in pairs]
        if fresh:
            # Interleave instead of appending: a run with per_run=2 would
            # otherwise always spend every slot on the first genre and never
            # reach the trend queries (or the other way round when appended).
            ordered: list[tuple[str, str]] = []
            for i, pair in enumerate(pairs):
                ordered.append(pair)
                if i < len(fresh):
                    ordered.append(fresh[i])
            pairs = ordered + fresh[len(pairs):]
            print(f"[discover] +{len(fresh)} search(es) from the latest trend scan")

    require_cc = bool(s.get("require_cc", True))
    per_genre = max(1, int(s.get("per_genre", 1) or 1))

    out: list[dict] = []
    taken: set[str] = set()
    for query, genre in pairs:
        if len(out) >= limit:
            break
        found = 0
        try:
            listing = extract(search_url(query, cc=require_cc), flat=True)
        except Exception as e:  # a blocked search must not sink the run
            print(f"[discover] search failed for '{query}': {e}")
            continue
        for e in (listing.get("entries") or []):
            if not e or found >= per_genre or len(out) >= limit:
                break
            vid = str(e.get("id") or "")
            if not vid or vid in taken or _used(state, vid):
                continue
            url = _entry_url(e, vid)
            try:
                info = extract(url, flat=False)  # the licence lives in full metadata
            except Exception as ex:
                print(f"[discover] could not read licence for {vid}: {ex}")
                continue
            if not licence_ok(info, require_cc):
                continue
            taken.add(vid)
            found += 1
            out.append({
                "url": url,
                "genre": genre,
                "content_type": "clip",
                "series": "",
                "source_name": _credit_name(info),
                "pick": "latest",
                "every": 0,
                "discovered": True,
                "license": str(info.get("license") or "")[:80],
                # only trend-driven searches carry one; the copy step uses it
                "angle": angle_by_query.get(
                    " ".join(str(query or "").lower().split()), ""),
            })
            if state is not None:
                state.d.setdefault("_discover", {}).setdefault(vid, {})["at"] = time.time()
                state._save()
    return out


def merge(cfg: dict, entries: list[dict]) -> dict:
    """cfg with discovered entries appended to the whitelist for this run only.

    Config is never rewritten: a discovery is a per-run decision, and a previous
    run's finds must not silently become permanent sources.
    """
    if not entries:
        return cfg
    sources = dict(cfg.get("sources") or {})
    sources["whitelist"] = list(sources.get("whitelist") or []) + entries
    return {**cfg, "sources": sources}
