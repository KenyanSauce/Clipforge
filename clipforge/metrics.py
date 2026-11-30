"""Results tracking: pull per-platform engagement back into state.json and
rank winners. The feedback loop that turns posting into learning.

  python main.py results        # collect metrics for everything posted

Free APIs only:
- YouTube Data API v3 videos().list part=statistics (same OAuth as posting;
  needs youtube-auth re-run once to include the read scope)
- TikTok Video Query API with the same TIKTOK_ACCESS_TOKEN as posting
- Instagram/Facebook: no freely-available metrics without a business graph
  token, so those are skipped with a clear message.
"""
import calendar
import time
from pathlib import Path



def _posted_age_days(item: dict) -> float:
    """Days since the first successful post (floor 6h to avoid div/0 skew)."""
    pa = item.get("posted_at") or {}
    stamps = sorted(t for t in pa.values() if t)
    if not stamps:
        return 1.0
    try:
        t0 = calendar.timegm(time.strptime(stamps[0], "%Y-%m-%dT%H:%M:%SZ"))  # stamps are UTC
    except ValueError:
        return 1.0
    return max(0.25, (time.time() - t0) / 86400)


def _video_id(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]


def _grouped_by_account(st, platform: str, extract) -> dict[str | None, dict[str, str]]:
    """{account_id: {api_id: clip_key}} so each page is queried with its own token.

    Reading everything with the primary token is how metrics silently go missing
    once a clip was published by a second account.
    """
    groups: dict[str | None, dict[str, str]] = {}
    for k, v in st.d.items():
        if k.startswith("_"):
            continue
        api_id = extract((v.get("links") or {}).get(platform, ""))
        if not api_id:
            continue
        acct = (v.get("posted_account") or {}).get(platform)
        groups.setdefault(acct, {})[api_id] = k
    return groups


def yt_stats(cfg: dict) -> dict[str, dict]:
    """{youtube_video_id: {views, likes, comments, title}} via free Data API.

    Queried once per channel that actually published something, using that
    channel's own OAuth token.
    """
    from . import accounts as A
    from .state import State

    out: dict[str, dict] = {}
    st = State(cfg["_paths"]["state"])

    def _vid(url: str) -> str:
        vid = _video_id(url) if (url and "youtu" in url) else ""
        return vid if len(vid) == 11 else ""  # real video id

    try:
        from clipforge.posters.youtube import _service
    except ImportError:
        return out
    for acct, owners in _grouped_by_account(st, "youtube", _vid).items():
        token_file = Path(A.token_file_for(acct or ""))
        if not token_file.exists():
            print(f"[results] youtube/{acct or 'default'}: no token file ({token_file.name}) — skipped")
            continue
        try:
            svc = _service(str(token_file))
            ids = list(owners)
            for i in range(0, len(ids), 50):
                resp = svc.videos().list(
                    part="statistics,snippet", id=",".join(ids[i:i + 50])).execute()
                for it in resp.get("items", []):
                    s = it.get("statistics", {})
                    out[it["id"]] = {
                        "views": int(s.get("viewCount", 0)),
                        "likes": int(s.get("likeCount", 0)),
                        "comments": int(s.get("commentCount", 0)),
                        "title": it["snippet"].get("title", ""),
                        "_key": owners[it["id"]],
                    }
        except Exception as e:
            print(f"[results] youtube/{acct or 'default'}: {e} "
                  "(re-run `python main.py youtube-auth` if scope changed)")
    return out


def tiktok_stats(cfg: dict) -> dict[str, dict]:
    """{publish_id: {views, likes, comments}} via free Video Query API.

    One query per account that posted: a page's videos are only readable with
    that page's own token.
    """
    import requests

    from . import accounts as A
    from .state import State

    out: dict[str, dict] = {}
    st = State(cfg["_paths"]["state"])

    def _pid(url: str) -> str:
        # publish_id stored via ok(publish_id) — plain ids become "tiktok:<id>" links
        return url.split("tiktok:")[-1].split("?")[0].rstrip("/") if url else ""

    rows = {r["id"]: r for r in A.accounts("tiktok")}
    for acct, owners in _grouped_by_account(st, "tiktok", _pid).items():
        rec = rows.get(acct or A.DEFAULT_ID) or {"id": acct or A.DEFAULT_ID}
        tok = A.resolved("tiktok", rec).get("TIKTOK_ACCESS_TOKEN")
        if not tok:
            print(f"[results] tiktok/{acct or 'default'}: no access token — skipped")
            continue
        ids = list(owners)
        try:
            for i in range(0, len(ids), 20):  # the API takes 20 ids per call
                r = requests.post(
                    "https://open.tiktokapis.com/v2/video/query/?fields=video_id,like_count,"
                    "comment_count,view_count",
                    json={"filters": {"video_ids": ids[i:i + 20]}},
                    headers={"Authorization": f"Bearer {tok}",
                             "Content-Type": "application/json"},
                    timeout=30,
                )
                r.raise_for_status()
                for v in (r.json().get("data") or {}).get("videos", []):
                    pid = v.get("video_id", "")
                    out[pid] = {"views": int(v.get("view_count", 0)),
                                "likes": int(v.get("like_count", 0)),
                                "comments": int(v.get("comment_count", 0)),
                                "_key": owners.get(pid, "")}
        except Exception as e:
            print(f"[results] tiktok/{acct or 'default'}: {e}")
    return out


def yt_followers(cfg: dict) -> dict[str | None, int]:
    """{account_id: subscriber_count} for every YouTube channel with a token.

    `channels.list(mine=True)` returns the channel the token owns, so each
    account is read with its own credentials. A channel that hides its
    subscriber count simply has no `subscriberCount` — skipped, not zero.
    """
    from . import accounts as A

    out: dict[str | None, int] = {}
    try:
        from clipforge.posters.youtube import _service
    except ImportError:
        return out
    for acct in A.accounts("youtube"):
        if not acct.get("enabled", True):
            continue
        aid = acct.get("id") or A.DEFAULT_ID
        token_file = Path(A.token_file_for(aid))
        if not token_file.exists():
            continue
        try:
            svc = _service(str(token_file))
            items = svc.channels().list(part="statistics", mine=True).execute().get("items", [])
            raw = ((items[0].get("statistics") or {}).get("subscriberCount")
                   if items else None)
            if raw is not None:
                out[aid] = int(raw)
        except Exception as e:
            print(f"[results] youtube/{aid}: subscribers unreadable: {e}")
    return out


def tiktok_followers(cfg: dict) -> dict[str | None, int]:
    """{account_id: follower_count} per TikTok account, using its own token."""
    import requests

    from . import accounts as A

    out: dict[str | None, int] = {}
    for acct in A.accounts("tiktok"):
        if not acct.get("enabled", True):
            continue
        aid = acct.get("id") or A.DEFAULT_ID
        tok = A.resolved("tiktok", acct).get("TIKTOK_ACCESS_TOKEN")
        if not tok:
            continue
        try:
            r = requests.get("https://open.tiktokapis.com/v2/user/info/?fields=follower_count",
                             headers={"Authorization": f"Bearer {tok}"}, timeout=30)
            r.raise_for_status()
            raw = (((r.json().get("data") or {}).get("user") or {}).get("follower_count"))
            if raw is not None:
                out[aid] = int(raw)
        except Exception as e:
            print(f"[results] tiktok/{aid}: followers unreadable: {e}")
    return out


def _note_follower(st, platform: str, account: str, count: int) -> None:
    """One sample per change (or per 6h), capped so state stays small."""
    book = st.d.setdefault("_followers", {})
    plat = book.setdefault(platform, {})
    old = plat.get(account) or {}
    samples = [s for s in (old.get("samples") or [])
               if isinstance(s, list) and len(s) == 2]
    now = time.time()
    if not samples or samples[-1][1] != count or now - float(samples[-1][0] or 0) > 6 * 3600:
        samples.append([round(now), int(count)])
    plat[account] = {"count": int(count), "at": round(now), "samples": samples[-60:]}


def collect_followers(cfg: dict, st) -> list[dict]:
    """Refresh subscriber/follower counts and return the current rows.

    Free endpoints only: YouTube Data API (per channel token) and TikTok's
    user info. Instagram/Facebook have no free follower endpoint like their
    missing view metrics, so they keep whatever was stored before.
    """
    fresh: dict[str, dict[str | None, int]] = {}
    try:
        fresh["youtube"] = yt_followers(cfg)
    except Exception as e:
        print(f"[results] youtube followers skipped: {e}")
    try:
        fresh["tiktok"] = tiktok_followers(cfg)
    except Exception as e:
        print(f"[results] tiktok followers skipped: {e}")
    updated = 0
    for platform, rows in fresh.items():
        for acct, count in rows.items():
            _note_follower(st, platform, acct or "default", count)
            updated += 1
    if updated:
        st._save()
    return follower_rows(st)


def follower_rows(st, days: float = 7) -> list[dict]:
    """Per account: current count and change over the last `days`.

    A single sample means the gain is unknown (None), not zero: the first
    collection is a baseline, not growth.
    """
    from . import accounts as A

    now = time.time()
    out = []
    for platform, by_acct in (st.d.get("_followers") or {}).items():
        if not isinstance(by_acct, dict):
            continue
        for acct, rec in by_acct.items():
            if not isinstance(rec, dict):
                continue
            samples = sorted((s for s in (rec.get("samples") or [])
                              if isinstance(s, list) and len(s) == 2))
            window = [s for s in samples if float(s[0]) >= now - days * 86400]
            count = int(rec.get("count") or 0)
            label = next((a.get("label") for a in A.accounts(platform)
                          if (a.get("id") or A.DEFAULT_ID) == acct), acct)
            out.append({
                "platform": platform, "account": acct, "label": label,
                "count": count,
                # two samples inside the window: the first is the baseline;
                # one sample means growth is unknown, not zero
                "gain": (count - int(window[0][1])) if len(window) >= 2 else None,
                "days": days, "at": rec.get("at"), "samples": len(samples),
            })
    out.sort(key=lambda r: (r["platform"], r["account"]))
    return out


def collect(cfg: dict, st) -> list[dict]:
    """Pull fresh stats for everything already posted and write them to state.
    Returns report rows sorted by performance score (views/day)."""
    yts = yt_stats(cfg)
    tts = tiktok_stats(cfg)

    updates = 0
    for vid, s in yts.items():
        key = s.pop("_key", "")
        if key and key in st.d:
            m = {k: s[k] for k in ("views", "likes", "comments")}
            st.set_metrics(key, "youtube", m)
            updates += 1
    for pid, s in tts.items():
        key = s.pop("_key", "")
        if key and key in st.d:
            m = {k: s[k] for k in ("views", "likes", "comments")}
            st.set_metrics(key, "tiktok", m)
            updates += 1

    rows = []
    for k, v in st.d.items():
        if k.startswith("_") or not v.get("edited"):
            continue
        # (per-page totals are computed separately, in page_summary)
        views = likes = 0
        plats = []
        for plat, m in (v.get("metrics") or {}).items():
            views += int(m.get("views", 0))
            likes += int(m.get("likes", 0))
            plats.append(plat)
        if not plats:
            continue
        age = _posted_age_days(v)
        rows.append({
            "key": k, "views": views, "likes": likes,
            "per_day": round(views / age, 1), "platforms": ",".join(plats),
            "score": round((views + 10 * likes) / age, 1),
        })
    rows.sort(key=lambda r: -r["score"])
    print(f"[results] {updates} platform metrics refreshed; "
          f"{len(rows)} clips have engagement data")
    for r in rows[:10]:
        print(f"  {r['key']:<28} views={r['views']:>8}  {r['views']}/day={r['per_day']:>8}  "
              f"likes={r['likes']:>6}  [{r['platforms']}]")
    followed = collect_followers(cfg, st)
    if followed:
        print("  followers (subscribers per page):")
        for f in followed:
            gain = "—" if f["gain"] is None else f"{f['gain']:+d}/{f['days']:g}d"
            print(f"    {f['platform'] + '/' + str(f['label']):<26} {f['count']:>9,}  {gain:>12}")
    pages = page_summary(st)
    if pages:
        print("  per page (which account earns the views):")
        for p in pages:
            print(f"    {p['page']:<26} {p['posts']:>3} clip(s)  {p['views']:>9,} views  "
                  f"avg {p['avg']:>7,}  {p['likes']:>6,} likes")
    return rows


def page_summary(st) -> list[dict]:
    """Views per page (platform/account) — did the routing pay off?

    With several pages per platform this is the number that answers "which page
    should this genre go to", so it is computed from the account that actually
    published each clip rather than assuming the primary one.
    """
    from . import accounts as A

    labels: dict[tuple[str, str], str] = {}
    pages: dict[tuple[str, str], dict] = {}
    for k, v in st.d.items():
        if k.startswith("_") or not v.get("edited"):
            continue
        for plat, m in (v.get("metrics") or {}).items():
            acct = (v.get("posted_account") or {}).get(plat) or A.DEFAULT_ID
            key = (plat, acct)
            if key not in labels:
                name = next((r.get("label") for r in A.accounts(plat) if r.get("id") == acct), acct)
                labels[key] = f"{plat}/{name}"
            row = pages.setdefault(key, {"page": labels[key], "platform": plat,
                                         "account": acct, "posts": 0, "views": 0, "likes": 0})
            row["posts"] += 1
            row["views"] += int(m.get("views", 0) or 0)
            row["likes"] += int(m.get("likes", 0) or 0)
    out = []
    for row in pages.values():
        row["avg"] = round(row["views"] / row["posts"]) if row["posts"] else 0
        out.append(row)
    out.sort(key=lambda r: -r["views"])
    return out


def website_links(st) -> int:
    """Count clips we can actually link to (for doctor/UI hints)."""
    return sum(1 for v in st.d.values()
               if any(str(u).startswith("http") for u in (v.get("links") or {}).values()))
