"""Trial editing branch: edit one video, never post or touch accounts/state.

This is the first, cautious step toward a separate editing flow. It accepts a
ClipForge clip, a Blender render, a MiniMax output, or any local video. It uses
only tools already on the PC: FFmpeg for the render and optionally a local
Ollama model for a small edit plan and hook/caption.

Model choice is task-aware. Simple text tasks prefer the smallest installed
model that fits and can answer without thinking. A heavier coding task prefers
the larger coder model. The user can override any task with a model name, or
leave it as "auto". AI failure never stops the edit: the deterministic preset
still renders the trial.

No state file, account, upload token, or post queue is touched here.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
import time
import uuid
from pathlib import Path

import requests

from . import scoring

# Tasks used by the trial branch. `level` controls the auto policy:
# light/standard -> smallest suitable model; heavy -> strongest suitable model.
# `think` False asks a thinking-capable model to answer directly (less load).
TRIAL_TASKS = {
    "caption": {
        "label": "hook and caption",
        "level": "light",
        "min_ctx": 4096,
        "think": False,
    },
    "edit_plan": {
        "label": "trial edit plan",
        "level": "standard",
        "min_ctx": 8192,
        "think": False,
    },
    "code": {
        "label": "Blender or pipeline code",
        "level": "heavy",
        "min_ctx": 8192,
        "think": False,
    },
}

STYLES = {
    "clean": {"grade": "", "punch_zoom": False},
    "punchy": {"grade": "pop", "punch_zoom": True},
    "cinematic": {"grade": "cinema", "punch_zoom": False},
    "warm": {"grade": "warm", "punch_zoom": False},
}

GRADES = ("", "warm", "cool", "pop", "mono", "cinema")

# Platform templates: safe text areas and a useful starting style. Values are
# pixels at the 720p preview; build_command scales them for 1080p. A user can
# override any field in config.json under trial_edit.platforms.
PLATFORM_TEMPLATES = {
    "youtube_shorts": {
        "label": "YouTube Shorts", "vertical": True, "style": "clean",
        "max_seconds": 45, "hook_y": 86, "caption_bottom": 170,
        "hook_seconds": 3.2, "caption_width": 32, "hook_width": 26,
    },
    "tiktok": {
        "label": "TikTok", "vertical": True, "style": "punchy",
        "max_seconds": 30, "hook_y": 150, "caption_bottom": 330,
        "hook_seconds": 2.6, "caption_width": 28, "hook_width": 24,
    },
    "reels": {
        "label": "Instagram Reels", "vertical": True, "style": "punchy",
        "max_seconds": 30, "hook_y": 140, "caption_bottom": 270,
        "hook_seconds": 2.8, "caption_width": 28, "hook_width": 24,
    },
    "youtube_wide": {
        "label": "YouTube wide (16:9)", "vertical": False, "style": "clean",
        "max_seconds": 60, "hook_y": 64, "caption_bottom": 64,
        "hook_seconds": 3.2, "caption_width": 42, "hook_width": 34,
    },
}
DEFAULT_PLATFORM = "youtube_shorts"
FILLER_RE = re.compile(r"^(?:um+|uh+|erm+|uhm+|hmm+|mmm+|ah+|eh+)$", re.I)
VIDEO_EXTS = (".mp4", ".mov", ".mkv", ".webm", ".m4v")
TRIAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,120}$")

# Tools we know can edit video. Only FFmpeg is needed for this automated trial.
EDIT_TOOLS = (
    ("ffmpeg", "automated trial render"),
    ("blender", "3D and simple video sequence"),
    ("kdenlive", "desktop editor (open source)"),
    ("shotcut", "desktop editor (open source)"),
    ("melt", "Kdenlive/Shotcut render engine"),
    ("gimp", "image editor (open source)"),
    ("krita", "painting and animation (open source)"),
    ("natron", "compositing (open source)"),
    ("davinci-resolve", "professional editor, GPU heavy"),
)

LOCAL_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "[::1]", "::1")


def _root(base_url: str) -> str:
    base = str(base_url or "http://127.0.0.1:11434/v1").rstrip("/")
    root = base[:-3].rstrip("/") if base.endswith("/v1") else base
    return root


def _is_local_endpoint(ai: dict) -> bool:
    base = str(ai.get("base_url") or "")
    return any(h in base for h in LOCAL_HOSTS)


def inventory(cfg: dict | None) -> dict:
    """List the local chat models already present on this machine.

    Ollama's own list is used even when its server is stopped. Model metadata
    adds size, context, thinking and vision flags when available, so the
    chooser does not guess from names alone. This function never raises.
    """
    ai = dict((cfg or {}).get("ai") or {})
    try:
        got = scoring.list_models(ai, detail=True)
    except Exception as e:                       # discovery must not stop a trial
        return {"models": [], "error": str(e)[:140], "source": ""}
    models = []
    for row in got.get("models") or []:
        if not isinstance(row, dict) or not row.get("id"):
            continue
        name = str(row["id"])
        caps = list(row.get("caps") or [])
        size = int(row.get("size") or 0)
        low = name.lower()
        models.append({
            "id": name,
            "size": size,
            "tier": "light" if 0 < size <= 8_000_000_000 else
                    ("heavy" if size > 8_000_000_000 else "unknown"),
            "ctx": int(row.get("ctx") or 0),
            "thinking": bool(row.get("thinking")),
            "can_disable_thinking": "thinking" in caps,
            "vision": "vision" in caps,
            "coder": ("coder" in low or "code" in low),
            "caps": caps,
            "completion": (not caps) or ("completion" in caps),
        })
    return {
        "models": sorted(models, key=lambda m: m["id"]),
        "source": got.get("source") or "",
        "note": got.get("note") or "",
        "error": got.get("error") or "",
    }


def _match_model(models: list[dict], wanted: str) -> dict | None:
    want = str(wanted or "").strip().lower()
    for m in models:
        mid = str(m["id"]).lower()
        if mid == want or mid == want + ":latest" or mid[:-7] == want:
            return m
    return None


def _think_for(model: dict, spec: dict) -> bool | None:
    """Ollama `think` value: None lets a normal model run as usual."""
    if not model.get("thinking"):
        return None
    if spec.get("think") is False:
        return False if model.get("can_disable_thinking") else None
    return True


def choose_model(cfg: dict | None, task: str, listing: dict | None = None,
                 override: str | None = None) -> dict:
    """Pick a model for one task: explicit choice > task/config > auto.

    The auto policy is deliberately small-first for light and standard work,
    and large-first for heavy work. A model that can disable thinking is
    allowed for direct JSON tasks; the model call asks it to answer directly.
    """
    spec = TRIAL_TASKS.get(task)
    if not spec:
        return {"task": task, "model": "", "error": f"unknown task: {task}"}
    inv = listing if listing is not None else inventory(cfg)
    models = [m for m in (inv.get("models") or []) if m.get("completion")]
    if not models:
        return {"task": task, "label": spec["label"], "model": "", "auto": True,
                "error": inv.get("error") or inv.get("note") or "no local models found"}

    tcfg = ((cfg or {}).get("trial_edit") or {}).get("ai") or {}
    task_choice = str((tcfg.get("tasks") or {}).get(task) or "").strip()
    default_choice = str(tcfg.get("model") or "auto").strip()
    choice = str(override).strip() if override not in (None, "") else (task_choice or default_choice)
    if not choice:
        choice = "auto"

    if choice.lower() not in ("auto", "default"):
        found = _match_model(models, choice)
        if not found:
            names = ", ".join(m["id"] for m in models)
            return {"task": task, "label": spec["label"], "model": "", "auto": False,
                    "source": "user", "requested": choice,
                    "error": f"model {choice!r} is not installed; available: {names}"}
        return {
            "task": task, "label": spec["label"], "model": found["id"],
            "auto": False, "source": "user", "requested": choice,
            "think": _think_for(found, spec),
            "reason": "chosen by the user",
        }

    min_ctx = int(spec.get("min_ctx") or 0)
    fitting = [m for m in models
               if not min_ctx or not m.get("ctx") or int(m["ctx"]) >= min_ctx]
    if not fitting:
        return {"task": task, "label": spec["label"], "model": "", "auto": True,
                "error": f"no installed model has the {min_ctx}-token context this task needs"}
    direct = [m for m in fitting
              if not m.get("thinking") or m.get("can_disable_thinking")]
    if spec.get("think") is False and direct:
        fitting = direct

    def key(m: dict):
        size = int(m.get("size") or 0)
        ctx = int(m.get("ctx") or 0)
        if spec.get("level") == "heavy":
            return (1 if (task == "code" and m.get("coder")) else 0,
                    1 if (not min_ctx or ctx >= min_ctx) else 0,
                    size, ctx, m["id"])
        # Smallest adequate model first. A model that needs no thinking is
        # preferred when sizes are equal; unknown sizes go last.
        return ((size or 10**18),
                0 if (not m.get("thinking") or m.get("can_disable_thinking")) else 1,
                ctx, m["id"])

    best = sorted(fitting, key=key, reverse=(spec.get("level") == "heavy"))[0]
    bits = []
    if spec.get("level") == "heavy":
        bits.append("strongest installed fit")
    else:
        bits.append("smallest installed fit")
        if best.get("thinking"):
            bits.append("thinking disabled for a direct answer")
    if min_ctx:
        bits.append(f"fits {min_ctx}-token task")
    if best.get("size"):
        bits.append(f"{best['size'] / 1e9:.1f} GB")
    if best.get("coder") and task == "code":
        bits.append("coder family")
    return {
        "task": task, "label": spec["label"], "model": best["id"],
        "auto": True, "source": "auto", "think": _think_for(best, spec),
        "reason": ", ".join(bits),
    }


def resolve_plan(cfg: dict | None, listing: dict | None = None,
                 overrides: dict | None = None) -> dict:
    """Resolve the task picks for one trial; includes `code` for inspection."""
    overrides = overrides or {}
    inv = listing if listing is not None else inventory(cfg)
    picks = {task: choose_model(cfg, task, listing=inv, override=overrides.get(task))
             for task in TRIAL_TASKS}
    return {"installed": inv, "picks": picks}


def parse_task_models(items: list[str] | None) -> dict:
    """Turn `caption=model` flags into a task -> model map."""
    out = {}
    for item in items or []:
        if "=" not in str(item):
            raise ValueError(f"expected TASK=MODEL, got {item!r}")
        task, model = str(item).split("=", 1)
        task, model = task.strip(), model.strip()
        if task not in TRIAL_TASKS:
            raise ValueError(f"unknown task {task!r}; choose from {', '.join(TRIAL_TASKS)}")
        if not model:
            raise ValueError(f"missing model name for task {task!r}")
        out[task] = model
    return out


def probe(path: str | Path) -> dict:
    """Read duration, size and audio info with the ffprobe already installed."""
    cmd = ["ffprobe", "-v", "error", "-show_entries",
           "format=duration:stream=codec_type,width,height",
           "-of", "json", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"error": (r.stderr or "ffprobe failed").strip()[:200]}
        data = json.loads(r.stdout or "{}")
    except Exception as e:
        return {"error": str(e)[:200]}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video:
        return {"error": "no video stream found"}
    try:
        duration = float((data.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return {"error": "could not read video duration"}
    return {
        "duration": round(duration, 3),
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


def editing_tools() -> dict:
    """Which local editors/tools are present. Nothing is installed here."""
    out = {}
    for name, role in EDIT_TOOLS:
        path = shutil.which(name)
        out[name] = {"installed": bool(path), "path": path or "", "role": role}
    return out


def _clean_text(value, limit: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[:limit + 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return text


def parse_json(text: str) -> dict | None:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _chat(cfg: dict, pick: dict, messages: list[dict], num_ctx: int) -> dict:
    """One non-streaming local Ollama chat that returns parsed JSON."""
    ai = dict(cfg.get("ai") or {})
    if not _is_local_endpoint(ai):
        return {"error": "trial AI uses a local endpoint only"}
    if pick.get("error") or not pick.get("model"):
        return {"error": pick.get("error") or "no model selected"}
    tcfg = ((cfg.get("trial_edit") or {}).get("ai") or {})
    try:
        timeout = float(tcfg.get("timeout") or 90)
    except (TypeError, ValueError):
        timeout = 90.0
    payload = {
        "model": pick["model"],
        "stream": False,
        "format": "json",
        "messages": messages,
        "options": {
            "temperature": 0.2,
            "num_ctx": int(num_ctx),
            "num_predict": 320,
        },
    }
    if pick.get("think") is not None:
        payload["think"] = bool(pick["think"])
    try:
        r = requests.post(_root(ai.get("base_url")) + "/api/chat",
                          json=payload, timeout=timeout)
        if r.status_code != 200:
            return {"error": f"Ollama HTTP {r.status_code}: {r.text[:160]}"}
        body = r.json()
        if body.get("error"):
            return {"error": str(body["error"])[:200]}
        msg = body.get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        parsed = parse_json(str(content or ""))
        if parsed is None:
            return {"error": "model did not return a JSON object"}
        return {"data": parsed}
    except Exception as e:
        return {"error": str(e)[:200]}


def platform_templates(cfg: dict | None) -> dict:
    """Built-in platform templates with optional config overrides."""
    out = {k: dict(v) for k, v in PLATFORM_TEMPLATES.items()}
    custom = ((cfg or {}).get("trial_edit") or {}).get("platforms") or {}
    if isinstance(custom, dict):
        for name, values in custom.items():
            if name in out and isinstance(values, dict):
                out[name].update(values)
            elif isinstance(values, dict):
                base = dict(out[DEFAULT_PLATFORM])
                base.update(values)
                out[str(name)] = base
    return out


def platform_default(cfg: dict | None) -> str:
    value = str(((cfg or {}).get("trial_edit") or {}).get("platform") or "").strip()
    return value if value in platform_templates(cfg) else DEFAULT_PLATFORM


def resolve_platform(cfg: dict | None, platform: str | None) -> dict:
    """Return one platform template. An unknown name falls back to the default."""
    templates = platform_templates(cfg)
    name = str(platform or platform_default(cfg)).strip()
    if name not in templates:
        name = platform_default(cfg)
    row = dict(templates[name])
    row["id"] = name
    return row


def default_plan(info: dict, style: str, max_seconds: float,
                 vertical: bool = True) -> dict:
    preset = STYLES.get(style) or STYLES["clean"]
    dur = float(info.get("duration") or 0)
    end = dur if not max_seconds or max_seconds <= 0 else min(dur, float(max_seconds))
    return {
        "trim_start": 0.0,
        "trim_end": round(end, 2),
        "grade": preset["grade"],
        "punch_zoom": preset["punch_zoom"],
        "vertical": bool(vertical),
    }


def validate_plan(raw: dict | None, info: dict, style: str,
                  max_seconds: float, vertical: bool = True) -> dict:
    """Keep only safe values; bad AI output falls back to the style preset."""
    fallback = default_plan(info, style, max_seconds, vertical)
    if not isinstance(raw, dict):
        return fallback
    dur = float(info.get("duration") or 0)
    plan = dict(fallback)
    try:
        start = float(raw.get("trim_start", fallback["trim_start"]))
        end = float(raw.get("trim_end", fallback["trim_end"]))
    except (TypeError, ValueError):
        start, end = fallback["trim_start"], fallback["trim_end"]
    start = max(0.0, min(start, max(0.0, dur - 0.5)))
    end = min(dur, end)
    top = max_seconds if max_seconds and max_seconds > 0 else dur
    end = min(end, start + float(top))
    if end - start < min(1.0, dur):
        start, end = fallback["trim_start"], fallback["trim_end"]
    plan["trim_start"] = round(start, 2)
    plan["trim_end"] = round(end, 2)
    grade = str(raw.get("grade", plan["grade"]) or "").strip().lower()
    if grade in GRADES:
        plan["grade"] = grade
    plan["vertical"] = bool(vertical)
    if isinstance(raw.get("punch_zoom"), bool):
        plan["punch_zoom"] = raw["punch_zoom"]
    if isinstance(raw.get("vertical"), bool):
        plan["vertical"] = raw["vertical"]
    return plan


def ask_plan(cfg: dict, info: dict, style: str, max_seconds: float,
             pick: dict, notes: str = "", transcript: str = "",
             vertical: bool = True) -> tuple[dict, dict]:
    """Ask the edit-plan model for choices; return validated plan + status."""
    fallback = default_plan(info, style, max_seconds, vertical)
    prompt = (
        f"Source: {info.get('name') or 'video'}\n"
        f"Duration: {info['duration']:.2f}s; frame: {info['width']}x{info['height']}; "
        f"audio: {'yes' if info.get('has_audio') else 'no'}\n"
        f"Style: {style}; preset grade: {STYLES.get(style, {}).get('grade') or 'none'}\n"
        f"Keep at most {max_seconds:g}s in this trial.\n"
        + (f"Notes from the user: {notes}\n" if notes else "")
        + (f"Clip transcript (time in source, use it to pick the best moment):\n{transcript}\n"
           if transcript else "No transcript is available.\n")
        + 'Reply JSON only: {"trim_start": 0, "trim_end": '
        + f'{fallback["trim_end"]}, "grade": "warm|cool|pop|mono|cinema|none", '
        '"punch_zoom": false, "vertical": true}. '
        "trim_start and trim_end must be valid seconds inside the source."
    )
    messages = [
        {"role": "system", "content": "You plan simple video edits. Use only the "
         "given facts. Prefer a short, clean cut. Reply with JSON only."},
        {"role": "user", "content": prompt},
    ]
    got = _chat(cfg, pick, messages, int(TRIAL_TASKS["edit_plan"]["min_ctx"]))
    if got.get("error"):
        return fallback, {"ok": False, "error": got["error"]}
    raw = got["data"]
    if str(raw.get("grade", "")).lower() in ("none", "original"):
        raw["grade"] = ""
    return validate_plan(raw, info, style, max_seconds, vertical), {"ok": True}


def ask_caption(cfg: dict, info: dict, style: str, pick: dict,
                notes: str = "", transcript: str = "") -> tuple[dict, dict]:
    """Ask the light model for a short hook and caption; never invent facts."""
    prompt = (
        f"Source file: {info.get('name') or 'video'}\n"
        f"Duration: {info['duration']:.2f}s; style: {style}\n"
        + (f"Notes from the user: {notes}\n" if notes else "")
        + (f"Spoken transcript of the selected moment:\n{transcript}\n"
           if transcript else "No transcript is available.\n")
        + 'Reply JSON only: {"hook": "at most 70 characters", '
        '"caption": "at most 140 characters, no hashtags"}. '
        "Use only facts in the transcript and notes. Do not invent facts."
    )
    messages = [
        {"role": "system", "content": "You write short video labels. Use only the "
         "given facts. Reply with JSON only."},
        {"role": "user", "content": prompt},
    ]
    got = _chat(cfg, pick, messages, int(TRIAL_TASKS["caption"]["min_ctx"]))
    if got.get("error"):
        return {}, {"ok": False, "error": got["error"]}
    raw = got["data"]
    return {
        "hook": _clean_text(raw.get("hook"), 70),
        "caption": _clean_text(raw.get("caption"), 140),
    }, {"ok": True}


def _textfile(path: Path, text: str) -> None:
    path.write_text(str(text or ""), encoding="utf-8")


def _esc_path(path: Path) -> str:
    return str(path).replace("\\", "/").replace(":", "\\:")


# --- transcript, smart cuts, scene snap, and framing ------------------------
def _transcript_cache_dir(cfg: dict) -> Path:
    data = (cfg.get("_paths") or {}).get("data")
    root = Path(data) if data else Path(__file__).resolve().parent.parent / "data"
    return root / "trial_edit" / ".cache" / "transcripts"


def _read_transcript_json(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("sents") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            start = float(row.get("start") or 0)
            end = float(row.get("end") or 0)
        except (TypeError, ValueError):
            continue
        if end <= start:
            continue
        out.append({"text": str(row.get("text") or "").strip(),
                    "start": start, "end": end,
                    "wts": row.get("wts") or []})
    return out


def cached_transcript(cfg: dict, src: Path) -> list[dict]:
    """Find an existing ClipForge ASR cache entry for this exact file."""
    out = (cfg.get("_paths") or {}).get("out")
    cache_dir = Path(out) / "asr_cache" if out else Path(__file__).resolve().parent.parent / "data" / "out" / "asr_cache"
    if not cache_dir.is_dir():
        return []
    wh = (cfg.get("edit") or {}).get("whisper") or {}
    compute = str(wh.get("compute_type") or "int8")
    sizes = []
    for size in (wh.get("model"), "base", "tiny"):
        if size and str(size) not in sizes:
            sizes.append(str(size))
    for size in sizes:
        for word_ts in (True, False):
            opts = {"vad_filter": True, "word_timestamps": word_ts}
            if wh.get("language"):
                opts["language"] = str(wh["language"])
            try:
                from .highlight import _transcript_key
                key = _transcript_key(str(src), size, compute, opts)
            except Exception:
                continue
            p = cache_dir / f"{key}.json"
            if p.is_file():
                rows = _read_transcript_json(p)
                if rows:
                    return rows
    return []


def _local_whisper_size() -> str:
    """Return an installed faster-whisper size without downloading anything."""
    hub = Path(os.environ.get("HF_HOME") or Path.home() / ".cache" / "huggingface") / "hub"
    for size in ("base", "tiny"):
        root = hub / f"models--Systran--faster-whisper-{size}"
        if any(root.glob("snapshots/*/model.bin")):
            return size
    return ""


def _transcribe_local(src: Path, limit_seconds: float, size: str) -> list[dict]:
    """Use the already cached faster-whisper model on CPU. Never downloads."""
    if shutil.which("ffmpeg") is None:
        return []
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return []
    limit = max(1.0, min(float(limit_seconds), 90.0))
    try:
        with tempfile.TemporaryDirectory(prefix="trial-asr-") as td:
            wav = Path(td) / "audio.wav"
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-t", f"{limit:.2f}", "-i", str(src),
                 "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)],
                capture_output=True, text=True, timeout=120)
            if r.returncode != 0 or not wav.is_file():
                return []
            model = WhisperModel(size, device="cpu", compute_type="int8",
                                 local_files_only=True)
            segments, _info = model.transcribe(
                str(wav), beam_size=1, vad_filter=True, word_timestamps=True,
                condition_on_previous_text=False)
            rows = []
            for seg in segments:
                words = []
                for w in (getattr(seg, "words", None) or []):
                    words.append([str(getattr(w, "word", "") or "").strip(),
                                  round(float(getattr(w, "start", 0) or 0), 3),
                                  round(float(getattr(w, "end", 0) or 0), 3)])
                text = str(getattr(seg, "text", "") or "").strip()
                if text:
                    rows.append({"text": text,
                                 "start": round(float(getattr(seg, "start", 0) or 0), 3),
                                 "end": round(float(getattr(seg, "end", 0) or 0), 3),
                                 "wts": words})
            return rows
    except Exception:
        return []


def transcript_for(cfg: dict, src: Path, info: dict, max_seconds: float,
                   allow_local: bool = True) -> tuple[list[dict], str]:
    """Get a transcript from ClipForge's cache, or transcribe the preview locally."""
    rows = cached_transcript(cfg, src)
    if rows:
        return rows, "cache"
    if not allow_local or not info.get("has_audio"):
        return [], "none"
    size = _local_whisper_size()
    if not size:
        return [], "none"
    try:
        dur = float(info.get("duration") or 0)
        cap = max_seconds if max_seconds and max_seconds > 0 else 60.0
        limit = round(min(dur, max(10.0, cap * 2.0), 90.0), 2)
        st = src.stat()
        key = hashlib.sha1(f"{src.resolve()}|{st.st_mtime_ns}|{st.st_size}|{limit}|{size}".encode()).hexdigest()[:20]
        cache = _transcript_cache_dir(cfg) / f"{key}.json"
        if cache.is_file():
            rows = _read_transcript_json(cache)
            if rows:
                return rows, "whisper-cache"
        rows = _transcribe_local(src, limit, size)
        if rows:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps({"version": 1, "size": size,
                                       "limit": limit, "sents": rows}), encoding="utf-8")
            tmp.replace(cache)
            return rows, f"whisper-{size}"
    except Exception:
        pass
    return [], "none"


def transcript_text(rows: list[dict], start: float | None = None,
                    end: float | None = None, limit: int = 1600) -> str:
    """Transcript lines as timestamped text for prompts, limited to a range."""
    lines = []
    for row in rows or []:
        a, b = float(row.get("start") or 0), float(row.get("end") or 0)
        if start is not None and b <= start:
            continue
        if end is not None and a >= end:
            continue
        text = _clean_text(row.get("text"), 300)
        if not text:
            continue
        stamp = int(max(0, a))
        lines.append(f"[{stamp // 60:02d}:{stamp % 60:02d}] {text}")
    text = "\n".join(lines)
    if len(text) > limit:
        text = text[:limit].rsplit("\n", 1)[0]
    return text


def filler_intervals(rows: list[dict], start: float, end: float) -> list[tuple[float, float]]:
    """Cut short lines that are only filler sounds (um, uh, hmm)."""
    out = []
    dur = max(0.0, end - start)
    for row in rows or []:
        a, b = float(row.get("start") or 0), float(row.get("end") or 0)
        if b <= start or a >= end or b - a > 1.5:
            continue
        tokens = re.findall(r"[A-Za-z']+", str(row.get("text") or "").lower())
        if not tokens or not all(FILLER_RE.match(t) for t in tokens):
            continue
        ra, rb = max(0.0, a - start), min(dur, b - start)
        if rb - ra > 0.08:
            out.append((round(ra, 3), round(rb, 3)))
    return out


def detect_silences(src: Path, start: float, dur: float,
                    noise: str = "-35dB", min_len: float = 0.45) -> list[tuple[float, float]]:
    """Find silent gaps in the selected cut; times are relative to trim start."""
    if shutil.which("ffmpeg") is None or dur <= 0:
        return []
    try:
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostats", "-ss", f"{start:.3f}",
             "-t", f"{dur:.3f}", "-i", str(src), "-vn", "-af",
             f"silencedetect=noise={noise}:d={min_len}", "-f", "null", "-"],
            capture_output=True, text=True, timeout=120)
    except Exception:
        return []
    text = r.stderr or ""
    out = []
    open_at = None
    for line in text.splitlines():
        m = re.search(r"silence_start:\s*([0-9.]+)", line)
        if m:
            open_at = float(m.group(1))
            continue
        m = re.search(r"silence_end:\s*([0-9.]+)", line)
        if m and open_at is not None:
            a, b = max(0.0, open_at), min(dur, float(m.group(1)))
            if b > a:
                out.append((a, b))
            open_at = None
    if open_at is not None:
        a = max(0.0, open_at)
        if dur > a:
            out.append((a, dur))
    return out


def keep_intervals(dur: float, silences: list[tuple[float, float]],
                   fillers: list[tuple[float, float]],
                   min_gap: float = 0.55, min_removed: float = 0.35) -> list[tuple[float, float]]:
    """Turn silent/filler spans into kept spans. Return [] when the cut is tiny."""
    dur = max(0.0, float(dur))
    if dur <= 0:
        return []
    cuts: list[tuple[float, float]] = []
    for a, b in silences or []:
        a, b = max(0.0, min(dur, float(a))), max(0.0, min(dur, float(b)))
        if b - a < min_gap:
            continue
        if a <= 0.08:
            ca, cb = 0.0, max(0.0, b - 0.08)
        elif b >= dur - 0.08:
            ca, cb = min(dur, a + 0.08), dur
        else:
            ca, cb = a + 0.05, b - 0.05
        if cb - ca > 0.12:
            cuts.append((ca, cb))
    for a, b in fillers or []:
        a, b = max(0.0, min(dur, float(a))), max(0.0, min(dur, float(b)))
        if b - a > 0.05:
            cuts.append((a, b))
    if not cuts:
        return []
    cuts.sort()
    merged: list[list[float]] = []
    for a, b in cuts:
        if merged and a <= merged[-1][1] + 0.02:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    kept = []
    pos = 0.0
    for a, b in merged:
        if a - pos > 0.10:
            kept.append((pos, a))
        pos = max(pos, b)
    if dur - pos > 0.10:
        kept.append((pos, dur))
    kept = [(round(max(0.0, a), 3), round(min(dur, b), 3)) for a, b in kept
            if b - a > 0.10]
    if not kept:
        return []
    removed = dur - sum(b - a for a, b in kept)
    if removed < min_removed or sum(b - a for a, b in kept) < max(1.0, dur * 0.45):
        return []
    return kept


def scene_cuts_for(cfg: dict, src: Path, start: float, dur: float) -> list[float]:
    try:
        from .highlight import scene_cuts
        threshold = float(((cfg.get("trial_edit") or {}).get("scene_threshold") or 0.35))
        return list(scene_cuts(str(src), threshold=threshold, ss=start, t=dur))
    except Exception:
        return []


def snap_to_scenes(start: float, end: float, cuts: list[float],
                   tolerance: float = 0.75) -> tuple[float, float]:
    """Move the trim edges onto nearby shot changes when that is safe."""
    if end - start < 2.0:
        return start, end
    new_start, new_end = start, end
    near_start = [c for c in cuts if start < c < end - 1.0 and abs(c - start) <= tolerance]
    if near_start:
        cand = min(near_start, key=lambda c: abs(c - start))
        if end - cand >= 1.0:
            new_start = cand
    near_end = [c for c in cuts if new_start + 1.0 < c < end and abs(c - end) <= tolerance]
    if near_end:
        cand = min(near_end, key=lambda c: abs(c - end))
        if cand - new_start >= 1.0:
            new_end = cand
    if new_end - new_start < min(2.0, end - start):
        return start, end
    return round(new_start, 3), round(new_end, 3)


def framing_for(cfg: dict, src: Path, info: dict, start: float, dur: float,
                cuts: list[float], vertical: bool) -> dict:
    if not vertical:
        return {"mode": "wide"}
    try:
        from . import framing
        plan = framing.plan(str(src), start, dur, cuts=cuts,
                            cfg=(cfg.get("edit") or {}).get("framing"),
                            size=(int(info.get("width") or 0), int(info.get("height") or 0)))
        if isinstance(plan, dict) and plan.get("mode"):
            return plan
    except Exception:
        pass
    return {"mode": "center", "reason": "fallback"}


def build_command(cfg: dict, src: Path, out: Path, info: dict, plan: dict,
                  size: int, threads: int, hook: str = "",
                  caption: str = "", overlays: bool = True,
                  platform: dict | None = None) -> list[str]:
    """Build the single FFmpeg pass for the trial. No posting logic here."""
    platform = platform or resolve_platform(cfg, None)
    vertical = bool(plan.get("vertical", True))
    if vertical:
        w, h = (720, 1280) if int(size) <= 720 else (1080, 1920)
    else:
        w, h = (1280, 720) if int(size) <= 720 else (1920, 1080)
    scale_px = h / 1280 if vertical else h / 720.0

    start = float(plan.get("trim_start") or 0)
    dur = max(0.1, float(plan.get("trim_end") or 0) - start)
    keep = [(max(0.0, min(dur, float(a))), max(0.0, min(dur, float(b))))
            for a, b in (plan.get("keep") or []) if float(b) > float(a)]
    keep = [(a, b) for a, b in keep if b - a > 0.08]
    if keep and sum(b - a for a, b in keep) > dur - 0.25:
        keep = []  # nothing useful was dropped
    out_dur = sum(b - a for a, b in keep) if keep else dur

    chains: list[str] = []
    framing = plan.get("framing") or {}
    if vertical:
        mode = str(framing.get("mode") or "center")
        if mode in ("crop", "fill"):
            try:
                from . import framing as _fr
                ff = _fr.filters(framing, (cfg.get("edit") or {}).get("framing"))
            except Exception:
                ff = []
            if ff:
                chain = "[0:v]" + ",".join(ff)
                if w != 1080:
                    chain += f",scale={w}:{h}:flags=bicubic"
                chains.append(chain + ",setsar=1[vfr]")
            else:
                chains.append(f"[0:v]crop=ih*9/16:ih,scale={w}:{h}:flags=bicubic,setsar=1[vfr]")
        elif mode == "blur_fit":
            chains.append(
                f"[0:v]split=2[bgs][fgs];"
                f"[bgs]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
                "boxblur=32:5,eq=brightness=-0.10:saturation=0.9[bg];"
                f"[fgs]scale={w}:-2:flags=bicubic[fg];"
                "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vfr]")
        else:
            chains.append(f"[0:v]crop=ih*9/16:ih,scale={w}:{h}:flags=bicubic,setsar=1[vfr]")
    else:
        # 16:9 frame: fill with the whole picture, blurred bars where needed.
        chains.append(
            f"[0:v]split=2[bgs][fgs];"
            f"[bgs]scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},"
            "boxblur=32:5,eq=brightness=-0.10:saturation=0.9[bg];"
            f"[fgs]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=bicubic[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[vfr]")

    span = "+".join(f"between(t\\,{a:.3f}\\,{b:.3f})" for a, b in keep) if keep else ""
    if keep:
        chains.append(f"[vfr]select='{span}',setpts=N/FRAME_RATE/TB[vcut]")
        vlabel = "vcut"
    else:
        vlabel = "vfr"

    fx: list[str] = ["eq=contrast=1.04:saturation=1.06"]
    from .edit import grade_filter
    grade = grade_filter(plan.get("grade") or "")
    if grade:
        fx.append(grade)
    if plan.get("punch_zoom"):
        fx.append("zoompan=z='min(1+0.05*on/300,1.05)':"
                  "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                  f"d=1:s={w}x{h}:fps=30")
    if overlays and hook:
        hf = out.with_suffix(".hook.txt")
        hw = max(12, int(platform.get("hook_width") or 26))
        _textfile(hf, "\n".join(textwrap.wrap(hook, width=hw)[:3]))
        fs = 34 if h <= 720 else 46
        hold = float(platform.get("hook_seconds") or 3.2)
        hy = int(round(float(platform.get("hook_y") or 86) * scale_px))
        fx.append(
            f"drawtext=textfile='{_esc_path(hf)}':expansion=none:"
            f"fontcolor=white:fontsize={fs}:box=1:boxcolor=black@0.55:"
            "boxborderw=12:line_spacing=10:x=(w-text_w)/2:"
            f"y={hy}:enable=lt(t\\,{hold:.2f})"
        )
    if overlays and caption:
        cf = out.with_suffix(".caption.txt")
        cw = max(14, int(platform.get("caption_width") or 32))
        _textfile(cf, "\n".join(textwrap.wrap(caption, width=cw)[:3]))
        fs = 24 if h <= 720 else 32
        bottom = int(round(float(platform.get("caption_bottom") or 170) * scale_px))
        fx.append(
            f"drawtext=textfile='{_esc_path(cf)}':expansion=none:"
            f"fontcolor=white:fontsize={fs}:box=1:boxcolor=black@0.50:"
            "boxborderw=10:line_spacing=8:x=(w-text_w)/2:"
            f"y=h-{bottom}"
        )
    chains.append(f"[{vlabel}]" + ",".join(fx) + "[vout]")

    if info.get("has_audio"):
        afx = []
        if keep:
            afx += [f"aselect='{span}'", "asetpts=N/SR/TB"]
        afx.append("loudnorm=I=-14:TP=-2:LRA=11")
        fade_out = min(0.12, max(0.04, out_dur / 6.0))
        afx += ["afade=t=in:st=0:d=0.05",
                f"afade=t=out:st={max(0.0, out_dur - fade_out):.3f}:d={fade_out:.3f}"]
        chains.append("[0:a]" + ",".join(afx) + "[aout]")

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{dur:.2f}",
           "-filter_complex", ";".join(chains), "-map", "[vout]"]
    if info.get("has_audio"):
        cmd += ["-map", "[aout]"]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-threads", str(max(1, int(threads)))]
    if info.get("has_audio"):
        cmd += ["-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2",
                "-shortest"]
    else:
        cmd += ["-an"]
    cmd += ["-movflags", "+faststart", str(out)]
    return cmd


def render_trial(cfg: dict, source: str, style: str | None = None,
                 platform: str | None = None,
                 model: str | None = None, task_models: dict | None = None,
                 size: int | None = None, max_seconds: float | None = None,
                 threads: int | None = None, out_dir: str | None = None,
                 no_ai: bool = False, no_text: bool = False,
                 hook: str = "", caption: str = "", notes: str = "",
                 transcribe: bool = True, queue_id: str = "",
                 compare_group: str = "", compare_model: str = "") -> dict:
    """Edit one file into an isolated preview folder. Returns full metadata."""
    started_at = time.time()
    base = {"trial": True, "posted": False, "ok": False, "ai_status": {},
            "settings": {"max_seconds": max_seconds, "style": style,
                         "platform": platform}}

    def fail(message: str, run_dir: Path | None = None, more: dict | None = None) -> dict:
        print(f"[trial-edit] {message}")
        base["error"] = message
        if more:
            base.update(more)
        base["seconds"] = round(time.time() - started_at, 2)
        if run_dir:
            try:
                (run_dir / "plan.json").write_text(json.dumps(base, indent=2), encoding="utf-8")
            except OSError:
                pass
        return base

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        return fail("ffmpeg/ffprobe is not installed; cannot edit")
    src = Path(source).expanduser()
    if not src.is_file():
        return fail(f"source not found: {src}")
    info = probe(src)
    if info.get("error"):
        return fail(f"{src.name}: {info['error']}")
    info["name"] = src.name

    tcfg = cfg.get("trial_edit") or {}
    plat = resolve_platform(cfg, platform)
    if not style:
        style = str(plat.get("style") or "clean")
    if style not in STYLES:
        style = "clean"
    vertical = bool(plat.get("vertical", True))
    try:
        size = int(size if size is not None else tcfg.get("size", 720))
        if max_seconds is None:
            cap = float(tcfg.get("max_seconds", 25))
            pmax = float(plat.get("max_seconds") or cap)
            max_seconds = min(cap, pmax) if pmax > 0 else cap
        else:
            max_seconds = float(max_seconds)
        threads = int(threads if threads is not None else tcfg.get("threads", 2))
    except (TypeError, ValueError):
        size, max_seconds, threads = 720, 25.0, 2
    if size not in (720, 1080):
        return fail(f"size must be 720 or 1080, got {size}")
    if threads < 1:
        threads = 1
    base["source"] = str(src.resolve())
    base["source_name"] = src.name
    base["platform"] = plat["id"]
    base["style"] = style

    inv = inventory(cfg)
    models = inv.get("models") or []
    if models:
        print("[trial-edit] installed chat models: " + ", ".join(
            f"{m['id']} ({m['size'] / 1e9:.1f} GB, {m['tier']})" if m.get("size")
            else m["id"] for m in models))
    else:
        print("[trial-edit] no local chat models found"
              + (f" ({inv.get('error')})" if inv.get("error") else ""))

    overrides = dict(task_models or {})
    if model and model != "auto":
        for task in TRIAL_TASKS:
            overrides.setdefault(task, model)
    picks = {task: choose_model(cfg, task, listing=inv, override=overrides.get(task))
             for task in TRIAL_TASKS}

    rows, tsource = transcript_for(cfg, src, info, max_seconds,
                                   allow_local=bool(transcribe))
    full_text = transcript_text(rows, limit=1600)
    if rows:
        print(f"[trial-edit] transcript: {len(rows)} lines ({tsource})")

    plan = default_plan(info, style, max_seconds, vertical)
    status = {"plan": {"ok": False, "skipped": True},
              "caption": {"ok": False, "skipped": True}}
    text = {"hook": _clean_text(hook, 70), "caption": _clean_text(caption, 140)}
    if not no_ai:
        picked_plan = picks["edit_plan"]
        if picked_plan.get("error"):
            status["plan"] = {"ok": False, "skipped": False, "error": picked_plan["error"]}
            print(f"[trial-edit] edit plan model: {picked_plan['error']} — using preset")
        else:
            plan, status["plan"] = ask_plan(cfg, info, style, max_seconds,
                                            picked_plan, notes, transcript=full_text,
                                            vertical=vertical)
            print(f"[trial-edit] edit plan -> {picked_plan['model']} "
                  f"({'auto' if picked_plan.get('auto') else 'user'}: {picked_plan.get('reason')})"
                  + ("" if status["plan"].get("ok") else
                     f" — {status['plan'].get('error')}; using preset"))

    # Shot changes: snap the trim to a nearby scene cut, then use the same cuts
    # to aim vertical framing at the subject.
    smart_on = bool(tcfg.get("smart_cuts", True))
    scene_on = bool(tcfg.get("scene_snap", True))
    start = float(plan.get("trim_start") or 0)
    end = float(plan.get("trim_end") or 0)
    trim_start_before, trim_end_before = start, end
    dur = max(0.1, end - start)
    cuts_abs = scene_cuts_for(cfg, src, start, dur) if (smart_on or scene_on) else []
    if scene_on and cuts_abs:
        s2, e2 = snap_to_scenes(start, end, cuts_abs)
        if abs(s2 - start) > 0.001 or abs(e2 - end) > 0.001:
            print(f"[trial-edit] scene snap: {start:.2f}-{end:.2f}s -> {s2:.2f}-{e2:.2f}s")
            start, end = s2, e2
            plan["trim_start"], plan["trim_end"] = round(start, 2), round(end, 2)
            dur = max(0.1, end - start)

    silences = detect_silences(src, start, dur) if (smart_on and info.get("has_audio")) else []
    fillers = filler_intervals(rows, start, end) if (smart_on and rows) else []
    keep = keep_intervals(dur, silences, fillers) if smart_on else []
    removed = round(dur - sum(b - a for a, b in keep), 2) if keep else 0.0
    if keep:
        plan["keep"] = [[round(a, 3), round(b, 3)] for a, b in keep]
        print(f"[trial-edit] smart cuts: removed {removed:.1f}s of silence/filler "
              f"({len(keep)} kept spans)")
    else:
        plan.pop("keep", None)
    selected_text = transcript_text(rows, start, end, limit=1400)
    framing = framing_for(cfg, src, info, start, dur, cuts_abs, vertical)
    plan["framing"] = framing

    if not no_ai:
        picked_caption = picks["caption"]
        if not text["hook"]:
            if picked_caption.get("error"):
                status["caption"] = {"ok": False, "skipped": False,
                                     "error": picked_caption["error"]}
                print(f"[trial-edit] caption model: {picked_caption['error']} — no overlay")
            else:
                text, status["caption"] = ask_caption(
                    cfg, info, style, picked_caption, notes, transcript=selected_text)
                print(f"[trial-edit] caption -> {picked_caption['model']} "
                      f"({'auto' if picked_caption.get('auto') else 'user'}: {picked_caption.get('reason')})"
                      + ("" if status["caption"].get("ok") else
                         f" — {status['caption'].get('error')}; no overlay"))
        elif caption == "":
            # Hook supplied by the user: keep it, and ask for a caption only if
            # a model is available. A failure is harmless.
            text["caption"] = ""
            status["caption"] = {"ok": False, "skipped": True,
                                 "error": "hook supplied by user; caption skipped"}

    out_root = Path(out_dir).expanduser() if out_dir else (
        Path(cfg["_paths"]["data"]) / "trial_edit")
    out_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", src.stem).strip("._") or "video"
    run_dir = out_root / f"{safe}-{stamp}"
    n = 2
    while run_dir.exists():
        run_dir = out_root / f"{safe}-{stamp}-{n}"
        n += 1
    run_dir.mkdir(parents=True)
    out = run_dir / "trial.mp4"
    overlays = not no_text and bool(text.get("hook") or text.get("caption"))
    cmd = build_command(cfg, src, out, info, plan, size, threads,
                        hook=text.get("hook", ""), caption=text.get("caption", ""),
                        overlays=overlays, platform=plat)
    print(f"[trial-edit] rendering {dur:.1f}s preview "
          f"({size}p, {threads} threads, framing: {framing.get('mode')})")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except Exception as e:
        return fail(f"ffmpeg did not run: {e}", run_dir)

    result = {
        "ok": False,
        "id": run_dir.name,
        "trial": True,
        "posted": False,
        "source": str(src.resolve()),
        "source_name": src.name,
        "created": stamp,
        "platform": plat["id"],
        "style": style,
        "tools": {k: v for k, v in editing_tools().items() if v.get("installed")},
        "installed_models": models,
        "selected_models": picks,
        "ai_status": status,
        "settings": {"style": style, "platform": plat["id"], "size": size,
                     "threads": threads, "max_seconds": max_seconds,
                     "overlays": overlays,
                     "platform_template": {k: v for k, v in plat.items()
                                           if k != "id"}},
        "transcript": {"source": tsource, "lines": len(rows),
                       "text": selected_text},
        "edit": {"scene_cuts": len(cuts_abs),
                 "scene_snapped": bool(abs(start - trim_start_before) > 0.001
                                       or abs(end - trim_end_before) > 0.001),
                 "silences": len(silences), "fillers": len(fillers),
                 "removed_seconds": removed, "keep": keep,
                 "framing": framing.get("mode"),
                 "framing_reason": framing.get("reason")},
        "plan": plan,
        "text": text,
        "output": str(out),
        "ffmpeg_ok": r.returncode == 0,
    }
    if queue_id:
        result["queue_id"] = queue_id
    if compare_group:
        result["compare_group"] = compare_group
        result["compare_model"] = compare_model
    if selected_text:
        (run_dir / "transcript.txt").write_text(selected_text, encoding="utf-8")
    if r.returncode != 0:
        result["error"] = (r.stderr or "ffmpeg failed")[-1000:]
        result["seconds"] = round(time.time() - started_at, 2)
        (run_dir / "plan.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print("[trial-edit] ffmpeg failed:\n" + result["error"])
        return result
    for suffix in (".hook.txt", ".caption.txt"):
        out.with_suffix(suffix).unlink(missing_ok=True)
    got = probe(out)
    result["output_info"] = got
    result["ok"] = True
    result["seconds"] = round(time.time() - started_at, 2)
    (run_dir / "plan.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"[trial-edit] output: {out}")
    if not got.get("error"):
        print(f"[trial-edit] size: {got['width']}x{got['height']}, "
              f"{got['duration']:.1f}s, audio: {'yes' if got['has_audio'] else 'no'}")
    print(f"[trial-edit] saved plan: {run_dir / 'plan.json'}")
    print("[trial-edit] trial only — nothing was posted and no state/accounts were changed")
    return result


def run_trial(cfg: dict, source: str, style: str | None = None,
              model: str | None = None, task_models: dict | None = None,
              size: int | None = None, max_seconds: float | None = None,
              threads: int | None = None, out_dir: str | None = None,
              no_ai: bool = False, no_text: bool = False,
              hook: str = "", caption: str = "", notes: str = "",
              platform: str | None = None, transcribe: bool = True) -> int:
    """CLI entry: edit one file into an isolated preview folder."""
    result = render_trial(
        cfg, source, style=style, platform=platform, model=model,
        task_models=task_models, size=size, max_seconds=max_seconds,
        threads=threads, out_dir=out_dir, no_ai=no_ai, no_text=no_text,
        hook=hook, caption=caption, notes=notes, transcribe=transcribe)
    return 0 if result.get("ok") else 1


# --- preview gallery, model compare, assets, and low-priority queue ---------
def trial_root(cfg: dict) -> Path:
    data = (cfg.get("_paths") or {}).get("data")
    if not data:
        data = Path(__file__).resolve().parent.parent / "data"
    return Path(data) / "trial_edit"


def asset_library(cfg: dict) -> dict:
    """Scan configured folders for Blender, MiniMax, or other local clips."""
    tcfg = cfg.get("trial_edit") or {}
    project = Path(__file__).resolve().parent.parent
    dirs = tcfg.get("asset_dirs") or ["assets", "data/trial_edit/assets"]
    rows, shown, seen = [], [], set()
    for raw in dirs if isinstance(dirs, list) else []:
        p = Path(str(raw)).expanduser()
        if not p.is_absolute():
            p = project / p
        shown.append(str(p))
        if not p.is_dir():
            continue
        try:
            files = sorted(p.rglob("*"), key=lambda q: q.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for f in files:
            try:
                if not f.is_file() or f.suffix.lower() not in VIDEO_EXTS:
                    continue
                rp = str(f.resolve())
                if rp in seen:
                    continue
                seen.add(rp)
                st = f.stat()
                rows.append({"path": rp, "name": f.name,
                             "folder": str(p),
                             "size": st.st_size,
                             "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))})
            except OSError:
                continue
    rows.sort(key=lambda r: r.get("mtime") or "", reverse=True)
    return {"dirs": shown, "files": rows[:300]}


def list_trials(cfg: dict) -> list[dict]:
    """Read every trial preview folder; never touches state or accounts."""
    root = trial_root(cfg)
    rows = []
    if not root.is_dir():
        return rows
    for run_dir in root.iterdir():
        if not run_dir.is_dir() or run_dir.name.startswith("."):
            continue
        pj = run_dir / "plan.json"
        if not pj.is_file():
            continue
        try:
            plan = json.loads(pj.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(plan, dict):
            continue
        src = str(plan.get("source") or "")
        out = str(plan.get("output") or (run_dir / "trial.mp4"))
        picks = plan.get("selected_models") or {}
        model = ""
        for task in ("caption", "edit_plan"):
            row = picks.get(task) if isinstance(picks, dict) else None
            if isinstance(row, dict) and row.get("model"):
                model = str(row["model"])
                if task == "caption":
                    break
        oi = plan.get("output_info") or {}
        rows.append({
            "id": run_dir.name,
            "source": src,
            "source_name": plan.get("source_name") or (Path(src).name if src else ""),
            "source_exists": bool(src and Path(src).is_file()),
            "output_exists": bool(out and Path(out).is_file()),
            "created": plan.get("created") or "",
            "mtime": pj.stat().st_mtime,
            "approved": bool(plan.get("approved")),
            "approved_at": plan.get("approved_at") or "",
            "posted": False,
            "ok": bool(plan.get("ok", plan.get("ffmpeg_ok"))),
            "error": str(plan.get("error") or ""),
            "platform": str(plan.get("platform") or ""),
            "style": str(plan.get("style") or (plan.get("settings") or {}).get("style") or ""),
            "model": model,
            "models": {str(k): str((v or {}).get("model") or "")
                       for k, v in (picks.items() if isinstance(picks, dict) else [])
                       if isinstance(v, dict)},
            "ai_status": plan.get("ai_status") or {},
            "transcript_source": str((plan.get("transcript") or {}).get("source") or "none"),
            "transcript_lines": int((plan.get("transcript") or {}).get("lines") or 0),
            "seconds": float(plan.get("seconds") or plan.get("compare_seconds") or 0),
            "duration": float(oi.get("duration") or 0),
            "width": int(oi.get("width") or 0),
            "height": int(oi.get("height") or 0),
            "text": plan.get("text") or {},
            "edit": plan.get("edit") or {},
            "compare_group": str(plan.get("compare_group") or ""),
            "compare_model": str(plan.get("compare_model") or ""),
            "queue_id": str(plan.get("queue_id") or ""),
        })
    rows.sort(key=lambda r: r.get("mtime") or 0, reverse=True)
    return rows


def trial_run_dir(cfg: dict, trial_id: str) -> Path | None:
    tid = str(trial_id or "")
    if not TRIAL_ID_RE.match(tid):
        return None
    root = trial_root(cfg).resolve()
    p = (root / tid).resolve()
    try:
        p.relative_to(root)
    except ValueError:
        return None
    return p if p.is_dir() else None


def _read_run_plan(run_dir: Path) -> dict:
    try:
        data = json.loads((run_dir / "plan.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_run_plan(run_dir: Path, plan: dict) -> None:
    tmp = run_dir / "plan.json.tmp"
    tmp.write_text(json.dumps(plan, indent=2), encoding="utf-8")
    tmp.replace(run_dir / "plan.json")


def set_trial_approval(cfg: dict, trial_id: str, approved: bool = True) -> tuple[dict, int]:
    run_dir = trial_run_dir(cfg, trial_id)
    if not run_dir:
        return {"error": "trial preview not found"}, 404
    plan = _read_run_plan(run_dir)
    if not plan:
        return {"error": "trial preview has no metadata"}, 404
    plan["approved"] = bool(approved)
    plan["approved_at"] = time.strftime("%Y-%m-%dT%H:%M:%S") if approved else ""
    _write_run_plan(run_dir, plan)
    return {"ok": True, "id": run_dir.name, "approved": bool(approved),
            "posted": False}, 200


def delete_trial(cfg: dict, trial_id: str) -> tuple[dict, int]:
    """Delete one preview folder only. The source file is never touched."""
    run_dir = trial_run_dir(cfg, trial_id)
    if not run_dir:
        return {"error": "trial preview not found"}, 404
    root = trial_root(cfg).resolve()
    if run_dir.resolve().parent != root:
        return {"error": "refusing to delete outside the trial folder"}, 400
    freed = 0
    try:
        for p in run_dir.rglob("*"):
            if p.is_file():
                freed += p.stat().st_size
        shutil.rmtree(run_dir)
    except OSError as e:
        return {"error": f"could not delete trial: {e}"}, 500
    return {"deleted": True, "id": trial_id, "freed_bytes": freed}, 200


def queue_paths(cfg: dict) -> tuple[Path, Path]:
    root = trial_root(cfg)
    return root / "queue.json", root / "queue.lock"


def load_queue(cfg: dict) -> list[dict]:
    qp, _ = queue_paths(cfg)
    try:
        data = json.loads(qp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("items") if isinstance(data, dict) else data
    return rows if isinstance(rows, list) else []


def save_queue(cfg: dict, items: list[dict]) -> None:
    qp, _ = queue_paths(cfg)
    qp.parent.mkdir(parents=True, exist_ok=True)
    tmp = qp.with_suffix(".tmp")
    tmp.write_text(json.dumps({"items": items}, indent=2), encoding="utf-8")
    tmp.replace(qp)


def enqueue_trial(cfg: dict, source: str, platform: str | None = None,
                  style: str | None = None, model: str | None = None,
                  notes: str = "", max_seconds: float | None = None,
                  size: int | None = None, threads: int | None = None,
                  hook: str = "", caption: str = "",
                  no_ai: bool = False, no_text: bool = False,
                  transcribe: bool = True) -> tuple[dict, int]:
    src = Path(str(source or "")).expanduser()
    if not str(source or "").strip() or not src.is_file():
        return {"error": "source video not found"}, 400
    if shutil.which("ffprobe") is None:
        return {"error": "ffprobe is not installed"}, 400
    plat = resolve_platform(cfg, platform)
    item = {
        "id": "q-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6],
        "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": "queued",
        "source": str(src.resolve()),
        "platform": plat["id"],
        "style": style if style in STYLES else (plat.get("style") or "clean"),
        "model": model if model and model != "auto" else "auto",
        "notes": _clean_text(notes, 500),
        "max_seconds": float(max_seconds) if max_seconds is not None else None,
        "size": int(size) if size in (720, 1080) else None,
        "threads": int(threads) if threads is not None else None,
        "hook": _clean_text(hook, 70),
        "caption": _clean_text(caption, 140),
        "no_ai": bool(no_ai),
        "no_text": bool(no_text),
        "transcribe": bool(transcribe),
        "trial_id": "", "error": "", "started": "", "finished": "",
    }
    items = load_queue(cfg)
    items.append(item)
    save_queue(cfg, items)
    return {"ok": True, "item": item, "queued": sum(1 for x in items if x.get("status") == "queued")}, 200


def process_queue(cfg: dict, log=print) -> int:
    """Process queued trial renders one at a time at low CPU priority."""
    try:
        import fcntl
    except ImportError:
        log("[trial-queue] low-priority queue is supported on Linux only")
        return 1
    qp, lp = queue_paths(cfg)
    qp.parent.mkdir(parents=True, exist_ok=True)
    lock = open(lp, "w")
    try:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("[trial-queue] another worker is already running")
            return 0
        try:
            os.nice(10)  # lower CPU priority; never blocks other work
        except Exception:
            pass
        log(f"[trial-queue] worker started (nice {os.nice(0)})")
        while True:
            items = load_queue(cfg)
            item = next((x for x in items if x.get("status") == "queued"), None)
            if not item:
                break
            item["status"] = "running"
            item["started"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            save_queue(cfg, items)
            log(f"[trial-queue] rendering {item['id']} from {Path(item['source']).name}")
            res = {}
            try:
                res = render_trial(
                    cfg, item["source"], style=item.get("style"),
                    platform=item.get("platform"),
                    model=None if item.get("model") in (None, "auto") else item.get("model"),
                    size=item.get("size"), max_seconds=item.get("max_seconds"),
                    threads=item.get("threads"),
                    no_ai=bool(item.get("no_ai")), no_text=bool(item.get("no_text")),
                    hook=item.get("hook") or "", caption=item.get("caption") or "",
                    notes=item.get("notes") or "", transcribe=bool(item.get("transcribe", True)),
                    queue_id=item["id"])
            except Exception as e:
                res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            items = load_queue(cfg)
            for row in items:
                if row.get("id") != item["id"]:
                    continue
                row["status"] = "done" if res.get("ok") else "error"
                row["trial_id"] = str(res.get("id") or "")
                row["error"] = str(res.get("error") or "")[:400]
                row["seconds"] = res.get("seconds") or 0
                row["finished"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            save_queue(cfg, items)
            log(f"[trial-queue] {item['id']} -> {'done' if res.get('ok') else 'error'}")
        log("[trial-queue] queue empty")
        return 0
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock.close()


def compare_models(cfg: dict, source: str, platform: str | None = None,
                   style: str | None = None, notes: str = "", size: int | None = None,
                   max_seconds: float | None = None, threads: int | None = None,
                   models: list[str] | None = None,
                   out_dir: str | None = None) -> dict:
    """Render the same clip with each installed model and report time + previews."""
    src = Path(str(source or "")).expanduser()
    if not src.is_file():
        return {"ok": False, "error": "source video not found"}
    inv = inventory(cfg)
    rows = [m for m in (inv.get("models") or []) if m.get("completion")]
    if models:
        chosen = []
        for wanted in models:
            hit = _match_model(rows, wanted)
            if hit and hit not in chosen:
                chosen.append(hit)
        rows = chosen
    rows = sorted(rows, key=lambda m: (int(m.get("size") or 0), m.get("id") or ""))[:3]
    if not rows:
        return {"ok": False, "error": inv.get("error") or "no installed chat models found"}
    group = "cmp-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    secs = float(max_seconds) if max_seconds is not None else 8.0
    secs = max(2.0, min(secs, 10.0))
    results = []
    for m in rows:
        t0 = time.time()
        res = render_trial(
            cfg, str(src), style=style, platform=platform, model=m["id"],
            size=size, max_seconds=secs, threads=threads, notes=notes,
            out_dir=out_dir, compare_group=group, compare_model=m["id"])
        elapsed = round(time.time() - t0, 2)
        trial_id = str(res.get("id") or "")
        if trial_id:
            run_dir = trial_run_dir(cfg, trial_id)
            if run_dir:
                plan = _read_run_plan(run_dir)
                if plan:
                    plan["compare_seconds"] = elapsed
                    _write_run_plan(run_dir, plan)
        results.append({
            "model": m["id"],
            "ok": bool(res.get("ok")),
            "seconds": elapsed,
            "trial_id": trial_id,
            "error": str(res.get("error") or ""),
            "text": res.get("text") or {},
            "models": {k: (v or {}).get("model") for k, v in (res.get("selected_models") or {}).items()
                       if isinstance(v, dict)},
        })
    return {"ok": any(r["ok"] for r in results), "group": group,
            "source_name": src.name, "max_seconds": secs, "results": results}


def print_inventory(cfg: dict) -> int:
    """Show detected local models, routed picks, and installed edit tools."""
    inv = inventory(cfg)
    rows = inv.get("models") or []
    print(f"[trial-edit] chat models: {inv.get('source') or 'not found'}"
          f"{' — ' + inv['note'] if inv.get('note') else ''}")
    if not rows:
        print(f"[trial-edit] no local chat models found"
              f"{' — ' + inv['error'] if inv.get('error') else ''}")
    for m in rows:
        bits = []
        if m.get("size"):
            bits.append(f"{m['size'] / 1e9:.1f} GB")
        if m.get("tier"):
            bits.append(m["tier"])
        if m.get("ctx"):
            bits.append(f"{m['ctx'] // 1024}k context")
        if m.get("thinking"):
            bits.append("thinking" + (", can disable" if m.get("can_disable_thinking") else ""))
        if m.get("vision"):
            bits.append("vision")
        if m.get("coder"):
            bits.append("coder")
        print(f"  - {m['id']}" + (f"  ({', '.join(bits)})" if bits else ""))
    for task, pick in resolve_plan(cfg, listing=inv)["picks"].items():
        label = pick.get("label") or task
        if pick.get("model"):
            how = "user" if pick.get("source") == "user" else "auto"
            print(f"[trial-edit] {label}: {pick['model']} ({how} — {pick.get('reason')})")
        else:
            print(f"[trial-edit] {label}: none — {pick.get('error')}")
    print("[trial-edit] installed edit tools:")
    for name, row in editing_tools().items():
        state = "yes" if row["installed"] else "no"
        print(f"  - {name}: {state} — {row['role']}")
    print("[trial-edit] automated trial uses FFmpeg only; no tool or model was installed")
    return 0
