"""Who pulls the trigger on a post — you, or the pipeline.

Both modes are reviewed; they differ in *who* does the reviewing:

  manual  a rendered clip waits in the queue until you tick ✅ on it in the
          dashboard and press "Post approved now". You see every clip before it
          goes public, which is the mode to run while an account is new.
  auto    the scheduled run publishes by itself, but every clip still has to
          pass the pre-publish quality gate first (duration, audio present and
          audible, not mostly black, not a near-duplicate of something already
          published, no blocked words in the title). A clip the gate blocks
          stays queued with the reason and a "Post anyway" override, so an
          automatic run is "reviewed by the gate", never unreviewed.

The one combination that would leave automatic publishing with no review at
all — `mode: auto` together with `quality.enabled: false` — is refused rather
than obeyed: the pass falls back to manual and says why, because publishing
unchecked clips is exactly what this module exists to prevent.

Legacy: before `post.mode` existed, `post.approve: true` meant manual. It is
still honoured when `mode` is absent, so an existing config.json keeps working.
"""
import math
import os
import time

from . import quality

MANUAL = "manual"
AUTO = "auto"
VALID = (MANUAL, AUTO)


def configured(cfg: dict | None) -> str:
    """The mode as written in config, before the safety fallback below."""
    post = (cfg or {}).get("post") or {}
    raw = post.get("mode")
    if isinstance(raw, str) and raw.strip().lower() in VALID:
        return raw.strip().lower()
    # legacy switch: approve:true meant "hold everything until I say so"
    return MANUAL if post.get("approve") else AUTO


def gate_off_fallback(cfg: dict | None) -> bool:
    """True when automatic mode was asked for but the gate that reviews it is off."""
    return configured(cfg) == AUTO and not bool(
        quality.settings(cfg).get("enabled", True))


def effective(cfg: dict | None) -> str:
    """The mode the next posting pass will actually use."""
    return MANUAL if gate_off_fallback(cfg) else configured(cfg)


def automatic(cfg: dict | None) -> bool:
    return effective(cfg) == AUTO


def requires_approval(cfg: dict | None) -> bool:
    """Does a clip need your ✅ before it may publish?"""
    return not automatic(cfg)


def summary(cfg: dict | None) -> str:
    """One line for logs and the dashboard."""
    if gate_off_fallback(cfg):
        return ("manual — post.mode is auto but the quality gate is off, so "
                "automatic publishing is held for your ✓")
    if effective(cfg) == MANUAL:
        return "manual — nothing posts until you hit ✅ on a clip in the dashboard"
    if review_window_seconds(cfg) > 0:
        return (f"automatic, with a {review_window_seconds(cfg) / 60:g} min review "
                "window — clips post themselves unless you veto them first")
    return "automatic — the pipeline posts, and the quality gate reviews every clip first"


# ------------------------------------------------------- optional review window ---
def review_window_seconds(cfg: dict | None) -> float:
    """How long a fresh clip is held for you to veto it, in automatic mode.

    `post.review_minutes` (default 30) is the whole control: with a window the
    clip waits that long before it may publish, so you can look at it and either
    ✅ it (post now) or delete it (skip). With `review_minutes: 0` there is no
    window at all - the clip goes out as soon as the gate passes it. In manual
    mode every clip waits for your ✅ anyway, so the window is meaningless there.
    """
    if not automatic(cfg):
        return 0.0
    post = (cfg or {}).get("post") or {}
    try:
        minutes = float(post.get("review_minutes", 30) or 0)
    except (TypeError, ValueError):
        minutes = 30.0
    return max(0.0, minutes) * 60.0


def render_age_seconds(item: dict, now: float | None = None) -> float:
    """How long ago this clip was rendered (falls back to the file's mtime).

    Unknown age counts as old, so a clip whose timestamp was never recorded can
    never be stuck in a window that would hold it forever.
    """
    now = time.time() if now is None else now
    stamp = item.get("edited_at")
    if isinstance(stamp, (int, float)) and stamp > 0:
        return max(0.0, now - float(stamp))
    path = item.get("edited")
    if path:
        try:
            return max(0.0, now - os.path.getmtime(path))
        except OSError:
            pass
    return float("inf")


def review_left(cfg: dict | None, item: dict, now: float | None = None) -> float:
    """Seconds left before this clip may publish on its own (0 = it may go now).

    A clip you ticked ✅ is released immediately — that is how you cut the
    window short.
    """
    window = review_window_seconds(cfg)
    if not window or item.get("approved"):
        return 0.0
    return max(0.0, window - render_age_seconds(item, now))


def review_minutes_left(cfg: dict | None, item: dict,
                        now: float | None = None) -> int:
    """Whole minutes left in the review window, rounded up.

    Rounding up matters at the dashboard's granularity: a clip with 20 seconds
    left is still held, so reporting ``0`` would hide both its countdown and
    the button that releases it early.
    """
    left = review_left(cfg, item, now)
    return max(1, math.ceil(left / 60.0)) if left > 0 else 0
