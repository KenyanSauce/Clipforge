import subprocess
from pathlib import Path
from shutil import which

# Output frame every render path targets: 1080x1920 is the size TikTok, Reels
# and Shorts all keep without a re-encode, and 720x1280 was visibly soft once
# the platforms stopped accepting the smaller upload as-is.
W, H = 1080, 1920

# One set of encoder settings for every finished clip (edit, highlight, promo).
# A fixed 1500k/2600k bitrate smeared the busy shots — confetti, crowds, a
# punch — because the bits are spent evenly instead of where the picture needs
# them. Capped CRF spends them on detail and still has a ceiling, so a grainy
# source cannot balloon to a size the upload APIs reject. 128k/48kHz stereo
# instead of 96k mono-ish keeps the music bed and the hook voice intact.
VIDEO_ARGS = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
              "-maxrate", "12M", "-bufsize", "24M", "-profile:v", "high",
              "-pix_fmt", "yuv420p", "-g", "60"]
AUDIO_ARGS = ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]


def edit_video(cfg: dict, src: str, out_name: str, srt: str | None = None,
               hook_text: str | None = None, vo_path: str | None = None,
               retention: str | None = None) -> str | None:
    """Turn a raw clip into a finished vertical post with one ffmpeg pass."""
    if which("ffmpeg") is None:
        print("[edit] ffmpeg is not installed; cannot edit")
        return None

    out_dir = Path(cfg["_paths"]["out"])
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / out_name
    ecfg = cfg["edit"]

    vf = []
    # 9:16 crop at 1080x1920, then a slow punch-in (zoom 1.0 -> 1.08). The crop
    # has to come before zoompan: zoompan stretches whatever it is handed to
    # fit its output size, so a 16:9 source fed straight in came out squashed
    # instead of centre-cropped.
    if ecfg.get("vertical"):
        # Frame for the subject, not the middle of the picture: follow faces,
        # or show a square (4:3) frame whole over a blurred copy of itself.
        plan = None
        fcfg = ecfg.get("framing") or {}
        if fcfg.get("enabled", True):
            try:
                from . import framing as FR
                from .highlight import scene_cuts
                dur = probe_duration(src)
                if dur > 0:
                    plan = FR.plan(src, 0.0, dur, cuts=scene_cuts(src, 0.35), cfg=fcfg)
                    print(f"[frame] {Path(src).name}: {FR.describe(plan)}")
            except Exception as e:           # framing must never stop an edit
                print(f"[frame] skipped: {e}")
                plan = None
        if plan:
            vf.extend(FR.filters(plan, fcfg))
        else:
            vf.append("crop=ih*9/16:ih")
            vf.append(f"scale={W}:{H}:flags=lanczos")
        vf.append("setsar=1")
        # A locked frame unless asked for: a gentle push-in ("slow"/true) is the
        # only move that reads as intentional on a short clip.
        if ecfg.get("punch_zoom"):
            zoom = "min(1+0.08*on/450,1.08)"  # slow punch-in over ~15s
            vf.append(
                f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s={W}x{H}:fps=30"
            )
        vf.append("eq=contrast=1.05:saturation=1.08")
        g = grade_filter(ecfg.get("grade") or "")
        if g:
            vf.append(g)
        if ecfg.get("watermark"):
            vf.append(
                "drawtext=text='{}':fontcolor=white@0.85:fontsize=34:"
                "box=1:boxcolor=black@0.35:boxborderw=8:x=(w-text_w)/2:y=64".format(
                    (ecfg["watermark"].replace(":", "\\:"))
                )
            )
    if srt:
        vf.append(f"subtitles={Path(srt).as_posix()}:force_style='Fontsize=26,PrimaryColour=&H00FFFFFF,OutlineColour=&H80000000,Outline=3,MarginV=120'")

    # attention/retention overlays: hook line at top, small retention line bottom-left
    if hook_text:
        _textfile(Path(out).with_suffix(".hooktxt"), hook_text)
        hold = float((ecfg.get("look") or {}).get("hook_seconds", 3.2))
        vf.append("drawtext=textfile='" + Path(out).with_suffix(".hooktxt").as_posix() +
                  "':fontcolor=white:fontsize=42:expansion=none:box=1:boxcolor=black@0.55:"
                  f"boxborderw=14:line_spacing=14:x=(w-text_w)/2:y=96" + ("" if (ecfg.get("look") or {}).get("persistent_headline") else f":enable=lt(t\\,{hold:.2f})"))
    if retention:
        _textfile(Path(out).with_suffix(".rettxt"), retention)
        vf.append("drawtext=textfile='" + Path(out).with_suffix(".rettxt").as_posix() +
                  "':fontcolor=white@0.65:fontsize=24:expansion=none:x=28:y=h-44")

    # -14 LUFS: the level phone speakers and platform normalisation expect, so
    # quiet dialogue and loud music stop swinging between clips.
    loud = ("acompressor=threshold=-26dB:ratio=4:attack=8:release=180:makeup=6dB,"
            "loudnorm=I=-14:TP=-2:LRA=11,alimiter=limit=0.70:level=0")
    cmd = ["ffmpeg", "-y", "-i", src]
    mi = music_input(ecfg)          # music extras + volume, or None
    has_audio = src_has_audio(src)
    if vo_path:
        cmd += ["-i", vo_path]
        m_idx = 2 if mi else -1
        parts = [f"[0:v]{','.join(vf)}[v]" if vf else None,
                 f"[0:a]volume=0.8,{loud}[a0]" if has_audio else None,
                 "[1:a]adelay=350|350,volume=1.2[a1]",
                 f"[{m_idx}:a]volume={mi[1]}[am]" if mi else None]
        parts = [p for p in parts if p]
        if has_audio and mi:
            parts.append(f"[a0][a1][am]amix=inputs=3:duration=first,{loud}[a]")
        elif has_audio:
            parts.append(f"[a0][a1]amix=inputs=2:duration=first,{loud}[a]")
        elif mi:
            parts.append(f"[a1][am]amix=inputs=2:duration=first,{loud}[a]")
        else:
            parts.append(f"[a1]{loud}[a]")
        if mi:
            cmd += mi[0]
        cmd += ["-filter_complex", ";".join(parts), "-map", "[v]" if vf else "0:v", "-map", "[a]"]
        if not has_audio and mi:
            cmd += ["-shortest"]  # endless music loop stops with the video
    elif mi:
        m_idx = 1
        parts = [f"[0:v]{','.join(vf)}[v]" if vf else None,
                 "[0:a]volume=1.0[a0]" if has_audio else None,
                 f"[{m_idx}:a]volume={mi[1]}[am]"]
        parts = [p for p in parts if p]
        if has_audio:
            parts.append(f"[a0][am]amix=inputs=2:duration=first,{loud}[a]")
            need_shortest = False
        else:
            parts.append(f"[am]{loud}[a]")
            need_shortest = True  # music loop is endless; stop with video
        cmd += mi[0]
        cmd += ["-filter_complex", ";".join(parts), "-map", "[v]" if vf else "0:v", "-map", "[a]"]
        if need_shortest:
            cmd += ["-shortest"]
    elif vf:
        cmd += ["-vf", ",".join(vf), "-af", loud]
    cmd += [*VIDEO_ARGS, *AUDIO_ARGS, "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"[edit] ffmpeg failed (rc={r.returncode}):\n{r.stderr[-1200:]}")
        return None
    try:
        for suffix in (".hooktxt", ".rettxt"):
            Path(out).with_suffix(suffix).unlink(missing_ok=True)
    except OSError:
        pass
    return str(out)


def grade_filter(name: str) -> str | None:
    """Optional color-grade presets (dashboard manual-edit and config edit.grade)."""
    return {
        "warm": "colorbalance=rs=.08:rm=.05:bs=-.08,eq=saturation=1.12",
        "cool": "colorbalance=rs=-.08:bm=.10,eq=saturation=1.05:brightness=0.02",
        "pop": "eq=contrast=1.12:saturation=1.25",
        "mono": "hue=s=0",
        "cinema": "eq=contrast=1.10:saturation=0.92:brightness=-0.02",
    }.get(name)


def _textfile(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")


def src_has_audio(src: str) -> bool:
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=codec_type", "-of", "csv=p=0", src],
        capture_output=True, text=True,
    )
    return bool((r.stdout or "").strip())


def music_input(ecfg: dict) -> tuple[list[str], float] | None:
    """If edit.music is configured with an existing file, return extras+[index, volume].

    An empty path means "no music bed" and has to be answered *before* the
    filesystem is touched: Path("") is Path("."), which exists, so the old
    check passed an empty music setting straight through and ffmpeg was handed
    the current directory as an input — every render died with "Is a
    directory". The shipped config has an empty music path by default.
    """
    m = ecfg.get("music") or {}
    raw = str(m.get("path") or "").strip()
    if not raw:
        return None
    p = Path(raw).expanduser()
    if not p.is_file():
        print(f"[edit] music file not found: {p} (skipping music)")
        return None
    return ["-stream_loop", "-1", "-i", str(p)], max(0.0, min(1.0, float(m.get("volume", 0.15))))


def make_thumb(video_path: str, at_fraction: float = 0.35) -> str | None:
    """Grab a mid-video frame as the clip's poster/thumbnail (<name>_thumb.jpg).
    Picked at ~35% in — well past the intro frame — so the thumbnail shows the
    clip's actual content, not frame 0."""
    if which("ffmpeg") is None or not Path(video_path).exists():
        return None
    try:
        dur = probe_duration(video_path)
        if dur <= 0:
            return None
        out = str(Path(video_path).with_suffix(".thumb.jpg"))
        at = min(max(0.5, dur * at_fraction), max(0.5, dur - 0.5))
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", video_path,
                            "-frames:v", "1", "-vf", "scale=270:-2", "-q:v", "4", out],
                           capture_output=True, text=True)
        if r.returncode == 0 and Path(out).exists():
            return out
    except Exception:
        pass
    return None


def probe_duration(path: str) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", path],
            capture_output=True, text=True,
        )
        return float(r.stdout.strip())
    except Exception:
        return 0.0
