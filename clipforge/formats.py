"""Content formats beyond a single highlight: movie promos and recaps.

A studio/library deal is not "cut one funny bit" — it is "post a 20-second
teaser for the movie opening Monday" or "post a 45-second montage of the best
beats". Both are montages: a few short cuts joined together, with the trailer
voice-over and an on-screen card on top.

- **promo** — 3–4 quick cuts, hook line + a big "COMING THIS MONDAY" card,
  voice-over on top of the original audio.
- **recap** — 6–8 longer cuts covering the strongest beats spread across the
  runtime, hook line, no CTA card.

Everything here is ffmpeg + edge-tts (already required), and every step fails
softly: a broken source returns (False, error) so the run continues.
"""
import random
import re
import subprocess
import textwrap
from pathlib import Path
from shutil import which

from .edit import AUDIO_ARGS, VIDEO_ARGS  # one delivery setting for every render

W, H = 1080, 1920

# Intermediate cuts are decoded and re-encoded once more during concat, so
# they are kept near-lossless (CRF 16); only the final pass pays for delivery.
INTERMEDIATE_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                     "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                     "-ar", "48000", "-ac", "2"]

# Same delivery loudness as the highlight/edit paths (-14 LUFS, limited peaks),
# so a teaser does not land quieter — or hotter — than the clips next to it.
LOUD = "loudnorm=I=-14:TP=-2:LRA=11,alimiter=limit=0.70:level=0"


def _run(cmd: list[str], timeout: int = 900) -> tuple[bool, str]:
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode == 0, (r.stderr or "")[-400:]


def pick_segments(duration: float, count: int, seg_len: float,
                  seed: str = "", margin: float = 0.08) -> list[tuple[float, float]]:
    """Evenly spread (start, length) cuts with a small deterministic jitter.

    Spreading them beats clustering everything at the opening: a teaser that
    shows a beginning, a middle and a climax feels like a trailer.
    """
    if duration <= 0 or count <= 0:
        return []
    seg_len = max(1.0, min(seg_len, duration / max(1, count)))
    usable = max(0.0, duration - seg_len)
    lo, hi = usable * margin, usable * (1 - margin)
    rng = random.Random(seed or f"{duration:.1f}|{count}")
    out = []
    for i in range(count):
        frac = (i + 0.5) / count
        start = lo + (hi - lo) * frac
        jitter = (hi - lo) / max(1, count) * 0.25
        start = max(0.0, min(usable, start + rng.uniform(-jitter, jitter)))
        out.append((round(start, 2), round(seg_len, 2)))
    return out


def _cut_segment(src: str, start: float, dur: float, out: Path) -> tuple[bool, str]:
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
           "-i", src,
           "-vf", f"crop=ih*9/16:ih,scale={W}:{H}:flags=lanczos,setsar=1",
           *INTERMEDIATE_ARGS, str(out)]
    return _run(cmd)


def _concat(parts: list[Path], out: Path, workdir: Path) -> tuple[bool, str]:
    lst = workdir / "concat.txt"
    lst.write_text("".join(f"file '{(p).as_posix()}'\n" for p in parts), encoding="utf-8")
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0",
           "-i", str(lst), *VIDEO_ARGS, *AUDIO_ARGS, str(out)]
    return _run(cmd)


def _overlay(src: Path, out: Path, hook: str, cta: str, vo_path: str | None,
             workdir: Path) -> tuple[bool, str]:
    """Draw the hook line + optional CTA card, mix the trailer voice over it."""
    hook_file = workdir / "hook.txt"
    hook_file.write_text("\n".join(textwrap.wrap(hook, width=24)[:3]), encoding="utf-8")
    filters = [
        "drawtext=textfile='" + hook_file.as_posix() + "':fontcolor=white:fontsize=54:"
        "expansion=none:line_spacing=14:box=1:boxcolor=black@0.55:boxborderw=18:"
        "x=(w-text_w)/2:y=110"
    ]
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src)]
    if cta:
        cta_file = workdir / "cta.txt"
        cta_file.write_text("\n".join(textwrap.wrap(cta, width=22)[:3]), encoding="utf-8")
        filters.append(
            "drawtext=textfile='" + cta_file.as_posix() + "':fontcolor=0xFFE066:fontsize=46:"
            "expansion=none:line_spacing=12:box=1:boxcolor=black@0.62:boxborderw=20:"
            "x=(w-text_w)/2:y=h-th-150")
    if vo_path:
        cmd += ["-i", vo_path]
        cmd += ["-filter_complex",
                "[0:v]" + ",".join(filters) + "[v];"
                "[0:a]volume=0.35[a0];[1:a]adelay=250|250,volume=1.5[a1];"
                "[a0][a1]amix=inputs=2:duration=first," + LOUD + "[a]",
                "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-vf", ",".join(filters), "-af", LOUD]
    cmd += [*VIDEO_ARGS, *AUDIO_ARGS, "-movflags", "+faststart", str(out)]
    return _run(cmd)


def montage(src: str, out_path: str, *, kind: str = "promo", title: str = "",
            hook: str = "", cta: str = "", voice: str | None = None,
            count: int = 3, seg_len: float = 5.0) -> tuple[bool, str]:
    """Cut N spread-out segments, join them, then add the trailer dressing."""
    if which("ffmpeg") is None:
        return False, "ffmpeg not installed"
    from .edit import probe_duration
    dur = probe_duration(src)
    if dur <= 0:
        return False, "could not read the source duration"
    segs = pick_segments(dur, count, seg_len, seed=f"{kind}|{title}|{dur:.0f}")
    if not segs:
        return False, "nothing to cut"

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    workdir = out.parent / f".{out.stem}_{kind}"
    workdir.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    try:
        for i, (start, length) in enumerate(segs, 1):
            part = workdir / f"part{i:02d}.mp4"
            ok, err = _cut_segment(src, start, length, part)
            if not ok:
                return False, f"segment {i} failed: {err}"
            parts.append(part)
        joined = workdir / "joined.mp4"
        ok, err = _concat(parts, joined, workdir)
        if not ok:
            return False, f"concat failed: {err}"
        vo = None
        if hook:
            from .hook import synth
            vo_file = workdir / "vo.mp3"
            if voice:
                vo = synth(hook, str(vo_file), voice)
            else:
                vo = synth(hook, str(vo_file))
        ok, err = _overlay(joined, out, hook or title or "Watch this", cta, vo, workdir)
        if not ok:
            return False, f"overlay failed: {err}"
    except subprocess.TimeoutExpired:
        return False, "ffmpeg timed out"
    finally:
        for f in workdir.glob("*"):
            try:
                f.unlink()
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass
    if not out.exists() or out.stat().st_size == 0:
        return False, "no output produced"
    return True, ""


def make_promo(src: str, out_path: str, *, title: str = "", hook: str = "",
               cta: str = "Coming this Monday — don't miss it",
               voice: str | None = None) -> tuple[bool, str]:
    """A 15–25 s teaser: 3 cuts + hook + big coming-soon card."""
    return montage(src, out_path, kind="promo", title=title, hook=hook, cta=cta,
                   voice=voice, count=3, seg_len=5.0)


def make_recap(src: str, out_path: str, *, title: str = "", hook: str = "",
               voice: str | None = None) -> tuple[bool, str]:
    """A 40–60 s montage of the strongest beats (no narration)."""
    return montage(src, out_path, kind="recap", title=title, hook=hook, cta="",
                   voice=voice, count=7, seg_len=7.0)


def promo_cta(cfg: dict | None, key: str = "") -> str:
    """Rotate the promo card text from config (formats.promo.ctas)."""
    ctas = (((cfg or {}).get("formats") or {}).get("promo") or {}).get("ctas") or []
    ctas = [c for c in ctas if str(c).strip()]
    if not ctas:
        return "Coming this Monday — don't miss it"
    return random.Random(key or "promo").choice(ctas)


def clean_series(name: str) -> str:
    """Normalise a series label so 'Breaking  Bad ' and 'breaking bad' match."""
    return re.sub(r"\s+", " ", (name or "").strip())
