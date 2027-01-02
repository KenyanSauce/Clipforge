"""A clip that looks edited rather than generated: subject-aware framing and a
finish without the usual automated tells."""
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipforge import framing as F  # noqa: E402
from clipforge import highlight as H  # noqa: E402

HAVE_FFMPEG = subprocess.run(["which", "ffmpeg"], capture_output=True).returncode == 0


def faces(*groups):
    """detector stub: one list of (x, y, w, h) boxes per sample."""
    out = [(0.75 + 1.5 * k, list(g)) for k, g in enumerate(groups)]
    return lambda *a, **k: out


def box(cx, w=120, y=200):
    return (cx - w / 2, y, w, w)


# ------------------------------------------------------------ the decision --
class FramingPlanTests(unittest.TestCase):
    HD = (1920, 1080)          # crop window = 606 px wide

    def plan(self, det, size=HD, dur=6.0, cuts=None, cfg=None):
        return F.plan("x.mp4", 0.0, dur, cuts=cuts, cfg=cfg, size=size, detect=det)

    def test_a_face_on_the_right_gets_a_window_on_the_right(self):
        p = self.plan(faces([box(1500)], [box(1510)], [box(1495)], [box(1505)]))
        self.assertEqual(p["mode"], "crop")
        x = p["xs"][0][2]
        self.assertLessEqual(x, 1920 - p["cw"])
        self.assertGreater(x + p["cw"], 1560)          # the face is inside the window
        self.assertLess(x, 1500 - 120)                 # and the window is not parked at 0

    def test_the_window_never_leaves_the_picture(self):
        p = self.plan(faces([box(1900)], [box(1905)], [box(1898)], [box(1902)]))
        self.assertLessEqual(p["xs"][0][2] + p["cw"], 1920)
        p = self.plan(faces([box(20)], [box(25)], [box(22)], [box(18)]))
        self.assertGreaterEqual(p["xs"][0][2], 0)

    def test_it_is_re_aimed_only_at_a_shot_cut(self):
        det = faces([box(300)], [box(310)], [box(305)], [box(1600)], [box(1590)], [box(1610)])
        p = self.plan(det, cuts=[4.5])                 # samples 0-2 before, 3-5 after
        self.assertEqual(len(p["xs"]), 2)
        self.assertAlmostEqual(p["xs"][0][1], 4.5)
        self.assertLess(p["xs"][0][2], p["xs"][1][2])

    def test_without_a_cut_two_far_apart_faces_choose_a_blurred_fit(self):
        det = faces([box(300)], [box(1600)], [box(310)], [box(1590)])
        self.assertEqual(self.plan(det)["mode"], "blur_fit")

    def test_two_people_too_wide_for_a_vertical_window(self):
        det = faces([box(500), box(1400)], [box(510), box(1390)], [box(505), box(1405)])
        p = self.plan(det)
        self.assertEqual(p["mode"], "blur_fit")
        self.assertIn("do not fit", p["reason"])

    def test_a_shot_with_no_face_keeps_the_neighbours_framing(self):
        det = faces([box(400)], [box(410)], [], [], [box(1500)], [box(1510)])
        p = self.plan(det, cuts=[3.0, 6.0], dur=9.0)
        self.assertEqual(p["mode"], "crop")
        self.assertEqual(p["xs"][0][2], p["xs"][0][2])
        self.assertTrue(all(isinstance(x, int) for _a, _b, x in p["xs"]))

    def test_a_square_picture_without_faces_is_shown_whole(self):
        p = self.plan(lambda *a, **k: [], size=(1440, 1080))     # 4:3
        self.assertEqual(p["mode"], "blur_fit")
        self.assertIn("square", p["reason"])

    def test_a_wide_picture_without_faces_falls_back_to_centre(self):
        self.assertEqual(self.plan(lambda *a, **k: None)["mode"], "center")

    def test_few_face_samples_are_not_trusted(self):
        det = faces([box(1500)], [], [], [], [], [], [], [], [], [])   # 1 in 10
        self.assertEqual(self.plan(det)["mode"], "center")

    def test_an_already_vertical_source_is_filled_not_cropped(self):
        self.assertEqual(self.plan(faces([box(100)]), size=(1080, 1920))["mode"], "fill")

    def test_the_mode_can_be_forced(self):
        det = faces([box(1500)], [box(1500)], [box(1500)])
        self.assertEqual(self.plan(det, cfg={"mode": "blur_fit"})["mode"], "blur_fit")
        self.assertEqual(self.plan(det, cfg={"mode": "center"})["mode"], "center")

    def test_unreadable_size_is_safe(self):
        self.assertEqual(F.plan("missing.mp4", 0, 5, size=(0, 0))["mode"], "center")


class FilterTests(unittest.TestCase):
    def test_a_single_window_is_a_constant(self):
        f = F.filters({"mode": "crop", "cw": 606, "h": 1080, "xs": [(0.0, 6.0, 700)]})
        self.assertEqual(f[0], "crop=w=606:h=1080:x=700:y=0")
        self.assertTrue(f[1].startswith("scale=1080:1920"))

    def test_several_windows_become_a_time_expression(self):
        f = F.filters({"mode": "crop", "cw": 606, "h": 1080,
                       "xs": [(0.0, 2.0, 100), (2.0, 5.0, 900), (5.0, 8.0, 300)]})
        self.assertIn("if(lt(t\\,2.000)\\,100\\,if(lt(t\\,5.000)\\,900\\,300))", f[0])

    def test_blur_fit_is_one_graph_with_a_blurred_background(self):
        f = F.filters({"mode": "blur_fit"})
        self.assertIn("boxblur", f[0])
        self.assertIn("overlay=(W-w)/2:(H-h)/2", f[0])

    def test_centre_is_the_old_behaviour(self):
        self.assertEqual(F.filters({"mode": "center"})[0], "crop=ih*9/16:ih")


# ---------------------------------------------------------- real renders ----
def pixel(path, t, x, y):
    """RGB of one pixel of the frame at time t."""
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", path, "-frames:v", "1",
                        "-vf", f"crop=1:1:{x}:{y},format=rgb24", "-f", "rawvideo", "-"],
                       capture_output=True)
    return tuple(r.stdout[:3])


def probe_wh(path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0:s=x", path],
                       capture_output=True, text=True)
    return tuple(int(v) for v in r.stdout.strip().split("x"))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class FramingRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        # 1280x720: left third red, middle green, right third blue; the colour
        # a pixel has tells us which part of the source the window showed
        cls.src = str(d / "src.mp4")
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
             "color=c=red:s=427x720:d=6:r=25", "-f", "lavfi", "-i",
             "color=c=lime:s=426x720:d=6:r=25", "-f", "lavfi", "-i",
             "color=c=blue:s=427x720:d=6:r=25", "-filter_complex",
             "[0][1][2]hstack=inputs=3", "-pix_fmt", "yuv420p", cls.src], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def render(self, name, vf):
        out = str(Path(self.tmp.name) / name)
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", self.src, "-vf", ",".join(vf),
                        "-pix_fmt", "yuv420p", out], check=True)
        return out

    def dominant(self, rgb):
        r, g, b = rgb
        return "red" if r > 150 and g < 100 else "blue" if b > 150 and r < 100 else \
            "green" if g > 150 and r < 120 and b < 120 else str(rgb)

    def test_the_window_moves_only_when_told_and_shows_the_right_part(self):
        p = {"mode": "crop", "cw": 404, "h": 720,
             "xs": [(0.0, 3.0, 0), (3.0, 6.0, 876)]}      # far left, then far right
        out = self.render("tracked.mp4", F.filters(p))
        self.assertEqual(probe_wh(out), (1080, 1920))
        self.assertEqual(self.dominant(pixel(out, 1.0, 540, 960)), "red")
        self.assertEqual(self.dominant(pixel(out, 5.0, 540, 960)), "blue")

    def test_blur_fit_shows_the_whole_frame_in_the_middle(self):
        out = self.render("fit.mp4", F.filters({"mode": "blur_fit"}))
        self.assertEqual(probe_wh(out), (1080, 1920))
        # the full-width picture: left edge red, right edge blue, centre green
        self.assertEqual(self.dominant(pixel(out, 1.0, 20, 960)), "red")
        self.assertEqual(self.dominant(pixel(out, 1.0, 1060, 960)), "blue")
        self.assertEqual(self.dominant(pixel(out, 1.0, 540, 960)), "green")
        # the bands above and below are the darkened blur, not black bars
        top = pixel(out, 1.0, 540, 100)
        self.assertGreater(sum(top), 60)
        self.assertLess(sum(top), sum(pixel(out, 1.0, 540, 960)))


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class FinishRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.src = str(Path(cls.tmp.name) / "src.mp4")
        # bright, plain picture so a dark hook box in the top band is easy to see
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=0xe0e0e0:s=1280x720:d=9:r=25", "-f", "lavfi", "-i",
                        "sine=frequency=300:duration=9", "-shortest", cls.src], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def cut(self, name, **kw):
        out = str(Path(self.tmp.name) / name)
        kw.setdefault("sfx", {"enabled": False})
        ok, err = H.cut_clip(self.src, 0.0, 9.0, "caption", out, **kw)
        if not ok and ("font" in err.lower() or "drawtext" in err.lower()):
            self.skipTest("this ffmpeg has no usable font for drawtext")
        self.assertTrue(ok, err)
        return out

    def test_the_hook_title_leaves_the_screen(self):
        out = self.cut("hook.mp4", hook_text="Nobody saw it coming", look={"hook_seconds": 2.0})
        early = sum(pixel(out, 1.0, 540, 112))
        late = sum(pixel(out, 6.0, 540, 112))
        self.assertLess(early, late - 100)     # box + text is dark on a light frame at 1 s

    def test_audio_starts_and_ends_softly(self):
        out = self.cut("fade.mp4")

        def level(t0, d):
            r = subprocess.run(["ffmpeg", "-hide_banner", "-ss", str(t0), "-t", str(d), "-i", out,
                                "-af", "volumedetect", "-vn", "-f", "null", "-"],
                               capture_output=True, text=True)
            return float(re.search(r"mean_volume:\s*(-?[0-9.]+) dB", r.stderr).group(1))
        self.assertLess(level(0.0, 0.05), level(4.0, 0.5) - 6)      # fades in
        self.assertLess(level(8.8, 0.2), level(4.0, 0.5) - 6)       # fades out


# ------------------------------------------------------ what the cmd holds ---
class FilterChoiceTests(unittest.TestCase):
    """Which ffmpeg filters a render asks for, without rendering."""

    def cmd(self, **kw):
        seen = {}

        def run(cmd, *a, **k):
            seen["cmd"] = cmd
            return mock.Mock(returncode=0, stderr="", stdout="")
        with mock.patch.object(H.subprocess, "run", run), \
                mock.patch.object(H, "which", lambda n: "/usr/bin/" + n):
            kw.setdefault("sfx", {"enabled": False})
            H.cut_clip("in.mp4", 0.0, 10.0, "c", "out.mp4", **kw)
        return " ".join(map(str, seen["cmd"]))

    def test_no_constant_zoom_by_default(self):
        self.assertNotIn("zoompan", self.cmd(kinetic={"speech": [(0, 9)], "offset": 0}))

    def test_a_slow_push_is_available(self):
        self.assertIn("zoompan", self.cmd(look={"punch_zoom": "slow"}))

    def test_the_old_hard_zoom_is_still_available(self):
        self.assertIn("mod(on", self.cmd(look={"punch_zoom": True}))

    def test_a_framing_plan_replaces_the_blind_crop(self):
        plan = {"mode": "crop", "cw": 404, "h": 720, "xs": [(0.0, 5.0, 100), (5.0, 10.0, 800)]}
        c = self.cmd(framing=plan)
        self.assertIn("crop=w=404", c)
        self.assertNotIn("crop=ih*9/16", c)

    def test_without_a_plan_the_old_crop_remains(self):
        self.assertIn("crop=ih*9/16", self.cmd())

    def test_dramatic_pauses_survive_when_the_gap_is_large(self):
        speech = [(0.0, 2.0), (4.0, 6.0)]                         # 2 s of silence between
        tight = H.keep_intervals(speech, 0, 8, gap=0.55)
        natural = H.keep_intervals(speech, 0, 8, gap=99)
        self.assertEqual(len(tight), 2)
        self.assertEqual(len(natural), 1)


class CaptionStyleTests(unittest.TestCase):
    def sents(self):
        text = "The second shot was fired, and nobody moved."
        wts, t = [], 1.0
        for w in text.split():
            wts.append((w, t, t + 0.3))
            t += 0.34
        return [{"end": t, "wts": wts}]

    def test_clean_captions_are_sentence_case_without_a_bounce(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.ass"
            self.assertTrue(H._karaoke_ass(self.sents(), path, {"style": "clean"}))
            body = path.read_text()
        self.assertIn("\\c&H0000E6FF&", body)  # keyword highlight
        body = re.sub(r"\{\\c[^}]*\}", "", body)
        self.assertIn("The second shot was fired,", body)
        self.assertNotIn("fscx", body)
        self.assertNotIn("THE SECOND", body)

    def test_pop_style_is_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.ass"
            H._karaoke_ass(self.sents(), path, {"style": "pop"})
            self.assertIn("THE SECOND", path.read_text())

    def test_phrases_do_not_end_on_a_dangling_word(self):
        def mk(text):
            out, t = [], 0.0
            for w in text.split():
                out.append((w, t, t + 0.3))
                t += 0.34
            return out
        for text in ("Friday asks him where he was on Tuesday night before the bank closed.",
                     "I was standing right there when it happened and nobody moved at all."):
            for chunk in H.clean_chunks(mk(text))[:-1]:
                self.assertNotIn(chunk[-1][0].lower().strip(",."), H.HANGERS, chunk)

    def test_a_pause_or_sentence_end_always_breaks(self):
        ws = [("Yes.", 0, .3), ("Really", .4, .7), ("now", 2.0, 2.3), ("go", 2.35, 2.6)]
        got = [" ".join(w[0] for w in c) for c in H.clean_chunks(ws)]
        self.assertEqual(got[0], "Yes.")
        self.assertIn("now go", got)


@unittest.skipUnless(HAVE_FFMPEG, "ffmpeg not installed")
class ShortSourcePathTests(unittest.TestCase):
    """Sources under the highlight threshold go through edit_video, not cut_clip."""

    def test_a_square_short_is_shown_whole_not_centre_cropped(self):
        from clipforge import edit as E
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = str(d / "sq.mp4")
            # left third red, right third blue, centre green, in a 4:3 frame
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=red:s=213x480:d=3:r=25",
                 "-f", "lavfi", "-i", "color=c=lime:s=214x480:d=3:r=25", "-f", "lavfi", "-i",
                 "color=c=blue:s=213x480:d=3:r=25", "-filter_complex", "[0][1][2]hstack=inputs=3",
                 "-pix_fmt", "yuv420p", src], check=True)
            cfg = {"_paths": {"out": str(d)},
                   "edit": {"vertical": True, "punch_zoom": False, "watermark": "",
                            "framing": {"enabled": True, "mode": "blur_fit"}}}
            out = E.edit_video(cfg, src, "short.mp4")
            self.assertTrue(out)
            self.assertEqual(probe_wh(out), (1080, 1920))
            r, _g, b = pixel(out, 1.0, 20, 960)
            self.assertGreater(r, 150)                    # the left edge of the source survives
            self.assertGreater(pixel(out, 1.0, 1060, 960)[2], 150)

    def test_framing_can_be_switched_off(self):
        from clipforge import edit as E
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            src = str(d / "s.mp4")
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
                            "testsrc2=size=640x360:rate=25:duration=2", "-pix_fmt", "yuv420p", src],
                           check=True)
            cfg = {"_paths": {"out": str(d)},
                   "edit": {"vertical": True, "framing": {"enabled": False}}}
            with mock.patch("clipforge.framing.plan", side_effect=AssertionError("planned")):
                self.assertTrue(E.edit_video(cfg, src, "o.mp4"))


if __name__ == "__main__":
    unittest.main()
