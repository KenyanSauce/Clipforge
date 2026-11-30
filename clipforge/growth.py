"""Which cuts earned views, and what to cut next.

`results` collects numbers; this module turns them into one page you can act
on: views/day per platform, the clips and hooks behind them, follower growth,
and a short list of next moves (re-clip this source, post more here, keep this
opener). Everything is derived from `state.json` — no API calls, so it is safe
to run offline or from the dashboard.

The advice is deliberately mechanical: it only claims what the numbers show
(sample sizes are printed), never "the algorithm likes X".
"""
import calendar
import time

from . import learn
from .metrics import follower_rows

PLATFORMS = ("youtube", "tiktok", "instagram", "facebook")
LABELS = {"youtube": "YouTube", "tiktok": "TikTok", "instagram": "Instagram",
          "facebook": "Facebook"}


def _epoch(stamp: str) -> float | None:
    try:
        return calendar.timegm(time.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return None


def _clip_rows(st) -> list[dict]:
    """One row per (clip, platform) with engagement, age and its creative."""
    rows = []
    for key, item in st.d.items():
        if key.startswith("_"):
            continue
        metrics = item.get("metrics") or {}
        if not metrics:
            continue
        age = learn.age_days(item)
        for platform, m in metrics.items():
            views = int(m.get("views") or 0)
            likes = int(m.get("likes") or 0)
            rows.append({
                "key": key,
                "platform": platform,
                "account": (item.get("posted_account") or {}).get(platform) or "default",
                "views": views,
                "likes": likes,
                "comments": int(m.get("comments") or 0),
                "age_days": round(age, 2),
                "per_day": round(views / age, 1),
                "title": item.get("title") or key,
                "hook": item.get("hook") or "",
                "series": item.get("series") or item.get("source_name") or "",
                "at": (item.get("posted_at") or {}).get(platform) or "",
                "edited": item.get("edited") or "",
            })
    return rows


def _series_rows(clips: list[dict]) -> list[dict]:
    groups: dict[str, dict] = {}
    for c in clips:
        name = (c["series"] or "").strip()
        if not name:
            continue
        g = groups.setdefault(name, {"series": name, "clips": 0, "views": 0,
                                     "likes": 0, "_scores": []})
        g["clips"] += 1
        g["views"] += c["views"]
        g["likes"] += c["likes"]
        g["_scores"].append(c["per_day"])
    rows = []
    for g in groups.values():
        scores = g.pop("_scores")
        g["per_day"] = round(sum(scores), 1)
        rows.append(g)
    rows.sort(key=lambda r: (-r["per_day"], -r["clips"]))
    return rows


def _best_hour(clips: list[dict]) -> dict | None:
    """The UTC hour most of the top quartile went out, if there is enough data.

    Only reported with at least 8 measured posts across 3+ distinct hours: a
    "best time" from four clips is noise, and posting at a bad hour on the
    strength of it is worse than not saying anything.
    """
    stamped = [(c, _epoch(c["at"])) for c in clips if c["at"]]
    stamped = [(c, e) for c, e in stamped if e]
    if len(stamped) < 8:
        return None
    if len({time.gmtime(e).tm_hour for _, e in stamped}) < 3:
        return None
    stamped.sort(key=lambda ce: -ce[0]["per_day"])
    top = stamped[:max(1, len(stamped) // 4)]
    hours = [time.gmtime(e).tm_hour for _, e in top]
    return {"hour": max(set(hours), key=hours.count), "sample": len(top)}


def _label(platform: str, account: str) -> str:
    """The name you gave this page in the dashboard, not a generic platform."""
    from . import accounts as A
    for a in A.accounts(platform):
        if (a.get("id") or A.DEFAULT_ID) == account:
            return a.get("label") or account
    return account


def _hook_rows(clips: list[dict]) -> list[dict]:
    """Views/day per opener for one page's clips (measured rows only)."""
    groups: dict[str, dict] = {}
    for c in clips:
        hook = (c["hook"] or "").strip()
        if not hook:
            continue
        g = groups.setdefault(hook, {"sample": hook, "posts": 0, "measured": 0,
                                     "views": 0, "per_day": 0.0})
        g["posts"] += 1
        g["measured"] += 1
        g["views"] += c["views"]
        g["per_day"] = round(g["per_day"] + c["per_day"], 1)
    return sorted(groups.values(), key=lambda h: (-h["per_day"], -h["posts"]))


def _account_rows(clips: list[dict], followed: dict, now: float,
                  targets: list[str]) -> list[dict]:
    """One row per (platform, account) — the unit the numbers actually belong to."""
    rows: dict[tuple[str, str], dict] = {}
    for c in clips:
        key = (c["platform"], c["account"])
        row = rows.setdefault(key, {
            "platform": c["platform"], "account": c["account"],
            "label": _label(c["platform"], c["account"]),
            "posts": 0, "posts_7d": 0, "views": 0, "likes": 0,
            "per_day": 0.0, "followers": None, "gain": None,
        })
        row["posts"] += 1
        row["views"] += c["views"]
        row["likes"] += c["likes"]
        row["per_day"] = round(row["per_day"] + c["per_day"], 1)
        if (_epoch(c["at"]) or 0) >= now - 7 * 86400:
            row["posts_7d"] += 1
    # enabled pages with no data yet still belong in the table: a zero is
    # information, and hiding the page is how "YouTube" becomes a mystery
    from . import accounts as A
    for platform in targets:
        for a in A.accounts(platform):
            if a.get("enabled"):
                rows.setdefault((platform, a["id"]), {
                    "platform": platform, "account": a["id"],
                    "label": a.get("label") or a["id"],
                    "posts": 0, "posts_7d": 0, "views": 0, "likes": 0,
                    "per_day": 0.0, "followers": None, "gain": None,
                })
    # a page can have followers before it has any measured post, and vice versa
    for (platform, account), fol in followed.items():
        row = rows.setdefault((platform, account), {
            "platform": platform, "account": account,
            "label": fol.get("label") or _label(platform, account),
            "posts": 0, "posts_7d": 0, "views": 0, "likes": 0,
            "per_day": 0.0, "followers": None, "gain": None,
        })
        row["followers"] = fol.get("count")
        row["gain"] = fol.get("gain")
    for (platform, account), row in rows.items():
        # an account is only live when its platform is on too; otherwise the
        # dashboard would show a working page inside a switched-off platform
        row["enabled"] = platform in targets and any(
            (a.get("id") or A.DEFAULT_ID) == account and a.get("enabled")
            for a in A.accounts(platform))
    owned: dict[tuple[str, str], list[dict]] = {}
    for c in clips:
        owned.setdefault((c["platform"], c["account"]), []).append(c)
    for key, row in rows.items():
        mine = owned.get(key, [])
        row["hooks"] = _hook_rows(mine)[:2]
        row["series"] = _series_rows(mine)[:2]
    out = list(rows.values())
    out.sort(key=lambda r: (r["platform"], -r["per_day"], -(r["followers"] or 0)))
    return out


def _recommend(cfg: dict, platforms: list[dict], accounts: list[dict],
               series: list[dict], hooks: list[dict], hour: dict | None,
               clips: list[dict]) -> list[str]:
    """Short, evidence-first next moves (at most eight, one or two per page)."""
    recs: list[str] = []
    measured_hooks = [h for h in hooks if h["measured"] >= 2 and h["per_day"] > 0]
    if measured_hooks:
        best = measured_hooks[0]
        recs.append(
            f"Keep opening with “{best['sample']}” — {best['per_day']:,.0f} views/day "
            f"across {best['measured']} measured post(s).")
    if series:
        s = series[0]
        if s["clips"] >= 2 or s["views"] >= 100:
            recs.append(
                f"Cut more from {s['series']} — {s['per_day']:,.0f} views/day over "
                f"{s['clips']} clip(s). The ⏭ button on a winner does this.")
    if clips:
        winner = max(clips, key=lambda c: c["per_day"])
        if winner["views"] >= 50:
            recs.append(
                f"Re-clip the source behind {winner['key'].split('#')[0]} "
                f"({winner['views']:,} views, {winner['per_day']:,.0f}/day) before it goes cold.")
    if hour:
        recs.append(
            f"Most of your top clips went out around {hour['hour']:02d}:00 UTC "
            f"({hour['sample']} clips) — release there when pacing allows.")
    # per account, never a single "YouTube" line that hides which page moved
    by_platform = {p["platform"]: p for p in platforms}
    for a in accounts:
        if not a["enabled"] or a["platform"] not in by_platform:
            continue
        if a["posts_7d"] < 3:
            recs.append(
                f"{LABELS.get(a['platform'], a['platform'])}/{a['label']} got "
                f"{a['posts_7d']} post(s) in the last 7 days; its daily cap is "
                f"{by_platform[a['platform']]['cap']}. Consistency, not volume spikes.")
        if a["followers"] is not None and a["views"] >= 100:
            gained = "no change yet" if a["gain"] is None else f"{a['gain']:+d}"
            per = (round(a["views"] / a["gain"]) if a["gain"] else None)
            recs.append(
                f"{LABELS.get(a['platform'], a['platform'])}/{a['label']} subscribers: "
                f"{a['followers']:,} ({gained} in {by_platform[a['platform']]['days']:g}d)"
                + (f", about 1 per {per:,} views." if per else "."))
    if not any(p["enabled"] for p in platforms):
        recs.append("No platform is enabled — turn one on under post.<platform>.enabled.")
    return recs[:8]


def _copy_winners(rows: list[dict]) -> dict[str, dict]:
    """The variant clearly ahead on each platform, by the publisher's own rule.

    Uses `copytools.variant_evidence`, the same aggregation the publisher uses,
    so `growth` cannot report a winner the posting path disagrees with. Rows
    from before titles were recorded cannot say which text won and are ignored,
    exactly as the picker ignores them.
    """
    from .copytools import variant_evidence

    out: dict[str, dict] = {}
    for platform in PLATFORMS:
        per = [r for r in rows if r.get("platform") == platform and r.get("title")]
        if not per:
            continue
        try:
            count = max(int(r.get("variant")) for r in per) + 1
        except (TypeError, ValueError):
            continue
        ev = variant_evidence(per, platform, max(2, count))
        win = ev.get("winner")
        if win is None:
            continue
        row = next((v for v in ev["variants"] if v["variant"] == win), None)
        if row:
            out[platform] = {**row, "margin_pct": ev.get("margin_pct")}
    return out


def report(cfg: dict, st, days: float = 7) -> dict:
    """One dict for `main.py growth --json` and the dashboard card."""
    targets = [p for p in PLATFORMS
               if isinstance((cfg.get("post") or {}).get(p), dict)
               and (cfg["post"][p] or {}).get("enabled")]
    clips = _clip_rows(st)
    follower_list = follower_rows(st, days)
    followed = {(r["platform"], r["account"]): r for r in follower_list}
    accounts = _account_rows(clips, followed, time.time(), targets)
    now = time.time()

    platforms = []
    for platform in PLATFORMS:
        rows = [c for c in clips if c["platform"] == platform]
        posts_7d = len([c for c in rows if (_epoch(c["at"]) or 0) >= now - 7 * 86400])
        views = sum(c["views"] for c in rows)
        likes = sum(c["likes"] for c in rows)
        top = sorted(rows, key=lambda c: (-c["per_day"], -c["views"]))[:3]
        acct_rows = [a for a in accounts if a["platform"] == platform]
        known = [a for a in acct_rows if a["followers"] is not None]
        platforms.append({
            "platform": platform,
            "enabled": platform in targets,
            "cap": int((((cfg.get("post") or {}).get(platform) or {}).get("max_per_day"))
                       or (cfg.get("post") or {}).get("max_per_day") or 0),
            "posts": len(rows),
            "posts_7d": posts_7d,
            "views": views,
            "likes": likes,
            "per_day": round(sum(c["per_day"] for c in rows), 1),
            # platform totals are the sum of pages; growth is unknown unless
            # every page has a baseline inside the window
            "followers": sum(a["followers"] for a in known) if known else None,
            "gain": (sum(a["gain"] for a in known)
                     if known and all(a["gain"] is not None for a in known) else None),
            "days": days,
            "accounts": acct_rows,
            "top": [{k: c[k] for k in ("key", "title", "views", "likes", "per_day",
                                       "hook", "series", "account")} for c in top],
        })

    hooks = learn.hook_report(st)
    series = _series_rows(clips)
    hour = _best_hour(clips)
    copy = learn.copy_variant_report(st)
    recs = _recommend(cfg, platforms, accounts, series, hooks, hour, clips)
    return {
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "days": days,
        "platforms": platforms,
        "accounts": accounts,
        "hooks": hooks[:6],
        "series": series[:6],
        "copy": copy[:8],
        "copy_winners": _copy_winners(copy),
        "best_hour": hour,
        "recommend": recs,
        "measured_posts": len({c["key"] for c in clips}),
    }


def render(rep: dict) -> str:
    """Plain-text report for the terminal."""
    lines = [f"ClipForge growth — {rep['at'][:10]} · "
             f"{rep['measured_posts']} clip(s) with metrics · last {rep['days']:g}d window"]
    for p in rep["platforms"]:
        state = "on" if p["enabled"] else "off"
        follow = ""
        if p["followers"] is not None:
            follow = f" · {p['followers']:,} subs"
            if p["gain"] is not None:
                follow += f" ({p['gain']:+d}/{p['days']:g}d)"
        lines.append(
            f"  {LABELS.get(p['platform'], p['platform']):<9} {state:<3} "
            f"{p['posts']:>3} clip(s) · {p['per_day']:>9,.0f} views/day · "
            f"{p['views']:>9,} views · {p['likes']:>6,} likes{follow}")
        for a in p["accounts"]:
            name = a["label"] if a["label"] == a["account"] else f"{a['label']} ({a['account']})"
            afollow = ("" if a["followers"] is None else
                       f" · {a['followers']:,} subs"
                       + ("" if a["gain"] is None else f" ({a['gain']:+d}/{rep['days']:g}d)"))
            lines.append(
                f"      {name[:34]:<34} {a['posts']:>3} clip(s) · "
                f"{a['per_day']:>9,.0f} views/day · {a['views']:>9,} views{afollow}"
                + ("" if a["enabled"] else "  [off]"))
            # what works *on this page* — pooled advice can mix audiences
            if a.get("hooks"):
                extra = f"best hook “{a['hooks'][0]['sample'][:40]}” " \
                        f"({a['hooks'][0]['per_day']:,.0f}/day, {a['hooks'][0]['posts']} post(s))"
                if a.get("series"):
                    extra += f" · source {a['series'][0]['series'][:28]}"
                lines.append(f"      ↳ {extra}")
        for c in p["top"]:
            lines.append(
                f"      {c['key'][:52]:<52} {c['views']:>8,}  {c['per_day']:>8,.0f}/day"
                + (f"  “{c['hook'][:44]}”" if c["hook"] else ""))
    if rep["hooks"]:
        lines.append("  hooks (views/day, measured/total):")
        for h in rep["hooks"]:
            lines.append(f"    {h['per_day']:>9,.0f}  {h['measured']}/{h['posts']}  "
                         f"“{h['sample']}”")
    if rep["series"]:
        lines.append("  sources worth cutting again:")
        for s in rep["series"][:4]:
            lines.append(f"    {s['per_day']:>9,.0f} views/day  {s['clips']} clip(s)  {s['series']}")
    if rep.get("copy"):
        lines.append("  copy A/B (views/day per title):")
        for v in [r for r in rep["copy"] if r.get("sample")][:6]:
            lines.append(
                f"    {v['per_day']:>9,.0f}  {v['posts']} post(s)  "
                f"{LABELS.get(v['platform'], v['platform'])} · variant {v['variant'] + 1}  "
                f"“{(v.get('sample') or v.get('title') or '')[:46]}”")
        for platform, win in (rep.get("copy_winners") or {}).items():
            gap = (f", +{win['margin_pct']}% over the runner-up"
                   if win.get("margin_pct") is not None else "")
            lines.append(
                f"    → {LABELS.get(platform, platform)} winner: variant "
                f"{win['variant'] + 1} “{(win.get('sample') or '')[:40]}” "
                f"({win['per_day']:,.0f}/day, {win['posts']} posts{gap})")
    if rep["recommend"]:
        lines.append("  what to cut next:")
        lines.extend(f"    • {r}" for r in rep["recommend"])
    return "\n".join(lines)
