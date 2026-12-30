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


if __name__ == "__main__":
    unittest.main()
