"""AI post copy: strict JSON, cached, and never required for a post."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import aicache, copywriter, scoring  # noqa: E402

LOCAL = {"base_url": "http://127.0.0.1:11434/v1", "model": "small:1b"}


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


class CopyParseTests(unittest.TestCase):
    def test_valid_copy_keeps_title_description_and_clean_tags(self):
        got = copywriter.parse_copy(json.dumps({
            "title": "The fridge heist", "description": "He stole the cake.",
            "hashtags": ["#cake", "#cake", "not a tag", "#dog-life"]}))
        self.assertEqual(got["title"], "The fridge heist")
        self.assertEqual(got["description"], "He stole the cake.")
        self.assertEqual(got["hashtags"], ["#cake", "#doglife"])

    def test_a_title_is_mandatory(self):
        self.assertIsNone(copywriter.parse_copy('{"description":"x","hashtags":["#a"]}'))

    def test_garbage_is_rejected(self):
        self.assertIsNone(copywriter.parse_copy("no copy today"))


class VariantTests(unittest.TestCase):
    def test_a_repeated_title_is_not_kept_as_a_second_variant(self):
        rows = [{"title": "Same title", "description": "one"},
                {"title": "same title", "description": "two"}]
        with mock.patch.object(copywriter, "write", side_effect=rows):
            got = copywriter.write_variants(LOCAL, "the dog stole a cake", count=2)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["description"], "one")


class CopyWriteTests(unittest.TestCase):
    def test_copy_is_cached_and_the_second_call_does_not_hit_the_model(self):
        cache = Path(tempfile.mkdtemp()) / "ai.json"
        body = reply(json.dumps({"title": "A real title", "description": "One sentence.",
                                 "hashtags": ["#one", "#two", "#three"]}))
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            first = copywriter.write(LOCAL, "the dog stole a cake", "Source",
                                     "auto", cache_path=cache)
            second = copywriter.write(LOCAL, "the dog stole a cake", "Source",
                                      "auto", cache_path=cache)
        self.assertEqual(first["title"], second["title"])
        post.assert_called_once()

    def test_the_trend_angle_reaches_the_prompt_and_the_copy(self):
        cache = Path(tempfile.mkdtemp()) / "ai.json"
        body = reply(json.dumps({"title": "Everyone is reacting"}))
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            got = copywriter.write(LOCAL, "wow look at this", "GTA 6", "celebrity",
                                   cache_path=cache,
                                   angle="everyone is reacting to the reveal")
        prompt = post.call_args[0][1]["messages"][1]["content"]
        self.assertIn("Angle to take", prompt)
        self.assertIn("everyone is reacting to the reveal", prompt)
        self.assertEqual(got["angle"], "everyone is reacting to the reveal")

    def test_no_angle_asks_for_no_angle(self):
        body = reply(json.dumps({"title": "A real title"}))
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            got = copywriter.write(LOCAL, "the dog stole a cake", "Source", "auto",
                                   cache_path=Path(tempfile.mkdtemp()) / "ai.json")
        self.assertNotIn("Angle to take", post.call_args[0][1]["messages"][1]["content"])
        self.assertNotIn("angle", got)

    def test_a_different_angle_is_a_different_cache_entry(self):
        cache = Path(tempfile.mkdtemp()) / "ai.json"
        body = reply(json.dumps({"title": "A real title"}))
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            for angle in ("angle one", "angle two"):
                copywriter.write(LOCAL, "text", "Source", "auto",
                                 cache_path=cache, angle=angle)
        self.assertEqual(post.call_count, 2)

    def test_a_failed_call_returns_none(self):
        why: dict = {}
        with mock.patch.object(scoring, "_post", side_effect=OSError("down")):
            got = copywriter.write(LOCAL, "text", why=why)
        self.assertIsNone(got)
        self.assertIn("down", why["error"])

    def test_a_different_endpoint_misses_the_cache(self):
        cache = Path(tempfile.mkdtemp()) / "ai.json"
        body = reply(json.dumps({"title": "A real title"}))
        other = {**LOCAL, "base_url": "http://127.0.0.1:11435/v1"}
        with mock.patch.object(scoring, "_post", return_value=body) as post:
            copywriter.write(LOCAL, "the dog stole a cake", "Source",
                             "auto", cache_path=cache)
            copywriter.write(other, "the dog stole a cake", "Source",
                             "auto", cache_path=cache)
        self.assertEqual(post.call_count, 2)


class CacheTests(unittest.TestCase):
    def test_a_value_survives_a_new_cache_instance_and_wrong_keys_miss(self):
        path = Path(tempfile.mkdtemp()) / "ai.json"
        aicache.put(path, "rank", ["m", "a"], [7.0, 3.0])
        self.assertEqual(aicache.get(path, "rank", ["m", "a"]), [7.0, 3.0])
        self.assertIsNone(aicache.get(path, "rank", ["m", "b"]))
        self.assertIsNone(aicache.get(path, "edit", ["m", "a"]))

    def test_stats_and_clear_report_and_remove_the_cache(self):
        path = Path(tempfile.mkdtemp()) / "ai.json"
        aicache.put(path, "rank", ["m"], [7.0])
        aicache.put(path, "copy", ["m"], {"title": "x"})
        got = aicache.stats(path)
        self.assertEqual(got["entries"], 2)
        self.assertEqual(got["tasks"], {"rank": 1, "copy": 1})
        self.assertGreater(got["bytes"], 0)
        self.assertTrue(aicache.clear(path))
        self.assertFalse(aicache.clear(path))
        self.assertEqual(aicache.stats(path)["entries"], 0)


if __name__ == "__main__":
    unittest.main()
