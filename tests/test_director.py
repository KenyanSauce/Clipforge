"""The optional AI edit plan: strict JSON, and no answer means no change."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import director, scoring  # noqa: E402

LOCAL = {"base_url": "http://127.0.0.1:11434/v1", "model": "small:1b"}


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


class ParsePlanTests(unittest.TestCase):
    def test_a_valid_plan_keeps_the_opening_and_is_zero_based(self):
        got = director.parse_plan(json.dumps(
            {"caption": "The fridge heist", "hook": "Wait for the cake…",
             "keep": [1, 3, 4]}), 4)
        self.assertEqual(got["keep"], [0, 2, 3])
        self.assertEqual(got["caption"], "The fridge heist")

    def test_a_fenced_answer_is_accepted(self):
        got = director.parse_plan('```json\n{"caption":"x","keep":[1,2]}\n```', 2)
        self.assertEqual(got["keep"], [0, 1])

    def test_dropping_the_opening_is_rejected(self):
        self.assertIsNone(director.parse_plan('{"keep":[2,3,4]}', 4))

    def test_dropping_more_than_half_is_rejected(self):
        self.assertIsNone(director.parse_plan('{"keep":[1]}', 4))

    def test_an_out_of_range_line_is_rejected(self):
        self.assertIsNone(director.parse_plan('{"keep":[1,9]}', 2))

    def test_garbage_is_rejected(self):
        self.assertIsNone(director.parse_plan("no edit needed", 3))

    def test_a_transcript_length_caption_is_dropped_but_the_edit_kept(self):
        got = director.parse_plan(json.dumps(
            {"caption": "word " * 25, "keep": [1, 2]}), 2)
        self.assertNotIn("caption", got)
        self.assertEqual(got["keep"], [0, 1])


class PlanTests(unittest.TestCase):
    def test_plan_uses_the_resolved_model_and_returns_its_choice(self):
        body = reply(json.dumps({"caption": "A clear caption", "hook": "Watch this",
                                 "keep": [1, 2, 4]}))
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            got = director.plan(LOCAL, ["one", "two", "three", "four"],
                                title="Test", genre="auto")
        self.assertEqual(got["model"], "small:1b")
        self.assertEqual(got["keep"], [0, 1, 3])
        self.assertEqual(post.call_args[0][1]["model"], "small:1b")

    def test_a_thinking_only_answer_falls_back(self):
        body = {"choices": [{"message": {"content": "",
                                          "reasoning_content": "let me think…"}}]}
        why: dict = {}
        with mock.patch.object(scoring, "_post", return_value=body):
            got = director.plan(LOCAL, ["one", "two", "three"], why=why)
        self.assertIsNone(got)
        self.assertIn("thinking model", why["error"])

    def test_a_failed_call_falls_back_without_raising(self):
        why: dict = {}
        with mock.patch.object(scoring, "_post", side_effect=OSError("down")):
            self.assertIsNone(director.plan(LOCAL, ["one", "two"], why=why))
        self.assertIn("down", why["error"])


if __name__ == "__main__":
    unittest.main()
