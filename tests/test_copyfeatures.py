"""Regression tests for editable copy, A/B variants, localization and previews."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from clipforge import copywriter, copytools, growth, learn, scoring, translator
from clipforge.state import State
from clipforge.subtitles import read_srt_segments
from clipforge import webui

LOCAL = {"base_url": "http://127.0.0.1:11434/v1", "model": "small:1b"}


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


class CopyFeatureTests(unittest.TestCase):
    def test_manual_copy_validation_cleans_tags_and_keeps_the_title(self):
        got = copywriter.clean({"title": "  The fridge heist ",
                                "description": " He stole it. ",
                                "hashtags": ["#cake", "cake", "#dog-life"]})
        self.assertEqual(got["title"], "The fridge heist")
        self.assertEqual(got["hashtags"], ["#cake", "#doglife"])
        self.assertIsNone(copywriter.clean({"title": "no"}))

    def test_two_variants_are_separate_questions_and_survive_failures(self):
        bodies = [
            reply(json.dumps({"title": "A real title",
                              "hashtags": ["#one", "#two", "#three"]})),
            reply(json.dumps({"title": "A different real title",
                              "hashtags": ["#one", "#two", "#three"]})),
        ]
        with mock.patch.object(scoring, "_post", side_effect=bodies) as post:
            got = copywriter.write_variants(LOCAL, "the dog stole a cake",
                                            "Source", count=2)
        self.assertEqual([v["variant"] for v in got], [0, 1])
        self.assertEqual(post.call_count, 2)

    def test_a_configured_language_is_attached_to_the_variant(self):
        body = reply(json.dumps({"title": "A real title"}))
        loc = {"title": "Un titulo real", "description": "Una frase.",
               "hashtags": ["#one"], "language": "Spanish"}
        with mock.patch.object(scoring, "_post", return_value=body), \
             mock.patch("clipforge.translator.localize", return_value=loc):
            got = copywriter.write_variants(
                {**LOCAL, "translate_to": "Spanish"}, "the dog stole a cake",
                "Source", count=1)
        self.assertEqual(got[0]["localized"]["title"], "Un titulo real")

    def test_translation_parses_and_keeps_the_original_hashtags(self):
        body = reply(json.dumps({"title": "Un titulo real",
                                 "description": "Una frase."}))
        with mock.patch.object(scoring, "_post", return_value=body):
            got = translator.localize(
                LOCAL, {"title": "A real title", "description": "One sentence.",
                        "hashtags": ["#one"]}, "Spanish")
        self.assertEqual(got["title"], "Un titulo real")
        self.assertEqual(got["hashtags"], ["#one"])

    def test_variant_choice_is_stable_and_platform_specific(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "Variant one", "hashtags": ["#one"]},
            {"title": "Variant two", "hashtags": ["#two"]},
        ]}
        first, _ = copytools.chosen_copy(item, "yt:x#hl01", "youtube")
        again, _ = copytools.chosen_copy(item, "yt:x#hl01", "youtube")
        self.assertEqual(first["title"], again["title"])
        self.assertIn(first["title"], ("Variant one", "Variant two"))

    def test_a_measured_winner_replaces_the_stable_hash(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "Variant one", "hashtags": ["#one"]},
            {"title": "Variant two", "hashtags": ["#two"]},
        ]}
        perf = [{"variant": 0, "platform": "tiktok", "posts": 5, "per_day": 100.0,
                 "title": "variant one"},
                {"variant": 1, "platform": "tiktok", "posts": 5, "per_day": 300.0,
                 "title": "variant two"}]
        self.assertEqual(copytools.variant_index(item, "k", "tiktok", perf=perf), 1)
        previews = copytools.preview_captions({"caption": {}}, item, "k",
                                              ["tiktok"], perf=perf)
        self.assertTrue(previews["tiktok"].startswith("Variant two"))

    def test_a_variant_with_two_titles_is_scored_as_one_variant(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "English title", "localized": {"title": "Titulo"}},
            {"title": "Other title"}]}
        perf = [{"variant": 0, "platform": "tiktok", "posts": 3, "per_day": 900.0,
                 "title": "english title"},
                {"variant": 0, "platform": "tiktok", "posts": 3, "per_day": 850.0,
                 "title": "titulo"},
                {"variant": 1, "platform": "tiktok", "posts": 4, "per_day": 200.0,
                 "title": "other title"}]
        # Row-based picking compared 900 with 850 from the *same* variant and
        # gave up, falling back to the hash (which points at variant 1 here).
        # Weighted by posts, variant 0 is one contender at 875 and wins.
        self.assertEqual(copytools.variant_index(item, "split-case", "tiktok",
                                                perf=perf), 0)

    def test_a_close_or_thin_result_keeps_the_stable_hash(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "Variant one"}, {"title": "Variant two"}]}
        base = copytools.variant_index(item, "k", "tiktok")
        close = [{"variant": 0, "platform": "tiktok", "posts": 8, "per_day": 100.0,
                  "title": "variant one"},
                 {"variant": 1, "platform": "tiktok", "posts": 8, "per_day": 110.0,
                  "title": "variant two"}]
        thin = [{"variant": 0, "platform": "tiktok", "posts": 2, "per_day": 100.0,
                 "title": "variant one"},
                {"variant": 1, "platform": "tiktok", "posts": 1, "per_day": 900.0,
                 "title": "variant two"}]
        self.assertEqual(copytools.variant_index(item, "k", "tiktok", perf=close), base)
        self.assertEqual(copytools.variant_index(item, "k", "tiktok", perf=thin), base)

    def test_learning_ignores_metrics_from_regenerated_copy(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "Variant one"}, {"title": "Variant two"}],
            "copy_variant_title": {"tiktok": "Variant two"}}
        perf = [{"variant": 0, "platform": "tiktok", "posts": 5, "per_day": 50.0,
                 "title": "variant one"},
                {"variant": 1, "platform": "tiktok", "posts": 9, "per_day": 900.0,
                 "title": "an older title"}]
        self.assertEqual(copytools.variant_index(item, "k", "tiktok", perf=perf),
                         copytools.variant_index(item, "k", "tiktok"))

    def test_a_platform_override_wins_over_the_variant(self):
        item = {"title": "Source",
                "ai_copy_variants": [{"title": "Variant one"},
                                     {"title": "Variant two"}],
                "ai_copy_platform": {"youtube": {"title": "YouTube title"}}}
        copy, idx = copytools.chosen_copy(item, "yt:x#hl01", "youtube")
        self.assertEqual(copy["title"], "YouTube title")
        self.assertEqual(idx, -1)
        other, idx = copytools.chosen_copy(item, "yt:x#hl01", "tiktok")
        self.assertNotEqual(other["title"], "YouTube title")
        self.assertGreaterEqual(idx, 0)

    def test_platform_captions_use_the_selected_variant(self):
        item = {"title": "Source", "ai_copy_variants": [
            {"title": "Variant one", "hashtags": ["#one"]},
            {"title": "Variant two", "hashtags": ["#two"]},
        ]}
        previews = copytools.preview_captions({"caption": {}}, item, "yt:x#hl01",
                                              ["youtube"])
        self.assertIn("youtube", previews)
        self.assertTrue(previews["youtube"].startswith("Variant"))

    def test_ab_report_joins_platform_metrics(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        st = SimpleNamespace(d={
            "k": {"posted_at": {"youtube": now},
                  "metrics": {"youtube": {"views": 120, "likes": 3}},
                  "copy_variant": {"youtube": 1}},
        })
        rows = learn.copy_variant_report(st)
        self.assertEqual(rows[0]["variant"], 1)
        self.assertEqual(rows[0]["platform"], "youtube")
        self.assertEqual(rows[0]["views"], 120)

    def test_srt_segments_keep_timing_and_spoken_digits(self):
        path = Path(tempfile.mkdtemp()) / "clip.srt"
        path.write_text(
            "1\n00:00:01,000 --> 00:00:02,500\n42\n\n"
            "2\n00:00:03,000 --> 00:00:04,000\nSecond line.\n",
            encoding="utf-8")
        got = read_srt_segments(path)
        self.assertEqual(got[0]["text"], "42")
        self.assertAlmostEqual(got[0]["start"], 1.0)
        self.assertAlmostEqual(got[1]["end"], 4.0)

    def test_the_dashboard_can_view_save_and_regenerate_copy(self):
        tmp = Path(tempfile.mkdtemp())
        cfg = {"_paths": {"state": str(tmp / "state.json"), "data": str(tmp)},
               "post": {"youtube": {"enabled": True}}, "ai": {}, "caption": {}}
        st = State(cfg["_paths"]["state"])
        st.set_meta("clip", title="Source", genre="comedy",
                    ai_copy={"title": "First title", "hashtags": ["#one"]},
                    ai_copy_variants=[{"title": "First title", "hashtags": ["#one"]},
                                      {"title": "Second title", "hashtags": ["#two"]}],
                    ai_copy_context="the dog stole the cake")
        view, code = webui._copy_view(cfg, "clip")
        self.assertEqual(code, 200)
        self.assertIn("youtube", view["previews"])
        saved, code = webui._copy_save(cfg, "clip", {
            "variant": 1, "copy": {"title": "Edited title", "hashtags": ["#new"]}})
        self.assertEqual(code, 200)
        self.assertEqual(saved["variants"][1]["title"], "Edited title")
        over, code = webui._copy_save(cfg, "clip", {
            "platform": "youtube",
            "copy": {"title": "YouTube only", "hashtags": ["#yt"]}})
        self.assertEqual(code, 200)
        self.assertEqual(over["overrides"]["youtube"]["title"], "YouTube only")
        cleared, code = webui._copy_save(cfg, "clip", {"platform": "youtube",
                                                      "clear": True})
        self.assertEqual(code, 200)
        self.assertNotIn("youtube", cleared["overrides"])
        with mock.patch("clipforge.copywriter.write_variants",
                        return_value=[{"title": "Fresh title"}]):
            fresh, code = webui._copy_regen(cfg, "clip")
        self.assertEqual(code, 200)
        self.assertEqual(fresh["variants"][0]["title"], "Fresh title")

    def test_copy_variant_and_language_settings_are_saved(self):
        path = Path(tempfile.mkdtemp()) / "config.json"
        path.write_text(json.dumps({"ai": {}}))
        res = webui._save_config_updates(path, {"ai_copy_variants": 2,
                                                "translate_to": "Spanish"})
        self.assertTrue(res.get("saved", True))
        ai = json.loads(path.read_text())["ai"]
        self.assertEqual(ai["copy_variants"], 2)
        self.assertEqual(ai["translate_to"], "Spanish")

    def test_auto_pick_finds_a_measured_model_whose_tag_changed(self):
        tmp = Path(tempfile.mkdtemp())
        (tmp / "model_compare.json").write_text(json.dumps({"tasks": {"copy": {
            "at": time.time(),
            "models": [{"model": "big", "ok": True, "seconds": 4.0},
                       {"model": "small", "ok": True, "seconds": 1.0}]}}}))
        listing = {"models": [
            {"id": "big:latest", "size": 9_000_000_000, "caps": ["completion"]},
            {"id": "small", "size": 5_000_000_000, "caps": ["completion"]},
        ]}
        got = scoring.auto_pick({"_paths": {"data": str(tmp)}}, "copy",
                                listing=listing)
        self.assertEqual(got["model"], "big:latest")

    def test_growth_reports_copy_ab_and_its_clear_winner(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        d = {}
        for i in range(3):
            d[f"c{i}"] = {"posted_at": {"tiktok": now},
                          "metrics": {"tiktok": {"views": 300, "likes": 0}},
                          "copy_variant": {"tiktok": 0},
                          "copy_variant_title": {"tiktok": "Weak title"}}
        for i in range(4):
            d[f"w{i}"] = {"posted_at": {"tiktok": now},
                          "metrics": {"tiktok": {"views": 3000, "likes": 0}},
                          "copy_variant": {"tiktok": 1},
                          "copy_variant_title": {"tiktok": "Strong title"}}
        with mock.patch("clipforge.growth.follower_rows", return_value=[]):
            rep = growth.report({"post": {"tiktok": {"enabled": True}},
                                 "caption": {}}, SimpleNamespace(d=d))
        self.assertEqual(rep["copy_winners"]["tiktok"]["variant"], 1)
        self.assertIn("copy A/B", growth.render(rep))

    def test_compare_runs_the_copy_and_edit_tasks(self):
        listing = {"models": [{"id": "m:1b", "caps": ["completion"]}]}
        with mock.patch.object(scoring, "_installed", return_value=listing), \
             mock.patch("clipforge.copywriter.write",
                        return_value={"title": "A real title"}) as write:
            got = scoring.compare_models({"base_url": LOCAL}, task="copy")
        self.assertEqual(got["task"], "copy")
        self.assertTrue(got["models"][0]["ok"])
        self.assertEqual(write.call_args.args[0]["tasks"]["copy"], "m:1b")
        with mock.patch.object(scoring, "_installed", return_value=listing), \
             mock.patch("clipforge.director.plan",
                        return_value={"keep": [0, 1], "caption": "A caption"}):
            got = scoring.compare_models({"base_url": LOCAL}, task="edit")
        self.assertEqual(got["task"], "edit")
        self.assertEqual(got["models"][0]["keep"], [0, 1])


if __name__ == "__main__":
    unittest.main()
