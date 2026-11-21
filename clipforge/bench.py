"""Measure this machine's real transcription speed instead of quoting a spec sheet.

Every suggestion about which Whisper model to use has the same problem: the
answer depends on the CPU, and a number measured on someone else's 4-core box
is a guess about yours. This cuts a short sample out of a source that is
already downloaded, transcribes it with a few model sizes, and records the
measured audio-seconds per wall-second in ``data/asr_bench.json``.

The measurement is deliberately cheap (a 20 s sample, by default tiny/base/
small) and reusable: doctor reads the saved result instead of re-measuring on
every run, and ``main.py bench`` refreshes it when the hardware changes.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

MEDIA_EXT = (".mp4", ".mkv", ".webm", ".mov", ".m4v", ".mp3", ".m4a",
             ".wav", ".flac", ".opus", ".ogg")
# medium/large-v3 on a CPU are a different category of wait; measure small
# first and only add bigger sizes deliberately.
DEFAULT_MODELS = ("tiny", "base", "small")
DEFAULT_SECONDS = 20.0
BENCH_NAME = "asr_bench.json"


def bench_path(cfg: dict) -> Path:
    return Path(cfg["_paths"]["data"]) / BENCH_NAME


def load(cfg: dict) -> dict:
    """The last saved measurement ({} when there is none)."""
    try:
        rec = json.loads(bench_path(cfg).read_text())
    except (OSError, ValueError):
        return {}
    return rec if isinstance(rec, dict) else {}


def local_media(cfg: dict, limit: int = 40) -> list[Path]:
    """Downloaded sources and finished clips, newest first, for measuring.

    Nothing outside the configured raw/out folders is touched, so this can be
    offered to the dashboard without becoming a file browser.
    """
    found: list[Path] = []
    for key in ("raw", "out"):
        root = Path((cfg.get("_paths") or {}).get(key) or "")
        if str(root) in ("", ".") or not root.is_dir():
            continue
        for p in root.rglob("*"):
            try:
                depth = len(p.relative_to(root).parts)
            except ValueError:
                continue
            if depth > 3 or not p.is_file() or p.suffix.lower() not in MEDIA_EXT:
                continue
            if p.name.startswith("bench"):
                continue
            found.append(p)
    found.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    return found[:limit]


def find_source(cfg: dict, name: str, limit: int = 2000) -> Path | None:
    """A downloaded source by file name, without becoming a file browser.

    Only the configured raw/out folders are searched and only the basename is
    matched, so a request cannot walk out of them with `../`.
    """
    base = Path(str(name or "")).name
    if not base:
        return None
    for p in local_media(cfg, limit=limit):
        if p.name == base:
            return p
    return None


def _duration(path: Path) -> float:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60)
        return float((r.stdout or "0").strip() or 0)
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


def sample(cfg: dict, seconds: float = DEFAULT_SECONDS) -> Path | None:
    """A short mono 16 kHz WAV cut from a local source, or None.

    Starts a quarter into the file rather than at 0 s: intros and silence would
    measure the wrong thing (or nothing at all).
    """
    for media in local_media(cfg):
        dur = _duration(media)
        if dur < 3:
            continue
        take = min(seconds, dur)
        start = min(max(0.0, dur * 0.25), max(0.0, dur - take))
        tmp = Path(tempfile.mkdtemp(prefix="clipforge-bench-"))
        wav = tmp / "sample.wav"
        try:
            r = subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}",
                 "-i", str(media), "-t", f"{take:.2f}", "-vn",
                 "-ac", "1", "-ar", "16000", str(wav)],
                capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(tmp, ignore_errors=True)
            continue
        if r.returncode == 0 and wav.exists() and wav.stat().st_size:
            return wav
        shutil.rmtree(tmp, ignore_errors=True)
    return None


def measure(cfg: dict, models=DEFAULT_MODELS, seconds: float = DEFAULT_SECONDS,
            compute: str = "int8", progress=print) -> dict:
    """Time each model on one short sample and save the result.

    Returns the saved record, or ``{"error": ...}`` without raising so doctor
    and the CLI can report a missing model/TTS stack instead of crashing.
    """
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return {"error": "faster-whisper is not installed "
                         "(pip install -r requirements-subtitles.txt)", "models": {}}
    wav = sample(cfg, seconds)
    if wav is None:
        return {"error": "no downloaded source with audio to measure — "
                         "run the pipeline once, or pass a file to `main.py bench`",
                "models": {}}
    result: dict[str, dict] = {}
    try:
        for size in models:
            progress(f"[bench] loading {size}…")
            try:
                t0 = time.time()
                model = WhisperModel(size, device="cpu", compute_type=compute)
                load_s = time.time() - t0
                t0 = time.time()
                segments, info = model.transcribe(str(wav), vad_filter=True)
                list(segments)  # transcribe() is lazy: consuming it is the cost
                wall = time.time() - t0
            except Exception as e:      # unknown size, no disk, not enough RAM
                progress(f"[bench] {size}: skipped ({e})")
                continue
            audio = float(getattr(info, "duration", 0) or seconds)
            result[size] = {
                "audio_s": round(audio, 1),
                "wall_s": round(wall, 1),
                "load_s": round(load_s, 1),
                "x_realtime": round(audio / wall, 2) if wall > 0 else 0.0,
            }
            progress(f"[bench] {size}: {result[size]['x_realtime']:g}x realtime "
                     f"({wall:.1f}s for {audio:.0f}s of audio)")
    finally:
        shutil.rmtree(wav.parent, ignore_errors=True)
    rec = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "cpu_count": os.cpu_count() or 0,
           "compute_type": compute,
           "sample_s": round(float(getattr(info, "duration", 0) or seconds), 1)
           if result else 0,
           "models": result}
    if not result:
        rec["error"] = "no model could be measured"
        return rec
    path = bench_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec, indent=2) + "\n")
    except OSError as e:
        progress(f"[bench] could not save the measurement: {e}")
    return rec


def pick(measured: dict, floor: float = 1.0,
         order=("tiny", "base", "small", "medium", "large-v3")) -> str | None:
    """Largest measured model that still transcribes at least `floor`x realtime."""
    runs = (measured or {}).get("models") or {}
    best = None
    for size in order:
        if float((runs.get(size) or {}).get("x_realtime") or 0) >= floor:
            best = size
    return best
