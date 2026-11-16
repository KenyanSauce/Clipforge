import subprocess
from pathlib import Path
from shutil import which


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
    # 9:16 vertical crop at 720x1280 with a slow punch-in (zoom 1.0 -> 1.08)
    if ecfg.get("vertical"):
        if ecfg.get("punch_zoom"):
            zoom = "min(1+0.08*on/450,1.08)"  # slow punch-in over ~15s
        else:
            zoom = "1"
        vf.append(
            f"zoompan=z='{zoom}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=720x1280:fps=30"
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
        vf.append("drawtext=textfile='" + Path(out).with_suffix(".hooktxt").as_posix() +
                  "':fontcolor=white:fontsize=42:expansion=none:box=1:boxcolor=black@0.55:"
                  "boxborderw=14:line_spacing=14:x=(w-text_w)/2:y=96")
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
    cmd += [
        "-c:v", "libx264", "-preset", "veryfast", "-b:v", "1500k", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "96k",
        "-movflags", "+faststart",
        str(out),
    ]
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
    """If edit.music is configured with an existing file, return extras+[index, volume]."""
    m = ecfg.get("music") or {}
    p = Path(str(m.get("path", ""))).expanduser()
    if not p.exists():
        if m.get("path"):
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
