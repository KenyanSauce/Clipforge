"""Hook learning loop: ranking, weights, and that winners actually get picked."""
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from clipforge import hook as H
from clipforge import learn
from clipforge.state import State

GOOD = "This is why nobody talks about {about}…"
MEH = "Watch this twice — you'll catch more…"
NEW = "That should not be possible…"


def _stamp(days_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_ago * 86400))


def _clip(st: State, key: str, template: str, views: int | None = None,
          likes: int = 0, days_ago: float = 1.0) -> None:
    st.d[key] = {
        "edited": f"/tmp/{key}.mp4",
        "title": key,
        "hook": template.replace("{about}", "this clip"),
        "hook_template": template,
        "posted": {"tiktok": True},
        "posted_at": {"tiktok": _stamp(days_ago)},
        "metrics": {"tiktok": {"views": views, "likes": likes}} if views is not None else {},
    }


class HookReportTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.st = State(self.dir / "state.json")
        for i in range(3):
            _clip(self.st, f"good{i}", GOOD, views=50000)
            _clip(self.st, f"meh{i}", MEH, views=200)
        _clip(self.st, "new1", NEW)          # posted, no metrics yet

    def test_hooks_are_ranked_by_views_per_day(self):
        rows = learn.hook_report(self.st)
        self.assertEqual([r["template"] for r in rows[:2]], [GOOD, MEH])
        self.assertEqual(rows[0]["posts"], 3)
        self.assertEqual(rows[0]["measured"], 3)
        self.assertGreater(rows[0]["per_day"], rows[1]["per_day"])

    def test_unmeasured_hook_still_reported(self):
        rows = {r["template"]: r for r in learn.hook_report(self.st)}
        self.assertEqual(rows[NEW]["posts"], 1)
        self.assertEqual(rows[NEW]["measured"], 0)

    def test_weights_reward_the_winner(self):
        w = learn.hook_weights(self.st)
        self.assertGreater(w[GOOD], 1.5, "the best hook must be weighted up")
        self.assertLess(w[MEH], 1.0, "the weakest measured hook is weighted down")
        self.assertNotIn(NEW, w, "hooks without data stay neutral (weight 1.0)")

    def test_weights_are_bounded_with_three_measurements(self):
        st = State(Path(tempfile.mkdtemp()) / "state.json")
        for i in range(2):
            _clip(st, f"top{i}", GOOD, views=90000)
            _clip(st, f"mid{i}", MEH, views=900)
            _clip(st, f"low{i}", NEW, views=90)
        w = learn.hook_weights(st)
        self.assertEqual(w[GOOD], 3.0, "a runaway winner is capped at 3x")
        self.assertEqual(w[NEW], 0.4, "a loser never drops to zero influence")

    def test_no_weights_without_enough_evidence(self):
        one = State(Path(tempfile.mkdtemp()) / "state.json")
        _clip(one, "a", GOOD, views=1000)
        self.assertEqual(learn.hook_weights(one), {})

    def test_summary_flags_when_learning(self):
        s = learn.summary(self.st)
        self.assertTrue(s["learning"])
        self.assertEqual(s["samples"], 6)
        self.assertEqual(len(s["hooks"]), 3)

    def test_empty_state_is_safe(self):
        empty = State(Path(tempfile.mkdtemp()) / "state.json")
        self.assertEqual(learn.hook_report(empty), [])
        self.assertEqual(learn.hook_weights(empty), {})
        self.assertFalse(learn.summary(empty)["learning"])


class PerformanceBriefTests(unittest.TestCase):
    def test_no_brief_without_enough_measured_posts(self):
        st = State(Path(tempfile.mkdtemp()) / "state.json")
        _clip(st, "one", GOOD, views=5000)
        self.assertIsNone(learn.performance_brief(st, min_measured=3))

    def test_brief_names_the_sources_and_genres_with_evidence(self):
        st = State(Path(tempfile.mkdtemp()) / "state.json")
        for i in range(2):
            _clip(st, f"a{i}", GOOD, views=50000)
            st.d[f"a{i}"]["source_name"] = "Library A"
            st.d[f"a{i}"]["genre"] = "sitcom"
            _clip(st, f"b{i}", MEH, views=100)
            st.d[f"b{i}"]["source_name"] = "Library B"
            st.d[f"b{i}"]["genre"] = "news"
        brief = learn.performance_brief(st)
        self.assertIn("Library A", brief)
        self.assertIn("best genres", brief)
        self.assertLess(len(brief), 700)


class WeightedPickTests(unittest.TestCase):
    def test_weights_bias_selection_but_never_block_a_line(self):
        picks = Counter()
        for _ in range(400):
            picks[H.make_hook([MEH, NEW], title="", weights={MEH: 3.0, NEW: 0.4})] += 1
        self.assertGreater(picks[MEH], picks[NEW] * 3, f"winner should dominate: {picks}")
        self.assertGreater(picks[NEW], 0, "the weaker line must still get airtime (exploration)")

    def test_hook_records_which_template_was_used(self):
        rec: dict = {}
        text = H.make_hook([GOOD, MEH], title="IShowSpeed", record=rec)
        self.assertEqual(rec["text"], text)
        self.assertIn(rec["template"], (GOOD, MEH))

    def test_no_weights_keeps_the_old_behaviour(self):
        seen = {H.make_hook([MEH, NEW], title="") for _ in range(60)}
        self.assertEqual(seen, {MEH, NEW})

    def test_subject_is_matched_as_a_whole_word(self):
        # "AI" must not make every line containing "wait"/"said" count as named
        rec: dict = {}
        H.make_hook([MEH, NEW, GOOD], title="AI", record=rec)
        self.assertIn(rec["template"], (MEH, NEW, GOOD))


if __name__ == "__main__":
    unittest.main()
