"""Hook voice-over + attention text. No LLM, no API keys: edge-tts is a free
public neural-TTS endpoint. If the network/synth fails the pipeline simply
posts the clip without the voiceover instead of dying.

Variety matters more than any single line: hooks are picked from genre packs,
recently used lines are skipped (so the same hook does not repeat until the
pool cycles), and voice-over voices rotate so consecutive clips do not sound
identical.
"""
import asyncio
import os
import random
import re
from pathlib import Path

DEFAULT_VOICE = "en-US-ChristopherNeural"

# Built-in fallback packs (config["hook"]["genre_templates"] overrides these).
PACKS: dict[str, list[str]] = {
    "auto": [
        "You won't guess what {about} just did\u2026",
        "This is why nobody talks about {about}\u2026",
        "Wait for it, it gets better\u2026",
        "You won't believe what happens at the end\u2026",
        "Almost nobody saw this coming\u2026",
        "This one lives rent free in my head\u2026",
        "The last ten seconds are the best part\u2026",
        "Watch this twice \u2014 you'll catch more\u2026",
        "Nobody expected that twist\u2026",
        "This should not have worked\u2026",
    ],
    "ted": [
        "The part nobody tells you\u2026",
        "This changes how you think about {about}\u2026",
        "Most people get this backwards\u2026",
        "One idea worth stealing from this talk\u2026",
        "Here's what nobody explains out loud\u2026",
        "The uncomfortable truth in one minute\u2026",
        "This is the insight people miss\u2026",
        "Listen to the end \u2014 it reframes everything\u2026",
    ],
    "sitcom": [
        "Wait for the punchline\u2026",
        "This is the moment it all goes wrong\u2026",
        "The joke everyone quotes is in here\u2026",
        "Nobody saw this twist coming\u2026",
        "This is where it gets good\u2026",
        "The funniest thirty seconds you'll see today\u2026",
        "Watch his face at the end\u2026",
        "There is no way that was improvised\u2026",
    ],
    "action": [
        "Everything goes wrong in three\u2026 two\u2026",
        "You will not see this ending coming\u2026",
        "Wait for the impact\u2026",
        "This is how fast it happens\u2026",
        "The last second is the best one\u2026",
        "Watch it twice to catch all of it\u2026",
        "This clip does not slow down\u2026",
        "That should not be possible\u2026",
    ],
    # news/happenings channels: "what is going on in France" type clips. {about}
    # is filled from the clip title, preferring a proper noun (a place or person).
    "news": [
        "You won't believe what just happened in {about}\u2026",
        "This is what everyone is talking about\u2026",
        "The part the headlines left out\u2026",
        "Two minutes that explain the whole story\u2026",
        "Nobody expected this today\u2026",
        "Look closely \u2014 this is the moment it turned\u2026",
        "Watch what happens at the end of this\u2026",
        "This is spreading faster than the news\u2026",
    ],
    # creator/celebrity clips (streamer reactions, interviews, viral moments)
    "celebrity": [
        "You would not believe what {about} just did\u2026",
        "{about} really said that out loud\u2026",
        "Wait for the reaction at the end\u2026",
        "This is the clip everyone is reposting\u2026",
        "Nobody on that stream expected this\u2026",
        "He did not just do that on camera\u2026",
        "The chat lost it when this happened\u2026",
        "Watch his face the second it lands\u2026",
    ],
}

TEMPLATES = PACKS["auto"]  # backwards-compatible alias

_LEAD_STOP = {"so", "and", "but", "well", "okay", "ok", "now", "then", "this", "that", "it", "i", "we", "you"}
_DROP = re.compile(r"[^A-Za-z']+")


def templates_for(hcfg: dict | None, genre: str = "auto") -> list[str]:
    """Templates for one genre: config pack first, then the config default
    list, then the built-in pack."""
    hcfg = hcfg or {}
    packs = hcfg.get("genre_templates") or {}
    pack = packs.get(genre) if genre else None
    return pack or hcfg.get("templates") or PACKS.get(genre) or PACKS["auto"]


def voices_for(hcfg: dict | None) -> list[str]:
    """Voice-over voices to rotate through (one = always the same voice)."""
    hcfg = hcfg or {}
    vs = [v for v in (hcfg.get("voices") or []) if v]
    return vs or [hcfg.get("voice") or os.environ.get("HOOK_VOICE", DEFAULT_VOICE)]


def pick_voice(voices: list[str] | None = None, last: str | None = None) -> str:
    """Next voice, never the one used on the previous clip when avoidable."""
    pool = [v for v in (voices or []) if v]
    if not pool:
        return os.environ.get("HOOK_VOICE", DEFAULT_VOICE)
    if len(pool) == 1:
        return pool[0]
    fresh = [v for v in pool if v != last] or pool
    return random.choice(fresh)


def _about(title: str = "", first_text: str = "") -> str:
    tokens = [w for w in _DROP.split(first_text or title or "") if w]
    if not tokens:
        return "this clip"
    # prefer a proper noun (a person/place the clip is about): mixed-case names
    # like 'IShowSpeed', or any titlecased non-lead word
    # 'IShowSpeed' / 'iShowSpeed' / 'McDonald' all count: an uppercase letter
    # after the first character is the giveaway, whatever the first letter is
    propern = [w for i, w in enumerate(tokens) if len(w) > 2
               and (any(c.isupper() for c in w[1:])
                    or (w[0].isupper() and i > 0 and w[1:].islower()))
               and w.lower() not in _LEAD_STOP]
    if propern:
        return propern[0]
    words = tokens[:4]
    while words and words[0].lower() in _LEAD_STOP:
        words.pop(0)
    return (" ".join(words[:4]) or "this clip").strip()


def make_hook(templates: list[str] | None = None, title: str = "",
              first_text: str = "", recent: list[str] | None = None,
              genre: str = "auto", weights: dict[str, float] | None = None,
              record: dict | None = None) -> str:
    """Pick a hook line that has not been used recently.

    `recent` is the running history (newest last) — lines in it are skipped so
    a channel does not repeat itself; once every candidate is used the cycle
    restarts. `genre` selects the pack when no explicit templates are given.

    `weights` (template -> sampling weight, from learn.hook_weights) biases the
    pick toward openers that have earned views. Weights never reach zero, so
    untested lines keep getting aired. `record`, when given, is filled with
    {"template", "text"} so the chosen line can be attributed later.
    """
    if templates:
        pool = [t for t in templates if t.strip()]
    else:
        pool = [t for t in (PACKS.get(genre) or PACKS["auto"]) if t.strip()]
    about = _about(title, first_text)
    single = " " not in about
    # verb-shaped templates only read naturally with a single-word noun
    # ("IShowSpeed"); use them only then, else the neutral no-slot templates
    if single:
        pairs = [(t, t.format(about=about)) for t in pool]
    else:
        # a multi-word subject only reads inside generic slots, so lines that
        # name it are skipped rather than stitched into the middle of a sentence
        # ("iShowSpeed reacts to the really said that out loud…")
        pairs = [(t, t.format(about=about)) for t in pool if "{about}" not in t]
        if not pairs:
            pairs = [(t, t.format(about=about)) for t in (TEMPLATES[3], TEMPLATES[4], TEMPLATES[5])]
    used = {u for u in (recent or []) if u}
    fresh = [p for p in pairs if p[1] not in used] or pairs  # cycle restarts when exhausted
    if about != "this clip":
        # whole-word match: a plain substring test makes the subject "AI" match
        # "Wait…" and "said", silently skewing which lines can be picked
        pat = re.compile(r"\b" + re.escape(about) + r"\b", re.I)
        named = [p for p in fresh if pat.search(p[1])]
        if named:
            fresh = named
    if weights:
        # floor of 0.35 keeps every line in the rotation (exploration)
        pick = random.choices(fresh, weights=[max(0.35, float(weights.get(t, 1.0) or 1.0))
                                              for t, _ in fresh], k=1)[0]
    else:
        pick = random.choice(fresh)
    if record is not None:
        record["template"], record["text"] = pick
    return pick[1]


def synth(text: str, out_path: str, voice: str | None = None) -> str | None:
    """One-off neural TTS through the free edge-tts endpoint. Returns path or None."""
    voice = voice or os.environ.get("HOOK_VOICE", DEFAULT_VOICE)
    try:
        import edge_tts
        asyncio.run(edge_tts.Communicate(text, voice).save(out_path))
    except Exception as e:
        print(f"[hook] TTS failed, continuing without voiceover: {e}")
        try:
            Path(out_path).unlink(missing_ok=True)
        except OSError:
            pass
        return None
    if not Path(out_path).exists() or Path(out_path).stat().st_size == 0:
        return None
    return out_path
