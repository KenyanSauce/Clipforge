"""Clips that make sense: exact sentence timing, thought-aware windows, the
viewer's verdict, and the selection loop that ties them together."""
import json
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import highlight as H  # noqa: E402
from clipforge import judge, scoring, understand as U  # noqa: E402


def sent(text, start, end):
    return {"text": text, "start": start, "end": end, "words": len(text.split()),
            "dur": end - start, "wts": []}


def words_for(text, t0, per=0.35, gap=0.05):
    out, t = [], t0
    for w in text.split():
        out.append(NS(word=" " + w, start=t, end=t + per))
        t += per + gap
    return out, t


# --------------------------------------------------------------- timing -----
class SentenceTimingTests(unittest.TestCase):
    def seg(self, text, t0=10.0):
        ws, t_end = words_for(text, t0)
        return NS(text=text, start=t0, end=t_end, words=ws)

    def test_each_sentence_starts_at_its_own_first_word(self):
        # "Yes." is one word; the old equal split gave it half the segment
        s = H.split_sentences([self.seg("Yes. I was standing right there when it happened.")])
        self.assertEqual(len(s), 2)
        self.assertAlmostEqual(s[1]["wts"][0][1], 10.40, places=2)   # first word of line 2
        self.assertLessEqual(abs(s[1]["start"] - 10.40), 0.05)
        self.assertEqual(s[1]["wts"][0][0], "I")

    def test_words_belong_to_the_sentence_they_were_spoken_in(self):
        s = H.split_sentences([self.seg("No. We should go now.")])
        self.assertEqual([w[0] for w in s[0]["wts"]], ["No."])
        self.assertEqual([w[0] for w in s[1]["wts"]], ["We", "should", "go", "now."])

    def test_sentences_never_overlap(self):
        s = H.split_sentences([self.seg("One. Two words. Three more words here.")])
        for a, b in zip(s, s[1:]):
            self.assertLessEqual(a["end"], b["start"] + 1e-6)

    def test_without_word_times_the_span_is_shared_by_length_not_equally(self):
        seg = NS(text="Yes. " + "word " * 9 + "end.", start=0.0, end=11.0, words=[])
        s = H.split_sentences([seg])
        self.assertLess(s[0]["end"], 2.0)       # one word of eleven, not half the span
        self.assertAlmostEqual(s[-1]["end"], 11.0)

    def test_mismatched_token_counts_still_assign_every_word(self):
        ws, t_end = words_for("a b c d e f", 0.0)
        pieces = ["a b.", "c d e f."]
        got = H._assign_words(pieces[:1] + ["c d e f g h i."], ws)   # counts disagree
        self.assertEqual(sum(len(g) for g in got), len(ws))

    def test_the_transcript_cache_is_invalidated(self):
        self.assertGreaterEqual(H.ASR_CACHE_VERSION, 2)


# ---------------------------------------------------------------- flags -----
class FlagTests(unittest.TestCase):
    def lines(self, *texts):
        return [sent(t, i * 3.0, i * 3.0 + 2.5) for i, t in enumerate(texts)]

    def test_connective_opening(self):
        s = self.lines("He left early.", "And that is why nobody saw him.")
        self.assertIn("opens_on_connective", U.start_problems(s, 1))

    def test_bare_reply_needs_the_question(self):
        s = self.lines("Did you see anyone?", "Yes.")
        self.assertIn("bare_reply", U.start_problems(s, 1))

    def test_pronoun_subject_is_unresolved_even_when_a_name_follows(self):
        s = self.lines("The case closed.", "He told Marcus Bell to wait.")
        self.assertIn("unresolved_reference", U.start_problems(s, 1))

    def test_a_clean_opening_has_no_flags(self):
        s = self.lines("It was quiet.", "Detective Friday walks into the warehouse.")
        self.assertEqual(U.start_problems(s, 1), [])

    def test_previous_line_unfinished_means_continuation(self):
        s = self.lines("and then he said", "that he would not come back.")
        self.assertIn("continues_sentence", U.start_problems(s, 1))

    def test_ending_mid_sentence_and_on_a_question(self):
        s = self.lines("He opened the door and", "Who was there?")
        self.assertIn("ends_mid_sentence", U.end_problems(s, 0))
        self.assertIn("ends_on_question", U.end_problems(s, 1))

    def test_an_ending_that_the_next_line_continues(self):
        s = [sent("He stopped.", 0, 2), sent("But then he turned.", 2.3, 4)]
        self.assertIn("thought_continues", U.end_problems(s, 0))


# ------------------------------------------------------------ boundaries ----
class BoundaryTests(unittest.TestCase):
    def test_a_pause_after_a_finished_sentence_is_a_boundary(self):
        s = [sent("First thing.", 0, 2), sent("Second thing.", 2.2, 4),
             sent("Third thing.", 5.2, 7)]
        b = U.boundary_strengths(s)
        self.assertGreater(b[2], b[1])
        self.assertGreaterEqual(b[2], 2.0)

    def test_a_shot_cut_at_the_boundary_adds_strength(self):
        s = [sent("First thing.", 0, 2), sent("Second thing.", 2.2, 4)]
        plain = U.boundary_strengths(s)[1]
        with_cut = U.boundary_strengths(s, cuts=[2.1])[1]
        self.assertAlmostEqual(with_cut - plain, 1.5)

    def test_a_far_away_cut_does_nothing(self):
        s = [sent("First thing.", 0, 2), sent("Second thing.", 2.2, 4)]
        self.assertEqual(U.boundary_strengths(s, cuts=[30.0]), U.boundary_strengths(s))

    def test_trailing_off_is_not_a_place_to_start(self):
        s = [sent("and then he said", 0, 2), sent("goodbye to everyone.", 2.3, 4)]
        self.assertLess(U.boundary_strengths(s)[1], 1.0)

    def test_cuts_come_from_curve_spikes(self):
        curve = [(0.25, 0.01), (0.5, 0.9), (0.75, 0.02), (1.0, 0.4)]
        self.assertEqual(U.cuts_from_curve(curve, 0.35), [0.5, 1.0])


# ------------------------------------------------------------ candidates ----
def scene(prefix, n, t0, gap=0.3, dur=2.4):
    out, t = [], t0
    for k in range(n):
        out.append(sent(f"{prefix} line number {k} is about the {prefix} case.", t, t + dur))
        t += dur + gap
    return out, t


class CandidateTests(unittest.TestCase):
    def two_scenes(self):
        a, t = scene("Alpha", 12, 0.0)
        b, _ = scene("Beta", 12, t + 2.0)
        return a + b

    def test_windows_respect_length_bounds(self):
        wins, _ = U.candidate_windows(self.two_scenes(), 20, 40)
        self.assertTrue(wins)
        for w in wins:
            self.assertGreaterEqual(w[-1]["end"] - w[0]["start"], 20 - 1e-6)
            self.assertLessEqual(w[-1]["end"] - w[0]["start"], 40 + 1e-6)

    def test_windows_stay_inside_one_speech_run(self):
        s = self.two_scenes()
        for w in U.candidate_windows(s, 20, 40)[0]:
            for a, b in zip(w, w[1:]):
                self.assertLessEqual(b["start"] - a["end"], H.SPEECH_GAP + 1e-6)

    def test_a_whole_scene_outranks_a_slice_of_one(self):
        wins, _ = U.candidate_windows(self.two_scenes(), 20, 40)
        best = wins[0]
        self.assertTrue(best[0]["text"].startswith(("Alpha line number 0", "Beta line number 0")))

    def test_windows_end_on_finished_sentences(self):
        for w in U.candidate_windows(self.two_scenes(), 20, 40)[0]:
            self.assertTrue(U.ends_sentence(w[-1]["text"]))

    def test_an_opening_that_depends_on_the_previous_line_pulls_context_in(self):
        a = [sent("The bank on Main Street was robbed on Tuesday.", 0.0, 2.5),
             sent("Forty thousand dollars were taken.", 2.8, 5.0),
             sent("He drove away in a grey sedan.", 5.3, 7.5),       # "He" = who?
             sent("Nobody saw the plate number.", 7.8, 10.0),
             sent("Police are asking for witnesses.", 10.3, 12.5),
             sent("Anyone with information should call.", 12.8, 15.0)]
        # a pause before line 2 makes it a tempting start
        for s in a[2:]:
            s["start"] += 1.0
            s["end"] += 1.0
        wins, _ = U.candidate_windows(a, 8, 20)
        starts = {w[0]["text"] for w in wins}
        self.assertNotIn("He drove away in a grey sedan.", starts)
        self.assertTrue(any(w.expanded for w in wins) or "The bank on Main Street was robbed on Tuesday." in starts)

    def test_expansion_never_breaks_the_maximum_length(self):
        s = [sent("Setup that matters a lot.", 0, 3)]
        s += [sent("He did the thing.", 3.1, 20)]
        s += [sent("Then it ended well.", 20.1, 40)]
        for w in U.candidate_windows(s, 15, 40)[0]:
            self.assertLessEqual(w[-1]["end"] - w[0]["start"], 40 + 1e-6)

    def test_an_evenly_paced_long_run_still_gets_several_candidates(self):
        s, _ = scene("Gamma", 60, 0.0, gap=0.3)            # ~160 s, no real pauses
        wins, _ = U.candidate_windows(s, 20, 40)
        self.assertGreater(len({w[0]["start"] for w in wins}), 2)

    def test_flat_input_yields_no_windows_rather_than_crashing(self):
        self.assertEqual(U.candidate_windows([], 20, 40)[0], [])
        self.assertEqual(U.candidate_windows([sent("Hi.", 0, 1)], 20, 40)[0], [])

    def test_describe_reports_the_framing(self):
        wins, _ = U.candidate_windows(self.two_scenes(), 20, 40)
        d = U.describe(wins[0])
        self.assertEqual(set(d), {"start_flags", "end_flags", "context_lines", "shape"})
        self.assertEqual(U.describe([sent("x.", 0, 1)])["shape"], 0.0)


# ----------------------------------------------------------------- judge ----
GOOD = '{"understandable":true,"score":8,"first":1,"last":4,"missing":""}'


class JudgeParseTests(unittest.TestCase):
    def test_a_valid_verdict(self):
        v = judge.parse_verdict(GOOD, 4)
        self.assertEqual((v["understandable"], v["score"], v["first"], v["last"]),
                         (True, 8.0, 0, 3))

    def test_fenced_and_chatty_answers_parse(self):
        v = judge.parse_verdict("Sure!\n```json\n" + GOOD + "\n```", 4)
        self.assertIsNotNone(v)

    def test_string_booleans(self):
        v = judge.parse_verdict('{"understandable":"no","score":2,"first":1,"last":4}', 4)
        self.assertFalse(v["understandable"])

    def test_an_out_of_range_span_is_ignored_not_fatal(self):
        v = judge.parse_verdict('{"understandable":true,"score":6,"first":9,"last":2}', 4)
        self.assertEqual((v["first"], v["last"]), (0, 3))

    def test_garbage_is_rejected(self):
        for bad in ("", "no json", "{}", '{"understandable":true}',
                    '{"understandable":true,"score":99}', "[1,2]"):
            self.assertIsNone(judge.parse_verdict(bad, 4), bad)

    def test_accept_rules(self):
        self.assertTrue(judge.accept(None, 4)[0])                        # fails open
        self.assertTrue(judge.accept({"understandable": True, "score": 6}, 4)[0])
        ok, why = judge.accept({"understandable": False, "score": 9,
                                "missing": "who 'he' is"}, 4)
        self.assertFalse(ok)
        self.assertIn("who 'he' is", why)
        self.assertFalse(judge.accept({"understandable": True, "score": 3}, 4)[0])


class JudgeReviewTests(unittest.TestCase):
    CFG = {"enabled": True, "base_url": "http://127.0.0.1:11434/v1", "model": "m"}

    def body(self, text):
        return {"choices": [{"message": {"content": text}}]}

    def test_review_sends_the_whole_clip_and_its_context(self):
        seen = {}

        def post(url, payload, headers, timeout=0):
            seen["prompt"] = payload["messages"][1]["content"]
            return self.body(GOOD)

        lines = [f"Line {i} " + "word " * 80 for i in range(4)]   # far over 600 chars
        with mock.patch.object(scoring, "_post", post):
            v = judge.review(self.CFG, lines, before=["Earlier talk."], after=["Later talk."])
        self.assertTrue(v["understandable"])
        self.assertIn("Line 3", seen["prompt"])                     # nothing truncated
        self.assertIn("[before] Earlier talk.", seen["prompt"])
        self.assertIn("[after] Later talk.", seen["prompt"])

    def test_a_network_failure_returns_none(self):
        with mock.patch.object(scoring, "_post", side_effect=OSError("down")):
            self.assertIsNone(judge.review(self.CFG, ["a b c.", "d e f."]))

    def test_an_unreadable_answer_returns_none(self):
        with mock.patch.object(scoring, "_post", return_value=self.body("I think it is fine")):
            self.assertIsNone(judge.review(self.CFG, ["a b c.", "d e f."]))

    def test_switched_off_makes_no_call(self):
        cfg = {**self.CFG, "judge": {"enabled": False}}
        with mock.patch.object(scoring, "_post") as post:
            self.assertIsNone(judge.review(cfg, ["a b c.", "d e f."]))
        post.assert_not_called()

    def test_the_answer_is_cached(self):
        with tempfile.TemporaryDirectory() as d:
            cache = str(Path(d) / "c.json")
            with mock.patch.object(scoring, "_post", return_value=self.body(GOOD)) as post:
                judge.review(self.CFG, ["a b c.", "d e f."], cache_path=cache)
                again = judge.review(self.CFG, ["a b c.", "d e f."], cache_path=cache)
            self.assertEqual(post.call_count, 1)
            self.assertTrue(again["cached"])


# ---------------------------------------------------- small helpers ---------
class HelperTests(unittest.TestCase):
    def test_ai_may_trim_the_end_but_not_lift_lines_from_the_middle(self):
        s = [sent("one", 0, 20), sent("two", 20, 40), sent("three", 40, 60),
             sent("four", 60, 80)]
        got = H.ai_keep_sentences(s, [0, 2, 3], 50, contiguous=True)
        self.assertEqual([x["text"] for x in got], ["one", "two", "three", "four"])
        got = H.ai_keep_sentences(s, [0, 1, 2], 50, contiguous=True)
        self.assertEqual([x["text"] for x in got], ["one", "two", "three"])

    def test_default_ai_keep_behaviour_is_unchanged(self):
        s = [sent("one", 0, 20), sent("two", 20, 40), sent("three", 40, 60)]
        self.assertEqual([x["text"] for x in H.ai_keep_sentences(s, [0, 2], 50)],
                         ["one", "three"])

    def test_the_ranker_sees_a_clips_opening_and_its_ending(self):
        text = "START " + "middle " * 300 + "THE PAYOFF."
        view = scoring._preview(text)
        self.assertLessEqual(len(view), scoring.MAX_CHARS + 1)
        self.assertTrue(view.startswith("START"))
        self.assertTrue(view.endswith("THE PAYOFF."))
        self.assertEqual(scoring._preview("short"), "short")


@unittest.skipUnless(subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0,
                     "ffmpeg not installed")
class VoiceoverDuckingTests(unittest.TestCase):
    """The hook voiceover used to play at full level over the dialogue, so the
    viewer heard two voices at once. The dialogue is a 300 Hz tone and the
    voiceover a 1200 Hz tone, so a band-pass isolates the dialogue's level."""

    def dialogue_db(self, path, t0, dur):
        import re
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-ss", str(t0), "-t", str(dur), "-i", path, "-af",
             "bandpass=f=300:width_type=h:w=120,volumedetect", "-vn", "-f", "null", "-"],
            capture_output=True, text=True)
        return float(re.search(r"mean_volume:\s*(-?[0-9.]+) dB", r.stderr).group(1))

    def render(self, d, with_vo):
        src, vo = d / "src.mp4", d / "vo.mp3"
        if not src.exists():
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=640x360:rate=25:duration=8", "-f", "lavfi", "-i",
                            "sine=frequency=300:duration=8", "-shortest", str(src)], check=True)
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "sine=frequency=1200:duration=2", str(vo)], check=True)
        out = d / ("with.mp4" if with_vo else "without.mp4")
        ok, err = H.cut_clip(str(src), 0.0, 8.0, "caption", str(out),
                             vo_path=str(vo) if with_vo else None,
                             sfx={"enabled": False}, kinetic={"punch_zoom": False})
        if not ok and ("font" in err.lower() or "drawtext" in err.lower()):
            self.skipTest("this ffmpeg has no usable font for drawtext")
        self.assertTrue(ok, err)
        return str(out)

    def test_dialogue_dips_while_the_voice_speaks_and_recovers_after(self):
        with tempfile.TemporaryDirectory() as d:
            out = self.render(Path(d), True)
            during = self.dialogue_db(out, 0.6, 1.5)     # voice runs 0.35 s - 2.35 s
            after = self.dialogue_db(out, 4.0, 3.0)
            self.assertGreater(after - during, 8.0)

    def test_no_voiceover_means_no_dip(self):
        with tempfile.TemporaryDirectory() as d:
            out = self.render(Path(d), False)
            self.assertLess(abs(self.dialogue_db(out, 0.6, 1.5)
                                - self.dialogue_db(out, 4.0, 3.0)), 2.0)


# ------------------------------------------------- the selection loop -------
def synth_transcript():
    """Three scenes separated by real pauses, each ~40 s; scene 2 opens badly."""
    scenes = [
        ["Detective Friday walks into the warehouse on Pier Nine.",
         "The night watchman says he heard a gunshot around midnight.",
         "A man in a grey coat ran toward the docks carrying a leather case.",
         "The case holds forty thousand dollars in marked bills.",
         "That money was stolen from the First National Bank on Tuesday.",
         "Friday now knows the shooting and the robbery are the same job.",
         "He tells the watchman to keep the pier closed until morning.",
         "The watchman nods and locks the gate behind them."],
        ["Yes.",
         "And that is why the captain wants answers by sunrise.",
         "Friday lays the marked bills on the desk in front of him.",
         "The captain studies the serial numbers for a long minute.",
         "Somebody inside the bank helped them, he says quietly.",
         "Friday agrees and asks for the employee list right away.",
         "The captain hands over eleven names on a single page.",
         "They leave the station just after two in the morning."],
        ["Marcus Bell opens the door in his pajamas and looks terrified.",
         "Friday asks him where he was on Tuesday night.",
         "Bell says he was home all evening with his sister.",
         "His sister is not in the apartment, Friday notices at once.",
         "Inside the closet is a grey coat, still damp from the rain.",
         "Bell sits down on the bed and puts his head in his hands.",
         "He admits he gave the gang the vault schedule last month.",
         "In return they promised him a share he never saw."],
    ]
    segs, t = [], 2.0
    for sc in scenes:
        for text in sc:
            d = max(0.8, len(text.split()) / 2.6)
            segs.append(NS(text=text, start=round(t, 2), end=round(t + d, 2), words=[]))
            t += d + 0.25
        t += 1.8
    return segs


class FakeModel:
    def __init__(self, *a, **k):
        pass

    def transcribe(self, src, **opts):
        return iter(synth_transcript()), None


class SelectionLoopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if subprocess.run(["which", "ffmpeg"], capture_output=True).returncode:
            raise unittest.SkipTest("ffmpeg not installed")
        cls.tmp = tempfile.TemporaryDirectory()
        cls.src = str(Path(cls.tmp.name) / "episode.m4a")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        "sine=frequency=220:duration=150", "-c:a", "aac", cls.src], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    AI = {"enabled": True, "base_url": "http://127.0.0.1:11434/v1", "model": "m",
          "judge": {"enabled": True, "min_score": 4.0, "max_reviews": 8}}

    def run_loop(self, judge_answer, ai=None, max_clips=2, **extra):
        calls = {"cuts": [], "judged": 0, "kw": []}
        fake = types.ModuleType("faster_whisper")
        fake.WhisperModel = FakeModel

        def post(url, payload, headers, timeout=0):
            user = payload["messages"][1]["content"]
            if "Score each numbered moment" in user:              # the ranker
                n = user.count("\n") and len([ln for ln in user.splitlines()
                                              if ln[:1].isdigit() and ". " in ln[:4]])
                return {"choices": [{"message": {"content": json.dumps(
                    {"scores": [{"i": i + 1, "score": 5} for i in range(max(n, 1))]})}}]}
            calls["judged"] += 1
            ans = judge_answer(user)
            if isinstance(ans, Exception):
                raise ans
            return {"choices": [{"message": {"content": ans}}]}

        def fake_cut(src, start, dur, caption, out, **kw):
            calls["cuts"].append((round(start, 1), round(dur, 1)))
            calls["kw"].append(kw)
            return True, ""

        out_dir = Path(self.tmp.name) / f"out{len(list(Path(self.tmp.name).iterdir()))}"
        with mock.patch.dict(sys.modules, {"faster_whisper": fake}), \
                mock.patch.object(scoring, "_post", post), \
                mock.patch.object(H, "cut_clip", fake_cut):
            opts = dict(genre="auto", scene_cfg={"enabled": False}, motion_cfg={"enabled": False})
            opts.update(extra)
            rows = H.make_highlights(
                self.src, out_dir=str(out_dir / "clips"), max_clips=max_clips,
                min_seconds=25, max_seconds=45,
                ai_cfg=ai if ai is not None else self.AI, cache_dir=str(out_dir / "asr"),
                **opts)
        return rows, calls

    def test_without_ai_the_loop_still_picks_framed_windows(self):
        rows, calls = self.run_loop(lambda u: GOOD, ai={})
        self.assertEqual(calls["judged"], 0)
        self.assertTrue(rows)
        for r in rows:
            self.assertIn("framing", r)
        # the bad opener (bare "Yes." / "And that is why") is not what a clip opens on
        self.assertNotIn(round(synth_transcript()[8].start, 1), [c[0] for c in calls["cuts"]])

    def test_a_clip_the_viewer_cannot_follow_is_dropped_and_the_next_one_used(self):
        seen = []

        def answer(prompt):
            seen.append(prompt)
            if len(seen) == 1:
                return '{"understandable":false,"score":7,"first":1,"last":5,"missing":"who is Friday"}'
            return GOOD

        rows, calls = self.run_loop(answer, max_clips=1)
        self.assertGreaterEqual(calls["judged"], 2)
        self.assertEqual(len(rows), 1)
        first_prompt_line = [ln for ln in seen[0].splitlines() if ln.startswith("1. ")][0]
        self.assertNotIn(first_prompt_line[3:20], rows[0]["text"])   # not the rejected opener

    def test_a_low_score_is_also_dropped(self):
        rows, _ = self.run_loop(lambda u: '{"understandable":true,"score":2,"first":1,"last":8,"missing":""}',
                                max_clips=2)
        self.assertEqual(rows, [])     # every reviewed candidate fell below min_score

    def test_an_unreachable_model_fails_open(self):
        rows, calls = self.run_loop(lambda u: OSError("connection refused"))
        self.assertTrue(rows)          # clips still ship; the gate never blocks a run

    def test_the_review_can_trim_the_start_inward(self):
        def answer(prompt):
            n = len([ln for ln in prompt.splitlines() if ln[:1].isdigit()])
            return json.dumps({"understandable": True, "score": 8, "first": 2,
                               "last": n, "missing": ""})

        rows, calls = self.run_loop(answer, max_clips=1)
        self.assertTrue(rows)
        first = synth_transcript()[0].start
        self.assertGreater(calls["cuts"][0][0], first + 0.5)

    def test_only_ai_hooks_means_no_stock_hook_and_no_voiceover(self):
        from clipforge import hook as HK
        with mock.patch.object(HK, "synth", side_effect=AssertionError("voiced a stock hook")):
            rows, calls = self.run_loop(lambda u: GOOD, ai={},
                                        hook_cfg={"enabled": True, "only_ai_hooks": True})
        self.assertTrue(rows)
        for kw in calls["kw"]:
            self.assertIsNone(kw["hook_text"])
            self.assertIsNone(kw["vo_path"])

    def test_stock_hooks_still_work_when_not_restricted(self):
        from clipforge import hook as HK
        with mock.patch.object(HK, "synth", return_value=None):
            rows, calls = self.run_loop(lambda u: GOOD, ai={},
                                        hook_cfg={"enabled": True, "only_ai_hooks": False})
        self.assertTrue(all(kw["hook_text"] for kw in calls["kw"]))

    def test_the_framing_plan_reaches_the_renderer(self):
        from clipforge import framing as FR
        plan = {"mode": "blur_fit", "reason": "test"}
        with mock.patch.object(FR, "plan", return_value=plan):
            rows, calls = self.run_loop(lambda u: GOOD, ai={})
        self.assertTrue(all(kw["framing"] == plan for kw in calls["kw"]))
        self.assertIn("blur_fit", rows[0]["framing"]["reframe"])

    def test_framing_can_be_switched_off(self):
        rows, calls = self.run_loop(lambda u: GOOD, ai={}, framing_cfg={"enabled": False})
        self.assertTrue(all(kw["framing"] is None for kw in calls["kw"]))

    def test_a_framing_failure_never_stops_a_render(self):
        from clipforge import framing as FR
        with mock.patch.object(FR, "plan", side_effect=RuntimeError("boom")):
            rows, calls = self.run_loop(lambda u: GOOD, ai={})
        self.assertTrue(rows)

    def test_drama_keeps_its_pauses_and_talk_is_tightened(self):
        look = {"jump_cut_gap": {"default": 0.55, "movie": 99}}
        _r, drama = self.run_loop(lambda u: GOOD, ai={}, genre="movie", look_cfg=look)
        _r, talk = self.run_loop(lambda u: GOOD, ai={}, genre="ted", look_cfg=look)
        self.assertEqual(drama["kw"][0]["kinetic"]["gap"], 99.0)
        self.assertEqual(talk["kw"][0]["kinetic"]["gap"], 0.55)

    def test_the_impact_record_says_what_the_viewer_did(self):
        rows, calls = self.run_loop(lambda u: GOOD, max_clips=1)
        impact = list(Path(self.tmp.name).glob("out*/impact.jsonl"))[-1]
        rec = json.loads(impact.read_text().splitlines()[-1])
        self.assertIsNotNone(rec["judge"])
        self.assertGreaterEqual(rec["judge"]["reviewed"], 1)


if __name__ == "__main__":
    unittest.main()
