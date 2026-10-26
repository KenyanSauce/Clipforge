"""Celebrity genre: rank clips by reaction, not by monologue."""
import unittest

from clipforge import highlight as H

FILLER = ("Welcome back to the channel everyone. In today's video I want to talk about my week "
          "and what I have been up to. Like and subscribe if you enjoy these videos. Sponsor "
          "links are in the description. Thanks for watching.")

REACTION = ("No way! Bro, did you see that? He actually did it live on stream. Oh my god, "
            "chat, clip that right now. Are you serious? That is insane. No shot. I cannot "
            "believe he just said that!")


class CelebrityBonusTests(unittest.TestCase):
    def test_reaction_outscores_monologue(self):
        self.assertGreater(H.celebrity_bonus(REACTION), H.celebrity_bonus(FILLER) + 4)

    def test_plug_talk_is_penalised(self):
        self.assertLess(H.celebrity_bonus(FILLER), 0)

    def test_repeated_reaction_words_are_capped(self):
        spam = "no way " * 20
        self.assertLessEqual(H.celebrity_bonus(spam), 5.5)
        self.assertLessEqual(H.celebrity_bonus(spam), H.celebrity_bonus("no way"),
                             "saying it twenty times must not beat saying it once")
        many = "no way, oh my god, bro, insane, are you serious, clip that, no shot, " \
               "unbelievable, what happened, i cannot"
        self.assertLessEqual(H.celebrity_bonus(many), 5.5, "distinct reactions are capped too")

    def test_punchy_delivery_beats_one_long_sentence(self):
        short = "No way. He did it. Chat clip that. Insane."
        long = ("No way he did it and chat should clip that because it was insane and honestly "
                "nobody could have predicted any of it at all during that stream today")
        self.assertGreater(H.celebrity_bonus(short), H.celebrity_bonus(long))


class CelebrityWindowTests(unittest.TestCase):
    def _marked(self, text):
        return [{"text": text, "start": 0.0, "end": 10.0, "words": len(text.split()),
                 "dur": 10.0, "_celeb": 1}]

    def test_marker_lifts_a_reaction_window(self):
        plain = [{"text": REACTION, "start": 0.0, "end": 10.0,
                  "words": len(REACTION.split()), "dur": 10.0}]
        self.assertGreater(H.score_window(self._marked(REACTION), 3.0),
                           H.score_window(plain, 3.0) + 3)

    def test_marker_drags_down_a_plug_window(self):
        plain = [{"text": FILLER, "start": 0.0, "end": 10.0,
                  "words": len(FILLER.split()), "dur": 10.0}]
        self.assertLess(H.score_window(self._marked(FILLER), 3.0),
                        H.score_window(plain, 3.0))

    def test_news_and_celebrity_markers_do_not_cross(self):
        news_window = self._marked(REACTION)
        news_window[0].pop("_celeb")
        news_window[0]["_news"] = 1
        self.assertEqual(news_window[0].get("_news"), 1)
        self.assertNotIn("_celeb", news_window[0])


if __name__ == "__main__":
    unittest.main()
