"""Optional LLM ranking: it can only reorder, never break a batch."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import scoring  # noqa: E402

CFG = {"enabled": True, "model": "m", "base_url": "https://x.test/v1", "weight": 1.5}


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


class ParseTests(unittest.TestCase):
    def test_scores_line_up_with_the_items(self):
        body = reply('{"scores":[{"i":2,"score":9},{"i":1,"score":3}]}')
        self.assertEqual(scoring._parse(body, 2), [3.0, 9.0])

    def test_a_fenced_answer_still_parses(self):
        body = reply('```json\n{"scores":[{"i":1,"score":7}]}\n```')
        self.assertEqual(scoring._parse(body, 1), [7.0])

    def test_a_bare_list_works(self):
        self.assertEqual(scoring._parse(reply("[4, 8]"), 2), [4.0, 8.0])

    def test_out_of_range_scores_are_clamped(self):
        self.assertEqual(scoring._parse(reply('{"scores":[{"i":1,"score":99}]}'), 1), [10.0])

    def test_a_partial_answer_is_rejected(self):
        # half a ranking would quietly bias the order toward the model's favourites
        self.assertIsNone(scoring._parse(reply('{"scores":[{"i":1,"score":7}]}'), 3))

    def test_garbage_is_rejected(self):
        self.assertIsNone(scoring._parse(reply("no idea, sorry"), 2))


class RankTests(unittest.TestCase):
    def test_no_key_means_no_call(self):
        with mock.patch.object(scoring.creds, "get", return_value=None), \
             mock.patch.object(scoring, "_post") as post:
            self.assertIsNone(scoring.rank(["a", "b"], CFG))
            post.assert_not_called()

    def test_disabled_means_no_call(self):
        with mock.patch.object(scoring, "_post") as post:
            self.assertIsNone(scoring.rank(["a"], {**CFG, "enabled": False}))
            post.assert_not_called()

    def test_a_failed_request_falls_back(self):
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", side_effect=OSError("down")):
            self.assertIsNone(scoring.rank(["a"], CFG))

    def test_a_good_answer_comes_back_in_order(self):
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post",
                               return_value=reply('{"scores":[{"i":1,"score":2},{"i":2,"score":8}]}')):
            self.assertEqual(scoring.rank(["a", "b"], CFG), [2.0, 8.0])

    def test_only_the_top_candidates_are_sent(self):
        texts = [f"line {i}" for i in range(scoring.MAX_ITEMS + 10)]
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", side_effect=OSError("stop")) as post:
            scoring.rank(texts, CFG)
        sent = post.call_args[0][1]["messages"][1]["content"]
        self.assertIn(f"{scoring.MAX_ITEMS}. ", sent)
        self.assertNotIn(f"{scoring.MAX_ITEMS + 1}. ", sent)

    def test_a_local_model_needs_no_key(self):
        # Ollama on this machine has no account, so demanding a key would just
        # switch the feature off for anyone using it.
        cfg = {"enabled": True, "model": "qwen3:8b",
               "base_url": "http://127.0.0.1:11434/v1"}
        with mock.patch.object(scoring.creds, "get", return_value=None), \
             mock.patch.object(scoring, "_post",
                               return_value=reply('{"scores":[{"i":1,"score":6}]}')) as post:
            self.assertEqual(scoring.rank(["a"], cfg), [6.0])
            self.assertNotIn("Authorization", post.call_args[0][2])

    def test_a_local_model_gets_a_longer_timeout(self):
        cfg = {"enabled": True, "model": "m", "base_url": "http://localhost:1234/v1"}
        with mock.patch.object(scoring.creds, "get", return_value=None), \
             mock.patch.object(scoring, "_post", return_value=reply("[5]")) as post:
            scoring.rank(["a"], cfg)
            self.assertGreater(post.call_args.kwargs["timeout"], scoring.TIMEOUT)

    def test_a_bonus_never_lets_a_bad_moment_win(self):
        # 0-10 model score, weight 1.5 -> at most 6 points
        self.assertEqual(scoring.bonus([10.0], 1.5), [6.0])
        self.assertEqual(scoring.bonus([0.0], 1.5), [0.0])


if __name__ == "__main__":
    unittest.main()
