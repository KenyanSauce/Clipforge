"""Shared post-copy selection and previews.

A clip can carry more than one AI copy variant. The variant is chosen from the
clip key and platform, so a retry publishes the same title instead of flipping
between alternatives. All title/caption rules live here so the dashboard
preview is the same text the poster will actually use.
"""
import hashlib
import re
from pathlib import Path

from .caption import caption_for

PLATFORMS = ("youtube", "tiktok", "instagram", "facebook")
# A/B only switches away from the stable hash when the evidence is real:
# each variant needs a few posts and the winner must lead by a clear margin.
AB_MIN_POSTS = 3
AB_MARGIN = 0.25


def base_title(item: dict, key: str) -> str:
    """Source-derived title, without paths or an .mp4 suffix."""
    raw = str(item.get("title") or "").strip()
    raw = raw.rsplit("/", 1)[-1]
    raw = re.sub(r"\.(mp4|mkv|webm|mov|m4v)$", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[\x00-\x1f]+", " ", raw)
    raw = re.sub(r"\s+", " ", raw).strip(" ._-")
    if not raw:
        raw = Path(str(item.get("edited") or key)).stem.replace("_", " ").strip() or "clip"
    tag = key.rsplit("#", 1)[-1] if "#" in key else ""
    num = re.search(r"(\d+)$", tag)
    if num:
        raw = f"{raw} — part {int(num.group(1))}"
    return raw[:95]


def credit_line(cfg: dict, item: dict) -> str:
    """Attribution line for licensed footage."""
    src = str(item.get("source_name") or "").strip()
    tpl = str(((cfg.get("caption") or {}).get("credit") or "")).strip()
    if not src or not tpl:
        return ""
    return tpl.replace("{source}", src)[:80]


def variants(item: dict) -> list[dict]:
    """Every usable copy variant, with the original single-copy shape as fallback."""
    rows = item.get("ai_copy_variants")
    if isinstance(rows, list):
        out = [r for r in rows if isinstance(r, dict) and r.get("title")]
        if out:
            return out
    one = item.get("ai_copy")
    return [one] if isinstance(one, dict) and one.get("title") else [{}]


def _norm_title(text) -> str:
    return " ".join(str(text or "").split()).lower()[:200]


def variant_titles(rows: list[dict]) -> list[set[str]]:
    """Every title a variant can publish (original and localized)."""
    out: list[set[str]] = []
    for row in rows:
        if not isinstance(row, dict):
            out.append(set())
            continue
        titles = {_norm_title(row.get("title"))}
        loc = row.get("localized")
        if isinstance(loc, dict):
            titles.add(_norm_title(loc.get("title")))
        out.append({t for t in titles if t})
    return out


def variant_evidence(perf, platform: str, count: int,
                     titles: list[set[str]] | None = None) -> dict:
    """Measured per-variant performance on one platform.

    Returns {platform, variants, winner, margin_pct, min_posts, margin}. The
    winner is decided here so the publisher, the copy editor and `growth`
    cannot disagree about which title is ahead. Evidence is grouped by
    variant, not by report row: one variant can publish more than one title
    (its original and the localized version), and those rows must not compete
    with each other — nor may the top two rows be the same variant.
    """
    groups: dict[int, list[dict]] = {}
    n = max(1, int(count))
    for r in (perf or []):
        try:
            idx = int(r.get("variant"))
        except (TypeError, ValueError):
            continue
        if r.get("platform") != platform or not 0 <= idx < n:
            continue
        if titles is not None:
            # Only evidence for the exact text still on this variant counts;
            # regenerated copy starts a new test even at the same index.
            allowed = titles[idx] if idx < len(titles) else set()
            if _norm_title(r.get("title")) not in allowed:
                continue
        groups.setdefault(idx, []).append(r)
    variants: list[dict] = []
    for idx, rows in groups.items():
        posts = sum(max(0, int(r.get("posts") or 0)) for r in rows)
        # posts-weighted mean, so a title with more evidence carries more
        total = sum(float(r.get("per_day") or 0) * max(0, int(r.get("posts") or 0))
                    for r in rows)
        sample = next((str(r.get("sample") or "") for r in rows
                       if str(r.get("sample") or "").strip()), "")
        variants.append({"variant": idx, "posts": posts,
                         "per_day": round(total / posts, 1) if posts else 0.0,
                         "sample": sample})
    variants.sort(key=lambda v: (-v["per_day"], -v["posts"], v["variant"]))
    eligible = [v for v in variants if v["posts"] >= AB_MIN_POSTS]
    winner = margin = None
    if len(eligible) >= 2:
        best, runner = eligible[0], eligible[1]
        if best["per_day"] > 0 and (runner["per_day"] <= 0 or
                                    best["per_day"] >= runner["per_day"] * (1 + AB_MARGIN)):
            winner = best["variant"]
            margin = (None if runner["per_day"] <= 0 else
                      round((best["per_day"] / runner["per_day"] - 1) * 100))
    return {"platform": platform, "variants": variants, "winner": winner,
            "margin_pct": margin, "min_posts": AB_MIN_POSTS, "margin": AB_MARGIN}


def learned_variant(perf, platform: str, count: int,
                    titles: list[set[str]] | None = None) -> int | None:
    """The variant that has measurably won on this platform, or None.

    `perf` is `learn.copy_variant_report(st)` rows. A hash spreads exposure
    evenly while a test is young; once one title wins by a clear margin across
    enough posts, continuing to split traffic wastes reach on the weaker one.
    """
    if count <= 1 or not perf:
        return None
    return variant_evidence(perf, platform, count, titles=titles)["winner"]


def variant_index(item: dict, key: str, platform: str, perf=None) -> int:
    """Stable per-platform pick, so a retry does not switch titles.

    Once a winner is measured, that variant is used instead of the hash — the
    dashboard preview and the poster both call this, so they cannot disagree.
    """
    n = len(variants(item))
    if n <= 1:
        return 0
    chosen = learned_variant(perf, platform, n,
                             titles=variant_titles(variants(item)))
    if chosen is not None:
        return chosen
    digest = hashlib.sha1(f"{key}|{platform}".encode()).digest()
    return digest[0] % n


def chosen_copy(item: dict, key: str, platform: str,
                perf=None) -> tuple[dict, int]:
    """The copy that will be posted, including overrides and localization."""
    override = (item.get("ai_copy_platform") or {}).get(platform)
    if isinstance(override, dict) and override.get("title"):
        return override, -1
    rows = variants(item)
    idx = variant_index(item, key, platform, perf=perf)
    row = rows[idx] if rows else {}
    local = row.get("localized") if isinstance(row, dict) else None
    return (local if isinstance(local, dict) and local.get("title") else row), idx


def title_for(item: dict, key: str, platform: str, perf=None) -> str:
    copy, _ = chosen_copy(item, key, platform, perf=perf)
    return str(copy.get("title") or base_title(item, key))


def preview_captions(cfg: dict, item: dict, key: str,
                     targets: list[str] | None = None,
                     perf=None) -> dict[str, str]:
    """The exact caption each target would receive right now."""
    platforms = [p for p in (targets or PLATFORMS) if p in PLATFORMS] or list(PLATFORMS)
    out = {}
    for platform in platforms:
        copy, _ = chosen_copy(item, key, platform, perf=perf)
        out[platform] = caption_for(
            platform, title_for(item, key, platform, perf=perf), cfg, key=key,
            credit=credit_line(cfg, item), genre=str(item.get("genre") or ""),
            series=str(item.get("series") or ""),
            extra_tags=copy.get("hashtags"),
            description=copy.get("description") or "",
        )
    return out
