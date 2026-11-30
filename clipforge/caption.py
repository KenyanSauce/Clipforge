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
# YouTube keeps #Shorts plus one tag that actually describes the clip.
TAG_COUNT = {"tiktok": 4, "youtube": 2, "instagram": 8, "facebook": 2}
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
# Words that would make a useless hashtag (#the, #official, #episode).
STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "those", "these",
    "you", "your", "yours", "his", "her", "hers", "its", "our", "ours",
    "their", "was", "were", "are", "have", "has", "had", "not", "but",
    "all", "any", "can", "will", "would", "could", "should", "just",
    "into", "over", "out", "who", "what", "when", "where", "why", "how",
    "here", "there", "then", "than", "also", "only", "much", "many",
    "one", "two", "own", "same", "some", "more", "most", "very",
    "really", "about", "after", "before", "again", "still", "even",
    "back", "down", "off", "get", "got", "going", "went", "say", "said",
    "see", "seen", "look", "like", "know", "think", "want", "need",
    "make", "made", "take", "took", "come", "came", "first", "last",
    "next", "end", "never", "ever", "nothing", "everything", "something",
    "ep", "episode", "part", "full", "official", "video", "clip", "clips",
    "hd", "4k", "new", "best", "top", "feat", "ft", "vs", "announcement",
    "trailer", "teaser", "watch", "stream", "live",
}
_SEP = re.compile(r"\s*[|•·]\s*")


def _uniq(tags: list[str]) -> list[str]:
    """Drop repeats, including ones that differ only in case (#Shorts/#shorts)."""
    seen: set[str] = set()
    out: list[str] = []
    for t in tags:
        k = t.lower()
        if k not in seen:
            seen.add(k)
            out.append(t)
    return out


def topical_tags(title: str = "", series: str = "", genre: str = "",
                 limit: int = 2) -> list[str]:
    """Tags people actually search for, taken from this clip.

    A series name is the strongest signal (#dragnet), then the distinctive
    words of the title, then the genre. Generic filler (#viral, #trending) only
    fills what is left, so reach never comes at the cost of relevance.
    """
    out: list[str] = []
    for text in (series or "", title or ""):
        for word in re.findall(r"[A-Za-z][A-Za-z'\-]{2,}", text):
            w = word.lower().strip("'-")
            tag = "#" + re.sub(r"[^a-z0-9]", "", w)
            if len(tag) < 4 or w in STOPWORDS or tag.lower() in {t.lower() for t in out}:
                continue
            out.append(tag)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    g = (genre or "").strip().lower()
    if g and g != "auto" and re.fullmatch(r"[a-z0-9]+", g) and "#" + g not in out:
        out.append("#" + g)
    return out[: limit + 1]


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
                credit: str = "", genre: str = "", series: str = "",
                extra_tags: list[str] | None = None, description: str = "") -> str:
    """Build the caption for one platform. `key` seeds the rotating choices.

    `credit` is an attribution line (e.g. "via streamex") for footage that comes
    from a licensed library; it is dropped when empty. `extra_tags` and
    `description` are optional AI copy: tags are preferred over the generic
    filler, and the description is used where the caption is the description
    (never as a YouTube title).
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

    # hashtags: the network's always-on tag, then tags drawn from this clip,
    # then a rotating niche mix — in that order, so relevance beats filler
    fixed = _uniq(list(ALWAYS.get(platform, [])))
    taken = {t.lower() for t in fixed}
    pool = [t for t in (ccfg.get("niche_tags") or NICHE_TAGS) if t.lower() not in taken]
    want = max(0, int(tag_over.get(platform, TAG_COUNT.get(platform, 3))) - len(fixed))
    ai_tags = _uniq([str(t).strip() for t in (extra_tags or [])
                     if str(t).strip().startswith("#")])
    topical = [t for t in (ai_tags + topical_tags(head, series, genre))
               if t.lower() not in taken | {p.lower() for p in pool}][:want]
    rest = [t for t in pool if t.lower() not in {x.lower() for x in topical}]
    tags = fixed + topical + rng.sample(rest, min(max(0, want - len(topical)), len(rest)))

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
    body_text = head
    desc = " ".join(str(description or "").split())[:240]
    if desc and platform != "youtube":       # YouTube uses the title as its title
        body_text = f"{head}\n{desc}"
    body = body_text if len(body_text) <= room else _truncate(body_text, max(12, room))
    return f"{body}\n\n{tail}".strip() if tail else body
