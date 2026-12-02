"""`main.py plan`: predict routing, caps and idle pages without touching anything."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from clipforge import plan
from clipforge.config import load_config
from clipforge.state import State

ACCOUNTS = {"tiktok": [
    {"id": "default", "label": "Trailers", "enabled": True,
     "accepts": {"types": ["promo"], "genres": ["movie"]}},
    {"id": "sitcom-page", "label": "Sitcom clips", "enabled": True,
     "accepts": {"genres": ["sitcom"]}},
    {"id": "recaps", "label": "Recaps", "enabled": True, "accepts": {"types": ["recap"]}},
]}


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "out").mkdir()
        self.cfg_path = self.tmp / "config.json"
        self.cfg_path.write_text(json.dumps({
            "data_dir": str(self.tmp),
            "sources": {"whitelist": [
                {"url": "https://s.test/film", "genre": "movie", "content_type": "promo",
                 "source_name": "Streamex"},
                {"url": "https://s.test/series", "genre": "sitcom", "content_type": "episode",
                 "series": "Corner Office"},
            ]},
            "post": {"approve": False, "max_per_day": 8, "spacing_minutes": 0,
                     "tiktok": {"enabled": True, "max_per_day": 2}},
        }))
        (self.tmp / "accounts.json").write_text(json.dumps(ACCOUNTS))
        self.env = mock.patch.dict(os.environ, {
            "CLIPFORGE_CONFIG": str(self.cfg_path),
            "CLIPFORGE_ACCOUNTS_FILE": str(self.tmp / "accounts.json"),
            "TIKTOK_ACCESS_TOKEN": "fake",
        })
        self.env.start()
        self.cfg = load_config(str(self.cfg_path))
        self.st = State(self.cfg["_paths"]["state"])

    def tearDown(self):
        self.env.stop()

    def _clip(self, key, title, **meta):
        self.st.mark_fetched(key.split("#")[0], "src.mp4")
        self.st.set_meta(key, title=title, **meta)
        self.st.mark_edited(key, str(self.tmp / "out" / (key.replace(":", "_") + ".mp4")))
        return key

    def _run(self):
        lines: list[str] = []
        code = plan.run(self.cfg, out=lines.append)
        return code, "\n".join(lines)

    def test_routes_each_clip_to_the_page_that_accepts_it(self):
        self._clip("yt:promo#hl01", "Blockbuster teaser", content_type="promo",
                   genre="movie", source_name="Streamex")
        self._clip("yt:sitcom#hl01", "Fax machine scene", content_type="clip",
                   genre="sitcom", series="Corner Office")
        code, text = self._run()
        self.assertEqual(code, 0)
        self.assertIn("Blockbuster teaser", text)
        self.assertIn("-> tiktok/Trailers", text)
        # the sitcom page exists but has no credentials of its own
        self.assertIn("the page that accepts it is not ready", text)

    def test_a_source_pin_names_its_account_and_holds_a_switched_off_site(self):
        self._clip("yt:pinned#hl01", "Pinned teaser", content_type="promo",
                   genre="movie", route_platform="tiktok",
                   route_account="default")
        self._clip("yt:held#hl01", "Held clip", content_type="promo",
                   genre="movie", route_platform="youtube")
        code, text = self._run()
        self.assertEqual(code, 0)
        self.assertIn("-> tiktok/Trailers", text)
        self.assertIn("pinned to a source site that is switched off", text)
        self.assertNotIn("Held clip", text)

    def test_names_the_source_that_can_never_feed_a_page(self):
        code, text = self._run()
        self.assertIn("Recaps", text)
        self.assertIn("types recap", text)
        self.assertIn("[idle]", text)

    def test_reports_the_daily_cap_and_pacing_instead_of_posting(self):
        self.cfg["post"]["max_per_day"] = 1
        self.cfg["post"]["spacing_minutes"] = 60
        self._clip("yt:promo#hl01", "Teaser", content_type="promo", genre="movie")
        self.st.set_meta("yt:old#hl01", title="old", content_type="promo", genre="movie")
        self.st.mark_edited("yt:old#hl01", str(self.tmp / "out" / "old.mp4"))
        self.st.set_posted("yt:old#hl01", "tiktok", True, url="u", account="default")
        code, text = self._run()
        self.assertIn("daily cap", text)
        self.assertIn("release pacing", text)
        self.assertIn("0 clip(s) on the next automatic run", text)
        self.assertFalse(self.st.d["yt:promo#hl01"].get("posted"), "plan must never post")

    def test_plan_is_read_only(self):
        self._clip("yt:promo#hl01", "Teaser", content_type="promo", genre="movie")
        before = self.cfg["_paths"]["state"].read_text()
        self._run()
        self.assertEqual(self.cfg["_paths"]["state"].read_text(), before,
                         "state.json must be byte-identical after a plan")

    def test_unapproved_clips_are_counted_when_approval_is_on(self):
        self.cfg["post"]["approve"] = True
        self._clip("yt:promo#hl01", "Teaser", content_type="promo", genre="movie")
        code, text = self._run()
        self.assertIn("waiting for ✅", text)
        self.assertIn("0 clip(s) waiting", text, "unapproved clips are not in the queue")


class DashboardPlanTests(unittest.TestCase):
    """The dashboard's Preview button must serve the same text as the CLI."""

    def test_plan_text_is_rendered_for_the_dashboard(self):
        from clipforge.webui import _plan_text
        tmp = Path(tempfile.mkdtemp())
        cfg_path = tmp / "config.json"
        cfg_path.write_text(json.dumps({
            "data_dir": str(tmp),
            "sources": {"whitelist": [{"url": "https://s.test/f", "content_type": "promo",
                                       "genre": "movie"}]},
            "post": {"tiktok": {"enabled": True}},
        }))
        (tmp / "accounts.json").write_text(json.dumps(ACCOUNTS))
        with mock.patch.dict(os.environ, {"CLIPFORGE_ACCOUNTS_FILE": str(tmp / "accounts.json")}):
            text = _plan_text(load_config(str(cfg_path)))
        self.assertIn("[queue]", text)
        self.assertIn("[sources]", text)
        self.assertIn("https://s.test/f", text)

    def test_plan_text_never_raises(self):
        from clipforge.webui import _plan_text
        text = _plan_text({})  # nonsense config: the dashboard must survive it
        self.assertTrue(text)
        self.assertIn("preview", text.lower())


if __name__ == "__main__":
    unittest.main()
