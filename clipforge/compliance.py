"""Platform-compliance checks on this config — the ones a setting can get wrong.

Nothing here is a guarantee, and nothing here can make reused footage original.
What it does is answer, from the actual config, the questions that decide whether
a channel gets paid or restricted:

  * is there a review path before anything goes public?
  * will the clips even qualify for TikTok's 1-minute payout floor?
  * is the posting volume and spacing plausible for a person?
  * is anything marketing whole episodes or films with no added value?
  * does licensed footage go out credited?
  * does YouTube upload land as a draft you can still stop?

Levels: "ok" (satisfied), "info" (worth knowing, not a fault), "warn" (a real
trade-off), "risk" (fix before publishing).
"""
from . import publishing, quality
from .highlight import length_from_config

# TikTok's Creator Rewards Program only pays for videos of at least 1 minute.
TIKTOK_PAYOUT_SECONDS = 60
# YouTube treats square/vertical uploads of up to 3 minutes as Shorts.
YOUTUBE_SHORTS_SECONDS = 180
# A YouTube upload costs 1600 quota units of 10,000/day, per Google Cloud project.
YOUTUBE_UPLOAD_QUOTA = 1600
YOUTUBE_DAILY_QUOTA = 10_000


def _sources(cfg: dict) -> list[dict]:
    wl = ((cfg.get("sources") or {}).get("whitelist") or [])
    out = []
    for w in wl:
        if isinstance(w, str):
            out.append({"url": w})
        elif isinstance(w, dict) and w.get("url"):
            out.append(w)
    return out


def checks(cfg: dict) -> list[dict]:
    """Every compliance finding for this config, most severe first."""
    rows: list[dict] = []

    def add(level: str, area: str, message: str) -> None:
        rows.append({"level": level, "area": area, "message": message})

    post = cfg.get("post") or {}
    platforms = [p for p, pc in post.items()
                 if isinstance(pc, dict) and pc.get("enabled")]

    # --- 1. is there a review path before publish? --------------------------
    window = publishing.review_window_seconds(cfg)
    if publishing.gate_off_fallback(cfg):
        add("risk", "review",
            "post.mode is auto but the quality gate is off — nothing reviews a clip "
            "before it posts, so the pass falls back to waiting for your ✓")
    elif not publishing.automatic(cfg):
        add("ok", "review", "manual mode — every clip waits for your ✓ before it posts")
    elif window > 0:
        add("ok", "review",
            f"automatic mode with a {window / 60:g} min review window — the gate checks "
            "each clip and you can still veto it")
    else:
        add("warn", "review",
            "automatic mode with review_minutes 0 — only the quality gate reviews clips; "
            "you cannot catch a bad one before it is live")

    # --- 2. TikTok's 1-minute payout floor ----------------------------------
    lo, hi = length_from_config(cfg.get("long_video_highlights"))
    if lo < TIKTOK_PAYOUT_SECONDS:
        add("warn", "clip length",
            f"highlight clips start at {lo:g}s — TikTok Creator Rewards only pays for "
            f"videos of {TIKTOK_PAYOUT_SECONDS}s or more, so these earn nothing there")
    else:
        add("ok", "clip length",
            f"highlight clips are {lo:g}s+ — over TikTok's {TIKTOK_PAYOUT_SECONDS}s "
            "Creator Rewards floor")
    if hi > YOUTUBE_SHORTS_SECONDS:
        add("warn", "clip length",
            f"highlight clips may run to {hi:g}s — YouTube only treats vertical uploads "
            f"of up to {YOUTUBE_SHORTS_SECONDS}s as Shorts, so longer cuts drop into the "
            "long-form feed instead")

    # --- 3. volume and spacing ---------------------------------------------
    for plat in platforms:
        cap = post.get(plat, {}).get("max_per_day", 0)
        if cap == 0:
            add("warn", "volume", f"{plat}: no per-account daily cap (max_per_day 0)")
        elif cap > 10:
            add("warn", "volume",
                f"{plat}: {cap} posts/day per account looks automated — 1-10 is a "
                "healthy range")
    day = post.get("max_per_day", 8)
    if day == 0:
        add("warn", "volume", "the global daily cap is off (post.max_per_day 0)")
    spacing = float(post.get("spacing_minutes", 0) or 0)
    if publishing.automatic(cfg) and spacing <= 0:
        add("warn", "volume",
            "spacing_minutes is 0 — an automatic run can release a backlog at once")
    if platforms and day and spacing > 0:
        add("ok", "volume",
            f"at most {day} posts/day, {spacing:g} min apart, "
            f"{post.get('max_per_run', 0) or 'no'} per run")

    # --- 4. the gate itself -------------------------------------------------
    q = quality.settings(cfg)
    if not q.get("enabled", True):
        add("risk", "quality gate",
            "the pre-publish gate is OFF — silent, black, duplicate or blocklisted "
            "clips can go public")
    elif not (q.get("block_words") or []):
        add("warn", "quality gate", "the gate is on but has no blocked words")
    else:
        add("ok", "quality gate",
            f"on: {q.get('min_seconds')}-{q.get('max_seconds')}s, duplicate distance "
            f"{q.get('duplicate_distance')}, {len(q.get('block_words') or [])} blocked word(s)")

    # --- 5. YouTube specifics ----------------------------------------------
    yt = post.get("youtube") if isinstance(post.get("youtube"), dict) else {}
    if yt.get("enabled"):
        privacy = str(yt.get("privacy") or "public").lower()
        if privacy == "private":
            add("info", "youtube",
                "uploads land as private drafts — an automatic run uploads, you publish "
                "in Studio; draft views earn nothing until you do")
        elif privacy == "unlisted":
            add("info", "youtube",
                "uploads are unlisted — viewable by link only, and not monetisable")
        else:
            add("info", "youtube", "uploads are public")
        if lo > TIKTOK_PAYOUT_SECONDS:
            add("info", "youtube",
                "a Short over 1 minute is blocked worldwide while any Content ID claim is "
                "active — publish footage you own or are licensed to reuse, and use "
                "Audio Library music, so nothing claims the clip")
        cap = int(yt.get("max_per_day", 0) or 0)
        if cap * YOUTUBE_UPLOAD_QUOTA > YOUTUBE_DAILY_QUOTA:
            add("warn", "youtube",
                f"{cap} uploads/day x {YOUTUBE_UPLOAD_QUOTA} units exceeds the free "
                f"{YOUTUBE_DAILY_QUOTA}/day quota — about "
                f"{YOUTUBE_DAILY_QUOTA // YOUTUBE_UPLOAD_QUOTA} uploads/day is the ceiling")

    # --- 6. the rights and originality side --------------------------------
    sources = _sources(cfg)
    heavy = [s for s in sources
             if str(s.get("content_type") or "").lower() in ("full", "episode")]
    if heavy:
        add("warn", "originality",
            f"{len(heavy)} source(s) post whole episodes/films — the highest "
            "reused-content risk; add commentary or analysis, or keep to promo/recap")
    credit = str((cfg.get("caption") or {}).get("credit") or "").strip()
    named = [s for s in sources if str(s.get("source_name") or "").strip()]
    if named and not credit:
        add("warn", "attribution",
            f"{len(named)} source(s) have a library name but caption.credit is empty — "
            "licensed footage goes out uncredited")
    elif named:
        add("ok", "attribution", f"licensed sources are credited ('{credit}')")
    disc = ((cfg.get("sources") or {}).get("discover") or {})
    if disc.get("enabled"):
        if disc.get("require_cc") is False:
            add("risk", "sourcing",
                "self-sourcing is on with require_cc off — it will take videos whose "
                "licence was never checked; turn require_cc back on")
        else:
            add("ok", "sourcing",
                "self-sourcing accepts only Creative Commons / public domain videos and "
                "credits the uploader; anything unreadable is skipped")
    if not sources:
        add("info", "originality", "no sources configured — nothing to publish yet")
    add("info", "originality",
        "no setting can make reused footage original: platforms judge whether the clip "
        "adds something the source did not (commentary, framing, selection). Source "
        "rights and added value are yours to supply — see docs/monetization.md")
    if "tiktok" in platforms:
        add("info", "tiktok",
            "public TikTok posting needs the Content Posting API audit; before that the "
            "app may only post privately (docs/tiktok-app-review.md)")

    order = {"risk": 0, "warn": 1, "info": 2, "ok": 3}
    rows.sort(key=lambda r: order.get(r["level"], 9))
    return rows


def summary(cfg: dict) -> dict:
    """Counts per level, for `doctor` and the dashboard."""
    rows = checks(cfg)
    out = {"ok": 0, "info": 0, "warn": 0, "risk": 0, "rows": rows}
    for r in rows:
        out[r["level"]] = out.get(r["level"], 0) + 1
    return out
