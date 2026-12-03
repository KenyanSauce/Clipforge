"""News genre: score clips by whether they read like a report, not chatter."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge import highlight as H
from clipforge.state import State

FILLER = ("Anyway guys welcome back to the channel. Like and subscribe if you enjoy "
          "these videos. Let me know in the comments what you think. Thanks for watching.")

REPORT = ("Police confirmed three arrests in Paris this morning. Officials said the "
          "protest drew thousands of people. The government announced a new law today, "
          "according to a spokesperson. Prosecutors charged two men and warned that more "
          "arrests would follow this week.")


def sents(lines: list[str], per: float = 3.0) -> list[dict]:
    out, t = [], 0.0
    for line in lines:
        out.append({"text": line, "start": t, "end": t + per, "words": len(line.split()),
                    "dur": per})
        t += per
    return out


class NewsBonusTests(unittest.TestCase):
    def test_a_report_outscores_filler(self):
        self.assertGreater(H.news_bonus(REPORT), H.news_bonus(FILLER) + 5)

    def test_filler_is_penalised(self):
        self.assertLess(H.news_bonus(FILLER), 0)

    def test_specific_beats_vague(self):
        vague = "Something happened somewhere and people are talking about it."
        specific = "Police in Paris confirmed three arrests today, officials said."
        self.assertGreater(H.news_bonus(specific), H.news_bonus(vague) + 3)

    def test_repetition_is_capped(self):
        spam = " ".join(["police court government"] * 20)
        self.assertLessEqual(H.news_bonus(spam), 9.0)
        self.assertEqual(H.news_bonus(spam), H.news_bonus("police court government"),
                         "repeating the same words must not multiply the score")

    def test_numbers_and_percentages_count(self):
        self.assertGreater(H.news_bonus("Inflation rose 3.5% while 12,000 homes were lost"),
                           H.news_bonus("Inflation went up while homes were lost"))


class NewsWindowTests(unittest.TestCase):
    def test_news_marker_is_only_set_for_the_news_genre(self):
        # 20 report lines = a 60 s speech run, long enough to window on at the
        # default 62 s minimum (a 9 s fixture can no longer form a window)
        for genre, expected in (("news", True), ("auto", False), ("ted", False)):
            windows, _ = H._genre_windows(sents([REPORT] * 20), genre, "unused.mp4")
            self.assertTrue(windows)
            marked = any(s.get("_news") for w in windows for s in w)
            self.assertEqual(marked, expected, f"genre {genre}")

    def test_marked_window_scores_higher_than_unmarked(self):
        report = sents([REPORT])
        plain = H.score_window(report, 3.0)
        marked = sents([REPORT])
        for s in marked:
            s["_news"] = 1
        self.assertGreater(H.score_window(marked, 3.0), plain + 5)

    def test_filler_window_is_not_rewarded(self):
        filler = sents([FILLER])
        plain = H.score_window(filler, 3.0)
        marked = sents([FILLER])
        for s in marked:
            s["_news"] = 1
        self.assertLess(H.score_window(marked, 3.0), plain)


class ReclipGenreTests(unittest.TestCase):
    """The winners loop must re-cut with the genre of the clip that won."""

    def test_reclip_keeps_the_winners_genre(self):
        import main as M
        tmp = Path(tempfile.mkdtemp())
        for sub in ("raw", "out"):
            (tmp / sub).mkdir()
        cfg = {"post": {}, "edit": {"music": None, "karaoke": {}},
               "_paths": {"data": tmp, "raw": tmp / "raw", "out": tmp / "out",
                          "state": tmp / "state.json"}}
        src = tmp / "src.mp4"
        src.write_bytes(b"x")
        st = State(cfg["_paths"]["state"])
        st.set_meta("yt:abc", source_url="https://example.test/news-video",
                    title="What is going on in France", genre="news")

        captured: dict = {}

        class Stop(Exception):
            pass

        def fake_highlights(*args, **kwargs):
            captured.update(kwargs)
            raise Stop

        with mock.patch.object(M.F, "download_youtube_downloadable", return_value=str(src)), \
             mock.patch.object(H, "make_highlights", fake_highlights):
            with self.assertRaises(Stop):
                M.cmd_reclip(cfg, "yt:abc")
        self.assertEqual(captured.get("genre"), "news")

    def test_reclip_falls_back_to_the_matching_source_entry(self):
        import main as M
        tmp = Path(tempfile.mkdtemp())
        for sub in ("raw", "out"):
            (tmp / sub).mkdir()
        cfg = {"post": {}, "edit": {"music": None, "karaoke": {}},
               "sources": {"whitelist": [
                   {"url": "https://other.test/a", "genre": "movie"},
                   {"url": "https://example.test/speed", "genre": "celebrity"}]},
               "_paths": {"data": tmp, "raw": tmp / "raw", "out": tmp / "out",
                          "state": tmp / "state.json"}}
        src = tmp / "src.mp4"
        src.write_bytes(b"x")
        st = State(cfg["_paths"]["state"])
        st.set_meta("yt:xyz", source_url="https://example.test/speed", title="iShowSpeed")

        captured: dict = {}

        class Stop(Exception):
            pass

        def fake_highlights(*args, **kwargs):
            captured.update(kwargs)
            raise Stop

        with mock.patch.object(M.F, "download_youtube_downloadable", return_value=str(src)), \
             mock.patch.object(H, "make_highlights", fake_highlights):
            with self.assertRaises(Stop):
                M.cmd_reclip(cfg, "yt:xyz")
        self.assertEqual(captured.get("genre"), "celebrity",
                         "must pick the entry for this URL, not simply the first one")


class ReclipDuplicateTests(unittest.TestCase):
    """A re-clip must not queue a render that is already published."""

    def test_reclip_skips_a_highlight_that_is_already_posted(self):
        import main as M
        tmp = Path(tempfile.mkdtemp())
        for sub in ("raw", "out"):
            (tmp / sub).mkdir()
        cfg = {"post": {}, "edit": {"music": None, "karaoke": {}},
               "quality": {"enabled": True, "duplicate_distance": 6},
               "_paths": {"data": tmp, "raw": tmp / "raw", "out": tmp / "out",
                          "state": tmp / "state.json"}}
        src = tmp / "src.mp4"
        src.write_bytes(b"x")
        st = State(cfg["_paths"]["state"])
        st.set_meta("yt:abc", source_url="https://example.test/v", title="Old winner")
        st.mark_fetched("yt:abc#hl01", str(src))
        st.mark_edited("yt:abc#hl01", str(src))
        st.set_posted("yt:abc#hl01", "youtube", True, url="https://youtu.be/x")
        st.set_meta("yt:abc#hl01", gate={"hash": "0"})
        dup = tmp / "dup.mp4"
        new = tmp / "new.mp4"
        dup.write_bytes(b"x")
        new.write_bytes(b"x")
        rows = [{"score": 1.0, "clip": str(dup), "hook": "h", "voice": "v"},
                {"score": 0.9, "clip": str(new), "hook": "h2", "voice": "v"}]

        with mock.patch.object(M.F, "download_youtube_downloadable", return_value=str(src)), \
             mock.patch.object(H, "make_highlights", lambda *a, **k: rows), \
             mock.patch.object(M.E, "make_thumb", return_value=None), \
             mock.patch.object(M.quality, "frame_hash",
                               side_effect=lambda p: "0" if "dup" in str(p)
                               else "ffffffffffffffffffff"):
            self.assertEqual(M.cmd_reclip(cfg, "yt:abc"), 0)

        st = State(cfg["_paths"]["state"])  # cmd_reclip saves through its own State
        queued = {k: v for k, v in st.d.items()
                  if k.startswith("yt:abc#hl") and k != "yt:abc#hl01"}
        self.assertEqual(len(queued), 1, queued)
        self.assertEqual(next(iter(queued.values()))["edited"], str(new))
        self.assertFalse(dup.exists(), "the duplicate render should be discarded")
        self.assertTrue(src.exists(), "a posted clip's own file must never be deleted")


if __name__ == "__main__":
    unittest.main()
