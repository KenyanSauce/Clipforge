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
import re
import shutil
import subprocess
import time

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


def _cli_models(timeout: float = 6) -> list[dict]:
    """Models installed on this machine, read from Ollama's own list.

    Useful when the Ollama server is not running (the CLI reads the models on
    disk), and it keeps the dashboard's picker useful without starting a
    service first. Never raises: no CLI means no answer.
    """
    exe = shutil.which("ollama")
    if not exe:
        return []
    try:
        out = subprocess.run([exe, "list"], capture_output=True, text=True,
                             timeout=timeout).stdout or ""
    except (OSError, subprocess.SubprocessError):
        return []
    rows = []
    for line in out.splitlines()[1:]:          # first line is the header
        parts = line.split()
        if not parts:
            continue
        size = 0
        m = re.search(r"([\d.]+)\s*(GB|MB|KB|B)\b", line)
        if m:
            size = int(float(m.group(1)) * {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9}[m.group(2)])
        rows.append({"id": parts[0], "size": size})
    return sorted(rows, key=lambda m: m["id"])


def _show_info(base: str, model: str, timeout: float = 2) -> dict:
    """What Ollama knows about one model: does it think, how much context.

    `/api/show` exists on Ollama only, so a failed call just means "unknown" —
    it must never break the listing itself.
    """
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    try:
        body = _post(root + "/api/show", {"model": model}, {}, timeout=timeout)
    except Exception:
        return {}
    if not isinstance(body, dict):
        return {}
    caps = [str(c) for c in (body.get("capabilities") or [])]
    ctx = 0
    for k, v in (body.get("model_info") or {}).items():
        if str(k).endswith(".context_length"):
            try:
                ctx = int(v)
            except (TypeError, ValueError):
                ctx = 0
            break
    return {"thinking": "thinking" in caps, "ctx": ctx}


def _describe(base: str, rows: list[dict], timeout: float = 2) -> None:
    """Add thinking/context to local models in place, in parallel and bounded."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=8) as pool:
        infos = list(pool.map(lambda m: _show_info(base, m["id"],
                                                 timeout=min(timeout, 2.0)), rows))
    for row, info in zip(rows, infos):
        row["thinking"] = bool(info.get("thinking"))
        row["ctx"] = int(info.get("ctx") or 0)


def list_models(cfg: dict | None, timeout: float = 6, detail: bool = False) -> dict:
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
            if detail and is_local(c):
                _describe(base, rows, timeout)
            return {"models": sorted(rows, key=lambda m: m["id"]), "source": base + "/models"}
    except Exception:
        pass
    # Only Ollama has a native listing worth a second try; asking a cloud host
    # for /api/tags just buries the real reason under a 404.
    if not is_local(c) and base.endswith("/v1"):
        return {"models": [],
                "error": "this endpoint did not list its models — type the name instead"}
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    reason = "the endpoint did not answer"
    try:
        body = _get(root + "/api/tags", {}, timeout)
        rows = [{"id": str(m.get("name")), "size": int(m.get("size") or 0)}
                for m in (body.get("models") or []) if isinstance(m, dict) and m.get("name")]
        if rows:
            if detail:
                _describe(root, rows, timeout)
            return {"models": sorted(rows, key=lambda m: m["id"]),
                    "source": root + "/api/tags"}
        reason = "the endpoint answered but no model is installed"
    except Exception as e:
        reason = (str(e) or reason)[:140]
    # The server can be stopped while models sit on disk; the CLI still knows
    # what is installed on *this* machine, which is what a local picker needs.
    # A cloud endpoint must never borrow the local Ollama list.
    if is_local(c):
        rows = _cli_models()
        if rows:
            return {"models": rows, "source": "ollama list",
                    "note": f"the Ollama server is not answering ({reason}); "
                            "these models are installed on this machine"}
    return {"models": [], "error": reason}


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
         genre: str = "auto", why: dict | None = None) -> list[float] | None:
    """Scores 0-10 aligned with `texts`, or None when scoring is unavailable.

    `why` (optional) receives the failure reason, for callers that show it
    instead of failing quietly the way the pipeline does.
    """
    c = cfg or {}
    if not texts or not enabled(c):
        if why is not None:
            why["error"] = "AI ranking is switched off"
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
        code = getattr(e.response, "status_code", "?")
        if why is not None:
            why["error"] = f"HTTP {code} from {base}" + (f": {detail}" if detail else "")
        print(f"[ai] scoring skipped: HTTP {code} "
              f"from {base}" + (f" — {detail}" if detail else ""))
        return None
    except Exception as e:                      # network, auth, quota, timeout
        if why is not None:
            why["error"] = str(e) or type(e).__name__
        print(f"[ai] scoring skipped: {e}")
        return None
    scores = _parse(body, len(items))
    if scores is None:
        # A "thinking" model can spend the whole answer budget on hidden
        # reasoning and return empty content; the run log should say that
        # instead of blaming the JSON.
        try:
            msg = (body.get("choices") or [{}])[0].get("message") or {}
        except (AttributeError, IndexError, TypeError):
            msg = {}
        reasoning = (str(msg.get("reasoning_content") or msg.get("reasoning") or "")
                     if isinstance(msg, dict) else "")
        thinking = (not str(msg.get("content") or "").strip() and bool(reasoning)
                    if isinstance(msg, dict) else False)
        if why is not None:
            why["error"] = ("the model answered with reasoning only (a thinking model) "
                            "— pick a non-thinking model for ranking" if thinking
                            else "the model answered, but not with usable scores")
        print(f"[ai] scoring skipped: {'reasoning-only answer' if thinking else 'unreadable answer'}")
    return scores


def probe(cfg: dict | None) -> dict:
    """One tiny scoring call: does this endpoint/model answer, and how fast?

    The pipeline's rank() swallows failures on purpose. When someone has just
    picked a model from the dropdown, though, they want the opposite: prove it
    answers before a run depends on it. Two throwaway lines, no state touched.
    """
    c = dict(cfg or {})
    c["enabled"] = True        # a test is explicit: prove the model before enabling it
    model = str(c.get("model") or DEFAULT_MODEL)
    c["timeout"] = 120 if is_local(c) else 20
    why: dict = {}
    started = time.time()
    scores = rank(["A dog works out how to open the fridge.",
                   "A council votes on a new bus route."], c, why=why)
    seconds = round(time.time() - started, 1)
    if scores is None:
        reason = why.get("error") or "no usable answer"
        low = reason.lower()
        if "timed out" in low or "timeout" in low:
            hint = " — it may still be loading, or too slow for this machine; retry, or pick a smaller model"
        elif "404" in reason or "not found" in low:
            hint = " — is that model installed? the picker lists what is; pull it in Ollama first"
        elif "401" in reason or "403" in reason or "unauthor" in low:
            hint = " — the API key was rejected; check the key for this provider"
        elif seconds < 1:
            hint = " — the endpoint did not answer; is the server running / URL right?"
        else:
            hint = ""
        return {"ok": False, "model": model, "seconds": seconds,
                "error": f"{model}: {reason}{hint}"}
    return {"ok": True, "model": model, "seconds": seconds,
            "scores": scores}


def bonus(scores, weight: float) -> list[float]:
    """Map 0-10 model scores onto points added to the heuristic score."""
    w = max(0.0, float(weight or 0.0))
    return [w * (s / 10.0) * 4.0 for s in scores]
