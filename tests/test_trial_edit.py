import tempfile
import unittest
from pathlib import Path

from clipforge import trial_edit as T

LOCAL = "http://127.0.0.1:11434/v1"

LISTING = {"models": [
    {"id": "qwen2.5-coder:14b", "size": 8_988_124_298, "ctx": 32768,
     "thinking": False, "can_disable_thinking": False, "coder": True,
     "caps": ["completion", "tools", "insert"], "completion": True},
    {"id": "qwen3.5:9b", "size": 6_550_825_550, "ctx": 262144,
     "thinking": True, "can_disable_thinking": True, "coder": False,
     "caps": ["completion", "vision", "tools", "thinking"], "completion": True},
    {"id": "embed:0.6b", "size": 600_000_000, "ctx": 512,
     "thinking": False, "can_disable_thinking": False, "coder": False,
     "caps": ["embedding"], "completion": False},
]}


class TrialModelChoiceTests(unittest.TestCase):
    def test_simple_tasks_use_the_light_model_with_direct_answers(self):
        pick = T.choose_model({"ai": {"base_url": LOCAL}}, "caption", listing=LISTING)
        self.assertEqual(pick["model"], "qwen3.5:9b")
        self.assertTrue(pick["auto"])
        self.assertIs(pick["think"], False)
        self.assertIn("smallest installed fit", pick["reason"])

    def test_heavy_coding_task_uses_the_coder_model(self):
        pick = T.choose_model({"ai": {"base_url": LOCAL}}, "code", listing=LISTING)
        self.assertEqual(pick["model"], "qwen2.5-coder:14b")
        self.assertIn("coder family", pick["reason"])

    def test_user_choice_beats_auto(self):
        pick = T.choose_model({"ai": {"base_url": LOCAL}}, "caption",
                              listing=LISTING, override="qwen2.5-coder:14b")
        self.assertEqual(pick["model"], "qwen2.5-coder:14b")
        self.assertFalse(pick["auto"])
        self.assertEqual(pick["source"], "user")

    def test_config_choice_can_set_one_task_or_all_tasks(self):
        cfg = {"ai": {"base_url": LOCAL}, "trial_edit": {"ai": {
            "model": "auto", "tasks": {"caption": "qwen2.5-coder:14b"}}}}
        got = T.resolve_plan(cfg, listing=LISTING)["picks"]
        self.assertEqual(got["caption"]["model"], "qwen2.5-coder:14b")
        self.assertEqual(got["edit_plan"]["model"], "qwen3.5:9b")

    def test_an_unknown_manual_model_is_reported(self):
        pick = T.choose_model({"ai": {"base_url": LOCAL}}, "caption",
                              listing=LISTING, override="missing:70b")
        self.assertEqual(pick["model"], "")
        self.assertIn("not installed", pick["error"])
        self.assertIn("qwen3.5:9b", pick["error"])

    def test_task_model_flags_are_validated(self):
        self.assertEqual(T.parse_task_models(["caption=auto"]), {"caption": "auto"})
        with self.assertRaises(ValueError):
            T.parse_task_models(["unknown=auto"])
        with self.assertRaises(ValueError):
            T.parse_task_models(["caption"])


class TrialPlanTests(unittest.TestCase):
    INFO = {"duration": 20.0, "width": 1080, "height": 1920, "has_audio": True,
            "name": "clip.mp4"}

    def test_default_plan_caps_the_trial_length(self):
        plan = T.default_plan(self.INFO, "punchy", 8)
        self.assertEqual(plan["trim_end"], 8.0)
        self.assertEqual(plan["grade"], "pop")
        self.assertTrue(plan["punch_zoom"])
        self.assertTrue(plan["vertical"])

    def test_bad_ai_plan_falls_back_to_the_preset(self):
        plan = T.validate_plan({"trim_start": "nope", "trim_end": 400,
                                "grade": "neon"}, self.INFO, "clean", 8)
        self.assertEqual(plan, T.default_plan(self.INFO, "clean", 8))

    def test_ai_plan_values_are_clamped(self):
        plan = T.validate_plan({"trim_start": 2, "trim_end": 500,
                                "grade": "cinema", "punch_zoom": False,
                                "vertical": False}, self.INFO, "clean", 8)
        self.assertEqual(plan["trim_start"], 2.0)
        self.assertEqual(plan["trim_end"], 10.0)
        self.assertEqual(plan["grade"], "cinema")
        self.assertFalse(plan["vertical"])

    def test_build_command_uses_low_cost_preview_settings(self):
        info = {**self.INFO, "duration": 12.0}
        plan = T.default_plan(info, "clean", 8)
        out = Path(tempfile.mkdtemp()) / "out.mp4"
        cmd = T.build_command({}, Path("in.mp4"), out, info, plan,
                              size=720, threads=2, hook="A hook", caption="A caption")
        self.assertIn("720:1280", " ".join(cmd))
        self.assertIn("veryfast", cmd)
        self.assertIn("2", cmd[cmd.index("-threads") + 1:cmd.index("-threads") + 2])
        self.assertIn("drawtext", " ".join(cmd))
        self.assertTrue(cmd[-1].endswith("out.mp4"))

    def test_platform_templates_set_safe_areas_and_style(self):
        tiktok = T.resolve_platform({}, "tiktok")
        self.assertTrue(tiktok["vertical"])
        self.assertEqual(tiktok["style"], "punchy")
        self.assertGreater(tiktok["caption_bottom"], T.resolve_platform({}, "youtube_shorts")["caption_bottom"])
        wide = T.resolve_platform({}, "youtube_wide")
        self.assertFalse(wide["vertical"])
        self.assertEqual(wide["style"], "clean")
        self.assertEqual(T.resolve_platform({}, "nope")["id"], "youtube_shorts")

    def test_platform_override_in_config_is_used(self):
        cfg = {"trial_edit": {"platform": "reels", "platforms": {"reels": {"caption_bottom": 500}}}}
        p = T.resolve_platform(cfg, None)
        self.assertEqual(p["id"], "reels")
        self.assertEqual(p["caption_bottom"], 500)

    def test_wide_template_builds_landscape_output(self):
        info = {**self.INFO, "width": 1920, "height": 1080, "duration": 12.0}
        plan = T.default_plan(info, "clean", 8, vertical=False)
        out = Path(tempfile.mkdtemp()) / "out.mp4"
        cmd = T.build_command({}, Path("in.mp4"), out, info, plan, size=720,
                              threads=2, hook="A hook", caption="A caption",
                              platform=T.resolve_platform({}, "youtube_wide"))
        joined = " ".join(cmd)
        self.assertIn("1280:720", joined)
        self.assertNotIn("crop=ih*9/16", joined)


def test_fillers_are_only_filler_sounds(self):
    rows = [{"text": "um, uh.", "start": 1.0, "end": 1.8},
            {"text": "umbrella", "start": 2.0, "end": 2.5},
            {"text": "hmm", "start": 2.6, "end": 3.0}]
    got = T.filler_intervals(rows, 0, 5)
    self.assertEqual(got, [(1.0, 1.8), (2.6, 3.0)])


def test_silence_and_filler_cuts_keep_short_spans(self):
    # 10s clip: speech 0-2s, gap 2-5s, speech 5-8s, filler 8-8.5s, speech 8.5-10s
    kept = T.keep_intervals(10.0, [(2.0, 5.0)], [(8.0, 8.5)])
    self.assertTrue(kept)
    total = sum(b - a for a, b in kept)
    self.assertGreater(total, 5.0)
    self.assertLess(total, 8.0)
    self.assertFalse(any(a < 3.5 < b for a, b in kept))
    self.assertEqual(T.keep_intervals(10.0, [(1.0, 1.2)], []), [])


def test_scene_snap_moves_edges_to_nearby_cut(self):
    got = T.snap_to_scenes(4.0, 14.0, [4.4, 13.5])
    self.assertEqual(got, (4.4, 13.5))
    self.assertEqual(T.snap_to_scenes(4.0, 14.0, [8.0]), (4.0, 14.0))


def test_transcript_text_is_limited_to_trim_range(self):
    rows = [{"text": "line one", "start": 0.0, "end": 2.0},
            {"text": "line two", "start": 5.0, "end": 7.0},
            {"text": "line three", "start": 9.0, "end": 11.0}]
    got = T.transcript_text(rows, 4.0, 8.0)
    self.assertIn("line two", got)
    self.assertNotIn("line one", got)
    self.assertNotIn("line three", got)
    self.assertIn("[00:05]", got)


def test_build_command_cuts_silence_and_supports_framing(self):
    info = {"duration": 10.0, "width": 640, "height": 480,
            "has_audio": True, "name": "in.mp4"}
    plan = T.default_plan(info, "clean", 10)
    plan["keep"] = [(0.0, 2.0), (4.0, 6.0)]
    plan["framing"] = {"mode": "blur_fit"}
    out = Path(tempfile.mkdtemp()) / "out.mp4"
    cmd = T.build_command({}, Path("in.mp4"), out, info, plan, size=720,
                          threads=2, platform=T.resolve_platform({}, "youtube_shorts"))
    joined = " ".join(cmd)
    self.assertIn("select=", joined)
    self.assertIn("aselect=", joined)
    self.assertIn("boxblur", joined)
    self.assertIn("overlay=", joined)


class TrialGalleryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.cfg = {"_paths": {"data": str(self.tmp), "out": str(self.tmp / "out"),
                               "state": str(self.tmp / "state.json")}}
        self.src = self.tmp / "blender.mp4"
        self.src.write_bytes(b"source")
        run = self.tmp / "trial_edit" / "demo-1"
        run.mkdir(parents=True)
        (run / "trial.mp4").write_bytes(b"preview")
        (run / "plan.json").write_text(__import__("json").dumps({
            "id": "demo-1", "ok": True, "posted": False,
            "source": str(self.src), "source_name": "blender.mp4",
            "output": str(run / "trial.mp4"), "created": "20261231-120000",
            "platform": "tiktok", "style": "punchy",
            "selected_models": {"caption": {"model": "qwen3.5:9b"}},
            "text": {"hook": "Hi", "caption": "Cap"},
            "transcript": {"source": "whisper-base", "lines": 2},
            "edit": {"removed_seconds": 0.7},
            "output_info": {"duration": 4.0, "width": 720, "height": 1280},
        }))

    def test_list_approve_and_delete_preview_without_touching_source(self):
        rows = T.list_trials(self.cfg)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], "demo-1")
        self.assertTrue(rows[0]["approved"] is False)
        got, code = T.set_trial_approval(self.cfg, "demo-1", True)
        self.assertEqual(code, 200)
        self.assertTrue(T.list_trials(self.cfg)[0]["approved"])
        got, code = T.delete_trial(self.cfg, "demo-1")
        self.assertEqual(code, 200)
        self.assertFalse((self.tmp / "trial_edit" / "demo-1").exists())
        self.assertTrue(self.src.exists())
        self.assertEqual(T.list_trials(self.cfg), [])

    def test_trial_id_traversal_is_refused(self):
        self.assertIsNone(T.trial_run_dir(self.cfg, "../outside"))
        _, code = T.delete_trial(self.cfg, "../outside")
        self.assertEqual(code, 404)

    def test_asset_library_finds_video_files(self):
        assets = self.tmp / "assets"
        assets.mkdir()
        (assets / "clip.mp4").write_bytes(b"x")
        (assets / "note.txt").write_text("x")
        self.cfg["trial_edit"] = {"asset_dirs": [str(assets)]}
        lib = T.asset_library(self.cfg)
        self.assertEqual([r["name"] for r in lib["files"]], ["clip.mp4"])

    def test_queue_enqueue_and_missing_source(self):
        payload, code = T.enqueue_trial(self.cfg, str(self.src), platform="tiktok",
                                        notes="test", max_seconds=5)
        self.assertEqual(code, 200)
        self.assertEqual(payload["queued"], 1)
        rows = T.load_queue(self.cfg)
        self.assertEqual(rows[0]["status"], "queued")
        self.assertEqual(rows[0]["platform"], "tiktok")
        bad, code = T.enqueue_trial(self.cfg, str(self.tmp / "missing.mp4"))
        self.assertEqual(code, 400)


if __name__ == "__main__":
    unittest.main()
