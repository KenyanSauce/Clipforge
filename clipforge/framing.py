"""Vertical framing that follows the subject, the way an editor reframes by hand.

The old render cropped the centre 9:16 slice out of every landscape frame. On a
talking head that is fine; on a 4:3 film (a quarter of the picture survives) or
a two-shot it cuts people in half. A human editor does one of three things, and
so does this module:

  crop       a 9:16 window follows the faces, re-aimed only at shot changes
             (so the move is hidden by the cut, never a visible pan)
  blur_fit   the whole frame, full width, over a darkened blurred copy of itself:
             the standard look when the picture will not fit a vertical window
  center     the old centre crop, when there is nothing to go on

`plan()` decides, `filters()` turns the decision into ffmpeg filters. Face
detection uses OpenCV's Haar cascade when OpenCV is installed (optional:
`pip install "opencv-python-headless<4.11"`); without it the choice falls back
to the picture's aspect ratio, which is already better than always cropping.

Config (`edit.framing`):
    {"mode": "auto" | "crop" | "blur_fit" | "center", "sample_every": 1.5,
     "fit_ratio": 0.95, "min_face_share": 0.2}
"""
import subprocess
from shutil import which

DEFAULTS = {
    "mode": "auto",
    "sample_every": 1.5,     # seconds between face samples
    "max_samples": 48,       # bounds the one decode pass
    "fit_ratio": 0.95,       # faces must fit in this share of the crop window
    "min_face_share": 0.2,   # share of samples with a face before trusting detection
    "bad_share": 0.3,        # share of face time that may not fit before blur_fit wins
    "wide_aspect": 1.5,      # below this a frame is too square to centre-crop
    "blur_sigma": 40,
    "dim": 0.10,
}

W, H = 1080, 1920


def settings(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (cfg or {}).items():
        if not str(k).startswith("_"):
            out[k] = v
    return out


def probe_size(src: str) -> tuple[int, int]:
    """(width, height) of the first video stream, (0, 0) when unreadable."""
    if which("ffprobe") is None:
        return 0, 0
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", src],
                           capture_output=True, text=True, timeout=60)
        w, h = (r.stdout or "").strip().split("x")[:2]
        return int(w), int(h)
    except (ValueError, OSError, subprocess.SubprocessError):
        return 0, 0


# ------------------------------------------------------------------ faces ---
def have_detector() -> bool:
    try:
        import cv2  # noqa: F401
        return True
    except ImportError:
        return False


def detect_faces(src: str, start: float, dur: float, size: tuple[int, int],
                 every: float = 1.5, max_samples: int = 48
                 ) -> list[tuple[float, list[tuple[float, float, float, float]]]] | None:
    """Face boxes (in source pixels) sampled across [start, start+dur).

    One ffmpeg pass writes a small grayscale frame every `every` seconds; OpenCV
    looks at each. Returns [(t_relative, [(x, y, w, h), ...]), ...], or None when
    OpenCV or its cascade is missing (the caller then goes by aspect ratio).
    """
    try:
        import cv2
        import numpy as np
    except ImportError:
        return None
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if casc.empty():
        return None
    w, h = size
    if not w or not h or which("ffmpeg") is None:
        return None
    every = max(0.25, float(every))
    dur = max(0.1, float(dur))
    n = min(int(max_samples), max(1, int(dur / every)))
    every = dur / n
    sw = 480
    sh = max(2, int(round(h * sw / w / 2)) * 2)
    r = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", src,
         "-vf", f"fps=1/{every:.4f},scale={sw}:{sh},format=gray", "-frames:v", str(n),
         "-f", "rawvideo", "-"],
        capture_output=True, timeout=300)
    raw = r.stdout or b""
    size_b = sw * sh
    scale = w / sw
    out = []
    for k in range(len(raw) // size_b):
        frame = np.frombuffer(raw[k * size_b:(k + 1) * size_b], np.uint8).reshape(sh, sw)
        found = casc.detectMultiScale(frame, 1.1, 5, minSize=(max(20, int(sh * 0.07)),) * 2)
        boxes = [(float(x) * scale, float(y) * scale, float(fw) * scale, float(fh) * scale)
                 for x, y, fw, fh in found]
        out.append((k * every + every / 2, boxes))
    return out


# ------------------------------------------------------------------- plan ---
def _shots(cuts: list[float] | None, start: float, dur: float) -> list[tuple[float, float]]:
    """Clip-relative (begin, end) of each shot, from source-time cut stamps."""
    rel = sorted({round(c - start, 3) for c in (cuts or []) if 0.15 < c - start < dur - 0.15})
    edges = [0.0] + rel + [dur]
    return list(zip(edges, edges[1:]))


def plan(src: str, start: float, dur: float, cuts: list[float] | None = None,
         cfg: dict | None = None, size: tuple[int, int] | None = None,
         detect=None) -> dict:
    """How to turn this stretch of `src` into a 9:16 frame.

    Returns {"mode": ..., "reason": ...} plus, for crop, {"cw", "h", "xs":
    [(begin, end, x)]} in clip-relative seconds. `detect` is injectable so the
    decision can be tested without video.
    """
    s = settings(cfg)
    w, h = size or probe_size(src)
    if not w or not h:
        return {"mode": "center", "reason": "unknown size"}
    aspect = w / h
    if aspect <= 9 / 16 * 1.02:
        return {"mode": "fill", "reason": "already vertical"}
    mode = str(s["mode"])
    if mode in ("blur_fit", "center"):
        return {"mode": mode, "reason": "configured"}

    cw = int(h * 9 / 16) // 2 * 2
    fallback = ({"mode": "blur_fit", "reason": f"{aspect:.2f}:1 is too square to centre-crop"}
                if aspect < float(s["wide_aspect"])
                else {"mode": "center", "reason": "no face information"})
    samples = (detect or detect_faces)(src, start, dur, (w, h),
                                       float(s["sample_every"]), int(s["max_samples"])) \
        if dur > 0 else None
    if not samples:
        return fallback if mode == "auto" else {"mode": "center", "reason": "no face information"}
    with_faces = [(t, b) for t, b in samples if b]
    if len(with_faces) < max(1, float(s["min_face_share"]) * len(samples)):
        return fallback

    shots = _shots(cuts, start, dur)
    fit = float(s["fit_ratio"]) * cw
    rows, bad_t, face_t = [], 0.0, 0.0
    for a, b in shots:
        inside = [bx for t, bx in with_faces if a <= t < b]
        if not inside:
            rows.append([a, b, None])
            continue
        boxes = [bx for group in inside for bx in group]
        left = min(x for x, _y, _w, _h in boxes)
        right = max(x + bw for x, _y, bw, _h in boxes)
        # aim at the middle of what is usually in frame, not the extreme left/right
        centres = sorted((min(x for x, *_ in g) + max(x + bw for x, _y, bw, _h in g)) / 2
                         for g in inside)
        aim = centres[len(centres) // 2]
        face_t += b - a
        if right - left > fit:
            bad_t += b - a
            rows.append([a, b, None])
        else:
            rows.append([a, b, max(0, min(w - cw, int(aim - cw / 2)))])
    if face_t and bad_t / face_t > float(s["bad_share"]) and mode == "auto":
        return {"mode": "blur_fit", "reason": "the people do not fit a vertical window"}
    known = [r[2] for r in rows if r[2] is not None]
    if not known:
        return fallback
    # shots without a usable face keep the framing of their neighbour
    last = known[0]
    for r in rows:
        if r[2] is None:
            r[2] = last
        else:
            last = r[2]
    merged: list[list[float]] = []
    for a, b, x in rows:
        if merged and abs(merged[-1][2] - x) <= 8:
            merged[-1][1] = b
        else:
            merged.append([a, b, x])
    return {"mode": "crop", "cw": cw, "h": h, "reason": "faces tracked",
            "xs": [(round(a, 3), round(b, 3), int(x)) for a, b, x in merged]}


# ---------------------------------------------------------------- filters ---
def _x_expr(xs: list[tuple[float, float, int]]) -> str:
    """Piecewise-constant crop x over clip time: re-aimed only at shot changes."""
    if len(xs) == 1:
        return str(xs[0][2])
    expr = str(xs[-1][2])
    for _a, b, x in reversed(xs[:-1]):
        expr = f"if(lt(t\\,{b:.3f})\\,{x}\\,{expr})"
    return expr


def filters(p: dict, cfg: dict | None = None) -> list[str]:
    """ffmpeg filter fragments that produce a 1080x1920 frame, chained in order."""
    s = settings(cfg)
    mode = (p or {}).get("mode", "center")
    scale = f"scale={W}:{H}:flags=lanczos"
    if mode == "crop":
        x = _x_expr(p["xs"])
        crop = f"crop=w={int(p['cw'])}:h={int(p['h'])}:x='{x}':y=0" if len(p["xs"]) > 1 \
            else f"crop=w={int(p['cw'])}:h={int(p['h'])}:x={x}:y=0"
        return [crop, scale]
    if mode == "blur_fit":
        sigma = int(s["blur_sigma"])
        dim = float(s["dim"])
        return [
            "split=2[bgs][fgs];"
            f"[bgs]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
            f"boxblur={sigma}:6,eq=brightness=-{dim:.2f}:saturation=0.9[bg];"
            f"[fgs]scale={W}:-2:flags=lanczos[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2",
            "setsar=1",
        ]
    if mode == "fill":
        return [f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos",
                f"crop={W}:{H}", "setsar=1"]
    return ["crop=ih*9/16:ih", scale]


def describe(p: dict) -> str:
    """One line for the log and the result row."""
    if not p:
        return "unframed"
    extra = f", {len(p['xs'])} shot(s)" if p.get("mode") == "crop" else ""
    return f"{p.get('mode')} ({p.get('reason', '')}{extra})"
