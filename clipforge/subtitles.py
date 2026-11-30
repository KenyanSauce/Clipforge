"""Optional auto-subtitles: transcribe with faster-whisper, write an .srt."""
import os
import re
from pathlib import Path


def transcribe_to_srt(src: str, title_hint: str = "clip") -> str | None:
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("[subs] faster-whisper not installed (pip install -r requirements-subtitles.txt); skipping subtitles")
        return None

    model_size = os.environ.get("WHISPER_MODEL", "base")
    try:
        model = WhisperModel(model_size, device="cpu", compute_type="int8")
    except Exception as e:
        print(f"[subs] model load failed: {e}; skipping subtitles")
        return None

    segs, info = model.transcribe(src, vad_filter=True)
    srt_path = Path(src).with_suffix(".srt")
    try:
        with open(srt_path, "w", encoding="utf-8") as f:
            for i, seg in enumerate(_merge(segs, info.duration), start=1):
                start = _ts(seg[0])
                end = _ts(seg[1])
                text = seg[2].strip()
                f.write(f"{i}\n{start} --> {end}\n{text}\n\n")
    except Exception as e:
        print(f"[subs] transcript failed: {e}; skipping subtitles")
        return None

    srt_path.parent.mkdir(parents=True, exist_ok=True)
    return str(srt_path)


def read_srt_segments(path: str | Path) -> list[dict]:
    """Timed spoken lines from an .srt, for AI edit without another ASR run."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for block in re.split(r"\r?\n\s*\r?\n", raw):
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if rows and rows[0].isdigit():
            rows = rows[1:]
        if not rows or "-->" not in rows[0]:
            continue
        times = re.findall(r"(\d+):(\d+):(\d+)[,.](\d+)", rows[0])
        if len(times) != 2:
            continue
        def sec(parts):
            h, m, s, ms = (int(x) for x in parts)
            return h * 3600 + m * 60 + s + ms / 1000.0
        text = " ".join(rows[1:]).strip()
        if text:
            out.append({"start": sec(times[0]), "end": sec(times[1]), "text": text})
    return out


def read_srt_text(path: str | Path, limit: int = 1600) -> str:
    """Plain spoken text from an .srt, for AI copy without another ASR run."""
    try:
        raw = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines: list[str] = []
    for block in re.split(r"\r?\n\s*\r?\n", raw):
        rows = [r.strip() for r in block.splitlines() if r.strip()]
        if rows and rows[0].isdigit():   # cue number, not spoken text
            rows = rows[1:]
        rows = [r for r in rows if "-->" not in r]
        if rows:
            lines.append(" ".join(rows))
    return " ".join(lines)[:max(0, int(limit))].strip()


def _merge(segments, total, max_gap: float = 0.6, max_len: int = 6):
    """Merge tiny whisper chunks into caption-sized lines."""
    buf_start = buf_end = None
    words = []
    for s in segments:
        for w in s.words or []:
            t = w.text
            words.append(t)
            if buf_start is None:
                buf_start = w.start
            buf_end = w.end
        if buf_start is not None and (buf_end - buf_start >= max_gap or len(words) >= max_len):
            yield (buf_start, buf_end, " ".join(words))
            buf_start, buf_end, words = None, None, []
    if buf_start is not None and words:
        yield (buf_start, buf_end, " ".join(words))


def _ts(seconds: float) -> str:
    ms = int(seconds * 1000)
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s = rem // 1000
    return f"{h:02d}:{m:02d}:{s:02d},{rem % 1000:03d}"
