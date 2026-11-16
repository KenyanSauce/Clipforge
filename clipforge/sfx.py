"""Sound effects under the cut: a whoosh when the picture jumps, a pop when a
caption changes.

The default library is synthesised with ffmpeg rather than downloaded, so the
project carries no third-party audio and nothing here can get a video claimed.
Drop your own `whoosh.wav` / `pop.wav` into the same folder to override them.
"""
import subprocess
from pathlib import Path
from shutil import which

DEFAULT_DIR = "assets/sfx"

_WHOOSH = ("anoisesrc=d=0.45:c=pink:r=48000:a=0.8",
           "highpass=f=280,lowpass=f=6500,"
           "afade=t=in:st=0:d=0.1,afade=t=out:st=0.28:d=0.17,volume=0.9")
_POP = ("sine=frequency=760:duration=0.2:r=48000",
        "afade=t=in:st=0:d=0.004,afade=t=out:st=0.02:d=0.16,volume=0.75")


def ensure_library(directory: str | Path | None = None) -> dict[str, Path]:
    """Return {name: path}, creating the synthetic defaults that are missing."""
    d = Path(directory or DEFAULT_DIR).expanduser()
    d.mkdir(parents=True, exist_ok=True)
    out: dict[str, Path] = {}
    for name, (src, af) in (("whoosh", _WHOOSH), ("pop", _POP)):
        p = d / f"{name}.wav"
        if not p.exists():
            p = _synth(p, src, af)
        if p:
            out[name] = p
    return out


def _synth(path: Path, lavfi_src: str, af: str) -> Path | None:
    if which("ffmpeg") is None:
        return None
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", lavfi_src,
         "-af", af, "-ar", "48000", "-ac", "2", str(path)],
        capture_output=True, text=True,
    )
    if r.returncode != 0 or not path.exists():
        print(f"[sfx] could not build {path.name}: {r.stderr[-200:]}")
        return None
    return path


def placements(cut_times, caption_times, *, min_gap: float = 1.4,
               limit: int = 24) -> list[tuple[str, float]]:
    """Where each effect goes, in output time.

    A whoosh sits on every jump cut (it masks the seam); a pop sits on a
    caption change, but never on top of a whoosh and never closer than
    `min_gap` to the previous effect — a sound per word is noise, and the
    rule from the edit guides is one effect per moment.
    """
    out: list[tuple[str, float]] = []

    def free(t: float) -> bool:
        return all(abs(t - u) >= min_gap for _n, u in out)

    for t in cut_times:
        t = max(0.0, t - 0.08)      # land just before the picture jumps
        if free(t):
            out.append(("whoosh", t))
    for t in caption_times:
        if len(out) >= limit:
            break
        if free(t) and all(n != "pop" or abs(t - u) >= 2.5 for n, u in out):
            out.append(("pop", t))
    out.sort(key=lambda x: x[1])
    return out[:limit]


def build_track(path: str | Path, duration: float,
                cues, library: dict[str, Path], *, gains: dict | None = None) -> str | None:
    """Mix the cues into one audio file as long as the clip. None on failure."""
    if which("ffmpeg") is None or not cues:
        return None
    gains = gains or {}
    inputs, chains, labels = [], [], []
    for i, (name, t) in enumerate(cues):
        src = library.get(name)
        if not src:
            continue
        inputs += ["-i", str(src)]
        delay = max(0, int(t * 1000))
        gain = float(gains.get(name, 0.16))
        chains.append(f"[{i}:a]adelay={delay}|{delay},volume={gain}[s{i}]")
        labels.append(f"[s{i}]")
    if not labels:
        return None
    # `apad` is endless by design, so the length is bounded at the OUTPUT with
    # -t. Padding inside the graph and trimming after it never reaches EOF and
    # hangs the filter forever.
    chains.append("".join(labels) +
                  f"amix=inputs={len(labels)}:duration=longest:normalize=0,apad[out]")
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error"] + inputs +
        ["-filter_complex", ";".join(chains), "-map", "[out]",
         "-t", f"{duration:.3f}",
         "-ar", "48000", "-ac", "2", str(path)],
        capture_output=True, text=True, timeout=120,
    )
    if r.returncode != 0:
        print(f"[sfx] track failed: {r.stderr[-300:]}")
        return None
    return str(path)
