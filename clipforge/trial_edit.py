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
import json
import re
import shutil
import subprocess
import textwrap
import time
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


def default_plan(info: dict, style: str, max_seconds: float) -> dict:
    preset = STYLES.get(style) or STYLES["clean"]
    dur = float(info.get("duration") or 0)
    end = dur if not max_seconds or max_seconds <= 0 else min(dur, float(max_seconds))
    return {
        "trim_start": 0.0,
        "trim_end": round(end, 2),
        "grade": preset["grade"],
        "punch_zoom": preset["punch_zoom"],
        "vertical": True,
    }


def validate_plan(raw: dict | None, info: dict, style: str,
                  max_seconds: float) -> dict:
    """Keep only safe values; bad AI output falls back to the style preset."""
    fallback = default_plan(info, style, max_seconds)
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
    for flag in ("punch_zoom", "vertical"):
        if isinstance(raw.get(flag), bool):
            plan[flag] = raw[flag]
    return plan


def ask_plan(cfg: dict, info: dict, style: str, max_seconds: float,
             pick: dict, notes: str = "") -> tuple[dict, dict]:
    """Ask the edit-plan model for choices; return validated plan + status."""
    fallback = default_plan(info, style, max_seconds)
    prompt = (
        f"Source: {info.get('name') or 'video'}\n"
        f"Duration: {info['duration']:.2f}s; frame: {info['width']}x{info['height']}; "
        f"audio: {'yes' if info.get('has_audio') else 'no'}\n"
        f"Style: {style}; preset grade: {STYLES.get(style, {}).get('grade') or 'none'}\n"
        f"Keep at most {max_seconds:g}s in this trial.\n"
        + (f"Notes from the user: {notes}\n" if notes else "")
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
    return validate_plan(raw, info, style, max_seconds), {"ok": True}


def ask_caption(cfg: dict, info: dict, style: str, pick: dict,
                notes: str = "") -> tuple[dict, dict]:
    """Ask the light model for a short hook and caption; never invent facts."""
    prompt = (
        f"Source file: {info.get('name') or 'video'}\n"
        f"Duration: {info['duration']:.2f}s; style: {style}\n"
        + (f"Notes from the user: {notes}\n" if notes else "No transcript is available.\n")
        + 'Reply JSON only: {"hook": "at most 70 characters", '
        '"caption": "at most 140 characters, no hashtags"}. '
        "Do not invent facts about the footage."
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


def build_command(cfg: dict, src: Path, out: Path, info: dict, plan: dict,
                  size: int, threads: int, hook: str = "",
                  caption: str = "", overlays: bool = True) -> list[str]:
    """Build the single FFmpeg pass for the trial. No posting logic here."""
    w, h = (720, 1280) if int(size) <= 720 else (1080, 1920)
    vf: list[str] = []
    if plan.get("vertical"):
        vf += ["crop=ih*9/16:ih", f"scale={w}:{h}:flags=bicubic", "setsar=1"]
    else:
        if int(info.get("height") or 0) > int(size):
            vf.append(f"scale=-2:{int(size)}:flags=bicubic")
    vf.append("eq=contrast=1.04:saturation=1.06")
    from .edit import grade_filter
    grade = grade_filter(plan.get("grade") or "")
    if grade:
        vf.append(grade)
    if plan.get("punch_zoom"):
        vf.append("zoompan=z='min(1+0.05*on/300,1.05)':"
                  "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                  f"d=1:s={w}x{h}:fps=30")
    if overlays and hook:
        hf = out.with_suffix(".hook.txt")
        _textfile(hf, hook)
        fs = 34 if size <= 720 else 46
        vf.append(
            f"drawtext=textfile='{_esc_path(hf)}':expansion=none:"
            f"fontcolor=white:fontsize={fs}:box=1:boxcolor=black@0.55:"
            "boxborderw=12:line_spacing=10:x=(w-text_w)/2:y=80:"
            "enable=lt(t\\,3.2)"
        )
    if overlays and caption:
        cf = out.with_suffix(".caption.txt")
        wrapped = "\n".join(textwrap.wrap(caption, width=32)[:3])
        _textfile(cf, wrapped)
        fs = 24 if size <= 720 else 32
        vf.append(
            f"drawtext=textfile='{_esc_path(cf)}':expansion=none:"
            f"fontcolor=white:fontsize={fs}:box=1:boxcolor=black@0.50:"
            "boxborderw=10:line_spacing=8:x=(w-text_w)/2:y=h-150"
        )
    start = float(plan.get("trim_start") or 0)
    dur = max(0.1, float(plan.get("trim_end") or 0) - start)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{dur:.2f}"]
    if vf:
        cmd += ["-vf", ",".join(vf)]
    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
            "-pix_fmt", "yuv420p", "-threads", str(max(1, int(threads)))]
    if info.get("has_audio"):
        cmd += ["-af", "loudnorm=I=-14:TP=-2:LRA=11",
                "-c:a", "aac", "-b:a", "96k", "-ar", "48000", "-ac", "2"]
    cmd += ["-movflags", "+faststart", str(out)]
    return cmd


def run_trial(cfg: dict, source: str, style: str = "clean",
              model: str | None = None, task_models: dict | None = None,
              size: int | None = None, max_seconds: float | None = None,
              threads: int | None = None, out_dir: str | None = None,
              no_ai: bool = False, no_text: bool = False,
              hook: str = "", caption: str = "", notes: str = "") -> int:
    """Edit one file into an isolated preview folder. Returns a shell code."""
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("[trial-edit] ffmpeg/ffprobe is not installed; cannot edit")
        return 1
    src = Path(source).expanduser()
    if not src.is_file():
        print(f"[trial-edit] source not found: {src}")
        return 1
    info = probe(src)
    if info.get("error"):
        print(f"[trial-edit] {src.name}: {info['error']}")
        return 1
    info["name"] = src.name

    tcfg = cfg.get("trial_edit") or {}
    try:
        size = int(size if size is not None else tcfg.get("size", 720))
        max_seconds = float(max_seconds if max_seconds is not None
                            else tcfg.get("max_seconds", 25))
        threads = int(threads if threads is not None else tcfg.get("threads", 2))
    except (TypeError, ValueError):
        size, max_seconds, threads = 720, 25.0, 2
    if size not in (720, 1080):
        print(f"[trial-edit] size must be 720 or 1080, got {size}")
        return 1
    if threads < 1:
        threads = 1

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
    if model:
        for task in TRIAL_TASKS:
            overrides.setdefault(task, model)
    picks = {task: choose_model(cfg, task, listing=inv, override=overrides.get(task))
             for task in TRIAL_TASKS}

    plan = default_plan(info, style, max_seconds)
    status = {"plan": {"ok": False, "skipped": True}, "caption": {"ok": False, "skipped": True}}
    text = {"hook": _clean_text(hook, 70), "caption": _clean_text(caption, 140)}
    if not no_ai:
        picked_plan = picks["edit_plan"]
        if picked_plan.get("error"):
            status["plan"] = {"ok": False, "skipped": False, "error": picked_plan["error"]}
            print(f"[trial-edit] edit plan model: {picked_plan['error']} — using preset")
        else:
            plan, status["plan"] = ask_plan(cfg, info, style, max_seconds,
                                            picked_plan, notes)
            print(f"[trial-edit] edit plan -> {picked_plan['model']} "
                  f"({'auto' if picked_plan.get('auto') else 'user'}: {picked_plan.get('reason')})"
                  + ("" if status["plan"].get("ok") else
                     f" — {status['plan'].get('error')}; using preset"))
        picked_caption = picks["caption"]
        if not text["hook"]:
            if picked_caption.get("error"):
                status["caption"] = {"ok": False, "skipped": False,
                                     "error": picked_caption["error"]}
                print(f"[trial-edit] caption model: {picked_caption['error']} — no overlay")
            else:
                text, status["caption"] = ask_caption(cfg, info, style,
                                                      picked_caption, notes)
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
                        overlays=overlays)
    print(f"[trial-edit] rendering {info['duration']:.1f}s preview "
          f"({plan['trim_end'] - plan['trim_start']:.1f}s, {size}p, {threads} threads)")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except Exception as e:
        print(f"[trial-edit] ffmpeg did not run: {e}")
        return 1
    result = {
        "trial": True,
        "posted": False,
        "source": str(src.resolve()),
        "created": stamp,
        "tools": {k: v for k, v in editing_tools().items() if v.get("installed")},
        "installed_models": models,
        "selected_models": picks,
        "ai_status": status,
        "settings": {"style": style, "size": size, "threads": threads,
                     "max_seconds": max_seconds, "overlays": overlays},
        "plan": plan,
        "text": text,
        "output": str(out),
        "ffmpeg_ok": r.returncode == 0,
    }
    if r.returncode != 0:
        result["error"] = (r.stderr or "ffmpeg failed")[-1000:]
        (run_dir / "plan.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print("[trial-edit] ffmpeg failed:\n" + result["error"])
        return 1
    for suffix in (".hook.txt", ".caption.txt"):
        out.with_suffix(suffix).unlink(missing_ok=True)
    got = probe(out)
    result["output_info"] = got
    (run_dir / "plan.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(f"[trial-edit] output: {out}")
    if not got.get("error"):
        print(f"[trial-edit] size: {got['width']}x{got['height']}, "
              f"{got['duration']:.1f}s, audio: {'yes' if got['has_audio'] else 'no'}")
    print(f"[trial-edit] saved plan: {run_dir / 'plan.json'}")
    print("[trial-edit] trial only — nothing was posted and no state/accounts were changed")
    return 0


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
