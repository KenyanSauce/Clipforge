"""Understanding layer: where a thought starts, where it ends, what it needs.

highlight.find_windows used to tile a speech run greedily from its first line:
every window began wherever the previous one happened to stop. Nothing in that
process knows what the speaker is *saying*, so a clip could open on "and that's
why he left" or stop one line before the answer. The heuristic scorer then
ranked those arbitrary slices on keywords.

This module adds the missing step, with no model and no extra dependency:

  * boundary_strengths()  how strongly a thought changes between two lines
                          (pause, finished sentence, a shot cut in the picture,
                          penalised when the line is a connective)
  * start_problems() /    why a clip would not make sense to a stranger:
    end_problems()        it opens on a connective, an unanswered question or a
                          pronoun with no referent, or stops mid-thought
  * candidate_windows()   windows that start where a thought starts, end where
                          one finishes, and pull in earlier lines when the
                          opening depends on something said before it

Everything is deterministic and unit-tested. An LLM (judge.py) can then confirm
the few finalists, which is far cheaper than asking it about everything.

Measured and rejected: word-overlap "topic shift" (TextTiling-style cohesion).
On dialogue the same names and nouns recur in every scene, so overlap does not
move at a scene change; it failed to locate any real boundary in testing. Only
signals that exist in the audio and picture are used.
"""
import re

TERMINAL = re.compile(r"[.!?…][\"')\]]*\s*$")
QUESTION_END = re.compile(r"\?[\"')\]]*\s*$")
WORD = re.compile(r"[a-z0-9']+")

# Words that begin a line which continues an earlier thought.
CONNECTIVES = frozenset({
    "and", "but", "so", "because", "cause", "which", "then", "also", "or", "nor",
    "yet", "although", "though", "however", "anyway", "plus", "otherwise",
    "meanwhile", "instead", "still", "except", "unless", "whereas", "whom",
})
# A line that opens on one of these has no subject to follow unless the
# previous line supplies it.
REFERENCE_PRONOUNS = frozenset({
    "he", "she", "they", "it", "this", "that", "these", "those", "him", "her",
    "them", "his", "hers", "their", "its",
})
# One-word answers: meaningless without the question before them.
SHORT_REPLY = frozenset({
    "yes", "no", "yeah", "yep", "nope", "right", "okay", "ok", "sure", "exactly",
    "correct", "maybe", "well", "uh", "um", "hm", "hmm", "true", "false",
})
DEFAULTS = {
    "enabled": True,
    "start_threshold": 2.0,    # boundary strength a line needs to open a clip
    "max_back_lines": 4,       # how far to reach back for missing context
    "max_candidates": 80,      # cap before scoring; scoring sees the best 24
    "cut_window": 0.5,         # a shot cut this close to a boundary counts as one
    "context_gap": 3.0,        # context may be pulled in across a pause this short
}


def settings(cfg: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (cfg or {}).items():
        if not str(k).startswith("_"):
            out[k] = v
    return out


class Window(list):
    """A list of sentence dicts that also remembers what is wrong with it.

    A list subclass so every consumer of plain windows keeps working; the extra
    attributes ride along without touching the shared sentence dicts (which
    overlapping windows reuse, so per-sentence flags would collide).
    """
    shape: float = 0.0          # score adjustment for how cleanly it is framed
    start_flags: tuple = ()
    end_flags: tuple = ()
    expanded: int = 0           # lines pulled in to supply context
    motion: float = 0.0         # picture-activity bonus (set by make_highlights)


# ------------------------------------------------------------- text probes --
def _tokens(text: str) -> list[str]:
    return WORD.findall(str(text or "").lower())


def _first_word(text: str) -> str:
    toks = _tokens(text)
    return toks[0] if toks else ""


def ends_sentence(text: str) -> bool:
    return bool(TERMINAL.search(str(text or "")))


def is_question(text: str) -> bool:
    return bool(QUESTION_END.search(str(text or "")))


def start_problems(sents: list[dict], i: int) -> list[str]:
    """Reasons a clip opening on line `i` would not stand alone."""
    text = sents[i]["text"]
    flags: list[str] = []
    prev = sents[i - 1] if i > 0 else None
    first = _first_word(text)
    if prev is not None and not ends_sentence(prev["text"]):
        flags.append("continues_sentence")       # the line before never finished
    if first in CONNECTIVES:
        flags.append("opens_on_connective")
    if text[:1].islower():
        flags.append("starts_lowercase")
    if first in SHORT_REPLY and len(_tokens(text)) <= 3 and prev is not None:
        flags.append("bare_reply")               # "Yes." answering a missing question
    if first in REFERENCE_PRONOUNS:
        # a name later in the line does not say who "He" is: the reference points
        # at something before the clip, so it needs that context or a confirmation
        flags.append("unresolved_reference")
    return flags


# Flags that make an opening unusable on their own; the rest only cost points.
HARD_START = frozenset({"continues_sentence", "opens_on_connective",
                        "starts_lowercase", "bare_reply"})


def end_problems(sents: list[dict], j: int) -> list[str]:
    """Reasons a clip stopping after line `j` would feel cut off."""
    text = sents[j]["text"]
    flags: list[str] = []
    if not ends_sentence(text):
        flags.append("ends_mid_sentence")
    elif is_question(text):
        flags.append("ends_on_question")
    last = _tokens(text)[-1:] or [""]
    if last[0] in CONNECTIVES:
        flags.append("ends_on_connective")
    if j + 1 < len(sents):
        gap = sents[j + 1]["start"] - sents[j]["end"]
        nxt = sents[j + 1]["text"]
        if gap < 0.8 and (_first_word(nxt) in CONNECTIVES or nxt[:1].islower()):
            flags.append("thought_continues")
    return flags


HARD_END = frozenset({"ends_mid_sentence", "ends_on_connective", "thought_continues"})


# ------------------------------------------------------- boundary strength --
def cuts_from_curve(curve: list[tuple[float, float]], threshold: float = 0.35) -> list[float]:
    """Shot-change times from the motion curve highlight.motion_curve already builds.

    Each sample is the picture difference since the previous sample, so a value
    above `threshold` means a hard cut happened in the last sample interval.
    """
    return [t for t, v in curve if v > threshold]


def boundary_strengths(sents: list[dict], cuts: list[float] | None = None,
                       cut_window: float = 0.5) -> list[float]:
    """strength[i] = how much a new thought begins at line i (index 0 = run start).

    Evidence, all of it observable in the media:
      * the pause before the line (0.5 s of silence is worth a full point)
      * whether the previous line was a finished sentence (+1) or trailed off (-2)
      * a shot cut in the picture right at the boundary (+1.5)
      * the line being a connective / continuation / bare reply (penalties)
    A strength of ~2 or more is a place where a stranger could pick the story up.
    """
    n = len(sents)
    out = [0.0] * n
    ordered = sorted(cuts or [])
    for i in range(n):
        if i == 0:
            out[0] = 3.0                         # the start of a run always counts
            continue
        pause = max(0.0, sents[i]["start"] - sents[i - 1]["end"])
        b = min(2.0, pause / 0.5)
        b += 1.0 if ends_sentence(sents[i - 1]["text"]) else -2.0
        if ordered:
            lo, hi = sents[i - 1]["end"] - cut_window, sents[i]["start"] + cut_window
            if any(lo <= c <= hi for c in ordered):
                b += 1.5
        flags = start_problems(sents, i)
        if "opens_on_connective" in flags or "starts_lowercase" in flags:
            b -= 1.5
        if "bare_reply" in flags:
            b -= 1.0
        out[i] = round(b, 3)
    return out


def _end_strength(sents: list[dict], strengths: list[float], j: int) -> float:
    """How good a place line `j` is to stop: finished, and followed by a change."""
    s = 1.0 if ends_sentence(sents[j]["text"]) else -2.0
    if j + 1 < len(sents):
        s += strengths[j + 1]
    else:
        s += 2.0                                 # end of the run: nothing follows
    for f in end_problems(sents, j):
        s -= 2.0 if f in HARD_END else 0.75
    return s


# -------------------------------------------------------------- candidates --
def _pace(sents: list[dict]) -> float:
    words = sum(s["words"] for s in sents)
    dur = max(1.0, sents[-1]["end"] - sents[0]["start"]) if sents else 1.0
    return round(words / dur, 2)


def _best_end(run: list[dict], strengths: list[float], i: int,
              min_s: float, max_s: float) -> int | None:
    """Inclusive index of the best line to end on, or None if none is long enough."""
    best, best_score = None, -1e9
    for j in range(i, len(run)):
        span = run[j]["end"] - run[i]["start"]
        if span > max_s:
            break
        if span < min_s:
            continue
        sc = _end_strength(run, strengths, j)
        # prefer endings near the middle of the allowed range over a hair above
        # the minimum: a little extra room lets the thought finish
        sc += 0.15 * min(span - min_s, 12.0) / 12.0
        if sc > best_score:
            best, best_score = j, sc
    return best


def _expand_start(sents: list[dict], g: int, g_end: int, max_s: float,
                  max_back: int, context_gap: float) -> tuple[int, int]:
    """Reach back for context while the opening depends on earlier lines.

    Works on the whole transcript (`g` and `g_end` are transcript indices), so a
    scene that opens on "He drove away..." after a short pause can still borrow
    the line that says who. Returns (new_start, steps). Stops as soon as the
    opening stands alone, when the clip would outgrow `max_s`, when the earlier
    line is further away than `context_gap` (that would be dead air), or after
    `max_back` lines.
    """
    steps = 0
    while steps < max_back and g > 0:
        flags = set(start_problems(sents, g))
        if not (flags & HARD_START or "unresolved_reference" in flags):
            break
        if sents[g]["start"] - sents[g - 1]["end"] > context_gap:
            break
        if sents[g_end]["end"] - sents[g - 1]["start"] > max_s:
            break
        g -= 1
        steps += 1
    return g, steps


def shape_bonus(start_flags, end_flags, expanded: int,
                start_strength: float, end_strength: float) -> float:
    """Score adjustment for how cleanly a window is framed."""
    b = 0.0
    # a clip that opens/closes on a real scene-level break beats one that opens
    # on an ordinary sentence boundary: 0 at strength 1, up to +2 at 3 (run edge)
    b += max(0.0, min(2.0, start_strength - 1.0))
    b += max(0.0, min(2.0, end_strength - 1.0))
    b -= 2.0 * sum(1 for f in start_flags if f in HARD_START)
    b -= 0.75 * sum(1 for f in start_flags if f not in HARD_START)
    b -= 2.0 * sum(1 for f in end_flags if f in HARD_END)
    b -= 0.75 * sum(1 for f in end_flags if f not in HARD_END)
    b -= 0.25 * expanded                         # context costs a little length
    return round(b, 2)


def _fill_starts(run: list[dict], strengths: list[float], starts: list[int],
                 min_s: float, max_s: float) -> list[int]:
    """Make sure a long, evenly-paced run is not left with a single candidate.

    Where no boundary cleared the threshold across more than a clip's length,
    add the strongest boundary in that stretch. Better a modest start than none.
    """
    have = sorted(set(starts))
    out = list(have)
    for a, b in zip(have, have[1:] + [len(run)]):
        base = run[a]["start"]
        cur = a
        while cur < b:
            lo = next((k for k in range(cur + 1, b) if run[k]["start"] - base >= min_s), None)
            if lo is None:
                break
            pool = [k for k in range(lo, b) if run[k]["start"] - base <= max_s]
            if not pool:
                break
            best = max(pool, key=lambda k: strengths[k])
            if strengths[best] > 0:
                out.append(best)
            cur, base = best, run[best]["start"]
    return sorted(set(out))


def candidate_windows(sents: list[dict], min_seconds: float, max_seconds: float,
                      cfg: dict | None = None, max_gap: float | None = None,
                      cuts: list[float] | None = None
                      ) -> tuple[list[Window], float]:
    """Windows that begin on a thought and end on one. Same shape as find_windows.

    Windows may overlap (several starts can share an ending); make_highlights
    already drops candidates that overlap an earlier pick, so the best framed
    one wins instead of whichever tiled first.
    """
    from .highlight import SPEECH_GAP, speech_runs
    s = settings(cfg)
    pace_avg = _pace(sents)
    min_run = max(4.0, min(min_seconds * 0.75, 12.0))
    seen: set[tuple[int, int, int]] = set()
    found: list[tuple[float, Window]] = []
    # strengths over the WHOLE transcript, so a run's first line is judged
    # against what was actually said before it, not against nothing
    all_strengths = boundary_strengths(sents, cuts, float(s["cut_window"]))
    pos = {id(x): k for k, x in enumerate(sents)}

    for run_no, run in enumerate(speech_runs(sents, SPEECH_GAP if max_gap is None else max_gap)):
        if not run or run[-1]["end"] - run[0]["start"] < min_run:
            continue
        g0 = pos[id(run[0])]
        strengths = all_strengths[g0:g0 + len(run)]
        # the first line of a run is a boundary, unless it cannot open a clip
        # (a bare "Yes." or "And that is why...")
        if g0 and set(start_problems(sents, g0)) & HARD_START:
            strengths[0] = 1.0
        starts = [i for i in range(len(run))
                  if i == 0 or strengths[i] >= float(s["start_threshold"])]
        for i in _fill_starts(run, strengths, starts, min_seconds, max_seconds):
            j = _best_end(run, strengths, i, min_seconds, max_seconds)
            if j is None:
                # the tail of a run too short for the target length: keep it only
                # when it is still a usable clip (matches find_windows)
                tail = run[-1]["end"] - run[i]["start"]
                if tail >= min_run and tail <= max_seconds and i > 0:
                    j = len(run) - 1
                else:
                    continue
            g2, steps = _expand_start(sents, g0 + i, g0 + j, max_seconds,
                                      int(s["max_back_lines"]), float(s["context_gap"]))
            key = (run_no, g2, g0 + j)
            if key in seen:
                continue
            seen.add(key)
            w = Window(sents[g2:g0 + j + 1])
            w.start_flags = tuple(start_problems(sents, g2))
            w.end_flags = tuple(end_problems(sents, g0 + j))
            w.expanded = steps
            # strength of the change right after the last line (3.0 = end of run)
            end_b = strengths[j + 1] if j + 1 < len(run) else 3.0
            start_b = all_strengths[g2] if steps else strengths[i]
            w.shape = shape_bonus(w.start_flags, w.end_flags, steps, start_b, end_b)
            found.append((w.shape + start_b * 0.1, w))
    found.sort(key=lambda t: -t[0])
    cap = int(s["max_candidates"])
    return [w for _sc, w in found[:cap]], pace_avg


def describe(w) -> dict:
    """Small summary of a window's framing, for logs and the result row."""
    return {"start_flags": list(getattr(w, "start_flags", ())),
            "end_flags": list(getattr(w, "end_flags", ())),
            "context_lines": int(getattr(w, "expanded", 0)),
            "shape": float(getattr(w, "shape", 0.0))}
