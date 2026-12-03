"""Publishing mode: manual (you ✓ each clip) vs auto (the gate ✓s each clip)."""
import os
import tempfile
import time
import unittest
from pathlib import Path

import main as M
from clipforge import accounts, publishing
from clipforge.state import State


def cfg(quality: bool = True, **post):
    return {"post": dict(post), "quality": {"enabled": quality}}


class ModeResolutionTests(unittest.TestCase):
    def test_explicit_mode_wins(self):
        self.assertEqual(publishing.effective(cfg(mode="manual")), "manual")
        self.assertEqual(publishing.effective(cfg(mode="auto")), "auto")

    def test_mode_is_case_and_space_insensitive(self):
        self.assertEqual(publishing.configured(cfg(mode="  MANUAL ")), "manual")

    def test_legacy_approve_switch_still_works(self):
        """An existing config.json with post.approve keeps its old meaning."""
        self.assertEqual(publishing.effective(cfg(approve=True)), "manual")
        self.assertEqual(publishing.effective(cfg(approve=False)), "auto")

    def test_mode_beats_a_stale_approve_key(self):
        self.assertEqual(publishing.effective(cfg(mode="auto", approve=True)), "auto")
        self.assertEqual(publishing.effective(cfg(mode="manual", approve=False)), "manual")

    def test_no_settings_at_all_is_the_historical_behaviour(self):
        self.assertEqual(publishing.effective({}), "auto")

    def test_unreadable_mode_falls_back_instead_of_crashing(self):
        self.assertEqual(publishing.effective(cfg(mode=17)), "auto")
        self.assertEqual(publishing.effective(cfg(mode="sometimes")), "auto")


class ReviewGuaranteeTests(unittest.TestCase):
    def test_manual_always_needs_approval(self):
        for gate in (True, False):
            c = cfg(quality=gate, mode="manual")
            self.assertTrue(publishing.requires_approval(c))
            self.assertFalse(publishing.automatic(c))

    def test_auto_with_the_gate_on_publishes_after_its_review(self):
        c = cfg(quality=True, mode="auto")
        self.assertTrue(publishing.automatic(c))
        self.assertFalse(publishing.requires_approval(c))
        self.assertFalse(publishing.gate_off_fallback(c))

    def test_auto_with_the_gate_off_is_refused(self):
        """No review at all is the one combination automatic mode may not run in."""
        c = cfg(quality=False, mode="auto")
        self.assertTrue(publishing.gate_off_fallback(c))
        self.assertEqual(publishing.effective(c), "manual")
        self.assertTrue(publishing.requires_approval(c))
        self.assertFalse(publishing.automatic(c))

    def test_gate_fallback_does_not_apply_to_manual_mode(self):
        self.assertFalse(publishing.gate_off_fallback(cfg(quality=False, mode="manual")))

    def test_summary_explains_the_fallback(self):
        self.assertIn("quality gate is off",
                      publishing.summary(cfg(quality=False, mode="auto")))
        self.assertIn("automatic", publishing.summary(cfg(quality=True, mode="auto")))
        self.assertIn("manual", publishing.summary(cfg(quality=True, mode="manual")))


class ReviewWindowTests(unittest.TestCase):
    """The optional "look at it before it posts" window in automatic mode."""

    def test_no_window_in_manual_mode(self):
        self.assertEqual(publishing.review_window_seconds(cfg(mode="manual",
                                                              review_minutes=30)), 0.0)

    def test_window_defaults_to_thirty_minutes(self):
        self.assertEqual(publishing.review_window_seconds(cfg(mode="auto")), 1800.0)

    def test_zero_minutes_means_post_without_review(self):
        c = cfg(mode="auto", review_minutes=0)
        self.assertEqual(publishing.review_window_seconds(c), 0.0)
        self.assertEqual(publishing.review_left(c, {"edited_at": time.time()}), 0.0)

    def test_fresh_clip_is_inside_the_window(self):
        c = cfg(mode="auto", review_minutes=30)
        left = publishing.review_left(c, {"edited_at": time.time() - 60})
        self.assertGreater(left, 1500)

    def test_window_expires(self):
        c = cfg(mode="auto", review_minutes=30)
        self.assertEqual(publishing.review_left(c, {"edited_at": time.time() - 31 * 60}), 0.0)

    def test_minutes_left_rounds_up_so_a_held_clip_never_shows_zero(self):
        c = cfg(mode="auto", review_minutes=30)
        item = {"edited_at": time.time() - (30 * 60 - 20)}  # 20 s left
        self.assertEqual(publishing.review_minutes_left(c, item), 1)
        self.assertEqual(publishing.review_minutes_left(
            c, {"edited_at": time.time() - 31 * 60}), 0)

    def test_a_tick_releases_it_early(self):
        c = cfg(mode="auto", review_minutes=30)
        item = {"edited_at": time.time(), "approved": True}
        self.assertEqual(publishing.review_left(c, item), 0.0)

    def test_age_falls_back_to_the_file(self):
        import tempfile
        c = cfg(mode="auto", review_minutes=30)
        d = tempfile.mkdtemp()
        f = Path(d) / "c.mp4"
        f.write_bytes(b"x")
        old = time.time() - 3600
        os.utime(f, (old, old))
        self.assertEqual(publishing.review_left(c, {"edited": str(f)}), 0.0)

    def test_unknown_age_is_never_stuck(self):
        c = cfg(mode="auto", review_minutes=30)
        self.assertEqual(publishing.review_left(c, {"edited": "/nope/missing.mp4"}), 0.0)


class Recorder:
    """Fake poster that records what would have been published."""

    def __init__(self):
        self.calls: list[str] = []

    def post(self, path, caption="", account=None):
        self.calls.append(Path(path).name)
        return f"ok(id-{Path(path).stem})"


class PostingPassTests(unittest.TestCase):
    """The posting pass itself must obey the mode — not just the dashboard."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self._env = {k: os.environ.get(k) for k in
                     ("CLIPFORGE_ACCOUNTS_FILE", "CLIPFORGE_CREDS_FILE", "TIKTOK_ACCESS_TOKEN")}
        os.environ["CLIPFORGE_ACCOUNTS_FILE"] = str(self.dir / "accounts.json")
        os.environ["CLIPFORGE_CREDS_FILE"] = str(self.dir / "credentials.json")
        os.environ.pop("TIKTOK_ACCESS_TOKEN", None)
        self.cfg = {
            "_paths": {"data": self.dir, "state": self.dir / "state.json",
                       "out": self.dir / "out"},
            "post": {"mode": "manual", "max_per_day": 0, "spacing_minutes": 0,
                     "max_per_run": 0, "tiktok": {"enabled": True, "max_per_day": 2}},
            "caption": {"enabled": True},
        }
        self.st = State(self.cfg["_paths"]["state"])
        self.rec = Recorder()
        self._old = M.POSTERS.get("tiktok")
        M.POSTERS["tiktok"] = self.rec
        rec = accounts.add("tiktok", "Main")
        accounts.set_creds("tiktok", rec["id"], {"TIKTOK_ACCESS_TOKEN": "tok-main"})
        self._clip("clip1")

    def tearDown(self):
        if self._old is not None:
            M.POSTERS["tiktok"] = self._old
        else:
            M.POSTERS.pop("tiktok", None)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _clip(self, key: str) -> None:
        self.st.d[key] = {"edited": f"{key}.mp4", "title": key,
                          "posted": {}, "posted_at": {}}
        self.st._save()

    def test_manual_mode_holds_an_unapproved_clip(self):
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [], "manual mode published without a ✓")
        self.assertFalse(self.st.d["clip1"]["posted"].get("tiktok"))

    def test_manual_mode_publishes_after_the_tick(self):
        self.st.set_approved("clip1", True)
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, ["clip1.mp4"])

    def test_auto_mode_publishes_reviewed_clips(self):
        self.cfg["post"]["mode"] = "auto"
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, ["clip1.mp4"])

    def test_auto_mode_without_the_gate_falls_back_to_manual(self):
        self.cfg["post"]["mode"] = "auto"
        self.cfg["quality"] = {"enabled": False}
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [],
                         "auto mode published with no gate and no ✓ — nothing reviewed it")

    def test_auto_review_window_holds_a_fresh_clip(self):
        self.cfg["post"].update(mode="auto", review_minutes=30)
        self.st.d["clip1"]["edited_at"] = int(time.time())
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, [], "a clip inside its review window posted itself")

    def test_auto_review_window_releases_an_old_clip(self):
        self.cfg["post"].update(mode="auto", review_minutes=30)
        self.st.d["clip1"]["edited_at"] = int(time.time()) - 31 * 60
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, ["clip1.mp4"])

    def test_ticking_releases_a_clip_inside_its_window(self):
        self.cfg["post"].update(mode="auto", review_minutes=30)
        self.st.d["clip1"]["edited_at"] = int(time.time())
        self.st.set_approved("clip1", True)
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, ["clip1.mp4"])

    def test_zero_review_minutes_posts_without_the_window(self):
        self.cfg["post"].update(mode="auto", review_minutes=0)
        self.st.d["clip1"]["edited_at"] = int(time.time())
        M._post_batch(self.cfg, self.st, ["tiktok"], pacing=False)
        self.assertEqual(self.rec.calls, ["clip1.mp4"])


class PublishTitleTests(unittest.TestCase):
    """The public title: no archive paths, no .mp4, highlights numbered."""

    def test_source_paths_and_extensions_never_reach_the_title(self):
        item = {"title": "Dragnet/Season 4/Dragnet (1951) - S04E02 - The Big Fraud.mp4"}
        self.assertEqual(M._publish_title(item, "yt:Dragnet1951"),
                         "Dragnet (1951) - S04E02 - The Big Fraud")

    def test_highlights_of_one_episode_get_different_titles(self):
        item = {"title": "Dragnet/Season 4/Dragnet (1951) - S04E02.mp4"}
        self.assertEqual(M._publish_title(item, "yt:x#hl01"),
                         "Dragnet (1951) - S04E02 — part 1")
        self.assertEqual(M._publish_title(item, "yt:x#hl02"),
                         "Dragnet (1951) - S04E02 — part 2")
        # a re-clip key carries a timestamp: the part is still the last two digits
        self.assertEqual(M._publish_title(item, "yt:x#hl12374403"),
                         "Dragnet (1951) - S04E02 — part 3")

    def test_a_titleless_clip_falls_back_to_its_file_name(self):
        self.assertEqual(M._publish_title({"title": "", "edited": "/tmp/my_clip.mp4"}, "x"),
                         "my clip")


if __name__ == "__main__":
    unittest.main()
