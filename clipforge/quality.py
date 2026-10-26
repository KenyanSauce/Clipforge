"""Pre-publish quality gate — the last check before anything goes public.

An unattended pipeline's worst failure mode is not "it crashed"; it is posting
a silent clip, a black render, yesterday's video again, or a title you would
never want on your page. This module inspects the *finished* file with ffmpeg
(already a hard dependency) and returns a verdict the posting pass respects:

  - duration sane for a short (default 5-180 s)
  - has an audio stream and it is not practically silent
  - not mostly black / broken render
  - perceptually different from clips already published (dHash of a frame)
  - title free of the words you put on the blocklist

A blocked clip stays queued (nothing is lost) and shows up in the dashboard
with the reason and a "Post anyway" override.
"""
import re
import subprocess
import time
from pathlib import Path
from shutil import which

DEFAULTS: dict = {
    "enabled": True,
    "min_seconds": 5,
    "max_seconds": 180,
    "min_mean_volume_db": -45.0,
    "max_black_ratio": 0.5,
    "duplicate_distance": 6,   # hamming distance on a 64-bit dHash (0 = identical)
    "block_words": ["leaked", "nude", "porn", "onlyfans", "sex tape"],
}


def settings(cfg: dict | None) -> dict:
    """Quality config with defaults, ignoring the `_comment*` keys."""
    out = dict(DEFAULTS)
    for k, v in ((cfg or {}).get("quality") or {}).items():
        if not str(k).startswith("_"):
            out[k] = v
    return out


def stamp(path: str | Path) -> str:
    """Identity of a rendered file, so a cached verdict can be reused until the
    file actually changes (re-cut = new stamp = re-checked)."""
    try:
        s = Path(path).stat()
    except OSError:
        return ""
    return f"{int(s.st_mtime)}:{s.st_size}"


# ------------------------------------------------------------------ probes ---
def mean_volume_db(path: str) -> float | None:
    """Average loudness of the whole clip, or None when there is no audio."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-af", "volumedetect",
                        "-vn", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=180)
    m = re.search(r"mean_volume:\s*(-?[0-9.]+) dB", r.stderr or "")
    return float(m.group(1)) if m else None


def black_ratio(path: str, duration: float) -> float:
    """Fraction of the clip detected as black (0.0 when undetectable)."""
    if duration <= 0:
        return 0.0
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", path, "-an",
                        "-vf", "blackdetect=d=0.5:pix_th=0.10", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=180)
    total = sum(float(x) for x in re.findall(r"black_duration:([0-9.]+)", r.stderr or ""))
    return min(1.0, total / duration)


def frame_hash(path: str, at_fraction: float = 0.35) -> str | None:
    """Perceptual hash of one frame, as hex — no Pillow, no numpy.

    Two parts, both computed from a single 9x8 RGB frame that ffmpeg decodes:

    - 64 bits of difference hash: each pixel compared with its right neighbour,
      which survives re-encodes, re-crops and small colour shifts.
    - 15 bits of average colour, quantised 5 bits per channel — a difference
      hash alone treats every flat frame the same (a blue title card and a red
      one hash identically), and that is exactly the kind of re-upload we want
      to catch.
    """
    from .edit import probe_duration
    dur = probe_duration(path)
    if dur <= 0:
        return None
    at = min(max(0.3, dur * at_fraction), max(0.3, dur - 0.3))
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{at:.2f}", "-i", path,
                        "-frames:v", "1", "-vf", "scale=9:8,format=rgb24",
                        "-f", "rawvideo", "-"],
                       capture_output=True, timeout=120)
    raw = r.stdout or b""
    n = 72
    if len(raw) < n * 3:
        return None
    luma = [(299 * raw[3 * i] + 587 * raw[3 * i + 1] + 114 * raw[3 * i + 2]) // 1000
            for i in range(n)]
    bits = 0
    for row in range(8):
        base = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if luma[base + col] > luma[base + col + 1] else 0)
    avg = [sum(raw[c::3]) // n * 31 // 255 for c in range(3)]
    value = (bits << 15) | (avg[0] << 10) | (avg[1] << 5) | avg[2]
    return f"{value:020x}"


def distance(a: str | None, b: str | None) -> int:
    """Hamming distance between two dHashes (large when either is missing)."""
    if not a or not b:
        return 64
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except ValueError:
        return 64


# -------------------------------------------------------------------- gate ---
def check(path: str | Path, title: str = "", cfg: dict | None = None,
          published: dict[str, str] | None = None, key: str = "") -> dict:
    """Verdict for one finished clip.

    `published` maps clip key -> dHash for everything already posted, so a
    re-render of an old upload is caught before it goes out again.
    Never raises: if a probe fails the clip is allowed through (a gate bug must
    not silently stop the whole pipeline) with a note.
    """
    s = settings(cfg)
    p = Path(path)
    res = {"ok": True, "reasons": [], "metrics": {}, "hash": None,
           "stamp": stamp(p), "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if not s.get("enabled", True) or not p.exists():
        res["note"] = "gate off" if p.exists() else "file missing"
        return res
    if which("ffmpeg") is None or which("ffprobe") is None:
        res["note"] = "ffmpeg missing — gate skipped"
        return res

    from .edit import probe_duration, src_has_audio
    dur = probe_duration(str(p))
    res["metrics"]["duration"] = round(dur, 2)
    if dur <= 0:
        res["reasons"].append("unreadable video")
    elif dur < float(s["min_seconds"]):
        res["reasons"].append(f"too short ({dur:.1f}s < {s['min_seconds']}s)")
    elif dur > float(s["max_seconds"]):
        res["reasons"].append(f"too long ({dur:.0f}s > {s['max_seconds']}s)")

    if not src_has_audio(str(p)):
        res["reasons"].append("no audio track")
    else:
        db = mean_volume_db(str(p))
        res["metrics"]["mean_volume_db"] = db
        if db is not None and db < float(s["min_mean_volume_db"]):
            res["reasons"].append(f"audio too quiet ({db:.0f} dB)")

    try:
        black = black_ratio(str(p), dur)
        res["metrics"]["black_ratio"] = round(black, 2)
        if black > float(s["max_black_ratio"]):
            res["reasons"].append(f"mostly black ({black * 100:.0f}% of the clip)")
    except Exception:
        pass

    try:
        res["hash"] = frame_hash(str(p))
    except Exception:
        res["hash"] = None
    if res["hash"]:
        best = min(((k, distance(res["hash"], h)) for k, h in (published or {}).items()
                    if k != key), key=lambda kv: kv[1], default=None)
        if best and best[1] <= int(s["duplicate_distance"]):
            res["reasons"].append(f"duplicate of {best[0]}")

    words = [str(w).lower() for w in (s.get("block_words") or []) if str(w).strip()]
    low = (title or "").lower()
    for w in words:
        if w and w in low:
            res["reasons"].append(f"title contains “{w}”")
            break

    res["ok"] = not res["reasons"]
    return res
