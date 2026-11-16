"""Optional LLM scoring: ask a chat model which moments would hold a stranger.

The heuristics in highlight.py score wording, pace and loudness. They cannot
tell a setup from a payoff, which is why a clip can be well-formed and still
boring. An LLM reads the whole line and does know the difference.

This is an *adjustment*, never a replacement: the model only re-ranks the
candidates the heuristics already found, and any failure (no key, no network,
a malformed answer) leaves the heuristic order untouched. A whole batch never
depends on an API being up.

Config (`ai` block):
    {"enabled": true, "base_url": "https://api.openai.com/v1",
     "model": "gpt-4o-mini", "key_env": "AI_API_KEY", "weight": 1.5}

Any OpenAI-compatible endpoint works (OpenAI, Groq, OpenRouter, Together, a
local Ollama behind its OpenAI shim…). The key is read through the same
credential store as every other key, so the dashboard can set it.
"""
import json

import requests

from . import creds

DEFAULT_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
MAX_ITEMS = 24          # one short request, not a whole transcript
MAX_CHARS = 600         # per candidate
TIMEOUT = 30

SYSTEM = (
    "You rank moments cut from a long video for a short vertical clip feed. "
    "A good moment opens with something a stranger cannot scroll past, pays it "
    "off inside the clip, and stands alone without the rest of the video. "
    "Judge only what you are given. Reply with JSON only."
)


def key_for(cfg: dict | None) -> str | None:
    name = str((cfg or {}).get("key_env") or "AI_API_KEY")
    return creds.get(name)


def enabled(cfg: dict | None) -> bool:
    c = cfg or {}
    return bool(c.get("enabled")) and bool(key_for(c))


def _prompt(texts: list[str], title: str, genre: str) -> str:
    listing = "\n".join(f"{i + 1}. {t}" for i, t in enumerate(texts))
    about = f"Source: {title}\n" if title else ""
    kind = f"Genre: {genre}\n" if genre and genre != "auto" else ""
    return (
        f"{about}{kind}"
        "Score each numbered moment 0-10 for how likely it is to stop a scroll "
        "in the first two seconds and keep the viewer to the end. 0 = forgettable, "
        "5 = fine, 10 = a genuine payoff. Never give every item the same score.\n\n"
        f"{listing}\n\n"
        'Reply exactly: {"scores":[{"i":1,"score":7},…]} for every item.'
    )


def _post(url: str, payload: dict, headers: dict) -> dict:
    """Single HTTP hop — replaced in tests."""
    r = requests.post(url, json=payload, headers=headers, timeout=TIMEOUT)
    r.raise_for_status()
    return r.json()


def _parse(body: dict, n: int) -> list[float] | None:
    """Pull n scores out of a chat completion, in item order."""
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return None
    if isinstance(content, list):  # some providers return content parts
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = str(content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text.split("\n", 1)[1] if "\n" in text else text
    if "{" in text:
        start, end = text.find("{"), text.rfind("}")
    else:                       # a bare list is a valid answer too
        start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    rows = data.get("scores") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    out: list[float | None] = [None] * n
    for pos, row in enumerate(rows):
        try:
            if isinstance(row, dict):
                idx = int(row.get("i", pos + 1)) - 1
                val = float(row.get("score"))
            else:  # bare list of numbers
                idx = pos
                val = float(row)
        except (TypeError, ValueError):
            continue
        if 0 <= idx < n:
            out[idx] = max(0.0, min(10.0, val))
    if any(v is None for v in out):
        return None       # a partial answer is as good as none: it would bias order
    return [float(v) for v in out]


def rank(texts: list[str], cfg: dict | None, title: str = "",
         genre: str = "auto") -> list[float] | None:
    """Scores 0-10 aligned with `texts`, or None when scoring is unavailable."""
    c = cfg or {}
    if not texts or not enabled(c):
        return None
    items = [str(t or "").strip()[:MAX_CHARS] for t in texts[:MAX_ITEMS]]
    if not items:
        return None
    base = str(c.get("base_url") or DEFAULT_BASE).rstrip("/")
    url = base + "/chat/completions"
    payload = {
        "model": str(c.get("model") or DEFAULT_MODEL),
        "temperature": 0,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": _prompt(items, title, genre)},
        ],
    }
    headers = {"Authorization": f"Bearer {key_for(c)}",
               "Content-Type": "application/json"}
    try:
        body = _post(url, payload, headers)
    except Exception as e:                      # network, auth, quota, timeout
        print(f"[ai] scoring skipped: {e}")
        return None
    scores = _parse(body, len(items))
    if scores is None:
        print("[ai] scoring skipped: unreadable answer")
    return scores


def bonus(scores, weight: float) -> list[float]:
    """Map 0-10 model scores onto points added to the heuristic score."""
    w = max(0.0, float(weight or 0.0))
    return [w * (s / 10.0) * 4.0 for s in scores]
