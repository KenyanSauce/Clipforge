"""Regression tests for editable copy, A/B variants, localization and previews."""
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

    def test_translation_does_not_duplicate_hashtags_in_the_description(self):
        body = reply(json.dumps({"title": "Un titulo real",
                                 "description": "Una frase. #perro #comedia"}))
        with mock.patch.object(scoring, "_post", return_value=body):
            got = translator.localize(
                LOCAL, {"title": "A real title", "description": "One sentence.",
                        "hashtags": ["#one"]}, "Spanish")
        self.assertEqual(got["description"], "Una frase.")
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


class _StubModel(BaseHTTPRequestHandler):
    """A tiny OpenAI-compatible endpoint, so the copy path is exercised over HTTP."""

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        # write_variants varies temperature per variant, so answer differently.
        title = ("Stub variant two" if float(body.get("temperature") or 0) > 0.5
                 else "Stub variant one")
        out = {"choices": [{"message": {"content": json.dumps({
            "title": title, "description": "A stubbed description.",
            "hashtags": ["#one", "#two", "#three"]})}}]}
        data = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class _QuietHandler(webui.Handler):
    def log_message(self, *a):
        pass


class CopyEditorHttpTests(unittest.TestCase):
    """The copy editor over real HTTP: view, save, override, regenerate."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.model = ThreadingHTTPServer(("127.0.0.1", 0), _StubModel)
        threading.Thread(target=self.model.serve_forever, daemon=True).start()
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps({
            "data_dir": str(self.tmp),
            "sources": {"whitelist": []},
            "post": {"youtube": {"enabled": True}},
            "caption": {},
            "ai": {"enabled": True, "auto_model": False, "model": "stub",
                   "base_url": f"http://127.0.0.1:{self.model.server_port}/v1",
                   "copy_enabled": True, "timeout": 10},
        }))
        from clipforge.config import load_config
        self.cfg = load_config(str(self.cfg_path))

        st = State(self.cfg["_paths"]["state"])
        titles = ["First title", "Second title"]
        st.set_meta("clip", title="Source", genre="comedy",
                    ai_copy={"title": titles[0]},
                    ai_copy_variants=[{"title": titles[0]}, {"title": titles[1]}],
                    ai_copy_context="the dog stole the whole cake")
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        # variant 0: 3 posts at 100/day. variant 1: 5 posts at 300/day.
        for i in range(3):
            st.set_meta(f"a{i}", posted_at={"youtube": now},
                        metrics={"youtube": {"views": 100, "likes": 0}},
                        copy_variant={"youtube": 0},
                        copy_variant_title={"youtube": "first title"})
        for i in range(5):
            st.set_meta(f"b{i}", posted_at={"youtube": now},
                        metrics={"youtube": {"views": 300, "likes": 0}},
                        copy_variant={"youtube": 1},
                        copy_variant_title={"youtube": "second title"})

        webui.Handler.cfg = self.cfg
        webui.Handler.config_path = self.cfg_path
        webui.Handler._cfg_sig = None
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_port}"

    def tearDown(self):
        for srv in (self.srv, self.model):
            srv.shutdown()
            srv.server_close()
        webui.Handler.cfg = {}
        webui.Handler.config_path = None
        webui.Handler._cfg_sig = None

    def _call(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status, json.loads(r.read())

    def test_the_editor_shows_its_evidence_and_saves_every_editing_path(self):
        code, view = self._call("GET", "/api/clip/clip/copy")
        self.assertEqual(code, 200)
        self.assertEqual(view["ab"]["youtube"]["winner"], 1)
        self.assertEqual(view["ab"]["youtube"]["margin_pct"], 200)
        # the cross-clip test is what the picker can actually learn from
        self.assertEqual(view["campaign"]["youtube"]["winner"], 1)
        self.assertEqual(sum(v["posts"] for v in view["campaign"]["youtube"]["variants"]), 8)
        self.assertIn("Second title", view["previews"]["youtube"])

        code, saved = self._call("POST", "/api/clip/clip/copy", {
            "variant": 0, "copy": {"title": "Edited title", "hashtags": ["#new"]}})
        self.assertEqual(code, 200)
        self.assertEqual(saved["variants"][0]["title"], "Edited title")

        code, over = self._call("POST", "/api/clip/clip/copy", {
            "platform": "youtube",
            "copy": {"title": "YouTube only", "hashtags": ["#yt"]}})
        self.assertEqual(code, 200)
        self.assertTrue(over["ab"]["youtube"]["override"])
        self.assertIn("YouTube only", over["previews"]["youtube"])

        code, cleared = self._call("POST", "/api/clip/clip/copy",
                                  {"platform": "youtube", "clear": True})
        self.assertEqual(code, 200)
        self.assertNotIn("youtube", cleared["overrides"])

    def test_regenerate_hits_the_model_and_returns_two_real_variants(self):
        code, fresh = self._call("POST", "/api/clip/clip/copy/regenerate")
        self.assertEqual(code, 200)
        self.assertEqual([v["title"] for v in fresh["variants"]],
                         ["Stub variant one", "Stub variant two"])
        self.assertTrue(fresh["has_context"])
        # the answer came through the real cache path
        self.assertTrue((self.tmp / "ai_cache.json").exists())
        again, _ = webui._copy_view(self.cfg, "clip")
        self.assertEqual(again["variants"][0]["title"], "Stub variant one")


if __name__ == "__main__":
    unittest.main()
