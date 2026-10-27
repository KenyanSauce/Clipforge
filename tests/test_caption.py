"""Caption engine tests: per-platform length, tags, rotation, cleaning."""
import re
import unittest

from clipforge.caption import caption_for, clean_title

ON = {"caption": {"enabled": True}}


def tags(text: str) -> list[str]:
    return re.findall(r"#\w+", text)


class CaptionTests(unittest.TestCase):
    def test_youtube_stays_within_title_limit(self):
        c = caption_for("youtube", "A ridiculously long source title " * 8, ON, key="k1")
        self.assertLessEqual(len(c), 90)
        self.assertIn("#Shorts", tags(c))
        self.assertLessEqual(len(tags(c)), 2, "YouTube gets #Shorts plus at most one real tag")

    def test_tiktok_gets_four_tags_and_a_cta(self):
        c = caption_for("tiktok", "Some moment", ON, key="k2")
        t = tags(c)
        self.assertEqual(len(t), 4)
        self.assertEqual(t[0], "#fyp")
        self.assertEqual(len(set(t)), len(t), "a tag must not repeat inside one caption")
        self.assertLessEqual(len(c), 150)
        self.assertIn("\n", c, "caption line and tag block should be separated")

    def test_instagram_gets_a_niche_tag_block(self):
        c = caption_for("instagram", "Some moment", ON, key="k3")
        self.assertEqual(len(tags(c)), 8)
        self.assertLessEqual(len(c), 300)

    def test_facebook_is_short_and_plain(self):
        c = caption_for("facebook", "Some moment", ON, key="k4")
        self.assertEqual(len(tags(c)), 2)
        self.assertFalse(any(e in c for e in "🔥🎬👀⚡"), "no emoji on Facebook")

    def test_same_clip_gets_the_same_caption(self):
        a = caption_for("tiktok", "Same title", ON, key="yt:abc#hl01")
        b = caption_for("tiktok", "Same title", ON, key="yt:abc#hl01")
        self.assertEqual(a, b)

    def test_different_clips_rotate_tags(self):
        outs = {caption_for("instagram", "Same title", ON, key=f"clip{i}") for i in range(12)}
        self.assertGreater(len(outs), 1, "every clip must not get an identical caption")

    def test_title_is_cleaned(self):
        t = clean_title("My Channel | Ep 3  #funny https://example.com/x")
        self.assertNotIn("http", t)
        self.assertNotIn("#funny", t)
        self.assertIn("—", t)
        self.assertTrue(t.startswith("My Channel"))

    def test_empty_title_falls_back(self):
        self.assertEqual(clean_title(""), "clip")

    def test_disabled_uses_the_legacy_line(self):
        c = caption_for("tiktok", "Some moment", {"caption": {"enabled": False}}, key="k5")
        self.assertEqual(c, "Some moment #fyp #Shorts #reels")

    def test_series_and_title_become_searchable_tags(self):
        c = caption_for("tiktok", "Episode 4: the stakeout", ON, key="k7", series="Dragnet")
        t = tags(c)
        self.assertIn("#dragnet", t, "the series is the strongest search signal")
        self.assertIn("#stakeout", t)
        self.assertEqual(len(t), 4)

    def test_useless_words_never_become_tags(self):
        t = tags(caption_for("instagram", "The official full episode", ON, key="k8"))
        for junk in ("#the", "#official", "#full", "#episode"):
            self.assertNotIn(junk, t)

    def test_genre_adds_a_tag_but_auto_does_not(self):
        self.assertIn("#comedy", tags(caption_for("tiktok", "A quiet moment", ON,
                                                 key="k9", genre="comedy")))
        self.assertNotIn("#auto", tags(caption_for("tiktok", "A quiet moment", ON,
                                                  key="k9", genre="auto")))

    def test_no_tag_repeats_even_across_case(self):
        t = [x.lower() for x in tags(caption_for("youtube", "Some shorts compilation",
                                                ON, key="k10"))]
        self.assertEqual(len(set(t)), len(t))

    def test_per_network_overrides(self):
        cfg = {"caption": {"enabled": True, "hashtags": {"tiktok": 2},
                           "max_chars": {"tiktok": 60}}}
        c = caption_for("tiktok", "An extremely long clip title that keeps going and going", cfg,
                        key="k6")
        self.assertEqual(len(tags(c)), 2)
        self.assertLessEqual(len(c), 60)


if __name__ == "__main__":
    unittest.main()
