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

    def test_a_thinking_model_with_no_answer_says_so(self):
        body = {"choices": [{"message": {"content": "",
                                            "reasoning_content": "let me think about this…"}}]}
        why: dict = {}
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", return_value=body):
            self.assertIsNone(scoring.rank(["a", "b"], CFG, why=why))
        self.assertIn("thinking model", why["error"])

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

    def test_a_probe_reports_the_answer_and_how_long_it_took(self):
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", return_value=reply("[6, 3]")):
            got = scoring.probe(CFG)
        self.assertTrue(got["ok"])
        self.assertEqual(got["model"], "m")
        self.assertEqual(got["scores"], [6.0, 3.0])
        self.assertGreaterEqual(got["seconds"], 0)

    def test_a_probe_works_even_before_ranking_is_enabled(self):
        # the whole point is to prove a new model before turning the pipeline on
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", return_value=reply("[8, 2]")) as post:
            got = scoring.probe({**CFG, "enabled": False})
            post.assert_called_once()
        self.assertTrue(got["ok"])

    def test_a_probe_says_why_it_failed_without_raising(self):
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", side_effect=OSError("down")):
            got = scoring.probe(CFG)
        self.assertFalse(got["ok"])
        self.assertIn("m: down", got["error"])
        self.assertIn("did not answer", got["error"])

    def test_a_timeout_points_at_the_model_not_the_network(self):
        import requests
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", side_effect=requests.Timeout()):
            got = scoring.probe(CFG)
        self.assertFalse(got["ok"])
        self.assertIn("may still be loading", got["error"])

    def test_a_missing_model_is_reported_as_a_404(self):
        class Resp:
            status_code = 404
            text = '{"error":"model not found"}'
        import requests
        err = requests.HTTPError(response=Resp())
        with mock.patch.object(scoring.creds, "get", return_value="k"), \
             mock.patch.object(scoring, "_post", side_effect=err):
            got = scoring.probe(CFG)
        self.assertFalse(got["ok"])
        self.assertIn("404", got["error"])
        self.assertIn("installed", got["error"])

    def test_the_picker_lists_what_the_endpoint_serves(self):
        # OpenAI-compatible /models: names, and sizes merged in for a local host
        def fake(url, headers, timeout=6):
            if url.endswith("/models"):
                return {"data": [{"id": "big:8b"}, {"id": "small:1b"}]}
            return {"models": [{"name": "big:8b", "size": 4_000_000_000},
                               {"name": "small:1b", "size": 1_000_000_000}]}
        with mock.patch.object(scoring, "_get", side_effect=fake):
            got = scoring.list_models({"base_url": "http://127.0.0.1:11434/v1"})
        self.assertEqual([m["id"] for m in got["models"]], ["big:8b", "small:1b"])
        self.assertEqual(got["models"][0]["size"], 4_000_000_000)

    def test_a_detailed_local_listing_marks_thinking_models_and_context(self):
        def fake_get(url, headers, timeout=6):
            if url.endswith("/models"):
                return {"data": [{"id": "lfm3:1.7b"}, {"id": "llama3.2:1b"}]}
            return {"models": [{"name": "lfm3:1.7b", "size": 1_100_000_000},
                               {"name": "llama3.2:1b", "size": 1_300_000_000}]}

        def fake_post(url, payload, headers, timeout=2):
            self.assertTrue(url.endswith("/api/show"))
            if payload["model"].startswith("lfm3"):
                return {"capabilities": ["completion", "thinking"],
                        "model_info": {"llama.context_length": 4096}}
            return {"capabilities": ["completion"],
                    "model_info": {"llama.context_length": 131072}}

        with mock.patch.object(scoring, "_get", side_effect=fake_get), \
             mock.patch.object(scoring, "_post", side_effect=fake_post):
            got = scoring.list_models({"base_url": "http://127.0.0.1:11434/v1"}, detail=True)
        rows = {m["id"]: m for m in got["models"]}
        self.assertTrue(rows["lfm3:1.7b"]["thinking"])
        self.assertEqual(rows["lfm3:1.7b"]["ctx"], 4096)
        self.assertFalse(rows["llama3.2:1b"]["thinking"])
        self.assertEqual(rows["llama3.2:1b"]["ctx"], 131072)

    def test_a_show_failure_leaves_the_listing_intact(self):
        with mock.patch.object(scoring, "_get",
                               return_value={"data": [{"id": "m:1b"}]}), \
             mock.patch.object(scoring, "_post", side_effect=OSError("no /api/show")):
            got = scoring.list_models({"base_url": "http://127.0.0.1:11434/v1"}, detail=True)
        self.assertEqual(got["models"][0]["id"], "m:1b")
        self.assertFalse(got["models"][0]["thinking"])
        self.assertEqual(got["models"][0]["ctx"], 0)

    def test_detail_is_off_by_default(self):
        with mock.patch.object(scoring, "_get",
                               return_value={"data": [{"id": "m:1b"}]}), \
             mock.patch.object(scoring, "_post") as post:
            scoring.list_models({"base_url": "http://127.0.0.1:11434/v1"})
            post.assert_not_called()

    def test_a_bare_ollama_is_asked_on_its_own_api(self):
        with mock.patch.object(scoring, "_get",
                               return_value={"models": [{"name": "qwen3.5:4b"}]}) as get:
            got = scoring.list_models({"base_url": "http://127.0.0.1:11434"})
        self.assertEqual([m["id"] for m in got["models"]], ["qwen3.5:4b"])
        self.assertTrue(get.call_args[0][0].endswith("/api/tags"))

    def test_an_offline_endpoint_reports_a_reason_not_an_exception(self):
        with mock.patch.object(scoring, "_get", side_effect=OSError("connection refused")), \
             mock.patch.object(scoring, "_cli_models", return_value=[]):
            got = scoring.list_models({"base_url": "http://127.0.0.1:9/v1"}, timeout=0.5)
        self.assertEqual(got["models"], [])
        self.assertIn("refused", got["error"])

    def test_installed_models_are_listed_when_the_server_is_stopped(self):
        # the CLI reads the models on disk, so the picker still works offline
        with mock.patch.object(scoring, "_get", side_effect=OSError("connection refused")), \
             mock.patch.object(scoring, "_cli_models",
                               return_value=[{"id": "gemma3:4b", "size": 3_300_000_000}]):
            got = scoring.list_models({"base_url": "http://127.0.0.1:11434/v1"})
        self.assertEqual([m["id"] for m in got["models"]], ["gemma3:4b"])
        self.assertIn("installed on this machine", got["note"])
        self.assertIn("refused", got["note"])

    def test_the_ollama_cli_list_is_parsed(self):
        out = ("NAME            ID    SIZE      MODIFIED\n"
               "qwen3:8b        abc   4.7 GB    2 days ago\n"
               "gemma3:latest   def   900 MB    3 weeks ago\n\n")
        done = mock.Mock(stdout=out)
        with mock.patch.object(scoring.shutil, "which", return_value="/usr/bin/ollama"), \
             mock.patch.object(scoring.subprocess, "run", return_value=done):
            rows = scoring._cli_models()
        self.assertEqual([r["id"] for r in rows], ["gemma3:latest", "qwen3:8b"])
        self.assertEqual(rows[1]["size"], 4_700_000_000)
        self.assertEqual(rows[0]["size"], 900_000_000)

    def test_a_cloud_endpoint_never_borrows_the_local_model_list(self):
        # Gemini's compatibility URL does not end in /v1, so it reaches the
        # second attempt; the machine's own Ollama models must not appear there.
        with mock.patch.object(scoring, "_get", side_effect=OSError("404")), \
             mock.patch.object(scoring, "_cli_models",
                               return_value=[{"id": "qwen3:8b", "size": 0}]):
            got = scoring.list_models({"base_url": "https://generativelanguage.googleapis.com/v1beta/openai"})
        self.assertEqual(got["models"], [])
        self.assertIn("404", got["error"])

    def test_no_ollama_cli_is_not_an_error(self):
        with mock.patch.object(scoring.shutil, "which", return_value=None):
            self.assertEqual(scoring._cli_models(), [])

    def test_a_cloud_endpoint_is_never_asked_for_ollama_tags(self):
        # a 404 on api.openai.com/api/tags hides the real answer: no listing
        with mock.patch.object(scoring.creds, "get", return_value=None), \
             mock.patch.object(scoring, "_get",
                               side_effect=OSError("401 Client Error")) as get:
            got = scoring.list_models({"base_url": "https://api.openai.com/v1"})
        self.assertEqual(got["models"], [])
        self.assertEqual(len(get.call_args_list), 1)
        self.assertFalse(get.call_args[0][0].endswith("/api/tags"))
        self.assertIn("type the name", got["error"])

    def test_a_cloud_listing_sends_the_key(self):
        with mock.patch.object(scoring.creds, "get", return_value="sk-1"), \
             mock.patch.object(scoring, "_get",
                               return_value={"data": [{"id": "openai/gpt-oss-120b"}]}) as get:
            scoring.list_models(CFG)
        self.assertEqual(get.call_args[0][1]["Authorization"], "Bearer sk-1")

    def test_a_bonus_never_lets_a_bad_moment_win(self):
        # 0-10 model score, weight 1.5 -> at most 6 points
        self.assertEqual(scoring.bonus([10.0], 1.5), [6.0])
        self.assertEqual(scoring.bonus([0.0], 1.5), [0.0])


if __name__ == "__main__":
    unittest.main()
