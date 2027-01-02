"""Highlight mode: score transcript windows and cut the best virality clips.

Pure heuristics (regex + keyword lists), no LLM, no API keys, no PyTorch.
Works on a local MP4 or a yt-dlp URL. Meant for single-core-tiny model runs;
faster-whisper tiny/int8 keeps RAM well under 2GB.
"""
import hashlib
import json
import os
import re
import subprocess
import textwrap
import time
from pathlib import Path
from shutil import which

# --- heuristic vocabularies --------------------------------------------------
QUESTION = re.compile(r"\b(how|why|what|when|which|who|where)\b", re.I)
QUESTION_MARK = re.compile(r"\?")
EMOTION = re.compile(
    r"\b(insane|crazy|amazing|wild|worst|best|scary|shocking|secret|mistake|"
    r"love|hate|fear|never|always|huge|perfect|banned|illegal|destroyed)\b", re.I)
LAUGH = re.compile(r"\[(laughs|laughter)\]|(\bhaha+\b)|(\blol\b)", re.I)
OPENERS = (
    "here's the thing", "the best", "you need to", "most people", "nobody tells you",
    "the biggest", "one of the", "i wish", "sounds crazy", "believe it or not",
    "the truth is", "listen", "actually", "surprising",
)
STRONG_STOP = re.compile(r"[.!?]\s*$")

# TikTok's Creator Rewards Program only pays for videos of at least 1 minute, so
# the default window sits just above it (62-95 s) instead of the old 30-60 s.
# Configurable via long_video_highlights.{min,max}_clip_seconds — drop back to
# 30/60 if reach matters more to you than monetisation.
MAX_CLIP_SECONDS = 95
MIN_CLIP_SECONDS = 62


# --- audio field analysis (no ML, pure ffmpeg metadata) ----------------------
def laughter_peaks(src: str, floor_rise_db: float = 0.0) -> list[dict]:
    """Sustained broadband RMS spikes = audience laughter / loud reactions.
    Returns [{start, end, gain_db, mean_rms}] sorted by length.
    """
    if not which("ffmpeg"):
        return []
    cmd = ["ffmpeg", "-v", "error", "-i", src, "-af",
           "astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
           "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    cur_time, rms_series = 0.0, []
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        m_pts = re.search(r"pts_time:([0-9.]+)", line)
        if m_pts:
            try:
                cur_time = float(m_pts.group(1))
            except ValueError:
                pass
            continue
        if "Overall.RMS_level=" in line:
            try:
                rms_series.append((cur_time, float(line.split("=", 1)[1])))
            except (ValueError, IndexError):
                pass
    if not rms_series:
        return []
    # smooth RMS (0.5 s window) so bursts read as continuous episodes;
    # adaptive threshold: floor + max(3 dB, 35% of observed dynamic range)
    frames = [(t, v) for t, v in rms_series if v == v]
    if not frames:
        return []
    win = max(1, int(0.5 / max(1e-6, frames[len(frames)//2][0])))
    sm = []
    for i, (t, v) in enumerate(frames):
        lo = max(0, i - win)
        sm.append((t, sum(x[1] for x in frames[lo:i + win + 1]) / (i + win + 1 - lo)))
    fl = sorted(v for _, v in sm)
    floor, hi = fl[len(fl) // 5], fl[int(len(fl) * 0.95)]
    floor_rise_db = max(3.0, 0.35 * (hi - floor)) or 3.0
    baseline_tv = [(t, v, floor) for t, v in sm]

    runs, cur = [], None
    for t, v, flv in baseline_tv:
        if v > flv + floor_rise_db:
            if cur is None:
                cur = [t, t, v]
            else:
                cur[1] = t
                cur[2] = max(cur[2], v)
        else:
            if cur is not None and cur[1] - cur[0] >= 1.2:
                runs.append({"start": cur[0], "end": cur[1],
                             "len": cur[1] - cur[0] + 0.25})
            cur = None
    if cur is not None and cur[1] - cur[0] >= 1.2:
        runs.append({"start": cur[0], "end": cur[1], "len": cur[1] - cur[0] + 0.25})
    runs.sort(key=lambda x: -x["len"])
    return runs


# Bump when split_sentences changes shape, so old caches are ignored rather
# than silently feeding the scorer fields it no longer expects.
ASR_CACHE_VERSION = 2   # v2: sentence times come from word times, not an equal split


def _transcript_key(src: str, size: str, compute: str, opts: dict) -> str:
    """A cache key that changes when the audio, the model or the ask changes."""
    p = Path(src)
    try:
        st = p.stat()
        stamp = f"{p.resolve()}|{st.st_mtime_ns}|{st.st_size}"
    except OSError:
        stamp = str(p.absolute())
    blob = json.dumps([ASR_CACHE_VERSION, stamp, size, compute,
                       opts.get("language"), bool(opts.get("word_timestamps"))])
    return hashlib.sha1(blob.encode()).hexdigest()[:20]


def _whisper_size(wh: dict, genre: str) -> str:
    """Which model transcribes this genre: per-genre pick, then sitcom legacy,
    then the default. A laugh track buries half the words, so tiny turns jokes
    into nonsense — but a clean podcast does not need `small`."""
    per_genre = wh.get("by_genre") or {}
    if isinstance(per_genre, dict) and per_genre.get(genre):
        return str(per_genre[genre])
    if genre == "sitcom" and wh.get("sitcom_model"):
        return str(wh["sitcom_model"])
    return str(wh.get("model") or "tiny")


def _transcript_read(cache_dir, key: str) -> list[dict] | None:
    path = Path(cache_dir) / f"{key}.json"
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    rows = data.get("sents") if isinstance(data, dict) else None
    if not isinstance(rows, list) or len(rows) < 3:
        return None
    for s in rows:                      # JSON turns word tuples into lists
        s["wts"] = [tuple(w) for w in (s.get("wts") or [])]
    return rows


def _transcript_write(cache_dir, key: str, sents: list[dict]) -> None:
    if len(sents) < 3:
        return                          # a failed pass is not worth remembering
    path = Path(cache_dir) / f"{key}.json"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"version": ASR_CACHE_VERSION, "sents": sents}, f)
        tmp.replace(path)               # never leave a half-written cache
    except OSError as e:
        print(f"[asr] could not cache transcript: {e}")


# One short line per source so the dashboard can show what ranking and caching
# actually did, instead of the user having to read the log to find out.
IMPACT_KEEP = 40


def _record_impact(path, rec: dict) -> None:
    path = Path(path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = []
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()[-IMPACT_KEEP:]
        except OSError:
            pass
        lines.append(json.dumps(rec, ensure_ascii=False))
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(lines[-IMPACT_KEEP:]) + "\n")
        tmp.replace(path)
    except (OSError, TypeError, ValueError) as e:
        print(f"[ai] could not record impact: {e}")


def _assign_words(pieces: list[str], words: list) -> list[list]:
    """Hand each sentence the words it was actually spoken with.

    Whisper gives one word list per *segment*, and a segment can hold several
    sentences. The old code dealt the words out in equal-sized piles, so a
    two-word "Yes." next to a long sentence took the long sentence's first
    words, and every later boundary drifted by seconds. Counting the words each
    sentence's text really contains puts the boundaries where the speech is.
    """
    if not words:
        return [[] for _ in pieces]
    counts = [max(1, len(p.split())) for p in pieces]
    total, n = sum(counts), len(words)
    out, pos, cum = [], 0, 0
    for c in counts:
        cum += c
        # exact when token counts agree; proportional when they do not
        # (numerals, hyphenation) so the last sentence still gets its words
        end = pos + c if n == total else round(n * cum / total)
        out.append(words[pos:end])
        pos = end
    return out


LEAD_PAD, TAIL_PAD = 0.12, 0.20   # Whisper word times run a touch tight


def split_sentences(segments) -> list[dict]:
    """Flatten whisper segments into sentence records with timing (and optional word timings).

    With word timestamps a sentence starts at its own first word and ends at its
    own last word. Without them the segment's span is shared out in proportion
    to how many words each sentence has (not equally), which is the best a
    transcript without word times can do.
    """
    sents = []
    for seg in segments:
        words = [w for w in (getattr(seg, "words", None) or [])]
        pieces = [p.strip() for p in re.split(r"(?<=[.!?])\s+", seg.text.strip()) if p.strip()]
        if not pieces:
            continue
        piece_words = _assign_words(pieces, words)
        counts = [max(1, len(p.split())) for p in pieces]
        total = sum(counts)
        span = max(0.3, seg.end - seg.start)
        done = 0
        for k, piece in enumerate(pieces):
            pw = piece_words[k]
            if pw:
                floor = sents[-1]["end"] if sents and k else 0.0
                start = max(floor, pw[0].start - LEAD_PAD, 0.0)
                end = pw[-1].end + TAIL_PAD
                if k + 1 < len(pieces) and piece_words[k + 1]:
                    end = min(end, piece_words[k + 1][0].start)   # never into the next line
                end = max(start + 0.3, end)
            else:
                start = seg.start + span * done / total
                end = seg.start + span * (done + counts[k]) / total
                end = seg.end if k == len(pieces) - 1 else min(seg.end, end)
            done += counts[k]
            sents.append({
                "text": piece,
                "start": start,
                "end": end,
                "words": len(piece.split()),
                "wts": [(w.word.strip(), w.start, w.end) for w in pw],
            })
    # spread segment duration across its sentences for pace estimation
    for i, s in enumerate(sents):
        next_start = sents[i + 1]["start"] if i + 1 < len(sents) else s["end"]
        s["dur"] = max(0.6, next_start - s["start"] if next_start > s["start"] else s["end"] - s["start"])
    return sents


STORYWORD = re.compile(
    r"\b(story|imagine|listen|dream|believe|vision|mission|discovered|\bwhen I was|\bone day|\bturns out)\b", re.I)

# --- news clips: a report is worth posting when it is specific and current ---
# "someone said something" is not a story; "police confirmed 3 arrests today" is.
NEWS_URGENT = re.compile(
    r"\b(breaking|just in|confirmed|officially?|announced|live|today|tonight|this morning|"
    r"moments ago|right now|latest|developing|update[sd]?|new footage)\b", re.I)
NEWS_INSTITUTION = re.compile(
    r"\b(police|officers?|court|judge|jury|government|ministers?|president|parliament|"
    r"senate|mayor|army|military|soldiers?|prosecutors?|spokesperson|authorit(?:y|ies)|"
    r"election|vote|protest(?:s|ers)?|strike|border|refugees?|hospital|fire(?:fighters)?|"
    r"flood|earthquake|storm|crash|emergency|rescue|arrest(?:ed|s)?|charged|banned|ruling|"
    r"investigation|sanctions?|treaty|summit|parliament|congress|senate)\b", re.I)
NEWS_FIGURE = re.compile(
    r"\b\d[\d,.]*\s*(?:people|dead|killed|injured|missing|percent|victims|arrests|years|"
    r"kilomet(?:er|re)s?|miles|homes|jobs|tonnes|ton)\b|\b\d{1,3}(?:,\d{3})+\b|"
    r"\b(?:dozens|hundreds|thousands|millions|billions)\b|\d+%", re.I)
NEWS_ATTRIBUTION = re.compile(r'"[^"]{12,}"|\b(?:said|told|according to|claimed|denied|admitted|warned)\b', re.I)
# filler and channel business: the opposite of news
NEWS_FILLER = re.compile(
    r"\b(like and subscribe|smash that|link in (?:the )?description|thanks? for watching|"
    r"welcome back|in today's video|let me know in the comments|guys|anyway)\b", re.I)


# --- celebrity clips: reactions, not narration -----------------------------
# A streamer moment is worth posting when something actually happens to them:
# a reaction, a shouted line, a clip-the-chat beat — not the intro.
CELEB_REACTION = re.compile(
    r"\b(no way|what (?:just|did|is|was)|are you serious|oh my god|oh my gosh|bro+|yo+|let'?s go|"
    r"stop|wait|look|chat|clip that|he (?:actually|really)|she (?:actually|really)|"
    r"did you see|insane|crazy|unbelievable|unreal|huh|nope|impossible|called it|"
    r"i can'?t|no shot|what happened)\b", re.I)
CELEB_FILLER = re.compile(
    r"\b(like and subscribe|smash that|link in (?:the )?description|thanks? for watching|"
    r"welcome back|in today'?s video|sponsor(?:ed)?|merch|let me know in the comments|guys)\b",
    re.I)
CELEB_ENERGY = re.compile(r"[!?]{1,}")


def celebrity_bonus(text: str) -> float:
    """How much this window sounds like a reaction rather than a monologue.

    Reaction phrases and shouty punctuation add, punchy sentence length adds a
    little, and intro/plug talk subtracts. Caps stop one repeated "bro" from
    carrying a clip.
    """
    sc = 0.0
    sc += min(3.0, 1.0 * len({m.lower() for m in CELEB_REACTION.findall(text)}))
    sc += min(1.5, 0.5 * len(CELEB_ENERGY.findall(text)))
    pieces = [p for p in re.split(r"(?<=[.!?])\s+", text) if p.strip()]
    words = len(text.split())
    if pieces and words / len(pieces) <= 12:
        sc += 1.0  # short, fast delivery reads as live reaction
    sc -= min(3.0, 1.5 * len(CELEB_FILLER.findall(text)))
    return round(sc, 2)


def news_bonus(text: str) -> float:
    """How much this window reads like an actual report rather than chatter.

    Specific beats vague: urgency words, named institutions, hard numbers and
    attributed speech add; filler and channel business subtract. The caps keep
    one repetitive phrase from dominating a window.
    """
    sc = 0.0
    sc += min(2.0, 1.0 * len(NEWS_URGENT.findall(text)))
    sc += min(3.0, 1.0 * len({m.lower() for m in NEWS_INSTITUTION.findall(text)}))
    sc += min(2.5, 1.25 * len(NEWS_FIGURE.findall(text)))
    if NEWS_ATTRIBUTION.search(text):
        sc += 1.5
    sc -= min(3.0, 1.5 * len(NEWS_FILLER.findall(text)))
    return round(sc, 2)


def score_window(sents: list[dict], pace_avg: float) -> float:
    text = " ".join(s["text"] for s in sents)
    dur = max(1.0, sents[-1]["end"] - sents[0]["start"])
    sc = 0.0
    if QUESTION.search(sents[0]["text"]):
        sc += 2
    sc += min(1, len(QUESTION_MARK.findall(text)) * 0.5)
    sc += min(3, len(EMOTION.findall(text)))
    if LAUGH.search(text):
        sc += 2
    opening = " ".join(text.split()[:4]).lower()
    if any(opening.startswith(o) or o in opening for o in OPENERS):
        sc += 2
    pace = sum(s["words"] for s in sents) / dur
    if pace_avg and pace > 1.25 * pace_avg:
        sc += 1.5  # fast energy spike
    elif pace_avg and pace < 0.75 * pace_avg:
        sc += 0.5  # slow dramatic moment
    sc += min(1.5, text.count("!") * 0.5)
    # genre bonuses attached by _genre_windows (laughter/scene-cut density)
    sc += sum(s.get("_laugh", 0) for s in sents)
    sc += sum(s.get("_cuts", 0) for s in sents)
    sc += sents[0].get("_motion", 0)  # window-level: the picture, not the words
    if sents and sents[0].get("_news"):
        sc += news_bonus(text)  # whole-window score: counting per sentence would reward length
    if sents and sents[0].get("_celeb"):
        sc += celebrity_bonus(text)
    # storytelling / insight markers (TED-ish)
    sc += min(2.5, 1.25 * len(STORYWORD.findall(text)))
    # prefer clean starts/ends on sentence boundaries
    sc += 0.5 if STRONG_STOP.search(sents[-1]["text"]) else 0
    return round(sc, 2)


SPEECH_GAP = 1.2      # a longer pause than this is a hole, not a beat
MIN_RUN_SECONDS = 8.0  # shorter speech runs cannot carry a clip


def speech_runs(sents: list[dict], max_gap: float = SPEECH_GAP) -> list[list[dict]]:
    """Split sentences into runs that play with no long hole in the audio.

    A window may only span one run. Before this, a window could start on the
    opening narration and end on a line 30 s later, swallowing whatever sat
    between — music, a silent shot, or a repeat of the same narration. That is
    why a clip could open with the narrator and then say nothing for 11 s.
    """
    runs, cur = [], []
    for s in sents:
        if cur and s["start"] - cur[-1]["end"] > max_gap:
            runs.append(cur)
            cur = []
        cur.append(s)
    if cur:
        runs.append(cur)
    return runs


def find_windows(sents: list[dict], min_seconds: float = MIN_CLIP_SECONDS,
                 max_seconds: float = MAX_CLIP_SECONDS,
                 max_gap: float = SPEECH_GAP) -> tuple[list[list[dict]], float]:
    """Greedy sentence-anchored windows, inside contiguous speech runs only."""
    total_words = sum(s["words"] for s in sents)
    total_dur = max(1.0, sents[-1]["end"] - sents[0]["start"]) if sents else 1.0
    pace_avg = total_words / total_dur

    # A window has to be able to carry most of the target length: a 6 s burst
    # of speech in a 16 s goal would otherwise ship as a 6 s clip. The floor
    # never exceeds 12 s, so a 62 s monetisation window still accepts shorter
    # runs rather than dropping the whole source.
    min_run = max(4.0, min(min_seconds * 0.75, 12.0))
    windows = []
    for run in speech_runs(sents, max_gap):
        if not run or run[-1]["end"] - run[0]["start"] < min_run:
            continue
        i = 0
        while i < len(run):
            j = i
            while j < len(run) and run[j]["end"] - run[i]["start"] < min_seconds:
                j += 1
            # extend to first sentence-end within the cap
            while j < len(run) and run[j]["end"] - run[i]["start"] <= max_seconds:
                if STRONG_STOP.search(run[j]["text"]) and run[j]["end"] - run[i]["start"] >= min_seconds:
                    break
                j += 1
            if j < len(run) and run[j]["end"] - run[i]["start"] <= max_seconds:
                j += 1
            if j <= i:
                # oversized single sentence (>= max): cap it to one item and
                # always advance i — guarantees termination. Encoding length is
                # bounded downstream by dur = min(max_seconds, end - start).
                j = min(i + 1, len(run))
            span = run[j - 1]["end"] - run[i]["start"]
            # the last window of a run is often just its tail: a 3 s leftover
            # is a scroll-past, not a clip, so it does not ship
            if span >= min_run:
                windows.append(run[i:j])
            i = j
    return windows, round(pace_avg, 2)


def length_from_config(hcfg: dict | None) -> tuple[float, float]:
    """(min, max) clip seconds from `long_video_highlights`.

    Defaults to the 62-95 s window above (over TikTok's 1-minute Creator
    Rewards floor). A config can lower it — `{"min_clip_seconds": 30,
    "max_clip_seconds": 60}` buys reach at the cost of TikTok payout.
    """
    h = hcfg or {}
    try:
        lo = float(h.get("min_clip_seconds", MIN_CLIP_SECONDS))
        hi = float(h.get("max_clip_seconds", MAX_CLIP_SECONDS))
    except (TypeError, ValueError):
        lo, hi = float(MIN_CLIP_SECONDS), float(MAX_CLIP_SECONDS)
    lo = max(1.0, lo)
    return lo, max(lo, hi)


def _write_caption(text: str, path: Path) -> None:
    lines = textwrap.wrap(text, width=34)[:3]
    path.write_text("\n".join(lines), encoding="utf-8")


def _emphasise(words: list[str], base: str) -> str:
    """Join a caption phrase with its longest meaningful word in yellow."""
    bare = [re.sub(r"\W", "", w) for w in words]
    best = max(range(len(words)), key=lambda i: len(bare[i]), default=None)
    if best is not None and len(bare[best]) >= 4:
        words = list(words)
        words[best] = "{\\c&H0000E6FF&}" + words[best] + "{\\c" + base + "&}"
    return " ".join(words)


GLOW = ["&H00B43CFF", "&H0028E6FF", "&H00FFF08C", "&H003CA0FF", "&H0050FF96"]  # ASS is BGR


def _motion(kind: int, y: int) -> str:
    """One of five entrances, all settling sharp at the centre."""
    return [
        f"\\move(540,{y + 110},540,{y},0,260)",                                   # rise
        f"\\pos(540,{y})\\fscx40\\fscy40\\t(0,170,\\fscx112\\fscy112)\\t(170,260,\\fscx100\\fscy100)",  # pop
        f"\\move(-200,{y},540,{y},0,240)",                                        # slide in
        f"\\pos(540,{y})\\fscx165\\fscy165\\t(0,220,\\fscx100\\fscy100)",        # slam
        f"\\move(540,{y - 120},540,{y},0,240)\\frz8\\t(0,300,\\frz0)",             # drop and settle
    ][kind % 5]


def _cinema_ass(sents: list[dict], path: Path, headline: tuple[str, str] | None = None,
                objects: list[tuple[float, str]] | None = None) -> bool:
    """Two-line centred captions with changing motion and colour, a compact
    white POV headline, and marker-pen labels for objects."""
    head = _KASS_HEADER.split("[V4+ Styles]")[0] + (
        "[V4+ Styles]\n" + _KASS_HEADER.split("[V4+ Styles]\n")[1].split("\n")[0] + "\n"
        "Style: C,Poppins ExtraBold,66,&H00FFFFFF,&H00FFFFFF,&H00101010,&H80000000,0,0,0,0,100,100,2,0,1,3,2,5,60,60,0,1\n"
        "Style: H,Poppins ExtraBold,46,&H00000000,&H00000000,&H00FFFFFF,&H00000000,0,-1,0,0,100,100,0,0,1,0,0,5,20,20,0,1\n"
        "Style: O,Permanent Marker,88,&H0000E6FF,&H0000E6FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,5,3,5,40,40,0,1\n"
        "\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    rows, n, end_all = [], 0, 0.0
    for s in sents:
        wts = s.get("wts") or []
        for chunk in clean_chunks(wts, max_words=5, max_chars=28) if wts else []:
            start, end = chunk[0][1], chunk[-1][2] + 0.15
            end_all = max(end_all, end)
            colour = GLOW[n % len(GLOW)]
            split = max(1, len(chunk) // 2) if len(chunk) > 1 else 0
            text = ""
            for i, (w, at, _e) in enumerate(chunk):
                on = max(0, int((at - start) * 1000))
                if i == split and split:
                    text += "\\N{\\fs90\\i1\\c" + colour + "&}"
                elif i == 0:
                    text += "{\\fs60}"
                text += ("{\\alpha&HFF&\\t(" + f"{on},{on + 140}" + ",\\alpha&H00&)}" + w.strip().upper() + " ")
            rows.append(f"Dialogue: 1,{_ass_t(start)},{_ass_t(end)},C,,0,0,0,,"
                        f"{{{_motion(n, 1060)}\\fad(60,200)}}{text.strip()}")
            n += 1
    if not rows:
        return False
    for at, name in objects or []:
        end_all = max(end_all, at + 1.8)
        rows.append(f"Dialogue: 4,{_ass_t(at)},{_ass_t(at + 1.8)},O,,0,0,0,,"
                    "{\\pos(540,760)\\fad(40,200)\\frz-6\\fscx30\\fscy30"
                    "\\t(0,160,\\fscx115\\fscy115)\\t(160,260,\\fscx100\\fscy100)}" + name)
    if headline:
        text, key = headline
        words = f'POV: "{text.upper()}!"'.split()
        words = ["{\\c&H001E1EE0&}" + w + "{\\c&H00000000&}"
                 if key and re.sub(r"\W", "", w).lower() == key.lower() else w for w in words]
        lines, cur, size, widest = [], [], 0, 0
        for w in words:
            length = len(re.sub(r"\{[^}]*\}", "", w))
            if cur and size + length > 30:
                lines.append(" ".join(cur))
                cur, size = [], 0
            cur.append(w)
            size += length + 1
            widest = max(widest, size - 1)
        lines.append(" ".join(cur))
        # a snug card: sized to the words, not the screen
        wide, tall = min(1040, int(widest * 18) + 40), 46 * len(lines) + 22
        x, top = (1080 - wide) // 2, 312
        when = f"0:00:00.00,{_ass_t(end_all + 2)}"
        rows.append(f"Dialogue: 2,{when},H,,0,0,0,,{{\\an7\\pos({x},{top})\\c&H00FFFFFF&\\p1}}"
                    f"m 0 0 l {wide} 0 {wide} {tall} 0 {tall}{{\\p0}}")
        rows.append(f"Dialogue: 3,{when},H,,0,0,0,,{{\\pos(540,{top + tall // 2})}}" + "\\N".join(lines))
    path.write_text(head + "\n".join(rows) + "\n", encoding="utf-8")
    return True


def _karaoke_ass(sents: list[dict], path: Path, style: dict | None = None) -> bool:
    """Write word-by-word karaoke captions (ASS) for the clip window.
    Returns True if there was timed word data to work with.

    style options (edit.karaoke):
      "pop": big mid-screen POP-word style  fontsize/pos/colour overrides
      any of fontsize, margin_v, primary, secondary as hex ASS colour strings
    """
    style = style or {}
    pop = style.get("style") == "pop"
    clean = style.get("style") == "clean"
    fontsize = int(style.get("fontsize", 76 if pop else 92 if clean else 64))
    # 'clean' sits in the lower third but above the platform buttons/caption zone
    margin_v = int(style.get("margin_v", 560 if pop else 400 if clean else 180))
    primary = style.get("primary", "&H0000F0FF" if pop else
                        "&H00FFFFFF" if clean else "&H0005F5FF")  # lime pop
    secondary = style.get("secondary", "&H01FFFFFF")
    header = ("".join(_KASS_HEADER.splitlines(True)[:4]) +
              f"\n[V4+ Styles]\n"
              f"Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
              f"Style: K,{'Poppins ExtraBold' if clean else 'DejaVu Sans'},{fontsize},{primary},{secondary},&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,5,3,2,40,40,{margin_v},1\n"
              "\n[Events]\n"
              "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n")
    rows = []
    for s in sents:
        wts = s.get("wts") or []
        if not wts:
            continue
        if clean:
            for chunk in clean_chunks(wts):
                rows.append(f"Dialogue: 0,{_ass_t(chunk[0][1])},{_ass_t(chunk[-1][2])},K,,0,0,0,,"
                            f"{{\\fad(60,60)}}{_emphasise([w.strip() for w, _a, _b in chunk], primary.rstrip('&'))}")
            continue
        if pop:
            # 1-3 words at a time, each chunk popping in: reads at thumb speed
            # and keeps the eye moving instead of parking a whole sentence.
            group: list[str] = []
            g0 = None
            for w, ts, e in wts:
                if g0 is None:
                    g0 = ts
                group.append(w.strip())
                if len(group) >= 3 or e - g0 >= 1.5:
                    pop_in = ("{\\fad(70,45)\\t(0,90,\\fscx112\\fscy112)"
                              "\\t(90,170,\\fscx100\\fscy100)}")
                    rows.append(f"Dialogue: 0,{_ass_t(g0)},{_ass_t(e)},K,,0,0,0,,"
                                f"{pop_in}{' '.join(group).upper()}")
                    group, g0 = [], None
            if group and g0 is not None:
                pop_in = ("{\\fad(70,45)\\t(0,90,\\fscx112\\fscy112)"
                          "\\t(90,170,\\fscx100\\fscy100)}")
                rows.append(f"Dialogue: 0,{_ass_t(g0)},{_ass_t(wts[-1][2])},K,,0,0,0,,"
                            f"{pop_in}{' '.join(group).upper()}")
            continue
        t0 = wts[0][1]
        t1 = max(wts[-1][2], s["end"])
        text = "".join(f"{{\\k{max(1, round((e - t0) * 100))}}}{w.strip()} "
                       for w, _ts, e in wts).strip()
        rows.append(f"Dialogue: 0,{_ass_t(t0)},{_ass_t(t1)},K,,0,0,0,,{text}")
    if not rows:
        return False
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return True


HANGERS = frozenset({"a", "an", "the", "of", "to", "in", "on", "at", "for", "with", "and",
                     "but", "or", "was", "is", "are", "were", "that", "his", "her", "their",
                     "my", "your", "our", "its", "by", "from", "as", "if", "so", "than"})


def clean_chunks(wts: list, max_words: int = 5, max_seconds: float = 2.2,
                 gap: float = 0.35, max_chars: int = 30) -> list[list]:
    """Break timed words into subtitle-sized phrases the way an editor would.

    A phrase ends after sentence punctuation, after a comma once it is long
    enough to read, at a pause, or when it would grow too wide for the screen.
    It never ends on a word that needs the next one ("the", "was", "and"), which
    is carried over instead: a caption that splits "was / fired" is one of the
    quickest tells of auto-generated subtitles.
    """
    chunks, cur = [], []
    for k, w in enumerate(wts):
        cur.append(w)
        word = w[0].strip()
        nxt = wts[k + 1] if k + 1 < len(wts) else None
        hard = (nxt is None or word.endswith((".", "!", "?", "…"))
                or (word.endswith((",", ";", ":")) and len(cur) >= 2)
                or nxt[1] - w[2] >= gap)
        soft = (len(cur) >= max_words or w[2] - cur[0][1] >= max_seconds
                or len(" ".join(x[0].strip() for x in cur + [nxt])) > max_chars if nxt else False)
        if hard or soft:
            if (not hard and len(cur) > 1
                    and word.lower().strip(",.;:!?") in HANGERS):
                carry = cur.pop()
                chunks.append(cur)
                cur = [carry]
                continue
            chunks.append(cur)
            cur = []
    if cur:
        chunks.append(cur)
    return chunks


def _ass_t(t: float) -> str:
    h = int(t // 3600)
    m = int(t % 3600 // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


_KASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: K,DejaVu Sans,64,&H0005F5FF,&H01FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,4,2,2,60,60,180,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


HARD_GAP = 0.55   # a pause longer than this gets cut out, not endured
CUT_PAD = 0.12    # air kept either side of a kept line


def keep_intervals(speech, lo: float, hi: float, gap: float = HARD_GAP,
                   pad: float = CUT_PAD,
                   protect=None) -> list[tuple[float, float]]:
    """Absolute (start, end) spans worth keeping inside [lo, hi].

    `speech` is the clip's line timings. Anything between two lines that is not
    speech — a music sting, a silent reaction shot, a held beat — is what the
    jump cut removes, so the clip never sits on dead air.

    `protect` are spans that must survive the cut even though nobody is talking
    over them: a sitcom's laugh track. Cutting the pause that holds the laugh
    trims the punchline off the joke — that is why comedy clips came back
    shorter than their window and stopped being funny.
    """
    spans = []
    for a, b in speech:
        a, b = max(lo, float(a) - pad), min(hi, float(b) + pad)
        if b - a >= 0.2:
            spans.append([a, b])
    for a, b in (protect or []):
        a, b = max(lo, float(a)), min(hi, float(b))
        if b - a >= 0.2:
            spans.append([a, b])
    spans.sort()
    merged: list[list[float]] = []
    for a, b in spans:
        if merged and a - merged[-1][1] <= gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(a, b) for a, b in merged]


def _map_time(t: float, keep: list[tuple[float, float]]) -> float:
    """Source time -> time in the jump-cut output (dropped gaps collapse)."""
    out = 0.0
    for a, b in keep:
        if t < a:
            return out
        if t <= b:
            return out + (t - a)
        out += b - a
    return out


def _span_expr(keep: list[tuple[float, float]], offset: float) -> str:
    return "+".join(f"between(t,{a - offset:.3f},{b - offset:.3f})" for a, b in keep)


def ai_keep_sentences(sents: list[dict], keep: list[int],
                      min_span: float = 0.0, contiguous: bool = False) -> list[dict]:
    """The AI's kept lines, unless that would cut the clip below its minimum.

    The model may drop filler, but a 60s+ clip must not turn into a 17s one:
    when the kept lines span less than `min_span` (usually 90% of the
    configured minimum), the deterministic window is kept intact instead.

    `contiguous` lets the model trim the ends of the clip but not lift lines out
    of the middle. A dropped middle line splices two parts of a conversation
    together, which is how a clip ends up answering a question nobody asked.
    """
    chosen = [sents[i] for i in keep if 0 <= i < len(sents)]
    if contiguous and chosen:
        lo, hi = min(keep), max(keep)
        chosen = [s for k, s in enumerate(sents) if lo <= k <= hi]
    if len(chosen) < 2:
        return sents
    if min_span and chosen[-1]["end"] - chosen[0]["start"] < min_span:
        return sents
    return chosen


def cut_clip(src: str, start: float, dur: float, caption: str, out: str,
             hook_text: str | None = None, vo_path: str | None = None,
             retention: str | None = None, music: dict | None = None,
             ass_karaoke: dict | None = None, effects: dict | None = None,
             kinetic: dict | None = None, sfx: dict | None = None,
             protect: list[tuple[float, float]] | None = None,
             framing: dict | None = None,
             look: dict | None = None) -> tuple[bool, str]:
    if which("ffmpeg") is None:
        return False, "ffmpeg not installed"
    capfile = Path(out).with_suffix(".txt")
    ass_file = Path(out).with_suffix(".ass")

    # --- kinetic pass: jump-cut the dead air, punch in on every kept line -----
    kin = kinetic or {}
    speech = [(float(a), float(b)) for a, b in (kin.get("speech") or [])]
    lk = look or {}
    keep = keep_intervals(speech, start, start + dur, gap=float(kin.get("gap", HARD_GAP)),
                          protect=protect) if speech else []
    if keep and sum(b - a for a, b in keep) > dur - 0.35:
        keep = []            # nothing actually dropped -> leave the clip intact
    sel = _span_expr(keep, start) if len(keep) > 1 else ""
    out_dur = sum(b - a for a, b in keep) if sel else dur

    use_karaoke = False
    if ass_karaoke:
        off = float(ass_karaoke.get("offset", 0.0))

        def _t(t: float, _off=off) -> float:
            return _map_time(t, keep) if sel else t - _off

        shifted = [{
            "end": _t(s.get("end", 0.0)),
            "wts": [(w, _t(ts), _t(e))
                    for w, ts, e in (s.get("wts") or []) if e > off],
        } for s in ass_karaoke.get("sents", [])]
        shifted = [s for s in shifted if s["wts"]]
        if shifted:
            st_ = ass_karaoke.get("style") or {}
            if st_.get("style") == "cinema":
                use_karaoke = _cinema_ass(
                    shifted, ass_file, ass_karaoke.get("headline"),
                    [(_t(off + at), nm) for at, nm in ass_karaoke.get("objects") or []])
            else:
                use_karaoke = _karaoke_ass(shifted, ass_file, style=st_)
    if framing:
        from . import framing as _frm
        vf = _frm.filters(framing)
    else:
        vf = ["crop=ih*9/16:ih", "scale=1080:1920"]
    if sel:
        vf.append("select='" + sel + "'")
        vf.append("setpts=N/FRAME_RATE/TB")
    # Punch-ins: a hard 9% step in, held ~0.4 s, every ~2 s. zoompan only sees
    # frame counters (`on`), not `t`, so the cadence is counted, not timed.
    # Around two visual changes a second is the pace short-form retention wants.
    #   False   no zoom (default): a locked frame is what most professional
    #           short-form edits are, and a constant jolt reads as automated
    #   "slow"  one gentle push-in across the clip
    #   True    the old hard step every ~2 s
    pz = kin.get("punch_zoom", lk.get("punch_zoom", False))
    if pz == "slow":
        z = f"min(1+0.05*on/{max(1, int(out_dur * 30))},1.05)"
        vf.append(f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                  f"d=1:s=1080x1920:fps=30")
    elif pz == "cuts":
        z = r"1+0.09*gt(mod(on\,150)\,75)"      # reframe every 2.5 s
        vf.append(f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                  f"d=1:s=1080x1920:fps=30")
    elif pz:
        z = r"1.04+0.09*gt(mod(on\,60)\,48)"
        vf.append(f"zoompan=z='{z}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                  f"d=1:s=1080x1920:fps=30")
    if use_karaoke and (ass_karaoke.get("style") or {}).get("style") == "cinema":
        vf.append("crop=1080:1380,pad=1080:1920:0:300:black")   # black bars
    if use_karaoke:
        vf.append("subtitles=" + ass_file.as_posix())
    else:
        _write_caption(caption, capfile)
        vf.append(
            "drawtext=textfile='" + capfile.as_posix() + "':fontcolor=white:fontsize=48:"
            "expansion=none:line_spacing=14:box=1:boxcolor=black@0.45:boxborderw=16:"
            "x=(w-text_w)/2:y=h-th-h/6",
        )
    if hook_text:
        hookfile = Path(out).with_suffix(".hooktxt")
        hookfile.write_text("\n".join(textwrap.wrap(hook_text.upper(), width=22)[:3]), encoding="utf-8")
        # a title card, not a permanent banner: it leaves once it has been read
        hold = float(lk.get("hook_seconds", 3.2))
        vf.append("drawtext=textfile='" + hookfile.as_posix() + "':fontcolor=black:fontsize=68:"
                  "expansion=none:line_spacing=16:box=1:boxcolor=0xFFE600:boxborderw=22:"
                  f"x=(w-text_w)/2:y=96" + ("" if lk.get("persistent_headline") else f":enable=lt(t\\,{hold:.2f})"))
    if retention:
        retfile = Path(out).with_suffix(".rettxt")
        retfile.write_text(retention, encoding="utf-8")
        vf.append("drawtext=textfile='" + retfile.as_posix() + "':fontcolor=white@0.65:"
                  "fontsize=24:expansion=none:x=28:y=h-44")
    # textfile path may contain filter-special chars; escape only those for ffmpeg,
    # expansion=none keeps the raw file text so text itself needs no escaping
    # (zoom/grade filters are appended unescaped: their : and , are graph syntax)
    esc = [v for v in vf if v.startswith(("drawtext", "subtitles"))]
    plain = [v for v in vf if not v.startswith(("drawtext", "subtitles"))]
    fx = effects or {}
    if fx:
        from .edit import grade_filter
        g = grade_filter(fx.get("grade") or "")
        if g:
            plain.append(g)
        if fx.get("zoom") and not pz:
            plain.append("zoompan=z='min(1+0.08*on/450,1.08)':"
                         "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1080x1920:fps=30")
    esc = [v.replace(":", "\\:").replace("'", "\\'") for v in esc]
    fonts = Path(__file__).resolve().parent.parent / "assets" / "fonts"
    try:
        rel = Path(os.path.relpath(fonts)).as_posix()
    except ValueError:          # other drive on Windows: system fonts
        rel = ""
    if rel and ":" not in rel:
        esc = [v + ":fontsdir=" + rel if v.startswith("subtitles") else
               v.replace("drawtext=", f"drawtext=fontfile={rel}/Anton-Regular.ttf:", 1) for v in esc]
    vf = plain + esc

    from .edit import AUDIO_ARGS, VIDEO_ARGS, music_input, src_has_audio
    extra: list[str] = []
    idx = 1                      # input 0 is the source clip
    vo_idx = music_idx = sfx_idx = -1
    if vo_path:
        vo_idx, idx = idx, idx + 1
        extra += ["-i", vo_path]
    m_vol = 0.0
    if music and music.get("path"):
        got = music_input({"music": music})
        if got:
            m_extra, m_vol = got
            music_idx, idx = idx, idx + 1
            extra += m_extra

    # --- sound effects: whoosh on a cut, pop on a caption change -------------
    cut_times = [_map_time(a, keep) for a, _b in keep[1:]] if sel else []
    cap_times = [_map_time(a, keep) if sel else max(0.0, a - start)
                 for a, _b in speech]
    sfx_track = None
    scfg = sfx or {}
    if scfg.get("enabled", True) and (cut_times or cap_times):
        from . import sfx as S
        cues = S.placements(cut_times, cap_times,
                            min_gap=float(scfg.get("min_gap", 1.4)))
        lib = S.ensure_library(scfg.get("dir"))
        if cues and lib:
            sfx_track = S.build_track(
                Path(out).with_suffix(".sfx.wav"), out_dur, cues, lib,
                gains={"whoosh": float(scfg.get("whoosh_volume", 0.16)),
                       "pop": float(scfg.get("pop_volume", 0.13))})
        if sfx_track:
            sfx_idx, idx = idx, idx + 1
            extra += ["-i", sfx_track]

    has_audio = src_has_audio(src)
    cmd = ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.2f}", "-t", f"{dur:.2f}",
           "-i", src] + extra
    # jump-cut the source audio exactly like the picture, then normalise to the
    # level phones and platform loudness targets expect (-14 LUFS)
    acut = ""
    if sel:
        acut = "aselect='" + sel + "',asetpts=N/SR/TB,"
    # loudnorm alone can still overshoot on a hard cut, so a limiter catches
    # the peaks: platforms reject or duck anything hotter than about -1 dBTP.
    loud = ("acompressor=threshold=-26dB:ratio=4:attack=8:release=180:makeup=6dB,"
            "loudnorm=I=-14:TP=-2:LRA=11,alimiter=limit=0.70:level=0")
    # a hard start and stop clicks and gives the cut away; a few frames of fade
    # is what an editor's export has
    fade_out = min(0.3, max(0.05, out_dur / 4))
    loud += (f",afade=t=in:st=0:d=0.06,"
             f"afade=t=out:st={max(0.0, out_dur - fade_out):.3f}:d={fade_out:.3f}")
    if vo_idx >= 0 or music_idx >= 0 or sfx_idx >= 0:
        parts = ["[0:v]" + ",".join(vf) + "[v]"]
        labels = []
        if has_audio:
            # The hook voiceover starts at 0.35 s. Played over the dialogue at
            # full level the viewer hears two people at once and neither is
            # understood, so the source dips while the voice is speaking.
            duck = ""
            if vo_idx >= 0:
                from .edit import probe_duration as _pd
                vo_end = 0.35 + max(0.0, _pd(vo_path))
                duck = f"volume=0.22:enable='lt(t\\,{vo_end:.2f})',"
            parts.append("[0:a]volume=0.8," + acut + duck + "anull[a0]")
            labels.append("[a0]")
        if vo_idx >= 0:
            parts.append(f"[{vo_idx}:a]adelay=350|350,volume=1.2[a1]")
            labels.append("[a1]")
        if music_idx >= 0:
            parts.append(f"[{music_idx}:a]volume={m_vol}[am]")
            labels.append("[am]")
        if sfx_idx >= 0:
            parts.append(f"[{sfx_idx}:a]volume=1.0[as]")
            labels.append("[as]")
        trim = f"atrim=0:{out_dur:.3f},"
        if len(labels) == 1:
            parts.append(f"{labels[0]}{trim}{loud}[a]")
        else:
            parts.append("".join(labels)
                         + f"amix=inputs={len(labels)}:duration=longest:normalize=0,"
                         + trim + loud + "[a]")
        cmd += ["-filter_complex", ";".join(parts), "-map", "[v]", "-map", "[a]"]
    else:
        cmd += ["-vf", ",".join(vf), "-af", acut + loud]
    cmd += [*VIDEO_ARGS, *AUDIO_ARGS, "-movflags", "+faststart", out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    for f in (capfile, ass_file, Path(out).with_suffix(".hooktxt"),
              Path(out).with_suffix(".rettxt"), Path(out).with_suffix(".sfx.wav")):
        try:
            f.unlink()
        except OSError:
            pass
    if r.returncode != 0:
        return False, r.stderr[-400:]
    if lk.get("broll"):
        from . import broll
        broll.apply(out)
    return True, ""


def scene_cuts(src: str, threshold: float = 0.35, ss: float | None = None,
               t: float | None = None) -> list[float]:
    """Timestamps of hard scene changes — density = action/excitement proxy.

    `ss`/`t` decode only a slice (seconds from the start, then length) and the
    seek offset is added back, so the caller always gets source timestamps.
    """
    if not which("ffmpeg"):
        return []
    seek = max(0.0, float(ss or 0.0))
    cmd = ["ffmpeg", "-v", "error"]
    if ss:
        cmd += ["-ss", f"{seek:.3f}"]
    if t:
        cmd += ["-t", f"{max(0.1, float(t)):.3f}"]
    cmd += ["-i", src, "-filter_complex",
            f"select='gt(scene,{threshold})',metadata=print:key=lavfi.scene_score:file=-",
            "-an", "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    cuts = []
    for line in (r.stdout or "").splitlines():
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            try:
                cuts.append(float(m.group(1)) + seek)
            except ValueError:
                pass
    return cuts


MOTION_FPS = 4.0


def motion_curve(src: str, fps: float = MOTION_FPS,
                 width: int = 160) -> list[tuple[float, float]]:
    """Per-sample picture-change scores (0-1) across the whole source.

    A talky stretch and a chase are indistinguishable in the transcript, so the
    only way to prefer the chase is to look at the pixels. Sampling at 4 fps on
    a 160 px wide copy is enough to tell movement from a static talking head and
    keeps the extra decode cheap.
    """
    if not which("ffmpeg"):
        return []
    cmd = ["ffmpeg", "-v", "error", "-i", src, "-vf",
           f"fps={fps:g},scale={int(width)}:-2,select='gte(scene,0)',"
           "metadata=print:key=lavfi.scene_score:file=-",
           "-an", "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    curve: list[tuple[float, float]] = []
    cur_t = 0.0
    for line in (r.stdout or "").splitlines():
        line = line.strip()
        m = re.search(r"pts_time:([0-9.]+)", line)
        if m:
            try:
                cur_t = float(m.group(1))
            except ValueError:
                pass
            continue
        if "lavfi.scene_score=" in line:
            try:
                curve.append((cur_t, float(line.split("=", 1)[1])))
            except (ValueError, IndexError):
                pass
    return curve


def motion_bonus(curve: list[tuple[float, float]], start: float, end: float,
                 weight: float = 3.0) -> float:
    """How much busier than the rest of the source this window is.

    Normalised against the source's own median, so a handheld film and a locked
    off studio camera are both judged against themselves.
    """
    if not curve or end <= start:
        return 0.0
    vals = sorted(v for _t, v in curve)
    median = vals[len(vals) // 2] or 1e-6
    inside = [v for t, v in curve if start <= t <= end]
    if len(inside) < 2:
        return 0.0
    ratio = (sum(inside) / len(inside)) / median
    return round(max(0.0, min(float(weight), (ratio - 1.0) * float(weight))), 2)


SCENE_TOLERANCE = 0.75


def snap_window(src: str, start: float, end: float,
                tol: float = SCENE_TOLERANCE, threshold: float = 0.35) -> tuple[float, float]:
    """Move the clip edges onto shot changes, never into the speech.

    A clip that starts mid-shot looks like a bad export. Opening on the cut
    that introduces the line and closing on the cut that leaves it reads as a
    deliberate edit — as long as the edge only ever moves outward, so the words
    stay inside. Anything further than `tol` away is left alone.
    """
    if not which("ffmpeg"):
        return start, end
    seek = max(0.0, start - tol - 0.5)
    cuts = scene_cuts(src, threshold, ss=seek, t=(end - start) + 2 * tol + 1.0)
    if not cuts:
        return start, end
    opens = [c for c in cuts if start - tol <= c <= start - 0.05]
    closes = [c for c in cuts if end + 0.05 <= c <= end + tol]
    new_start = max(opens) if opens else start
    new_end = min(closes) if closes else end
    if new_end - new_start < 1.0:
        return start, end
    return new_start, new_end


def _text_key(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9']+", text.lower()))


def same_story(a: str, b: str, overlap: float = 0.7) -> bool:
    """True when two windows say the same thing (repeated narration, recaps).

    Episode recaps and "previously on" blocks repeat whole lines verbatim, and a
    batch used to ship both copies as separate clips. Overlap is measured on
    word sets so a one-word difference does not hide a repeat.
    """
    ka, kb = _text_key(a), _text_key(b)
    if not ka or not kb:
        return False
    return len(ka & kb) / len(ka | kb) >= overlap


def _genre_windows(sents: list[dict], genre: str, src: str,
                   min_seconds: float = MIN_CLIP_SECONDS,
                   max_seconds: float = MAX_CLIP_SECONDS,
                   laughs: list[dict] | None = None,
                   smart: dict | None = None,
                   cuts: list[float] | None = None) -> tuple[list[list[dict]], str]:
    """Genre-aware window generation + scoring note.

    `laughs` lets the caller pass one shared laughter scan instead of every
    genre branch paying for its own (it decodes the whole source).
    """
    general_windows, pace_avg = find_windows(sents, min_seconds, max_seconds)
    if smart is not None:
        # thought-aware candidates replace the blind tiling; if they find
        # nothing (a very short source) the old windows still apply
        from . import understand
        better, pace = understand.candidate_windows(sents, min_seconds, max_seconds,
                                                    smart, cuts=cuts)
        if better:
            general_windows, pace_avg = better, pace
    notes: dict = {}
    if genre == "sitcom":
        laughs = laughter_peaks(src) if laughs is None else laughs
        if laughs:
            # anchor a joke window right before every laughter burst
            for l in laughs[:6]:
                anchor = max(0.0, l["start"] - 22.0)
                anchored = [s for s in sents if s["start"] >= anchor and s["end"] <= l["end"] + 1.0]
                if anchored and len(anchored) > 1:
                    anchored[0]["start"] = max(anchor, anchored[0]["start"])
                    anchored[-1]["end"] = min(l["end"] + 1.0, anchored[-1]["end"])
                    general_windows.append(anchored)
                    # score laughter directly (louder/longer laughter = funnier)
                    for s in anchored:
                        s["_laugh"] = min(20.0, l["len"] * 2.0)
            notes["genre"] = "sitcom"
    elif genre == "ted":
        notes["genre"] = "ted"
    elif genre == "news":
        notes["genre"] = "news"
        for w in general_windows:
            for s in w:
                s["_news"] = 1  # score_window then applies news_bonus to the window
    elif genre == "celebrity":
        notes["genre"] = "celebrity"
        # deliberately no audio bonus here: a loudness rise is just as common in
        # a shouted plug as in a real reaction (testing on spoken audio found
        # peaks on almost every sentence), so the transcript decides
        for w in general_windows:
            for s in w:
                s["_celeb"] = 1
    elif genre == "action":
        cuts = scene_cuts(src)
        notes["cuts"] = len(cuts)
        if cuts and general_windows:
            for w in general_windows:
                cuts_in = sum(1 for c in cuts if w[0]["start"] <= c <= w[-1]["end"])
                dur = max(1.0, w[-1]["end"] - w[0]["start"])
                for s in w:
                    s["_cuts"] = cuts_in / dur * 60.0 * 2.0  # cuts/min scaled
    else:  # auto/fastest path
        laughs = laughter_peaks(src) if laughs is None else laughs
        for l in laughs[:3]:
            for w in general_windows:
                if w[0]["start"] <= l["start"] <= w[-1]["end"]:
                    for s in w:
                        s["_laugh"] = min(10.0, l["len"])
    return general_windows, pace_avg


def make_highlights(src: str, out_dir: str = "output", max_clips: int = 5,
                    min_score: float = 0.0, hook_cfg: dict | None = None,
                    source_title: str = "", genre: str = "auto",
                    music: dict | None = None,
                    karaoke_cfg: dict | None = None,
                    sfx_cfg: dict | None = None,
                    scene_cfg: dict | None = None,
                    ai_cfg: dict | None = None,
                    ai_edit_cfg: dict | None = None,
                    ai_brief: str | None = None,
                    ai_cache_path=None,
                    motion_cfg: dict | None = None,
                    understand_cfg: dict | None = None,
                    framing_cfg: dict | None = None,
                    look_cfg: dict | None = None,
                    whisper_cfg: dict | None = None,
                    cache_dir: str | None = None,
                    min_seconds: float = MIN_CLIP_SECONDS,
                    max_seconds: float = MAX_CLIP_SECONDS,
                    recent_hooks: list[str] | None = None,
                    hook_weights: dict[str, float] | None = None,
                    trend_angle: str = "") -> list[dict]:
    """Full highlight pass on one local file. Returns summary rows.

    `recent_hooks` is the channel's recently used hook history so the clips
    from one batch (and one run) do not repeat the same line; `hook_weights`
    biases the picks toward openers that have earned views before.
    `trend_angle` is the trend scan's reason this footage is timely; it only
    steers the wording of the copy."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        print("faster-whisper missing — pip install -r requirements-subtitles.txt")
        return []

    Path(out_dir).mkdir(parents=True, exist_ok=True)
    # gracefully bail on sources with no audio stream (e.g. pure-feed edits)
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a",
                        "-show_entries", "stream=codec_type", "-of", "csv=p=0", src],
                       capture_output=True, text=True)
    if not (r.stdout or "").strip():
        print("No audio stream in source — transcript scoring skipped.")
        return []
    want_karaoke = bool(karaoke_cfg and karaoke_cfg.get("enabled"))
    wh = whisper_cfg or {}
    size = _whisper_size(wh, genre)
    compute = str(wh.get("compute_type") or "int8")
    opts = {"vad_filter": True, "word_timestamps": want_karaoke}
    if wh.get("language"):
        opts["language"] = str(wh["language"])
    # Transcribing is the slowest step by far (~2x realtime at base), and a
    # re-run of the same source almost always wants the same transcript.
    cache_dir = Path(cache_dir) if cache_dir else Path(out_dir).parent / "asr_cache"
    key = _transcript_key(src, size, compute, opts)
    sents = _transcript_read(cache_dir, key)
    cached = sents is not None
    if sents is not None:
        print(f"[asr] transcript cached ({len(sents)} lines, {size}) — load skipped")
    else:
        try:
            model = WhisperModel(size, device="cpu", compute_type=compute)
        except Exception as e:          # unknown size, no disk, no RAM
            print(f"[asr] {size} unavailable ({e}); falling back to tiny")
            model = WhisperModel("tiny", device="cpu", compute_type="int8")
            size, compute = "tiny", "int8"
            key = _transcript_key(src, size, compute, opts)
            sents = _transcript_read(cache_dir, key)
            cached = sents is not None
        if sents is None:
            if size != "tiny":
                print(f"[asr] transcribing with {size}")
            segments, _info = model.transcribe(src, **opts)
            sents = split_sentences(list(segments))
            _transcript_write(cache_dir, key, sents)
    if len(sents) < 3:
        print("Not enough speech detected for highlight splitting.")
        return []
    n_sents = len(sents)                # the loop below rebinds `sents`

    transcript = sents                  # full transcript, for context around a clip
    laughs = laughter_peaks(src) if genre in ("sitcom", "auto") else None
    from . import understand
    ucfg = understand.settings(understand_cfg)
    # Motion: prefer the window where something is happening on screen. One
    # decode for the whole source, scored against its own median. It is read
    # before the windows are built because its spikes are also the shot cuts
    # that tell the window builder where a scene begins.
    mot = motion_cfg or {}
    curve = motion_curve(src, float(mot.get("fps", MOTION_FPS))) if mot.get("enabled", True) else []
    windows, pace_avg = _genre_windows(sents, genre, src, min_seconds, max_seconds,
                                       laughs=laughs,
                                       smart=ucfg if ucfg.get("enabled") else None,
                                       cuts=understand.cuts_from_curve(curve) if curve else None)
    if windows and curve:
        weight = float(mot.get("weight", 3.0))
        for win in windows:
            b = motion_bonus(curve, win[0]["start"], win[-1]["end"], weight)
            if b and isinstance(win, understand.Window):
                win.motion = b          # on the window: overlapping windows share sentences
            elif b:
                win[0]["_motion"] = b
    scored = sorted(
        [{"sents": w, "score": round(score_window(w, pace_avg)
                                     + float(getattr(w, "shape", 0.0))
                                     + float(getattr(w, "motion", 0.0)), 2)}
         for w in windows],
        key=lambda x: -x["score"],
    )
    # An LLM only re-ranks what the heuristics already surfaced, and never more
    # than one short request. No key / no network = unchanged order.
    ai = ai_cfg or {}
    impact_ai = None
    if ai.get("enabled") and scored:
        from . import scoring
        top = scored[:scoring.MAX_ITEMS]
        why: dict = {}
        got = scoring.rank([" ".join(s["text"] for s in it["sents"]) for it in top],
                           ai, title=source_title, genre=genre, why=why,
                           brief=ai_brief or "", cache_path=ai_cache_path)
        if got:
            before = list(scored)      # identity order, so we can say what moved
            for it, pts, raw in zip(top, scoring.bonus(got, ai.get("weight", 1.5)), got):
                it["score"] = round(it["score"] + pts, 2)
                it["llm"] = round(raw, 1)
            scored.sort(key=lambda x: -x["score"])
            moved = sum(1 for a, b in zip(before, scored) if a is not b)
            was = before.index(scored[0]) + 1
            tail = "" if was == 1 else f", new best was heuristic #{was}"
            model = why.get("model") or ai.get("model") or "model"
            print(f"[ai] {model} scored {len(got)} moments: "
                  f"{moved} of {len(scored)} changed place{tail}")
            impact_ai = {"model": str(model),
                         "scored": len(got), "moved": moved,
                         "new_best": was, "auto": bool(why.get("auto"))}

    results = []
    taken: list[tuple[float, float]] = []
    taken_text: list[str] = []
    edited_by_ai: list[dict] = []
    copied_by_ai: list[dict] = []
    n = 0
    recent = [h for h in (recent_hooks or []) if h]
    last_voice = None
    from . import judge
    jcfg = judge.settings(ai_cfg)
    judging = judge.active(ai_cfg)
    pos = {id(s): k for k, s in enumerate(transcript)}
    reviews, rejected, trimmed = 0, [], 0
    why_judge: dict = {}
    for item in scored:
        if n >= max_clips or item["score"] < min_score:
            break
        sents = item["sents"]
        start, end = sents[0]["start"], sents[-1]["end"]
        dur = min(max_seconds, end - start)
        clip_end = start + dur
        # overlap dedupe: skip windows that share >40% of their span with an
        # already-selected clip (e.g. a 30s window and a 60s window covering it)
        if any(min(clip_end, t1) - max(start, t0) > 0.4 * (clip_end - start)
               for t0, t1 in taken):
            continue
        window_text = " ".join(s["text"] for s in sents)
        if any(same_story(window_text, t) for t in taken_text):
            continue  # the same narration already carries another clip
        verdict = None
        frame = understand.describe(sents)
        if judging and reviews < int(jcfg.get("max_reviews") or 0):
            k0, k1 = pos.get(id(sents[0]), 0), pos.get(id(sents[-1]), len(transcript) - 1)
            reviews += 1
            verdict = judge.review(
                ai_cfg, [s["text"] for s in sents],
                before=[s["text"] for s in transcript[max(0, k0 - 6):k0]],
                after=[s["text"] for s in transcript[k1 + 1:k1 + 4]],
                title=source_title, genre=genre, why=why_judge,
                cache_path=ai_cache_path)
            keep_it, reason = judge.accept(verdict, float(jcfg.get("min_score") or 0))
            if not keep_it:
                rejected.append({"start": round(start, 1), "reason": reason})
                print(f"[judge] rejected clip at {start:.0f}s — {reason}")
                continue
            if verdict and jcfg.get("allow_trim") and (verdict["first"] or verdict["last"] < len(sents) - 1):
                cut = sents[verdict["first"]:verdict["last"] + 1]
                if cut and cut[-1]["end"] - cut[0]["start"] >= min_seconds:
                    sents = cut          # only when the trimmed clip is still long enough
                    start, end = sents[0]["start"], sents[-1]["end"]
                    dur = min(max_seconds, end - start)
                    clip_end = start + dur
                    window_text = " ".join(s["text"] for s in sents)
                    frame = {**frame, "trimmed_by_review": True}
                    trimmed += 1
        taken.append((start, clip_end))
        taken_text.append(window_text)
        # open on the incoming shot and close on the outgoing one, never inward
        scene = scene_cfg or {}
        if scene.get("enabled", True):
            start, clip_end = snap_window(
                src, start, clip_end,
                tol=float(scene.get("tolerance", SCENE_TOLERANCE)),
                threshold=float(scene.get("threshold", 0.35)))
            dur = clip_end - start
        # keep the laughs even though nobody talks over them
        protect = [(l["start"], l["end"] + 0.25) for l in (laughs or [])
                   if l["end"] > start and l["start"] < clip_end] or None
        # Optional AI edit direction: only tightens within the chosen window, and
        # any unusable answer leaves the deterministic cut exactly as it was.
        ai_plan = None
        edit_sents = sents
        caption_text = sents[0]["text"]
        if (ai_edit_cfg or {}).get("enabled") and sents:
            from . import director
            ai_plan = director.plan(ai_cfg or {}, [s["text"] for s in sents],
                                    title=source_title, genre=genre,
                                    cache_path=ai_cache_path)
            if ai_plan:
                caption_text = ai_plan.get("caption") or caption_text
                keep = [i for i in (ai_plan.get("keep") or []) if 0 <= i < len(sents)]
                edit_sents = ai_keep_sentences(
                    sents, keep, min_span=min_seconds * 0.9,
                    contiguous=not (ai_edit_cfg or {}).get("allow_middle_cuts", False))
                edited_by_ai.append(ai_plan)
        ai_copy = None
        ai_copy_variants: list[dict] = []
        copy_context = ""
        if (ai_cfg or {}).get("copy_enabled") and (sents or edit_sents):
            from . import copywriter
            copy_context = " ".join(s["text"] for s in edit_sents)[:1600]
            ai_copy_variants = copywriter.write_variants(
                ai_cfg or {}, copy_context, title=source_title, genre=genre,
                cache_path=ai_cache_path, angle=trend_angle,
                count=int((ai_cfg or {}).get("copy_variants") or 1))
            ai_copy = ai_copy_variants[0] if ai_copy_variants else None
            copied_by_ai.extend(ai_copy_variants)
        n += 1
        out = str(Path(out_dir) / f"clip_{n:02d}.mp4")
        hook_text = vo = hook_ret = None
        picked: dict = {}
        if hook_cfg and hook_cfg.get("enabled"):
            from . import hook as H
            hook_ret = hook_cfg.get("retention_text")
            if ai_plan and ai_plan.get("hook"):
                hook_text = ai_plan["hook"]
                picked = {"template": "ai", "text": hook_text}
            elif not hook_cfg.get("only_ai_hooks"):
                hook_text = H.make_hook(H.templates_for(hook_cfg, genre), title=source_title,
                                        first_text=sents[0]["text"], recent=recent,
                                        genre=genre, weights=hook_weights, record=picked)
            # only_ai_hooks: a hook written for THIS clip, or none. A stock line
            # ("You won't guess what X just did...") over footage that did nothing
            # of the kind is what makes a channel read as automated
            if hook_text:
                recent.append(hook_text)
                last_voice = H.pick_voice(H.voices_for(hook_cfg), last_voice)
                vo = H.synth(hook_text, str(Path(out).with_suffix(".vo.mp3")),
                             last_voice)
        story_head = None
        if (karaoke_cfg or {}).get("style") == "cinema" and want_karaoke:
            from . import story
            story_head = story.headline(ai_cfg, " ".join(s["text"] for s in edit_sents))
            hook_text = vo = None       # headline replaces the card; original audio only
            if story_head:
                title_ = f'POV: {story_head[0]}'[:90]
                ai_copy = {**(ai_copy or {"hashtags": ["#Shorts", "#story"]}), "title": title_}
                ai_copy_variants = [ai_copy]
        seen_objects = []
        if (karaoke_cfg or {}).get("style") == "cinema" and want_karaoke:
            from . import objects
            seen_objects = objects.find(ai_cfg, src, start, dur)
        if not (music or {}).get("path"):
            tracks = sorted((Path(__file__).resolve().parent.parent / "assets" / "music").glob("*.mp3"))
            if tracks:
                music = {**(music or {}), "path": str(tracks[n % len(tracks)])}
        # Reframe for THIS stretch: follow the faces, re-aimed only on shot cuts
        fr_plan = None
        if (framing_cfg or {}).get("enabled", True):
            from . import framing as FR
            try:
                fr_plan = FR.plan(src, start, dur,
                                  cuts=scene_cuts(src, 0.35, ss=max(0.0, start - 0.2),
                                                  t=dur + 0.4),
                                  cfg=framing_cfg)
            except Exception as e:      # framing must never stop a render
                print(f"[frame] skipped: {e}")
            if fr_plan:
                print(f"[frame] clip at {start:.0f}s: {FR.describe(fr_plan)}")
        # Drama keeps its natural pauses; talk and reaction content is tightened
        jc = (look_cfg or {}).get("jump_cut_gap") or {}
        gap = float(jc.get(genre, jc.get("default", HARD_GAP)))
        ok, err = cut_clip(src, start, dur, caption_text, out,
                           hook_text=hook_text, vo_path=vo, retention=hook_ret,
                           music=music, framing=fr_plan, look=look_cfg,
                           kinetic={"speech": [(s["start"], s["end"]) for s in edit_sents],
                                    "offset": start, "gap": gap},
                           sfx=sfx_cfg, protect=protect,
                           ass_karaoke=({"sents": edit_sents, "offset": start,
                                         "style": karaoke_cfg, "headline": story_head, "objects": seen_objects} if want_karaoke else None))
        try:
            if vo:
                Path(vo).unlink()
        except OSError:
            pass
        if not ok:
            print(f"clip_{n:02d}: FAILED ({err})")
            n -= 1
            continue
        from .edit import probe_duration
        actual = probe_duration(out)   # jump cuts/AI trim can shorten the window
        results.append({
            "clip": out, "score": item["score"], "llm": item.get("llm"),
            "start": round(start, 1), "duration": round(actual or dur, 1),
            "text": caption_text[:70],
            "hook": hook_text, "hook_template": picked.get("template"),
            "voice": last_voice, "ai_edit": ai_plan, "ai_copy": ai_copy,
            "ai_copy_variants": ai_copy_variants,
            "ai_copy_context": copy_context if ai_copy_variants else "",
            "framing": {**frame, "reframe": FR.describe(fr_plan) if fr_plan else None}
            if fr_plan else frame,
            "review": verdict,
        })
    _record_impact(Path(out_dir).parent / "impact.jsonl", {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "source": Path(src).name, "genre": genre,
        "asr": {"model": size, "cached": cached, "lines": n_sents},
        "ai": impact_ai, "clips": len(results),
        "judge": ({"reviewed": reviews, "rejected": rejected, "trimmed": trimmed,
                   "model": why_judge.get("model")} if judging else None),
        "ai_edit": ({"clips": len(edited_by_ai),
                     "models": sorted({p.get("model") for p in edited_by_ai if p.get("model")})}
                    if edited_by_ai else None),
        "ai_copy": ({"clips": len(copied_by_ai),
                     "models": sorted({p.get("model") for p in copied_by_ai if p.get("model")})}
                    if copied_by_ai else None),
    })
    return results


def retranscribe(src: str, model: str | None = None, *,
                 whisper_cfg: dict | None = None, genre: str = "auto",
                 karaoke_cfg: dict | None = None,
                 out_dir: str = "output",
                 cache_dir: str | None = None) -> dict:
    """Force a fresh transcript for one source, optionally with another model.

    The normal path transcribes a source/model pair once and then reuses the
    cache. This is the deliberate opposite: it always transcribes, so a source
    that came out garbled (a laugh track on `base`, say) can be re-heard with a
    model chosen after the fact. It writes the same cache entry
    make_highlights reads, so the next run gets the better transcript for free.

    `model` wins over the configured per-genre pick; a wrong/uninstalled size
    raises, and the caller reports it rather than falling back silently (the
    point of pressing the button is to know which model actually ran).
    """
    from faster_whisper import WhisperModel

    wh = dict(whisper_cfg or {})
    size = str(model or _whisper_size(wh, genre))
    compute = str(wh.get("compute_type") or "int8")
    opts = {"vad_filter": True,
            "word_timestamps": bool(karaoke_cfg and karaoke_cfg.get("enabled"))}
    if wh.get("language"):
        opts["language"] = str(wh["language"])
    cache_dir = Path(cache_dir) if cache_dir else Path(out_dir).parent / "asr_cache"
    key = _transcript_key(src, size, compute, opts)
    replaced = _transcript_read(cache_dir, key) is not None
    started = time.time()
    obj = WhisperModel(size, device="cpu", compute_type=compute)
    segments, _info = obj.transcribe(src, **opts)
    sents = split_sentences(list(segments))
    _transcript_write(cache_dir, key, sents)
    return {"source": Path(src).name, "model": size, "lines": len(sents),
            "seconds": round(time.time() - started, 1),
            "replaced": replaced, "cache_key": key}


def print_summary(rows: list[dict]) -> None:
    print(f"\n{len(rows)} clips written:")
    for r in rows:
        print(f"  {Path(r['clip']).name}  {r['duration']}s  score={r['score']}  \"{r['text']}\u2026\"")
    if not rows:
        print("  (none met the score threshold)")
