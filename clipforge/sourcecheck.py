"""`main.py check-source <url>` — will this source work, and which page feeds on it?

Adding a source is the step that decides everything downstream: whether yt-dlp
can read the site at all, whether it is one video or a catalogue, how long the
items are, and which of your pages would actually accept the clips. Getting that
wrong looks identical to "the pipeline is broken" — nothing posts, for weeks.

Read-only: it extracts metadata (no download) and prints the config entry to
paste in, plus the pages that would take it.
"""
import json

from . import accounts
from .fetch import _normalize_source, resolve_channel_tabs


def _duration(seconds) -> str:
    try:
        s = int(float(seconds or 0))
    except (TypeError, ValueError):
        return "?"
    if s <= 0:
        return "?"
    return f"{s // 60}:{s % 60:02d}"


def entry_json(entry: dict) -> str:
    """The single whitelist line, in the order a human reads it."""
    out = {"url": entry["url"]}
    for field in ("genre", "content_type", "series", "source_name"):
        value = entry.get(field)
        if value and not (field == "genre" and value == "auto"):
            out[field] = value
    if entry.get("pick") == "random":
        out["pick"] = "random"
    if entry.get("every"):
        out["every"] = entry["every"]
    return json.dumps(out, ensure_ascii=False)


def check(cfg: dict, url: str, genre: str = "auto", content_type: str = "",
          series: str = "", source_name: str = "", pick: str = "", out=print) -> int:
    url = (url or "").strip()
    search = url.startswith("ytsearch")
    if not (url.startswith("http") or search):
        out("check-source: paste an http(s) link or a ytsearchN:query "
            "(a channel, playlist, series, single video or search)")
        return 1
    entry = _normalize_source({"url": url, "genre": genre, "content_type": content_type,
                               "series": series, "source_name": source_name,
                               "pick": pick or "latest"})
    out(f"Checking {url}\n")
    try:
        import yt_dlp
    except ImportError:
        out("yt-dlp is not installed: pip install -r requirements.txt")
        return 1
    opts = {"quiet": True, "no_warnings": True, "extract_flat": "download",
            "playlistend": 5, "noplaylist": True}
    if search:
        # one age-gated result must not hide the rest of the search
        opts["ignoreerrors"] = True
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
            tabs = bool((info.get("entries") or [])
                        and all((e or {}).get("_type") == "playlist"
                                for e in info.get("entries")))
            channel_hint = info.get("channel") or info.get("uploader") or ""
            info = resolve_channel_tabs(ydl, info)
    except Exception as e:  # noqa: BLE001 - any failure means "this will not work"
        channel_hint = ""
        out(f"NO — the downloader cannot read this URL:\n  {type(e).__name__}: {e}")
        out("\nIf the site needs a login, use a link that plays without one, or check that\n"
            "the library gives you direct video links (any URL yt-dlp supports works).")
        return 1

    # ignoreerrors leaves a None where an entry failed (age-gated, private);
    # those are not results, and indexing one would crash the whole check.
    entries = [e for e in (info.get("entries") or []) if e]
    playlist = bool(entries)
    out("YES — the downloader can read it.")
    if tabs:
        out("  channel:      listed its tabs (Videos/Live/Shorts) — checked the Videos tab")
    title = ((info.get("channel") or info.get("uploader")) or channel_hint if tabs else None) \
        or info.get("title") or info.get("id") or "(untitled)"
    out(f"  title:        {str(title)[:80]}")
    uploader = (info.get("uploader") or info.get("channel") or channel_hint
                or info.get("extractor_key") or "?")
    out(f"  from:         {str(uploader)[:60]}")
    if playlist:
        out(f"  catalogue:    {len(entries)} item(s) visible"
            + (f" — first: “{str(entries[0].get('title') or '')[:50]}” "
               f"{_duration(entries[0].get('duration'))}" if entries else ""))
        durations = [e.get("duration") or 0 for e in entries]
        if any(durations):
            out(f"  item length:  {_duration(min(d for d in durations if d))} – "
                f"{_duration(max(durations))}")
        if entry["pick"] == "random":
            out("  pick:         random — a different unseen item each run (up to 200 scanned)")
    else:
        length = _duration(info.get("duration"))
        out(f"  length:       {length if length != '?' else 'unknown (the site exposes no duration)'}")

    out("\nAdd this to config.json → sources.whitelist (or paste it into the Sources table):")
    out("  " + entry_json(entry))

    min_src = int((cfg.get("fetch") or {}).get("min_source_duration_seconds", 60) or 0)
    dur = info.get("duration") or 0
    if not playlist and dur and dur < min_src:
        out(f"\n  note: {_duration(dur)} is under fetch.min_source_duration_seconds "
            f"({min_src}s), so a run would skip it unless long-video highlights are off.")
    if not playlist and dur and dur < 30 and entry["content_type"] in ("promo", "recap"):
        out(f"\n  note: a {entry['content_type']} needs a film/episode-length source "
            f"({_duration(dur)} is too short) — it would be cut as a normal clip instead.")

    probe = {"content_type": entry["content_type"], "genre": entry["genre"],
             "series": entry.get("series") or "", "source_name": entry.get("source_name") or ""}
    feeds, pages = [], []
    for plat in ("tiktok", "youtube", "instagram", "facebook"):
        for page in accounts.status(plat):
            if not page.get("enabled"):
                continue
            pages.append(page)
            if accounts.accepts({"accepts": page.get("accepts") or {}}, probe):
                feeds.append(f"{plat}/{page['label']}" + ("" if page["ready"] else " (not ready)"))
    out("\nPages that would accept clips from it:")
    if feeds:
        for line in feeds:
            out(f"  ✓ {line}")
    else:
        out("  none — every page's filters exclude it.")
        if pages:
            out("  Either clear a page's 'only genres / only formats / only from' filters, or\n"
                "  match one of them, e.g. give this source a genre a page already accepts.")
        else:
            out("  no pages exist yet: add one in Setup & accounts, or leave its filters empty\n"
                "  so it accepts everything.")
    out("\nNothing was downloaded or changed. When it looks right, add the entry and run\n"
        "`python main.py plan` to confirm the lane before a real run.")
    return 0
