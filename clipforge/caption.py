"""Per-platform captions: right length, right hashtags, right CTA for each network.

Every platform used to get the same `title #fyp #Shorts #reels` line. That is
wrong everywhere: YouTube Shorts wants a short title where only #Shorts earns
its place, TikTok wants a punchy line with a few broad tags, Instagram wants a
longer caption with a niche tag block, Facebook wants a plain sentence or two.

The caption for a clip is seeded from its key, so the same clip keeps the same
caption if a run is retried, while different clips get different tags/CTAs.
Everything here is local and free.
"""
import random
import re

# Character budgets (TikTok 2 200 in theory, but a caption people can read
# without "more" is worth more than tags). YouTube's title hard-caps at 100.
MAX_LEN = {"tiktok": 150, "youtube": 90, "instagram": 300, "facebook": 400}
# How many hashtags each network gets (already includes the always-on ones).
TAG_COUNT = {"tiktok": 4, "youtube": 1, "instagram": 8, "facebook": 2}
ALWAYS = {"tiktok": ["#fyp"], "youtube": ["#Shorts"], "instagram": [], "facebook": []}
# YouTube titles read badly with emoji and CTAs; the rest like a light touch.
EMOJI = {"tiktok": True, "youtube": False, "instagram": True, "facebook": False}
CTAS = [
    "Follow for more",
    "Save this one",
    "Watch it twice",
    "Which one would you pick?",
    "Full video on the channel",
]
EMOJIS = ["🔥", "🎬", "👀", "⚡"]
NICHE_TAGS = [
    "#clips", "#viral", "#trending", "#mustwatch", "#highlights",
    "#foryou", "#shorts", "#reels", "#watchtillend", "#storytime",
]
_SEP = re.compile(r"\s*[|•·]\s*")


def clean_title(title: str) -> str:
    """Strip junk from a source title so it can be used as a caption line."""
    t = re.sub(r"https?://\S+", "", title or "")
    t = re.sub(r"#\w+", "", t)          # we add our own tags
    t = _SEP.sub(" — ", t)              # "Channel | Episode 3" reads better
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"^[\s\-—:]+|[\s\-—:|]+$", "", t)
    return t or "clip"


def _truncate(text: str, limit: int) -> str:
    """Cut at a word boundary without leaving a dangling separator."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"[:limit]
    cut = text[: limit - 1].rstrip(" -—:|,")
    if " " in cut and len(cut) > limit * 0.6:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "…"


def caption_for(platform: str, title: str, cfg: dict | None = None, key: str = "",
                credit: str = "") -> str:
    """Build the caption for one platform. `key` seeds the rotating choices.

    `credit` is an attribution line (e.g. "via streamex") for footage that comes
    from a licensed library; it is dropped when empty.
    """
    ccfg = (cfg or {}).get("caption") or {}
    head = clean_title(title)
    credit = (credit or "").strip()
    if not ccfg.get("enabled", True):
        return " ".join(x for x in (head[:120], credit, "#fyp #Shorts #reels") if x).strip()

    platform = (platform or "").lower()
    len_over = ccfg.get("max_chars") if isinstance(ccfg.get("max_chars"), dict) else {}
    tag_over = ccfg.get("hashtags") if isinstance(ccfg.get("hashtags"), dict) else {}
    limit = int(len_over.get(platform, MAX_LEN.get(platform, 200)))
    rng = random.Random(f"{key or head}|{platform}")

    # hashtags: the network's always-on tag first, then a rotating niche mix
    fixed = list(ALWAYS.get(platform, []))
    pool = [t for t in (ccfg.get("niche_tags") or NICHE_TAGS) if t not in fixed]
    want = max(0, int(tag_over.get(platform, TAG_COUNT.get(platform, 3))) - len(fixed))
    tags = fixed + rng.sample(pool, min(want, len(pool)))

    cta = ""
    if EMOJI.get(platform) and ccfg.get("emoji", True):
        cta = f"{rng.choice(CTAS)} {rng.choice(EMOJIS)}"
    elif platform in ("instagram", "facebook"):
        cta = rng.choice(CTAS)

    tail = "\n".join(x for x in (cta, credit, " ".join(tags)) if x)
    room = limit - len(tail) - 2  # the blank line before the tag block
    if room < 12:                    # tags alone ate the budget: drop the CTA
        tail = "\n".join(x for x in (credit, " ".join(tags)) if x)
        room = limit - len(tail) - 2
    if room < 12:                    # still tight: keep only the tags
        tail = " ".join(tags)
        room = limit - len(tail) - 2
    body = head if len(head) <= room else _truncate(head, max(12, room))
    return f"{body}\n\n{tail}".strip() if tail else body
