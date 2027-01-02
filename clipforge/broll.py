"""Cut B-roll into the middle band of a clip; audio, headline and captions stay."""
import random, subprocess
from pathlib import Path

from .edit import VIDEO_ARGS, probe_duration

DIR = Path(__file__).resolve().parent.parent / "assets" / "broll"


def apply(path: str, every: float = 9.0, hold: float = 2.2, folder: Path = DIR, limit: int = 6) -> bool:
    files = sorted(p for p in Path(folder).glob("*") if p.suffix.lower() in (".mp4", ".mov", ".webm"))
    dur = probe_duration(path)
    starts = []
    t = 5.0
    while t + hold < dur and len(starts) < limit:
        starts.append(t)
        t += every
    if not files or not starts:
        return False
    picks = random.Random(Path(path).name)
    cmd, graph, last = ["ffmpeg", "-v", "error", "-y", "-i", path], [], "0:v"
    for i, s in enumerate(starts, 1):
        cmd += ["-stream_loop", "-1", "-t", str(hold), "-i", str(picks.choice(files))]
        graph.append(f"[{i}:v]scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,"
                     f"setsar=1,setpts=PTS-STARTPTS+{s}/TB[b{i}]")
        graph.append(f"[{last}][b{i}]overlay=0:330:eof_action=pass:enable='between(t,{s},{s + hold})'[v{i}]")
        last = f"v{i}"
    tmp = str(Path(path).with_suffix(".broll.mp4"))
    cmd += ["-filter_complex", ";".join(graph), "-map", f"[{last}]", "-map", "0:a?", *VIDEO_ARGS,
            "-c:a", "copy", "-movflags", "+faststart", tmp]
    if subprocess.run(cmd, capture_output=True).returncode != 0:
        Path(tmp).unlink(missing_ok=True)
        return False
    Path(tmp).replace(path)
    return True
