"""Per-source destinations: a whitelist link can pin a site and an account."""
import unittest

from clipforge import routing


class RoutingTests(unittest.TestCase):
    def cfg(self, **enabled):
        post = {p: {"enabled": True} for p, on in enabled.items() if on}
        return {"post": post}

    def test_no_pin_keeps_every_enabled_site(self):
        cfg = self.cfg(youtube=True, tiktok=True, instagram=False)
        self.assertEqual(routing.routes(cfg, {}), {"youtube": "", "tiktok": ""})

    def test_a_site_pin_limits_the_clip_to_that_site(self):
        cfg = self.cfg(youtube=True, tiktok=True)
        got = routing.routes(cfg, {"route_platform": "tiktok"})
        self.assertEqual(got, {"tiktok": ""})

    def test_an_account_pin_travels_with_the_site(self):
        cfg = self.cfg(youtube=True)
        got = routing.routes(cfg, {"route_platform": "youtube",
                                   "route_account": "dailysync"})
        self.assertEqual(got, {"youtube": "dailysync"})

    def test_a_pin_to_a_switched_off_site_holds_the_clip(self):
        cfg = self.cfg(youtube=True, tiktok=False)
        self.assertEqual(routing.routes(cfg, {"route_platform": "tiktok"}), {})

    def test_an_account_without_a_site_is_ignored_and_an_unknown_site_clears_both(self):
        self.assertEqual(routing.normalize("", "dailysync"), ("", ""))
        self.assertEqual(routing.normalize("myspace", "x"), ("", ""))

    def test_labels_name_the_linked_account_when_it_exists(self):
        cfg = self.cfg(youtube=True)
        self.assertEqual(routing.routes(cfg, {"route_platform": "youtube"}),
                         {"youtube": ""})
        self.assertTrue(routing.label("youtube"))
        self.assertTrue(routing.label("youtube", "missing-account").startswith("YouTube/"))
