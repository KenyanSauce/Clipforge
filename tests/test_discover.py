"""Self-sourcing: only footage whose licence allows reuse, credited, per run."""
import tempfile
import unittest
from pathlib import Path

from clipforge import compliance, discover
from clipforge.state import State

CC = "Creative Commons Attribution license (reuse allowed)"
STD = "Standard YouTube License"


def cfg(**disc):
    d = {"enabled": True, "per_run": 2, "per_genre": 1, "require_cc": True,
         "queries": {"movie": ["public domain film"]}}
    d.update(disc)
    return {"sources": {"whitelist": [], "discover": d}}


class FakeSearch:
    """Fake yt-dlp: a search listing, then per-video full metadata."""

    def __init__(self, listing, licences):
        self.listing = listing        # [(video_id, title)]
        self.licences = licences      # {video_id: licence or None}
        self.calls: list[tuple[str, bool]] = []

    def __call__(self, url, flat=True):
        self.calls.append((url, flat))
        if flat:
            return {"entries": [{"id": vid, "title": t, "url": f"https://youtu.be/{vid}"}
                                for vid, t in self.listing]}
        vid = url.rsplit("/", 1)[-1]
        return {"id": vid, "license": self.licences.get(vid),
                "uploader": f"chan-{vid}"}


class LicenceTests(unittest.TestCase):
    def test_cc_and_public_domain_are_reusable(self):
        self.assertTrue(discover.licence_ok({"license": CC}))
        self.assertTrue(discover.licence_ok({"license": "Public Domain"}))

    def test_standard_licence_is_not(self):
        self.assertFalse(discover.licence_ok({"license": STD}))

    def test_unreadable_licence_is_not_reusable(self):
        self.assertFalse(discover.licence_ok({}))
        self.assertFalse(discover.licence_ok({"license": None}))
        self.assertFalse(discover.licence_ok({"license": "  "}))

    def test_require_cc_off_accepts_everything(self):
        self.assertTrue(discover.licence_ok({}, require_cc=False))


class SearchTests(unittest.TestCase):
    def test_search_url_carries_the_cc_filter(self):
        url = discover.search_url("public domain film")
        self.assertIn("youtube.com/results", url)
        self.assertIn(discover.CC_FILTER, url)
        self.assertIn("public+domain+film", url)

    def test_unfiltered_url_when_asked(self):
        self.assertNotIn("sp=", discover.search_url("x", cc=False))


class FindTests(unittest.TestCase):
    def test_disabled_means_no_work(self):
        search = FakeSearch([], {})
        self.assertEqual(discover.find(cfg(enabled=False), extract=search), [])
        self.assertEqual(search.calls, [])

    def test_only_reusable_videos_are_returned(self):
        search = FakeSearch([("a", "cc one"), ("b", "standard one"), ("c", "pd one")],
                            {"a": CC, "b": STD, "c": None})
        rows = discover.find(cfg(per_run=5, per_genre=5), extract=search)
        self.assertEqual([r["url"] for r in rows], ["https://youtu.be/a"])

    def test_unreadable_licence_is_skipped_not_assumed(self):
        search = FakeSearch([("a", "no licence field")], {"a": None})
        self.assertEqual(discover.find(cfg(), extract=search), [])

    def test_flat_id_results_get_a_followable_watch_url(self):
        """Flat search results may carry only the video id in `url`."""
        seen = []

        def extract(url, flat=True):
            seen.append((url, flat))
            if flat:
                return {"entries": [{"id": "abc123", "title": "cc", "url": "abc123"}]}
            return {"id": "abc123", "license": CC, "uploader": "chan"}

        row = discover.find(cfg(), extract=extract)[0]
        self.assertEqual(row["url"], "https://www.youtube.com/watch?v=abc123")
        self.assertIn((row["url"], False), seen)

    def test_entry_is_whitelist_shaped_and_credited(self):
        search = FakeSearch([("a", "cc")], {"a": CC})
        row = discover.find(cfg(), extract=search)[0]
        self.assertEqual(row["genre"], "movie")
        self.assertEqual(row["content_type"], "clip")
        self.assertIn("chan-a", row["source_name"])
        self.assertTrue(row["discovered"])
        self.assertIn("Creative Commons", row["license"])

    def test_limit_and_per_genre(self):
        listing = [(f"v{i}", f"t{i}") for i in range(6)]
        search = FakeSearch(listing, {f"v{i}": CC for i in range(6)})
        self.assertEqual(len(discover.find(cfg(per_run=2, per_genre=5), extract=search)), 2)
        search = FakeSearch(listing, {f"v{i}": CC for i in range(6)})
        c = cfg(per_run=5, per_genre=1, queries={"movie": ["a"], "ted": ["b"]})
        self.assertEqual(len(discover.find(c, extract=search)), 2)

    def test_flat_query_list_form(self):
        search = FakeSearch([("a", "cc")], {"a": CC})
        c = cfg(queries=[{"query": "talks", "genre": "ted"}])
        self.assertEqual(discover.find(c, extract=search)[0]["genre"], "ted")

    def test_a_search_failure_does_not_raise(self):
        def boom(url, flat=True):
            raise RuntimeError("blocked")
        self.assertEqual(discover.find(cfg(), extract=boom), [])

    def test_already_used_videos_are_not_picked_again(self):
        d = Path(tempfile.mkdtemp())
        st = State(d / "state.json")
        search = FakeSearch([("a", "cc"), ("b", "cc")], {"a": CC, "b": CC})
        first = discover.find(cfg(per_run=1), state=st, extract=search)
        self.assertEqual(len(first), 1)
        second = discover.find(cfg(per_run=5, per_genre=5), state=st, extract=search)
        self.assertEqual([r["url"] for r in second], ["https://youtu.be/b"])


class MergeTests(unittest.TestCase):
    def test_merge_is_per_run_and_does_not_touch_the_config(self):
        c = cfg()
        merged = discover.merge(c, [{"url": "https://youtu.be/a"}])
        self.assertEqual(merged["sources"]["whitelist"], [{"url": "https://youtu.be/a"}])
        self.assertEqual(c["sources"]["whitelist"], [])

    def test_merge_keeps_the_whitelist(self):
        c = cfg()
        c["sources"]["whitelist"] = [{"url": "https://archive.org/details/x"}]
        merged = discover.merge(c, [{"url": "https://youtu.be/a"}])
        self.assertEqual(len(merged["sources"]["whitelist"]), 2)
        self.assertEqual(c["sources"]["whitelist"][0]["url"], "https://archive.org/details/x")

    def test_merge_with_nothing_is_a_noop(self):
        c = cfg()
        self.assertIs(discover.merge(c, []), c)


class ComplianceSourcingTests(unittest.TestCase):
    def test_cc_gate_is_reported_ok(self):
        rows = [r for r in compliance.checks(
            {"post": {"mode": "manual"}, "sources": {"discover": {"enabled": True,
                                                                  "require_cc": True}}})
                if r["area"] == "sourcing"]
        self.assertEqual(rows[0]["level"], "ok")

    def test_turning_the_cc_gate_off_is_a_risk(self):
        rows = [r for r in compliance.checks(
            {"post": {"mode": "manual"}, "sources": {"discover": {"enabled": True,
                                                                  "require_cc": False}}})
                if r["area"] == "sourcing"]
        self.assertEqual(rows[0]["level"], "risk")


if __name__ == "__main__":
    unittest.main()
