"""Optional auto-subtitles: transcribe with faster-whisper, write an .srt."""
import os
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
