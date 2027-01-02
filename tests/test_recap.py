import subprocess, tempfile, unittest
from unittest import mock
from pathlib import Path

from clipforge import recap
from clipforge.state import State


def fake_tts(text, out, voice=None):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=f=220", "-t",
                    str(len(text.split()) * 0.36), out], check=True)


class RecapTests(unittest.TestCase):
    def test_scripts_have_valid_copy(self):
        for item in recap.load():
            self.assertTrue(4 <= len(recap.copy_for(item)["title"]) <= 90)

    def test_recap_is_rendered_and_queued(self):
        with tempfile.TemporaryDirectory() as d:
            st = State(Path(d) / "s.json")
            short = [{**recap.load()[0], "beats": [["", "A short test line."]]}]
            with mock.patch.object(recap, "load", lambda: short):
                made = recap.queue(st, d, 1, fake_tts, min_words=0)
            self.assertEqual(len(made), 1)
            self.assertTrue(Path(st.d[made[0]]["edited"]).exists())


class StoryStyleTests(unittest.TestCase):
    def test_headline_answer_is_validated(self):
        from clipforge import story
        self.assertEqual(story.parse('{"headline":"He escaped using chemistry","keyword":"chemistry"}')[1], "chemistry")
        self.assertIsNone(story.parse("no json here"))
        from clipforge import objects
        self.assertEqual(objects.parse('{"object":"hidden key"}'), "HIDDEN KEY")
        self.assertIsNone(objects.parse('{"object":null}'))
        self.assertEqual(objects.find({}, "x.mp4", 0, 10), [])
