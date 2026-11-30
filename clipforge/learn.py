"""Feedback loop: learn which hook lines actually earn views.

Every clip records the hook template that opened it. Once metrics come back
(`main.py results`), this module joins the two: hooks are ranked by views per
day, and `hook_weights` turns that ranking into sampling weights so the proven
openers get picked more often — while unexplored lines keep a floor so the
system never stops testing (that floor is the whole point: a winner today is
not necessarily a winner next month).

No ML, no keys, no extra storage: everything is derived from `state.json`.
"""
import calendar
import statistics
import time


def age_days(item: dict) -> float:
    """Days since the first successful post, floored at 6 h to avoid div/0."""
    stamps = sorted(t for t in (item.get("posted_at") or {}).values() if t)
    if not stamps:
        return 1.0
    try:
        t0 = calendar.timegm(time.strptime(stamps[0], "%Y-%m-%dT%H:%M:%SZ"))
    except (ValueError, TypeError):
        return 1.0
    return max(0.25, (time.time() - t0) / 86400.0)


def clip_score(item: dict) -> float | None:
    """Views/day style score (likes weighted 10x), or None without metrics."""
    views = likes = 0
    seen = False
    for m in (item.get("metrics") or {}).values():
        views += int(m.get("views") or 0)
        likes += int(m.get("likes") or 0)
        seen = True
    if not seen:
        return None
    return (views + 10 * likes) / age_days(item)


def hook_report(st, min_posts: int = 1) -> list[dict]:
    """Hooks grouped by template, best views/day first.

    Rows: {template, sample, posts, measured, views, per_day}. `posts` counts
    every clip that used the hook, `measured` only those with metrics back.
    """
    groups: dict[str, dict] = {}
    for key, item in st.d.items():
        if key.startswith("_"):
            continue
        tpl = item.get("hook_template") or item.get("hook")
        if not tpl:
            continue
        g = groups.setdefault(tpl, {"template": tpl, "sample": item.get("hook") or tpl,
                                    "posts": 0, "measured": 0, "views": 0, "_scores": []})
        g["posts"] += 1
        score = clip_score(item)
        if score is None:
            continue
        g["measured"] += 1
        g["views"] += sum(int(m.get("views") or 0) for m in (item.get("metrics") or {}).values())
        g["_scores"].append(score)
    rows = []
    for g in groups.values():
        scores = g.pop("_scores")
        if g["posts"] < min_posts:
            continue
        per_day = round(statistics.mean(scores), 1) if scores else 0.0
        rows.append({**g, "per_day": per_day})
    rows.sort(key=lambda r: (-r["per_day"], -r["measured"], r["template"]))
    return rows


def hook_weights(st, min_posts: int = 2) -> dict[str, float]:
    """Sampling weight per hook template (1.0 = neutral, unknown = 1.0).

    Needs at least two hooks with real data, otherwise there is nothing to
    learn from and everything stays equal.
    """
    measured = [r for r in hook_report(st) if r["measured"] >= min_posts and r["per_day"] > 0]
    if len(measured) < 2:
        return {}
    median = statistics.median(r["per_day"] for r in measured) or 1.0
    return {r["template"]: max(0.4, min(3.0, r["per_day"] / median)) for r in measured}


def performance_brief(st, min_measured: int = 3, top: int = 2) -> str | None:
    """A short, evidence-only note on what is earning views.

    Fed to the ranking prompt as context, never as a hard override. Returns
    None until there are enough measured posts; a couple of lucky clips must
    not turn into a permanent thumb on the scale.
    """
    measured = [v for k, v in getattr(st, "d", {}).items()
                if not k.startswith("_") and clip_score(v) is not None]
    if len(measured) < max(1, int(min_measured)):
        return None

    def best(getter, label: str) -> str | None:
        groups: dict[str, list[float]] = {}
        for item in measured:
            name = str(getter(item) or "").strip()
            if not name:
                continue
            groups.setdefault(name, []).append(float(clip_score(item) or 0))
        rows = [(name, len(vals), sum(vals) / len(vals))
                for name, vals in groups.items() if len(vals) >= 2]
        if not rows:
            return None
        rows.sort(key=lambda r: (-r[2], -r[1], r[0]))
        return f"{label}: " + "; ".join(
            f"{name} ({n} posts, {per_day:.0f}/day)" for name, n, per_day in rows[:top])

    bits = [
        best(lambda v: v.get("source_name") or v.get("series"), "best sources"),
        best(lambda v: v.get("genre"), "best genres"),
        best(lambda v: v.get("hook_template") or v.get("hook"), "best hooks"),
    ]
    bits = [b for b in bits if b]
    if not bits:
        return None
    return ("Measured performance on this channel (views/day, use only to break "
            "close calls): " + " | ".join(bits))[:600]


def _norm_title(text) -> str:
    return " ".join(str(text or "").split()).lower()[:200]


def copy_variant_report(st, min_posts: int = 1) -> list[dict]:
    """A/B copy results, joined to the platform each variant was posted on.

    Rows are grouped by the title too, not only by variant index: regenerating
    the copy must start a fresh experiment instead of crediting old views to new
    text. Records from before titles were stored group under an empty title and
    are ignored by the learned picker.
    """
    groups: dict[tuple[int, str, str], dict] = {}
    for key, item in getattr(st, "d", {}).items():
        if key.startswith("_"):
            continue
        used = item.get("copy_variant") or {}
        titles = item.get("copy_variant_title") or {}
        for platform, raw_idx in used.items():
            try:
                idx = int(raw_idx)
            except (TypeError, ValueError):
                continue
            metric = (item.get("metrics") or {}).get(platform) or {}
            if not metric:
                continue
            views = int(metric.get("views") or metric.get("plays") or 0)
            likes = int(metric.get("likes") or 0)
            raw_title = str(titles.get(platform) if isinstance(titles, dict) else "")[:80]
            title = _norm_title(raw_title)
            g = groups.setdefault((idx, platform, title), {
                "variant": idx, "platform": platform, "title": title,
                "sample": raw_title, "posts": 0,
                "views": 0, "likes": 0, "_scores": [],
            })
            g["posts"] += 1
            g["views"] += views
            g["likes"] += likes
            g["_scores"].append((views + 10 * likes) / age_days(item))
    rows = []
    for g in groups.values():
        scores = g.pop("_scores")
        if g["posts"] < min_posts:
            continue
        g["measured"] = g["posts"]
        g["per_day"] = round(statistics.mean(scores), 1) if scores else 0.0
        rows.append(g)
    rows.sort(key=lambda r: (-r["per_day"], -r["posts"], r["variant"], r["platform"]))
    return rows


def summary(st, top: int = 4) -> dict:
    """Compact dashboard view: top hooks + how much evidence there is."""
    rows = hook_report(st)
    measured = [r for r in rows if r["measured"]]
    return {
        "hooks": [{"sample": r["sample"], "template": r["template"],
                   "posts": r["posts"], "measured": r["measured"],
                   "per_day": r["per_day"]} for r in rows[:top] if r["measured"] or r["posts"]],
        "samples": sum(r["measured"] for r in rows),
        "templates": len(rows),
        "learning": bool(measured) and len(measured) >= 2,
        "copy_variants": copy_variant_report(st)[:4],
    }
