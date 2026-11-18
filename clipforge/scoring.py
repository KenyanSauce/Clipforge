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


# Providers whose standard env var is worth checking before giving up, so
# switching base_url to a provider you already have a key for just works.
ENV_BY_HOST = (
    ("api.groq.com", "GROQ_API_KEY"),
    ("openrouter.ai", "OPENROUTER_API_KEY"),
    ("generativelanguage.googleapis.com", "GEMINI_API_KEY"),
    ("api.openai.com", "OPENAI_API_KEY"),
    ("api.anthropic.com", "ANTHROPIC_API_KEY"),
)

# A model on this machine (Ollama, llama.cpp, LM Studio) has no account and
# therefore no key: asking for one would just switch the feature off.
LOCAL_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "[::1]", "::1")


def is_local(cfg: dict | None) -> bool:
    base = str((cfg or {}).get("base_url") or DEFAULT_BASE)
    return any(h in base for h in LOCAL_HOSTS)


def key_for(cfg: dict | None) -> str | None:
    """The store's key first, then the provider's own env var.

    The dashboard writes AI_API_KEY; a shell that already exports
    GROQ_API_KEY should not need a second copy of the same secret.
    """
    c = cfg or {}
    v = creds.get(str(c.get("key_env") or "AI_API_KEY"))
    if v:
        return v
    base = str(c.get("base_url") or DEFAULT_BASE)
    for host, env in ENV_BY_HOST:
        if host in base:
            return creds.get(env)
    return None


def enabled(cfg: dict | None) -> bool:
    c = cfg or {}
    if not c.get("enabled"):
        return False
    return bool(key_for(c)) or is_local(c)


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


def _post(url: str, payload: dict, headers: dict, timeout: float = TIMEOUT) -> dict:
    """Single HTTP hop — replaced in tests."""
    r = requests.post(url, json=payload, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _get(url: str, headers: dict, timeout: float = 6) -> dict:
    """Single HTTP hop — replaced in tests."""
    r = requests.get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()


def _local_sizes(base: str, timeout: float = 6) -> dict:
    """name -> bytes, for the size hint next to a local model's name."""
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    try:
        body = _get(root + "/api/tags", {}, timeout)
        return {str(m.get("name")): int(m.get("size") or 0)
                for m in (body.get("models") or []) if isinstance(m, dict) and m.get("name")}
    except Exception:
        return {}


def list_models(cfg: dict | None, timeout: float = 6) -> dict:
    """The models this endpoint actually serves, so nobody has to guess names.

    OpenAI-compatible `/models` covers Groq, OpenAI, OpenRouter and Ollama's
    shim; a bare Ollama (no /v1 in the URL) answers on its native `/api/tags`.
    Never raises: an offline endpoint just returns an empty list and a reason.
    """
    c = dict(cfg or {})
    base = str(c.get("base_url") or DEFAULT_BASE).rstrip("/")
    key = key_for(c)
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    try:
        body = _get(base + "/models", headers, timeout)
        rows = [{"id": str(m.get("id")), "size": int(m.get("size") or 0)}
                for m in (body.get("data") or []) if isinstance(m, dict) and m.get("id")]
        if rows:
            if is_local(c):         # Ollama's shim omits sizes; its own API has them
                sizes = _local_sizes(base, timeout)
                for m in rows:
                    m["size"] = sizes.get(m["id"]) or sizes.get(m["id"] + ":latest") or m["size"]
            return {"models": sorted(rows, key=lambda m: m["id"]), "source": base + "/models"}
    except Exception:
        pass
    # Only Ollama has a native listing worth a second try; asking a cloud host
    # for /api/tags just buries the real reason under a 404.
    if not is_local(c) and base.endswith("/v1"):
        return {"models": [],
                "error": "this endpoint did not list its models — type the name instead"}
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    try:
        body = _get(root + "/api/tags", {}, timeout)
        rows = [{"id": str(m.get("name")), "size": int(m.get("size") or 0)}
                for m in (body.get("models") or []) if isinstance(m, dict) and m.get("name")]
        if rows:
            return {"models": sorted(rows, key=lambda m: m["id"]),
                    "source": root + "/api/tags"}
        return {"models": [], "error": "the endpoint answered but no model is installed"}
    except Exception as e:
        return {"models": [], "error": (str(e) or "the endpoint did not answer")[:140]}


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
    headers = {"Content-Type": "application/json"}
    key = key_for(c)
    if key:                     # local servers have no account to authenticate
        headers["Authorization"] = f"Bearer {key}"
    # A local model answers slower than a hosted one, and the whole point of
    # using it is not to be cut off by a cloud-sized timeout.
    timeout = float(c.get("timeout") or (180 if is_local(c) else TIMEOUT))
    try:
        body = _post(url, payload, headers, timeout=timeout)
    except requests.HTTPError as e:               # a stale model name is a 404
        detail = ""
        try:
            detail = (e.response.text or "")[:200].strip()
        except Exception:
            pass
        print(f"[ai] scoring skipped: HTTP {getattr(e.response, 'status_code', '?')} "
              f"from {base}" + (f" — {detail}" if detail else ""))
        return None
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
