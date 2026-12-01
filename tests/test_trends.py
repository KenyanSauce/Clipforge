"""Trend discovery: live signals in, clip ideas out, and no invented topics."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import main as M
from clipforge import discover
from clipforge import fetch as F
from clipforge import scoring, trends, webui

RSS_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
<title>Daily Search Trends</title>
<item>
  <title>gta 6</title>
  <ht:approx_traffic>500,000+</ht:approx_traffic>
  <ht:news_item><ht:news_item_title>New GTA 6 trailer breaks records</ht:news_item_title></ht:news_item>
</item>
<item><title>storm warning</title></item>
</channel></rss>"""


REDDIT_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<entry><title>GTA 6 is out</title><category term="gaming"/></entry>
<entry><title>Storm warning</title><category term="weather"/></entry>
</feed>"""


class _Resp:
    status_code = 200

    def __init__(self, content=b"", body=None):
        self.content = content
        self._body = body if body is not None else {}

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


def _local_cfg(tmp: Path) -> dict:
    data = tmp / "data"
    data.mkdir(parents=True, exist_ok=True)
    for name in ("raw", "out"):
        (data / name).mkdir(parents=True, exist_ok=True)
    return {"_paths": {"data": data, "state": data / "state.json",
                       "out": data / "out", "raw": data / "raw"},
            "ai": {"enabled": True, "base_url": "http://127.0.0.1:11434/v1",
                   "model": "phi4-mini:latest", "auto_model": False, "timeout": 5}}


class SignalTests(unittest.TestCase):
    def test_google_trends_parses_topic_traffic_and_headline(self):
        got = trends.google_trends("US", get=lambda *a, **k: _Resp(content=RSS_XML))
        self.assertEqual([g["topic"] for g in got], ["gta 6", "storm warning"])
        self.assertEqual(got[0]["heat"], "500,000+")
        self.assertIn("trailer", got[0]["detail"])
        self.assertEqual(got[1]["detail"], "")

    def test_reddit_keeps_titles_and_drops_nsfw(self):
        body = {"data": {"children": [
            {"data": {"title": "GTA 6 is out", "score": 1200, "subreddit": "gaming"}},
            {"data": {"title": "something else", "over_18": True}},
        ]}}
        got = trends.reddit(get=lambda *a, **k: _Resp(body=body))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["topic"], "GTA 6 is out")
        self.assertEqual(got[0]["heat"], "1,200 pts")
        self.assertEqual(got[0]["detail"], "r/gaming")

    def test_the_public_rss_feed_stands_in_for_the_blocked_json(self):
        seen: list[str] = []

        def get(url, **kw):
            seen.append(url)
            if "hot.json" in url:
                class Blocked(_Resp):
                    status_code = 403
                return Blocked()
            return _Resp(content=REDDIT_ATOM)

        got = trends.reddit(get=get)
        self.assertEqual([g["topic"] for g in got], ["GTA 6 is out", "Storm warning"])
        self.assertEqual(got[0]["detail"], "r/gaming")
        self.assertEqual(got[0]["heat"], "")   # RSS has no score; never invent one
        self.assertIn("/.rss", seen[1])

    def test_a_blocked_reddit_says_how_to_unblock_it(self):
        class Blocked(_Resp):
            status_code = 403

            def raise_for_status(self):
                raise AssertionError("the actionable error must win")

        with self.assertRaises(RuntimeError) as ctx:
            trends.reddit(get=lambda *a, **k: Blocked())
        self.assertIn("HTTP 403", str(ctx.exception))
        self.assertIn("reddit.com/prefs/apps", str(ctx.exception))

    def test_a_client_token_switches_to_the_authenticated_api(self):
        seen: dict = {}
        body = {"data": {"children": [
            {"data": {"title": "GTA 6", "score": 5, "subreddit": "gaming"}}]}}

        def get(url, headers=None, timeout=None):
            seen.update(url=url, headers=headers or {})
            return _Resp(body=body)

        got = trends.reddit(get=get, token="tok")
        self.assertIn("oauth.reddit.com", seen["url"])
        self.assertEqual(seen["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(got[0]["topic"], "GTA 6")

    def test_no_reddit_app_means_no_token_request(self):
        post = mock.Mock()
        self.assertEqual(trends.reddit_token({}, post=post), "")
        post.assert_not_called()

    def test_collect_uses_the_configured_reddit_app(self):
        cfg = {"reddit": {"client_id": "id", "client_secret": "secret"}}
        with mock.patch.object(trends, "reddit_token", return_value="tok") as tok, \
             mock.patch.object(trends, "google_trends", return_value=[]), \
             mock.patch.object(trends, "youtube", return_value=[]), \
             mock.patch.object(trends, "reddit", return_value=[
                 {"topic": "gta 6", "source": "reddit", "heat": "", "detail": ""}]):
            rep = trends.collect(per_source=5, cfg=cfg)
        tok.assert_called_once_with(cfg)
        self.assertEqual(rep["sources"]["reddit"]["via"], "authenticated")

    def test_youtube_chart_reads_snippet_and_views(self):
        class Req:
            def execute(self):
                return {"items": [{"snippet": {"title": "GTA 6 moment",
                                               "channelTitle": "Somewhere"},
                                   "statistics": {"viewCount": "4200"}}]}

        class Videos:
            def list(self, **kw):
                self.kw = kw
                return Req()

        class Svc:
            def videos(self):
                return Videos()

        with mock.patch.object(trends, "_youtube_tokens",
                               return_value=["secrets/token_youtube.json"]), \
             mock.patch("clipforge.posters.youtube._service", return_value=Svc()):
            got = trends.youtube("US", 5)
        self.assertEqual(got[0]["topic"], "GTA 6 moment")
        self.assertEqual(got[0]["heat"], "4,200 views")
        self.assertEqual(got[0]["detail"], "Somewhere")

    def test_youtube_falls_back_to_a_working_channel(self):
        class Req:
            def execute(self):
                return {"items": [{"snippet": {"title": "Live chart",
                                               "channelTitle": "C"},
                                   "statistics": {"viewCount": "7"}}]}

        class Svc:
            def videos(self):
                return self

            def list(self, **kw):
                return Req()

        calls = []

        def service(token_file):
            calls.append(token_file)
            if token_file == "dead.json":
                raise RuntimeError("invalid_grant: Token has been expired or revoked")
            return Svc()

        with mock.patch.object(trends, "_youtube_tokens",
                               return_value=["dead.json", "live.json"]), \
             mock.patch("clipforge.posters.youtube._service", side_effect=service):
            got = trends.youtube("US", 5)
        self.assertEqual(calls, ["dead.json", "live.json"])
        self.assertEqual(got[0]["topic"], "Live chart")

    def test_youtube_without_a_connection_does_not_start_an_oauth_flow(self):
        with mock.patch.object(trends, "_youtube_tokens", return_value=[]), \
             mock.patch("clipforge.posters.youtube._service") as service:
            with self.assertRaises(RuntimeError) as caught:
                trends.youtube("US", 5)
        service.assert_not_called()
        self.assertIn("no YouTube channel", str(caught.exception))

    def test_youtube_names_a_dead_token_after_every_channel_fails(self):
        with mock.patch.object(trends, "_youtube_tokens",
                               return_value=["a.json", "b.json"]), \
             mock.patch("clipforge.posters.youtube._service",
                        side_effect=RuntimeError("invalid_grant")):
            with self.assertRaises(RuntimeError) as caught:
                trends.youtube("US", 5)
        self.assertIn("reconnect", str(caught.exception))

    def test_an_echoed_or_generic_why_borrows_the_headline_detail(self):
        signals = [{"topic": "cranston car dealership tire theft", "source": "google",
                    "detail": "$55,000 worth of tires and rims stolen from 9 vehicles"}]
        got = trends.concrete_whys([
            {"topic": "Cranston Car Dealership Tire Theft", "genre": "news",
             "queries": ["cranston tire theft"],
             "why": "Cranston car dealership tire theft"},
            {"topic": "Storm warning", "genre": "news", "queries": ["storm"],
             "why": "A dramatic moment with a person reacting to the situation."},
            {"topic": "Cranston Car Dealership Tire Theft", "genre": "news",
             "queries": ["cranston tire theft"],
             "why": "Nine cars stripped of $55,000 in tires in one night"},
        ], signals)
        self.assertIn("$55,000", got[0]["why"])
        # no matching headline: drop the filler instead of forwarding it
        self.assertEqual(got[1]["why"], "")
        # a concrete model answer is not overwritten
        self.assertEqual(got[2]["why"],
                         "Nine cars stripped of $55,000 in tires in one night")

    def test_render_pulls_an_idea_with_its_own_genre(self):
        text = trends.render({"signals": [{"topic": "storm warning", "source": "google"}],
                              "topics": [
            {"topic": "Storm warning", "genre": "news",
             "queries": ["storm flooding"], "why": "Coastal towns flood"}]})
        self.assertIn('--genre news', text)
        self.assertNotIn('--genre celebrity', text)

    def test_one_blocked_source_does_not_empty_the_report(self):
        with mock.patch.object(trends, "google_trends", side_effect=OSError("blocked")), \
             mock.patch.object(trends, "reddit", return_value=[
                 {"topic": "gta 6", "source": "reddit", "heat": "", "detail": ""}]), \
             mock.patch.object(trends, "youtube", side_effect=ImportError("no client")):
            rep = trends.collect(per_source=5)
        self.assertEqual([s["topic"] for s in rep["signals"]], ["gta 6"])
        self.assertEqual(rep["sources"]["google"]["count"], 0)
        self.assertIn("blocked", rep["sources"]["google"]["error"])
        self.assertIn("missing dependency", rep["sources"]["youtube"]["error"])

    def test_one_word_spikes_are_dropped_even_with_a_headline(self):
        with mock.patch.object(trends, "google_trends", return_value=[
                {"topic": "white", "source": "google", "heat": "1000+", "detail": ""},
                {"topic": "mirror", "source": "google", "heat": "100+",
                 "detail": "Manchester City charges"},
                {"topic": "gta6 pc port", "source": "google", "heat": "1000+",
                 "detail": "Rockstar squashes recompilation"}]), \
             mock.patch.object(trends, "reddit", return_value=[]), \
             mock.patch.object(trends, "youtube", return_value=[]):
            rep = trends.collect(per_source=5)
        self.assertEqual([s["topic"] for s in rep["signals"]], ["gta6 pc port"])
        self.assertEqual(rep["dropped"], 2)

    def test_service_ads_are_dropped_before_the_model(self):
        with mock.patch.object(trends, "google_trends", return_value=[
                {"topic": "car accident attorney", "source": "google",
                 "heat": "500+", "detail": ""},
                {"topic": "gta 6 pc port", "source": "google", "heat": "",
                 "detail": ""}]), \
             mock.patch.object(trends, "reddit", return_value=[]), \
             mock.patch.object(trends, "youtube", return_value=[]):
            rep = trends.collect(per_source=5)
        self.assertEqual([s["topic"] for s in rep["signals"]], ["gta 6 pc port"])
        self.assertEqual(rep["dropped"], 1)

    def test_a_blocked_source_error_keeps_its_actionable_part(self):
        msg = ("Reddit refused this network (HTTP 403). The free anonymous feed "
               "is blocked from many hosts — add reddit.client_id and "
               "reddit.client_secret (a free 'web app' at reddit.com/prefs/apps)")
        with mock.patch.object(trends, "google_trends", return_value=[]), \
             mock.patch.object(trends, "youtube", return_value=[]), \
             mock.patch.object(trends, "reddit_token", return_value=""), \
             mock.patch.object(trends, "reddit", side_effect=RuntimeError(msg)):
            rep = trends.collect(per_source=5)
        self.assertIn("reddit.com/prefs/apps", rep["sources"]["reddit"]["error"])

    def test_channel_genres_trusts_the_whitelist_first(self):
        cfg = {"sources": {"whitelist": [{"url": "https://x", "genre": "celebrity"},
                                          "https://y"],
                            "discover": {"queries": {"movie": ["film"]}}}}
        self.assertEqual(trends.channel_genres(cfg), ["celebrity"])

    def test_channel_genres_falls_back_to_discovery_buckets(self):
        cfg = {"sources": {"whitelist": ["https://y"],
                            "discover": {"queries": {"movie": ["film"],
                                                      "news": ["report"]}}}}
        self.assertEqual(trends.channel_genres(cfg), ["movie", "news"])

    def test_duplicate_stories_are_kept_once(self):
        same = {"topic": "GTA 6!", "source": "reddit", "heat": "", "detail": ""}
        other = {**same, "topic": "gta 6", "source": "google"}
        with mock.patch.object(trends, "google_trends", return_value=[other]), \
             mock.patch.object(trends, "reddit", return_value=[same]), \
             mock.patch.object(trends, "youtube", return_value=[]):
            rep = trends.collect(per_source=5)
        self.assertEqual(len(rep["signals"]), 1)


class IdeaTests(unittest.TestCase):
    def test_parse_accepts_a_clean_answer(self):
        got = trends.parse_topics(json.dumps({"topics": [
            {"topic": "GTA 6 reactions", "genre": "celebrity",
             "queries": ["gta 6 reaction"], "why": "everyone is reacting"}]}))
        self.assertEqual(got[0]["genre"], "celebrity")
        self.assertEqual(got[0]["queries"], ["gta 6 reaction"])

    def test_parse_sanitises_junk_instead_of_trusting_it(self):
        got = trends.parse_topics(json.dumps({"topics": [
            {"topic": "  GTA   6  ", "genre": "not-a-genre"},
            {"topic": ""}, "nope"]}))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["topic"], "GTA 6")
        self.assertEqual(got[0]["genre"], "auto")
        self.assertEqual(got[0]["queries"], ["GTA 6"])   # never empty

    def test_parse_drops_the_same_story_twice(self):
        got = trends.parse_topics(json.dumps({"topics": [
            {"topic": "GTA 6 reveal", "queries": ["gta 6 reaction"]},
            {"topic": "GTA 6 reactions", "queries": ["gta 6 reaction"]},
            {"topic": "Cricket final", "queries": ["aus vs eng"]}]}))
        self.assertEqual([t["topic"] for t in got],
                         ["GTA 6 reveal", "Cricket final"])

    def test_parse_rejects_non_json(self):
        self.assertIsNone(trends.parse_topics("I think GTA 6 is trending"))
        self.assertIsNone(trends.parse_topics('{"topics": "nope"}'))

    def test_a_model_answer_is_used_and_cached(self):
        cfg = _local_cfg(Path(self.tmp.name))
        cache = Path(self.tmp.name) / "cache.json"
        answer = {"choices": [{"message": {"content": json.dumps({"topics": [
            {"topic": "GTA 6 reactions", "genre": "celebrity",
             "queries": ["gta 6 reaction"], "why": "reaction bait"}]})}}]}
        signals = [{"topic": "gta 6", "source": "google", "heat": "", "detail": ""}]
        with mock.patch.object(scoring, "_post", return_value=answer) as post:
            got = trends.suggest(cfg["ai"], signals, cache_path=cache)
            again = trends.suggest(cfg["ai"], signals, cache_path=cache)
        self.assertEqual(got[0]["topic"], "GTA 6 reactions")
        self.assertEqual(again, got)
        self.assertEqual(post.call_count, 1)   # same headlines + model = free

    def test_a_bad_answer_returns_none_with_the_reason(self):
        cfg = _local_cfg(Path(self.tmp.name))
        why: dict = {}
        with mock.patch.object(scoring, "_post", return_value={
                "choices": [{"message": {"content": "no json here"}}]}):
            got = trends.suggest(cfg["ai"], [{"topic": "gta 6"}], why=why)
        self.assertIsNone(got)
        self.assertIn("usable topics", why["error"])
        self.assertEqual(why["task"], "trends")

    def test_a_thinking_only_answer_is_named_as_such(self):
        cfg = _local_cfg(Path(self.tmp.name))
        why: dict = {}
        with mock.patch.object(scoring, "_post", return_value={"choices": [{
                "message": {"content": "", "reasoning_content": "let me think"}}]}):
            self.assertIsNone(trends.suggest(cfg["ai"], [{"topic": "x"}], why=why))
        self.assertIn("thinking model", why["error"])

    def test_fallback_guesses_genre_and_keeps_the_signal_as_the_query(self):
        got = trends.fallback([{"topic": "GTA 6 reaction", "source": "google"},
                               {"topic": "election result", "source": "reddit"}], limit=2)
        self.assertEqual(got[0]["genre"], "celebrity")
        self.assertEqual(got[1]["genre"], "news")
        self.assertEqual(got[0]["queries"], ["GTA 6 reaction"])
        self.assertEqual(got[0]["source"], "signal")

    def test_reuse_counts_are_cached_and_expire(self):
        cache = Path(self.tmp.name) / "reuse.json"
        topics = [{"topic": "GTA 6", "queries": ["gta 6 reaction"]}]
        calls: list[str] = []

        def extract(url, flat=True):
            calls.append(url)
            return {"entries": [{"id": "a"}]}

        first = trends.check_reuse(topics, extract=extract, cache_path=cache)
        again = trends.check_reuse(topics, extract=extract, cache_path=cache)
        self.assertEqual(first, again)
        self.assertEqual(first[0]["candidates"], 1)
        self.assertEqual(len(calls), 1)      # the second scan reused the count
        data = json.loads(cache.read_text())
        for row in data.values():
            row["at"] -= 7 * 3600           # older than REUSE_TTL_H
        cache.write_text(json.dumps(data))
        trends.check_reuse(topics, extract=extract, cache_path=cache)
        self.assertEqual(len(calls), 2)      # expired entries are re-probed

    def test_check_reuse_probes_every_idea_the_card_shows(self):
        topics = [{"topic": f"idea {i}", "queries": [f"query {i}"]}
                  for i in range(5)]
        with mock.patch.object(trends, "reusable", side_effect=lambda q, extract=None: {
                "query": q, "cc": True, "candidates": 2}) as probe:
            got = trends.check_reuse(topics)
        self.assertEqual(len(got), 5)
        self.assertEqual(probe.call_count, 5)

    def test_a_checked_scan_does_not_print_the_not_run_hint(self):
        text = trends.render({"topics": [{"topic": "GTA 6"}], "searched": True,
                              "signals": [{"topic": "gta 6"}],
                              "reuse": [{"topic": "GTA 6", "query": "gta 6",
                                         "cc": True, "candidates": 2}]})
        self.assertNotIn("Licence check not run", text)
        self.assertIn("2 candidate(s)", text)

    def test_check_reuse_reports_an_empty_licence_pool(self):
        topics = [{"topic": "GTA 6", "queries": ["gta 6 reaction"]}]
        with mock.patch.object(trends, "reusable",
                               return_value={"query": "gta 6 reaction",
                                             "cc": True, "candidates": 0}):
            got = trends.check_reuse(topics)
        self.assertEqual(got[0]["candidates"], 0)
        self.assertIn("not licenced for reuse", trends.render(
            {"geo": "US", "sources": {}, "signals": [{"topic": "gta 6"}],
             "topics": topics, "reuse": got}))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()


class ReportTests(unittest.TestCase):
    """The scan is saved so the dashboard and discovery can reuse it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _local_cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _scan(self):
        return {"geo": "US", "sources": {},
                "signals": [{"topic": "gta 6"}],
                "topics": [{"topic": "GTA 6 reactions", "genre": "celebrity",
                            "queries": ["gta 6 reaction", "gta 6 stream"]},
                           {"topic": "Cricket", "genre": "sports",
                            "queries": ["aus vs eng"]}]}

    def test_new_marks_only_ideas_absent_from_the_last_scan(self):
        trends.save(self.cfg, {"topics": [{"topic": "GTA 6 reactions"},
                                         {"topic": "Cricket"}]})
        prev = trends.load(self.cfg)
        got = trends.mark_new([{"topic": "gta 6 reactions"},
                               {"topic": "Nvidia decline"}], prev)
        self.assertEqual([g["new"] for g in got], [False, True])
        # a renamed headline with the same search query is the same story
        renamed = trends.mark_new([{"topic": "GTA 6 reveal",
                                    "queries": ["gta 6 reactions"]}], prev)
        self.assertFalse(renamed[0]["new"])
        # the first scan has nothing to compare against: everything is new
        self.assertTrue(all(t["new"] for t in trends.mark_new(
            [{"topic": "anything"}], None)))

    def test_a_scan_is_saved_and_loaded_with_its_age(self):
        self.assertTrue(trends.save(self.cfg, self._scan()))
        got = trends.load(self.cfg)
        self.assertEqual(got["topics"][0]["topic"], "GTA 6 reactions")
        self.assertLess(got["age_hours"], 1)
        self.assertFalse(got["stale"])
        self.assertIsNotNone(trends.load(self.cfg, max_age_h=12))

    def test_a_stale_scan_is_shown_but_not_discovered_from(self):
        trends.save(self.cfg, self._scan())
        path = trends.report_path(self.cfg)
        body = json.loads(path.read_text())
        body["at"] -= 48 * 3600
        path.write_text(json.dumps(body))
        self.assertTrue(trends.load(self.cfg)["stale"])
        self.assertIsNone(trends.load(self.cfg, max_age_h=12))
        self.assertEqual(trends.discover_queries(self.cfg), [])

    def test_discover_queries_keep_the_ideas_genre(self):
        trends.save(self.cfg, self._scan())
        self.assertEqual(trends.discover_queries(self.cfg, topics=2),
                         [("gta 6 reaction", "celebrity"),
                          ("gta 6 stream", "celebrity"),
                          ("aus vs eng", "sports")])

    def test_angles_map_each_query_to_the_ideas_reason(self):
        scan = self._scan()
        scan["topics"][0]["why"] = "everyone is reacting to the reveal"
        scan["topics"][1]["why"] = "the series is decided today"
        trends.save(self.cfg, scan)
        got = trends.angles(self.cfg, topics=1)
        self.assertEqual(got["gta 6 reaction"], "everyone is reacting to the reveal")
        self.assertNotIn("aus vs eng", got)
        self.assertEqual(trends.angles(self.cfg, max_age_h=0), {})
        # None means every row, for a whitelist source outside the top ideas
        self.assertEqual(trends.angles(self.cfg, topics=None)["aus vs eng"],
                         "the series is decided today")

    def test_an_unreadable_report_is_not_an_error(self):
        trends.report_path(self.cfg).write_text("{not json")
        self.assertIsNone(trends.load(self.cfg))
        self.assertEqual(trends.discover_queries(self.cfg), [])


class DiscoveryFeedTests(unittest.TestCase):
    def test_trend_queries_are_searched_behind_the_cc_filter(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        cfg["sources"] = {"whitelist": [], "discover": {
            "enabled": True, "per_run": 5, "per_genre": 2,
            "require_cc": True, "trend_topics": 1,
            "queries": {"movie": ["public domain film"]}}}
        trends.save(cfg, {"topics": [{"topic": "GTA 6 reactions",
                                       "genre": "celebrity",
                                       "queries": ["gta 6 reaction"]}]})
        urls: list[str] = []

        def extract(url, flat=True):
            urls.append(url)
            return {"entries": []}

        discover.find(cfg, extract=extract)
        self.assertTrue(any("gta+6+reaction" in u for u in urls))
        self.assertTrue(all(discover.CC_FILTER in u for u in urls),
                        "a trend search must never drop the licence filter")
        # interleaved, so a small per_run still searches the stable pool first
        self.assertIn("public+domain+film", urls[0])
        self.assertIn("gta+6+reaction", urls[1])


    def test_a_trend_find_carries_the_angle_to_the_copy_step(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        cfg["sources"] = {"whitelist": [], "discover": {
            "enabled": True, "per_run": 1, "per_genre": 1, "queries": {}}}
        trends.save(cfg, {"topics": [{"topic": "GTA 6", "genre": "celebrity",
                                       "queries": ["gta 6 reaction"],
                                       "why": "everyone is reacting"}]})

        def extract(url, flat=True):
            if flat:
                return {"entries": [{"id": "abc"}]}
            return {"license": "Creative Commons Attribution", "uploader": "who"}

        got = discover.find(cfg, extract=extract)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["angle"], "everyone is reacting")

    def test_a_plain_search_has_no_angle(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        cfg["sources"] = {"whitelist": [], "discover": {
            "enabled": True, "per_run": 1, "per_genre": 1, "use_trends": False,
            "queries": {"movie": ["public domain film"]}}}

        def extract(url, flat=True):
            if flat:
                return {"entries": [{"id": "abc"}]}
            return {"license": "public domain", "uploader": "who"}

        got = discover.find(cfg, extract=extract)
        self.assertEqual(got[0]["angle"], "")


class SpawnTests(unittest.TestCase):
    def test_the_dashboard_trends_job_runs_the_reuse_check(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        with mock.patch("clipforge.webui.subprocess.Popen") as popen, \
             mock.patch("clipforge.webui._open_log", return_value=io.StringIO()):
            popen.return_value.poll.return_value = None
            res = webui._spawn("trends", cfg)
        self.addCleanup(webui.Handler.procs.pop, "trends", None)
        self.assertTrue(res["started"])
        cmd = popen.call_args[0][0]
        self.assertIn("trends", cmd)
        self.assertIn("--search", cmd)


class TrendCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _local_cfg(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = M.cmd_trends(self.cfg, **kw)
        return code, buf.getvalue()

    def test_it_prints_signals_and_ideas(self):
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": [{"topic": "gta 6", "source": "google",
                                          "heat": "500,000+", "detail": ""}],
                "sources": {"google": {"count": 1, "error": None}}}), \
             mock.patch("clipforge.trends.suggest", return_value=[
                 {"topic": "GTA 6 reactions", "genre": "celebrity",
                  "queries": ["gta 6 reaction"], "why": "reaction bait"}]):
            code, text = self._run()
        self.assertEqual(code, 0)
        self.assertIn("gta 6", text)
        self.assertIn("GTA 6 reactions", text)
        self.assertIn("ytsearch5:gta 6 reaction", text)
        self.assertIn("Licence check not run", text)   # don't read silence as "none"
        self.assertTrue(trends.report_path(self.cfg).exists(),
                        "a scan the dashboard can show must be saved")

    def test_json_shape_and_the_fallback_note(self):
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": [{"topic": "gta 6", "source": "google",
                                          "heat": "", "detail": ""}],
                "sources": {}}), \
             mock.patch("clipforge.trends.suggest", return_value=None):
            code, text = self._run(as_json=True)
        rep = json.loads(text)
        self.assertEqual(code, 0)
        self.assertEqual(rep["topics"][0]["topic"], "gta 6")
        self.assertIn("raw signals", rep["note"])

    def test_json_stays_one_clean_document_when_the_model_fails(self):
        signals = [{"topic": "gta 6", "source": "google", "heat": "", "detail": ""}]
        err = io.StringIO()
        buf = io.StringIO()
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": signals, "sources": {}}), \
             mock.patch.object(scoring, "_post", side_effect=RuntimeError("endpoint down")), \
             redirect_stdout(buf), redirect_stderr(err):
            code = M.cmd_trends(self.cfg, as_json=True)
        rep = json.loads(buf.getvalue())   # diagnostics must not corrupt stdout
        self.assertEqual(code, 0)
        self.assertIn("endpoint down", err.getvalue())
        self.assertEqual(rep["note"], "endpoint down")   # why these are raw signals

    def test_an_unsaved_scan_says_the_dashboard_will_not_see_it(self):
        err = io.StringIO()
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": [{"topic": "gta 6"}], "sources": {}}), \
             mock.patch("clipforge.trends.suggest", return_value=None), \
             mock.patch("clipforge.trends.save", return_value=False), \
             redirect_stderr(err):
            code, _ = self._run()
        self.assertEqual(code, 0)
        self.assertIn("could not save", err.getvalue())

    def test_add_saves_idea_as_a_source_and_keeps_config_comments(self):
        cfgfile = Path(self.tmp.name) / "config.json"
        cfgfile.write_text(json.dumps({
            "data_dir": "data",
            "_comment": "keep me",
            "sources": {"whitelist": ["https://example.com/list"],
                        "_comment_whitelist": "also keep me"}}))
        cfg = M.load_config(str(cfgfile))
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": [{"topic": "gta 6"}], "sources": {}}), \
             mock.patch("clipforge.trends.suggest", return_value=[
                 {"topic": "GTA 6 reactions", "genre": "celebrity",
                  "queries": ["gta 6 reaction"]}]):
            code, text = self._run_with(cfg, as_json=True, add=1)
        rep = json.loads(text)
        self.assertEqual(code, 0)
        self.assertTrue(rep["added"]["added"])
        raw = json.loads(cfgfile.read_text())
        self.assertEqual(raw["_comment"], "keep me")
        self.assertEqual(raw["sources"]["_comment_whitelist"], "also keep me")
        self.assertEqual(raw["sources"]["whitelist"][1],
                         {"url": "ytsearch5:gta 6 reaction",
                          "genre": "celebrity", "every": 24})

    def test_add_refuses_a_duplicate_source(self):
        cfgfile = Path(self.tmp.name) / "config.json"
        cfgfile.write_text(json.dumps({
            "data_dir": "data",
            "sources": {"whitelist": [
                {"url": "ytsearch5:GTA 6 reaction"}]}}))
        cfg = M.load_config(str(cfgfile))
        got = trends.add_source(cfg, "gta 6 reaction", "celebrity")
        self.assertFalse(got["added"])
        self.assertEqual(got["reason"], "already a source")
        self.assertEqual(len(json.loads(cfgfile.read_text())["sources"]["whitelist"]), 1)

    def _run_with(self, cfg, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = M.cmd_trends(cfg, **kw)
        return code, buf.getvalue()

    def test_no_signals_is_a_failed_scan(self):
        with mock.patch("clipforge.trends.collect", return_value={
                "geo": "US", "signals": [], "sources": {}}), \
             mock.patch("clipforge.trends.suggest", return_value=None):
            code, _ = self._run()
        self.assertEqual(code, 1)


class YtsearchSourceTests(unittest.TestCase):
    """A `ytsearchN:topic` whitelist entry is a real, pollable source."""

    def test_a_search_query_yields_downloadable_candidates(self):
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 8,
                         "max_source_duration_seconds": 90},
               "sources": {"whitelist": [
                   {"url": "ytsearch5:gta 6 reaction", "genre": "celebrity"}]}}
        ydl = mock.MagicMock()
        ydl.extract_info.return_value = {"entries": [
            {"id": "abc123", "title": "GTA 6 reaction", "duration": 30}]}
        cm = mock.MagicMock()
        cm.__enter__.return_value = ydl
        cm.__exit__.return_value = False
        with mock.patch("yt_dlp.YoutubeDL", return_value=cm) as ydl_cls:
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(ydl_cls.call_args[0][0]["noplaylist"], True)
        # one age-gated hit must not take the whole search down with it
        self.assertTrue(ydl_cls.call_args[0][0]["ignoreerrors"])
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["id"], "yt:abc123")
        self.assertEqual(got[0]["url"], "https://youtu.be/abc123")
        self.assertEqual(got[0]["genre"], "celebrity")

    def test_a_trend_search_source_inherits_the_angle(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        cfg["fetch"] = {"poll_every_h": 0, "min_source_duration_seconds": 8}
        cfg["sources"] = {"whitelist": [
            {"url": "ytsearch5:GTA 6 reaction", "genre": "celebrity"}]}
        trends.save(cfg, {"topics": [{"topic": "GTA 6", "genre": "celebrity",
                                       "queries": ["gta 6 reaction"],
                                       "why": "everyone is reacting"}]})
        ydl = mock.MagicMock()
        ydl.extract_info.return_value = {"entries": [
            {"id": "abc", "title": "GTA 6", "duration": 30}]}
        cm = mock.MagicMock()
        cm.__enter__.return_value = ydl
        cm.__exit__.return_value = False
        with mock.patch("yt_dlp.YoutubeDL", return_value=cm):
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(got[0]["angle"], "everyone is reacting")

    def test_a_source_added_from_a_lower_idea_row_keeps_its_angle(self):
        """+ source works on any card row, not only the top trend_topics."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = _local_cfg(Path(tmp.name))
        cfg["fetch"] = {"poll_every_h": 0, "min_source_duration_seconds": 8}
        cfg["sources"] = {"whitelist": [
            {"url": "ytsearch3:Nvidia stock Jensen Huang", "genre": "news"}]}
        trends.save(cfg, {"topics": [
            {"topic": "A", "genre": "news", "queries": ["a query"],
             "why": "why A"},
            {"topic": "B", "genre": "news", "queries": ["b query"],
             "why": "why B"},
            {"topic": "Nvidia Stock Decline", "genre": "news",
             "queries": ["Nvidia stock Jensen Huang"],
             "why": "the stock is falling on CEO drama"}]})
        ydl = mock.MagicMock()
        ydl.extract_info.return_value = {"entries": [
            {"id": "abc", "title": "Nvidia", "duration": 30}]}
        cm = mock.MagicMock()
        cm.__enter__.return_value = ydl
        cm.__exit__.return_value = False
        with mock.patch("yt_dlp.YoutubeDL", return_value=cm):
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(got[0]["angle"], "the stock is falling on CEO drama")

    def test_a_plain_source_has_no_angle(self):
        cfg = {"fetch": {"poll_every_h": 0, "min_source_duration_seconds": 8},
               "sources": {"whitelist": [{"url": "https://x", "genre": "movie"}]}}
        ydl = mock.MagicMock()
        ydl.extract_info.return_value = {"entries": [
            {"id": "abc", "title": "A film", "duration": 30}]}
        cm = mock.MagicMock()
        cm.__enter__.return_value = ydl
        cm.__exit__.return_value = False
        with mock.patch("yt_dlp.YoutubeDL", return_value=cm):
            got = F.fetch_youtube_whitelist(cfg, 5)
        self.assertEqual(got[0]["angle"], "")


if __name__ == "__main__":
    unittest.main()
