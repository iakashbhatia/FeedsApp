"""Tests for check_feeds.py. Run with: python3 -m unittest discover -s tests -v"""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, time as dtime, timezone
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import check_feeds as c  # noqa: E402

PT = ZoneInfo("America/Los_Angeles")
BLOG = c.Feed(name="AWS News Blog", url="https://blog.example/feed/", site="https://blog.example/", top_weight=30)
NEWS = c.Feed(name="AWS What's New", url="https://news.example/feed/", site="https://news.example/", max_individual=5)


def pt(text: str) -> datetime:
    """A Pacific wall-clock time, as the UTC moment the script works with."""
    return datetime.fromisoformat(text).replace(tzinfo=PT).astimezone(timezone.utc)


def daily(**changes) -> c.DailyTop:
    settings = dict(
        label="re:Invent",
        start=date(2026, 11, 29),
        end=date(2026, 12, 5),
        send_at=dtime(18, 0),
        zone=PT,
        count=10,
        pause_regular_alerts=True,
        focus=("Amazon Bedrock", "agent"),
    )
    settings.update(changes)
    return c.DailyTop(**settings)


def post(key: str, title: str = "", *, when: str = "2026-11-30T09:00", link: str = "", description: str = "") -> dict:
    return {
        "guid": f"id-{key}",
        "title": title or f"Post {key}",
        "link": link or f"https://example.com/{key}",
        "pubDate": format_datetime(datetime.fromisoformat(when).replace(tzinfo=PT)),
        "description": description,
    }


def rss(posts: list[dict]) -> bytes:
    parts = ['<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Test</title>']
    for entry in posts:
        parts.append("<item>")
        for tag in ("title", "link", "guid", "pubDate", "description"):
            if entry.get(tag):
                parts.append(f"<{tag}>{escape(entry[tag])}</{tag}>")
        parts.append("</item>")
    parts.append("</channel></rss>")
    return "".join(parts).encode("utf-8")


class FakeWeb:
    """Stands in for fetch_feed: answers from a dict of URL -> feed bytes (or an exception to raise)."""

    def __init__(self, pages: dict) -> None:
        self.pages = pages
        self.requested: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.requested.append(url)
        answer = self.pages.get(url, c.RequestFailed("fetch failed: HTTP 404 Not Found"))
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeNotifier:
    def __init__(self, fail_after: int | None = None, gap: float = 0.0) -> None:
        self.sent: list[dict] = []
        self.fail_after = fail_after
        self.gap = gap

    def send(self, payload: dict) -> None:
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise c.RequestFailed("notification failed: HTTP 503 Service Unavailable")
        self.sent.append(payload)


def state_with(feed: c.Feed, seen_keys: list[str]) -> dict:
    return {"version": 1, "feeds": {feed.url: {"name": feed.name, "seen": [f"id-{k}" for k in seen_keys]}}}


def entry(key: str, title: str, *, feed: c.Feed = NEWS, link: str = "", links=(), summary: str = "", when: str = "") -> dict:
    return {
        "feed": feed.url,
        "feed_name": feed.name,
        "site": feed.site,
        "weight": feed.top_weight,
        "id": f"id-{key}",
        "title": title,
        "link": link or f"https://example.com/{key}",
        "summary": summary,
        "links": list(links),
        "published": when,
        "gathered": "",
    }


WEIGHTS = {BLOG.url: BLOG.top_weight, NEWS.url: NEWS.top_weight}


class WebTestCase(unittest.TestCase):
    def use_web(self, pages: dict) -> FakeWeb:
        web = FakeWeb(pages)
        patcher = mock.patch.object(c, "fetch_feed", web)
        patcher.start()
        self.addCleanup(patcher.stop)
        return web


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def write(self, data) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(data, handle)
        handle.close()
        self.addCleanup(os.unlink, handle.name)
        return Path(handle.name)

    def config(self, **top) -> dict:
        settings = {"start": "2026-11-29", "end": "2026-12-05", "timezone": "America/Los_Angeles"}
        settings.update(top)
        return {"feeds": [{"url": "https://a.example/feed"}], "daily_top": settings}

    def test_daily_top_is_read_with_defaults(self):
        feeds, top = c.load_config(self.write(self.config(label="re:Invent", focus=[" Bedrock "])))
        self.assertEqual(feeds[0].top_weight, 0)
        self.assertEqual((top.start, top.end), (date(2026, 11, 29), date(2026, 12, 5)))
        self.assertEqual((top.send_at, top.count, top.pause_regular_alerts), (dtime(18, 0), 10, True))
        self.assertEqual(top.focus, ("Bedrock",))
        self.assertEqual(top.title, "re:Invent")

    def test_no_daily_top_or_turned_off(self):
        self.assertIsNone(c.load_config(self.write({"feeds": [{"url": "https://a.example/feed"}]}))[1])
        self.assertIsNone(c.load_config(self.write(self.config(enabled=False)))[1])
        self.assertIsNone(c.load_config(self.write([{"url": "https://a.example/feed"}]))[1], "old list format")

    def test_bad_daily_top_settings_are_explained(self):
        bad = {
            "start": {"start": "Nov 29"},
            "before": {"end": "2026-11-01"},
            "send_at": {"send_at": "6pm"},
            "time zone": {"timezone": "Pacific"},
            "count": {"count": 0},
            "true or false": {"pause_regular_alerts": "yes"},
            "focus": {"focus": "Bedrock"},
        }
        for words, change in bad.items():
            with self.subTest(change=change):
                with self.assertRaises(c.ConfigError) as caught:
                    c.load_config(self.write(self.config(**change)))
                self.assertIn(words, str(caught.exception))
        with self.assertRaises(c.ConfigError):
            c.load_config(self.write({"feeds": [{"url": "https://a.example/feed"}], "daily_top": {"start": "2026-11-29"}}))

    def test_bad_feed_settings_are_explained(self):
        for change in ({"top_weight": True}, {"top_weight": "30"}, {"top_weight": 101}):
            with self.subTest(change=change):
                with self.assertRaises(c.ConfigError):
                    c.load_config(self.write({"feeds": [dict({"url": "https://a.example/feed"}, **change)]}))

    def test_the_real_feeds_json_loads(self):
        feeds, top = c.load_config(Path(c.__file__).with_name("feeds.json"))
        self.assertEqual(len(feeds), 2)
        self.assertEqual(top.title, "re:Invent")
        self.assertEqual(top.zone.key, "America/Los_Angeles")


# --------------------------------------------------------------------------
# When the list is gathering and when it is due
# --------------------------------------------------------------------------


class TimingTests(unittest.TestCase):
    def test_window_and_due_day(self):
        top = daily()
        cases = [
            ("2026-11-28T23:59", False, None),  # the night before
            ("2026-11-29T00:00", True, None),  # gathering starts at midnight
            ("2026-11-29T17:59", True, None),
            ("2026-11-29T18:00", True, date(2026, 11, 29)),  # first list
            ("2026-11-30T02:30", True, date(2026, 11, 29)),  # a late run still sends the day before's list
            ("2026-12-05T17:59", True, date(2026, 12, 4)),
            ("2026-12-05T18:00", False, date(2026, 12, 5)),  # last list; regular alerts are back
            ("2026-12-09T09:00", False, date(2026, 12, 5)),
        ]
        for when, gathering, due in cases:
            with self.subTest(when=when):
                self.assertEqual(top.window_open(pt(when)), gathering)
                self.assertEqual(top.due_day(pt(when)), due)


# --------------------------------------------------------------------------
# Gathering items and pausing regular alerts
# --------------------------------------------------------------------------


class GatheringTests(WebTestCase):
    def test_paused_run_gathers_items_without_alerts(self):
        self.use_web({NEWS.url: rss([post("3"), post("2"), post("1")])})
        state, notifier = state_with(NEWS, ["1"]), FakeNotifier()
        run = c.plan_run(daily(), state, pt("2026-11-30T09:00"))
        result = c.check_feed(NEWS, state, notifier, run)
        self.assertEqual(notifier.sent, [])
        self.assertEqual(result.outcome, "2 new, held for the re:Invent top list")
        self.assertEqual(set(state["feeds"][NEWS.url]["seen"]), {"id-1", "id-2", "id-3"}, "nothing floods in later")
        self.assertEqual([e["id"] for e in state["daily_top"]["pool"]], ["id-2", "id-3"])

        # The next run finds nothing new and gathers nothing twice.
        c.check_feed(NEWS, state, notifier, c.plan_run(daily(), state, pt("2026-11-30T10:00")))
        self.assertEqual(len(state["daily_top"]["pool"]), 2)

    def test_with_pause_off_extra_runs_gather_and_regular_runs_still_alert(self):
        self.use_web({NEWS.url: rss([post("3"), post("2"), post("1")])})
        top, state, notifier = daily(pause_regular_alerts=False), state_with(NEWS, ["1"]), FakeNotifier()

        result = c.check_feed(NEWS, state, notifier, c.plan_run(top, state, pt("2026-11-30T09:47"), extra=True))
        self.assertEqual(result.outcome, "2 new, left for the next regular check")
        self.assertEqual(notifier.sent, [])
        self.assertEqual(state["feeds"][NEWS.url]["seen"], ["id-1"])

        result = c.check_feed(NEWS, state, notifier, c.plan_run(top, state, pt("2026-11-30T11:17")))
        self.assertEqual(result.outcome, "2 new, sent individually")
        self.assertEqual([p["title"] for p in notifier.sent], ["Post 2", "Post 3"])
        self.assertEqual(len(state["daily_top"]["pool"]), 2, "gathered once, not again by the regular run")

    def test_outside_the_window_alerts_are_unchanged(self):
        self.use_web({NEWS.url: rss([post("9"), post("8"), post("7"), post("6"), post("5"), post("4"), post("1")])})
        state, notifier = state_with(NEWS, ["1"]), FakeNotifier()
        result = c.check_feed(NEWS, state, notifier, c.plan_run(daily(), state, pt("2026-11-28T19:17")))
        self.assertEqual(result.outcome, "6 new, sent as one summary")
        self.assertEqual(notifier.sent[0]["title"], "AWS What's New: 6 new items")
        self.assertNotIn("daily_top", state)

    def test_a_new_feed_is_confirmed_but_its_backlog_is_not_gathered(self):
        self.use_web({NEWS.url: rss([post("2"), post("1")])})
        state, notifier = {"version": 1, "feeds": {}}, FakeNotifier()
        c.check_feed(NEWS, state, notifier, c.plan_run(daily(), state, pt("2026-11-30T09:00")))
        self.assertEqual(notifier.sent[0]["title"], "Now watching AWS What's New")
        self.assertEqual(state["daily_top"]["pool"], [])


class OverflowTests(WebTestCase):
    def test_a_feed_listing_only_new_items_says_some_may_be_missed(self):
        self.use_web({BLOG.url: rss([post("3"), post("2")])})
        state = state_with(BLOG, ["1"])
        result = c.check_feed(BLOG, state, FakeNotifier(), c.plan_run(daily(), state, pt("2026-12-01T10:00")))
        self.assertEqual(result.outcome, "2 new, held for the re:Invent top list; the feed listed only new items, so some may have been missed")

    def test_no_warning_when_a_known_item_is_listed_or_on_a_first_run(self):
        self.use_web({BLOG.url: rss([post("3"), post("2"), post("1")])})
        self.assertEqual(c.check_feed(BLOG, state_with(BLOG, ["1"]), FakeNotifier()).outcome, "2 new, sent individually")
        first = c.check_feed(BLOG, {"version": 1, "feeds": {}}, FakeNotifier())
        self.assertNotIn("missed", first.outcome)


class ParsingTests(unittest.TestCase):
    def test_links_in_the_description_are_kept(self):
        description = 'Read <a href="https://blog.example/post/?a=1&amp;b=2">the blog</a> and <a href="mailto:x@y">mail</a>.'
        item = c.parse_feed(rss([post("1", description=description)]))[0]
        self.assertEqual(item.links, ["https://blog.example/post/?a=1&b=2"])
        self.assertEqual(item.summary, "Read the blog and mail .")


# --------------------------------------------------------------------------
# Ranking
# --------------------------------------------------------------------------


class RankingTests(unittest.TestCase):
    def titles(self, pool, **changes):
        return [pick["title"] for pick in c.rank_top(pool, daily(**changes), WEIGHTS)]

    def test_blog_launches_first_and_region_expansions_last(self):
        pool = [
            entry("1", "Amazon EC2 M8g instances now available in Asia Pacific (Jakarta)"),
            entry("2", "Amazon Connect now supports more languages"),
            entry("3", "Announcing Amazon Graviton5 instances"),
            entry("4", "New AWS Security Agent finds flaws before you ship (preview)", feed=BLOG),
            entry("5", "Amazon RDS now available in the AWS GovCloud (US) Regions"),
        ]
        self.assertEqual(
            self.titles(pool),
            [
                "New AWS Security Agent finds flaws before you ship (preview)",
                "Announcing Amazon Graviton5 instances",
                "Amazon Connect now supports more languages",
                "Amazon EC2 M8g instances now available in Asia Pacific (Jakarta)",
                "Amazon RDS now available in the AWS GovCloud (US) Regions",
            ],
        )

    def test_scores_and_reasons(self):
        top = daily()
        points, reasons = c.score_entry(entry("1", "Introducing Amazon Bedrock thing, now generally available", feed=BLOG), top, 30)
        self.assertEqual(points, 30 + 12 + 4 + 14 + 6)
        self.assertEqual(
            reasons, ["AWS News Blog +30", "new launch +12", "named launch +4", "generally available +14", "focus +6"]
        )
        self.assertEqual(c.score_entry(entry("2", "Top announcements of AWS re:Invent 2026"), top, 0)[0], 15)
        self.assertEqual(c.score_entry(entry("3", "AWS Weekly Roundup: lots of things"), top, 0)[0], -20)
        self.assertEqual(c.score_entry(entry("4", "Lower prices for Amazon S3 Glacier"), top, 0)[0], 5)
        self.assertEqual(c.score_entry(entry("5", "Plain update", summary="Works with agents now"), top, 0)[0], 1)
        self.assertEqual(c.score_entry(entry("6", "Amazon CloudWatch adds tracing at no additional cost"), top, 0)[0], 5)
        self.assertEqual(c.score_entry(entry("7", "AWS WAF introduces simplified pricing"), top, 0)[0], 12 + 5)
        self.assertEqual(c.score_entry(entry("8", "Amazon Transcribe Turbo, now in public preview"), top, 0)[0], 6)

    def test_focus_terms_with_capitals_match_exactly(self):
        top = daily(focus=("Agent", "Trainium", "generative AI"))
        points = {t: c.score_entry(entry("x", t), top, 0)[0] for t in (
            "AWS DevOps Agent adds Access Profiles",
            "Amazon Connect lets supervisors log agents out",
            "AgentCore gets a new runtime",
            "Trainium3 UltraServers arrive",
            "Generative AI apps get faster",
        )}
        self.assertEqual(list(points.values()), [6, 0, 0, 6, 6])

    def test_named_launches_beat_tweaks(self):
        top = daily(focus=())
        self.assertEqual(c.score_entry(entry("1", "Amazon API Gateway announces API Portal"), top, 0)[1], ["new launch +12", "named launch +4"])
        self.assertEqual(c.score_entry(entry("2", "Amazon Neptune introduces the Graph Sessions feature"), top, 0)[0], 16)
        self.assertEqual(c.score_entry(entry("3", "AWS WAF announces automated discovery of endpoints"), top, 0)[0], 12)
        minor = c.score_entry(entry("4", "Amazon Connect launches the ability to log agents out from the dashboard"), top, 0)
        self.assertEqual(minor, (6, ["new launch +12", "minor change -6"]))
        self.assertEqual(c.score_entry(entry("5", "Announcing metal size for Amazon EC2 G7 instances"), top, 0)[0], 6)

    def test_cross_region_features_are_not_region_expansions(self):
        top = daily(focus=())
        self.assertEqual(c.score_entry(entry("1", "Amazon Aurora adds cross-Region switchover"), top, 0)[0], 0)
        self.assertEqual(c.score_entry(entry("2", "Amazon Aurora expands to two new Regions"), top, 0)[0], -25)
        self.assertEqual(c.score_entry(entry("3", "Amazon Q is now in Europe (Spain)"), top, 0)[0], -25)

    def test_focus_terms_break_ties(self):
        pool = [entry("1", "Amazon S3 adds bigger objects"), entry("2", "Amazon Bedrock adds a model")]
        self.assertEqual(self.titles(pool)[0], "Amazon Bedrock adds a model")
        self.assertEqual(self.titles(pool, focus=())[0], "Amazon S3 adds bigger objects", "tie goes to feed order otherwise")

    def test_the_same_story_from_two_feeds_is_picked_once(self):
        blog_post = entry("b", "Amazon S3 Vectors is generally available", feed=BLOG, link="https://blog.example/s3-vectors/")
        announcement = entry("w", "Amazon S3 Vectors now GA", links=["https://www.blog.example/s3-vectors", "https://aws.example/s3/"])
        same_title = entry("t", "Amazon S3 Vectors is generally available!", feed=NEWS)
        other = entry("o", "Amazon S3 Tables adds a feature")
        self.assertEqual(
            self.titles([announcement, other, blog_post, same_title]),
            ["Amazon S3 Vectors is generally available", "Amazon S3 Tables adds a feature"],
        )

    def test_at_most_three_picks_per_product_and_count_respected(self):
        pool = [entry(str(n), f"Amazon Bedrock adds feature {n}", feed=BLOG) for n in range(5)]
        pool += [entry(f"x{n}", f"Introducing AWS Thing{n}") for n in range(10)]
        picks = self.titles(pool)
        self.assertEqual(len(picks), 10)
        self.assertEqual(sum("Bedrock" in title for title in picks), 3)
        self.assertEqual(self.titles(pool, count=2), ["Amazon Bedrock adds feature 0", "Amazon Bedrock adds feature 1"])

    def test_newer_items_win_ties(self):
        pool = [entry("old", "Old one", when="2026-11-30T08:00:00+00:00"), entry("new", "Later one", when="2026-11-30T09:00:00+00:00")]
        self.assertEqual(self.titles(pool, focus=()), ["Later one", "Old one"])

    def test_product_key(self):
        self.assertEqual(c.product_key("Introducing Amazon Nova 3"), "amazon nova")
        self.assertEqual(c.product_key("New: AWS Lambda durable functions"), "aws lambda")
        self.assertEqual(c.product_key("Accelerate AI with Amazon SageMaker"), "accelerate")
        self.assertEqual(c.product_key(""), "")


# --------------------------------------------------------------------------
# Sending the list
# --------------------------------------------------------------------------


class SendingTests(unittest.TestCase):
    def setUp(self):
        self.slept: list[float] = []
        patcher = mock.patch.object(c, "sleep", self.slept.append)
        patcher.start()
        self.addCleanup(patcher.stop)

    def state_with_pool(self, count: int) -> dict:
        state = {"version": 1, "feeds": {}}
        pool = c.top_state(state)["pool"]
        for n in range(count):
            feed = BLOG if n < 3 else NEWS
            pool.append(entry(str(n), f"Introducing AWS Thing{n}" if n < 6 else f"AWS Thing{n} update", feed=feed, summary=f"About {n}"))
        return state

    def test_list_goes_out_last_place_first_with_one_sound(self):
        state, notifier = self.state_with_pool(12), FakeNotifier(gap=1.0)
        result = c.run_daily_top(daily(), state, notifier, pt("2026-11-29T18:47"), WEIGHTS)

        self.assertEqual([p["title"].split()[0] for p in notifier.sent], [f"#{n}" for n in range(10, 0, -1)])
        self.assertEqual([p["priority"] for p in notifier.sent], [2] * 9 + [3])
        first = notifier.sent[-1]
        self.assertEqual(first["title"], "#1 Introducing AWS Thing0")
        self.assertEqual(first["message"], "re:Invent top 10 for Sun Nov 29, from 12 new items\nAWS News Blog · About 0")
        self.assertEqual(first["click"], "https://example.com/0")
        self.assertEqual(notifier.sent[0]["message"], "AWS What's New · About 9")
        self.assertEqual(self.slept, [1.0] * 9)
        self.assertEqual(result.outcome, "Sun Nov 29: sent 10 of 10, picked from 12 new items")
        data = state["daily_top"]
        self.assertEqual((data["last_day"], data["pool"], data["pending"]), ("2026-11-29", [], None))

        # Later runs that day send nothing more.
        self.assertIsNone(c.run_daily_top(daily(), state, notifier, pt("2026-11-29T19:47"), WEIGHTS))
        self.assertEqual(len(notifier.sent), 10)

    def test_nothing_is_sent_before_the_time_or_when_nothing_was_gathered(self):
        state, notifier = self.state_with_pool(3), FakeNotifier()
        self.assertIsNone(c.run_daily_top(daily(), state, notifier, pt("2026-11-29T17:59"), WEIGHTS))
        empty = {"version": 1, "feeds": {}}
        result = c.run_daily_top(daily(), empty, notifier, pt("2026-11-29T18:30"), WEIGHTS)
        self.assertEqual(result.outcome, "Sun Nov 29: nothing new to rank")
        self.assertEqual(empty["daily_top"]["last_day"], "2026-11-29")
        self.assertEqual(notifier.sent, [])

    def test_a_failed_send_resumes_next_run_without_repeats(self):
        state = self.state_with_pool(12)
        failing = FakeNotifier(fail_after=3)
        result = c.run_daily_top(daily(), state, failing, pt("2026-11-30T18:47"), WEIGHTS)
        self.assertIn("HTTP 503", result.error)
        self.assertIn("7 not sent yet", result.outcome)
        self.assertEqual(state["daily_top"]["last_day"], "")

        # Items gathered in between wait for the next day's list.
        state["daily_top"]["pool"].append(entry("late", "Introducing AWS Late thing", feed=BLOG))
        working = FakeNotifier()
        result = c.run_daily_top(daily(), state, working, pt("2026-11-30T19:47"), WEIGHTS)
        self.assertEqual(result.error, "")
        sent = [p["title"].split()[0] for p in failing.sent + working.sent]
        self.assertEqual(sent, [f"#{n}" for n in range(10, 0, -1)], "each rank exactly once, in order")
        self.assertEqual([e["id"] for e in state["daily_top"]["pool"]], ["id-late"])
        self.assertEqual(state["daily_top"]["last_day"], "2026-11-30")

    def test_a_missed_day_catches_up_with_one_list(self):
        state, notifier = self.state_with_pool(4), FakeNotifier()
        state["daily_top"]["last_day"] = "2026-11-29"
        result = c.run_daily_top(daily(), state, notifier, pt("2026-12-01T20:00"), WEIGHTS)
        self.assertEqual(len(notifier.sent), 4)
        self.assertTrue(result.outcome.startswith("Tue Dec 1: sent 4 of 4"))
        self.assertTrue(notifier.sent[-1]["message"].startswith("re:Invent top 4 for Tue Dec 1, from 4 new items"))

    def test_the_last_list_goes_out_after_gathering_stops_then_state_is_tidied(self):
        state, notifier = self.state_with_pool(2), FakeNotifier()
        state["daily_top"]["collected"] = {NEWS.url: ["id-1"]}
        state["daily_top"]["last_day"] = "2026-12-04"
        now = pt("2026-12-05T21:00")
        self.assertFalse(daily().window_open(now))
        c.run_daily_top(daily(), state, notifier, now, WEIGHTS)
        self.assertEqual(len(notifier.sent), 2)
        c.tidy_top_state(daily(), state, pt("2026-12-06T07:17"))
        self.assertEqual((state["daily_top"]["pool"], state["daily_top"]["collected"]), ([], {}))

    def test_turning_the_list_off_forgets_it_and_old_pending_lists_are_dropped(self):
        state = self.state_with_pool(2)
        c.tidy_top_state(None, state, pt("2026-11-30T10:00"))
        self.assertNotIn("daily_top", state)

        state = self.state_with_pool(0)
        state["daily_top"]["pending"] = {"day": "2025-12-05", "items": [{"rank": 1, "title": "old"}], "keys": [], "picked": 1, "from": 1}
        notifier = FakeNotifier()
        result = c.run_daily_top(daily(), state, notifier, pt("2026-11-29T18:30"), WEIGHTS)
        self.assertEqual(notifier.sent, [])
        self.assertEqual(result.outcome, "Sun Nov 29: nothing new to rank")

    def test_before_the_dates_leftovers_are_cleared(self):
        state = self.state_with_pool(2)
        state["daily_top"]["pending"] = {"day": "2026-11-29", "items": [], "keys": [], "picked": 0, "from": 0}
        c.tidy_top_state(daily(), state, pt("2026-11-28T10:00"))
        self.assertEqual((state["daily_top"]["pool"], state["daily_top"]["pending"]), ([], None))

    def test_broken_list_state_is_repaired(self):
        state = {"version": 1, "feeds": {}, "daily_top": {"pool": "oops", "pending": [1], "collected": None}}
        data = c.top_state(state)
        self.assertEqual((data["pool"], data["pending"], data["collected"], data["last_day"]), ([], None, {}, ""))


# --------------------------------------------------------------------------
# End to end, through main() and real HTTP
# --------------------------------------------------------------------------


class FakeServer:
    """A local web server that plays both the feeds and ntfy."""

    def __init__(self) -> None:
        self.feeds: dict[str, bytes] = {}
        self.published: list[dict] = []
        self.requests: list[str] = []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                server.requests.append(self.path)
                body = server.feeds.get(self.path)
                self.send_response(200 if body else 404)
                self.end_headers()
                self.wfile.write(body or b"")

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                server.published.append(json.loads(self.rfile.read(length)))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class EndToEndTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeServer()
        self.addCleanup(self.server.close)
        folder = Path(tempfile.mkdtemp())
        self.config = folder / "feeds.json"
        self.state = folder / "state" / "seen.json"
        self.summary = folder / "summary.md"
        self.config.write_text(
            json.dumps(
                {
                    "feeds": [
                        {"name": "Blog", "url": self.server.url + "/blog", "top_weight": 30},
                        {"name": "News", "url": self.server.url + "/news"},
                    ],
                    "daily_top": {
                        "label": "re:Invent",
                        "start": "2026-11-29",
                        "end": "2026-12-05",
                        "timezone": "America/Los_Angeles",
                        "count": 3,
                        "focus": ["Bedrock"],
                    },
                }
            ),
            encoding="utf-8",
        )
        environment = {
            "NTFY_TOPIC": "test-topic",
            "NTFY_SERVER": self.server.url,
            "NTFY_TOKEN": "",
            "GITHUB_ACTIONS": "",
            "GITHUB_STEP_SUMMARY": str(self.summary),
            "NO_PROXY": "127.0.0.1",
            "no_proxy": "127.0.0.1",
        }
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = mock.patch.object(c, "sleep", lambda seconds: None)
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def run_at(self, when: str, *extra: str) -> tuple[int, str]:
        output = io.StringIO()
        with mock.patch.object(c, "clock", lambda: pt(when)), redirect_stdout(output), redirect_stderr(io.StringIO()):
            code = c.main(["--config", str(self.config), "--state", str(self.state), *extra])
        return code, output.getvalue()

    def test_a_week_of_the_list(self):
        server = self.server
        server.feeds = {"/blog": rss([post("b1")]), "/news": rss([post("n1")])}
        self.assertEqual(self.run_at("2026-11-28T19:17")[0], 0)
        self.assertEqual([p["title"] for p in server.published], ["Now watching Blog", "Now watching News"])

        # Saturday evening, before the dates: a regular alert as always.
        server.feeds["/news"] = rss([post("n2", "AWS Thing n2"), post("n1")])
        self.run_at("2026-11-28T21:17")
        self.assertEqual(server.published[-1]["title"], "AWS Thing n2")

        # Sunday: new items are held and gathered, also by extra runs.
        server.feeds["/blog"] = rss([post("b2", "Introducing Amazon Bedrock Widgets"), post("b1")])
        server.feeds["/news"] = rss([post(f"n{k}", f"AWS Thing n{k}") for k in (5, 4, 3, 2, 1)])
        code, output = self.run_at("2026-11-29T09:47", "--extra")
        self.assertEqual(code, 0)
        self.assertIn("News: 3 new, held for the re:Invent top list", output)
        self.assertEqual(len(server.published), 3, "no alerts while the list is gathering")

        # The first run after 6 pm sends the list: #3 first, #1 last.
        published_before = len(server.published)
        code, output = self.run_at("2026-11-29T18:47", "--extra")
        self.assertEqual(code, 0)
        sent = server.published[published_before:]
        self.assertEqual([p["title"][:2] for p in sent], ["#3", "#2", "#1"])
        self.assertEqual(sent[-1]["title"], "#1 Introducing Amazon Bedrock Widgets")
        self.assertEqual(sent[-1]["priority"], 3)
        self.assertEqual({p["topic"] for p in sent}, {"test-topic"})
        self.assertIn("re:Invent top list: Sun Nov 29: sent 3 of 3, picked from 4 new items", output)
        self.assertIn("| re:Invent top list |", self.summary.read_text(encoding="utf-8"))

        saved = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(saved["daily_top"]["last_day"], "2026-11-29")
        self.assertEqual(saved["daily_top"]["pool"], [], "the 4th item had its chance; it does not crowd Monday's list")

        # Monday's list only ranks Monday's items.
        server.feeds["/news"] = rss([post("n6", "AWS Thing n6")] + [post(f"n{k}") for k in (5, 4, 3, 2, 1)])
        self.run_at("2026-11-30T11:17")
        published_before = len(server.published)
        self.run_at("2026-11-30T18:47", "--extra")
        self.assertEqual([p["title"] for p in server.published[published_before:]], ["#1 AWS Thing n6"])

    def test_extra_runs_outside_the_dates_do_nothing(self):
        self.server.feeds = {"/blog": rss([post("b1")]), "/news": rss([post("n1")])}
        self.state.parent.mkdir(parents=True)
        self.state.write_text(json.dumps({"version": 1, "feeds": {}, "daily_top": {"last_day": "2026-12-05"}}), encoding="utf-8")
        code, output = self.run_at("2026-12-06T09:47", "--extra")
        self.assertEqual(code, 0)
        self.assertEqual(self.server.requests, [])
        self.assertEqual(self.server.published, [])
        self.assertIn("nothing to do on this run", output)

    def test_dry_run_and_preview_change_nothing(self):
        self.server.feeds = {
            "/blog": rss([post("b2", "Introducing Amazon Bedrock Widgets", when="2026-11-27T09:00"), post("b1", when="2026-11-01T09:00")]),
            "/news": rss([post("n1", "AWS Thing now available in Europe (Spain)", when="2026-11-26T09:00")]),
        }
        code, output = self.run_at("2026-11-28T10:00", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("would send", output)
        self.assertFalse(self.state.exists())

        code, output = self.run_at("2026-11-28T10:00", "--preview-top", "7")
        self.assertEqual(code, 0)
        self.assertIn("Blog: read 2 items, 1 from the last 7 days", output)
        self.assertIn("#1 [+52] Introducing Amazon Bedrock Widgets  (Blog; Blog +30, new launch +12, named launch +4, focus +6)", output)
        self.assertIn("#2 [-25] AWS Thing now available in Europe (Spain)", output)
        self.assertIn("re:Invent top 2 from the last 7 days", self.summary.read_text(encoding="utf-8"))
        self.assertFalse(self.state.exists())
        self.assertEqual(self.server.published, [])

    def test_test_notification(self):
        code, output = self.run_at("2026-11-29T07:00", "--test")
        self.assertEqual(code, 0)
        self.assertIn("Test notification: sent; check your phone", output)
        self.assertEqual(len(self.server.published), 1)
        sent = self.server.published[0]
        self.assertEqual((sent["topic"], sent["title"], sent["tags"]), ("test-topic", "FeedsApp test", ["white_check_mark"]))
        self.assertEqual(
            sent["message"],
            "If you can see this on your phone, notifications are working.\n"
            "re:Invent top 3: once a day after 6 pm PST, Sun Nov 29 to Sat Dec 5. Regular alerts pause on those days.",
        )
        self.assertEqual(self.server.requests, [], "no feeds are read")
        self.assertFalse(self.state.exists())

        # After the dates it only says notifications work.
        self.run_at("2026-12-10T07:00", "--test")
        self.assertEqual(self.server.published[1]["message"], "If you can see this on your phone, notifications are working.")

    def test_test_notification_that_cannot_be_sent_fails_the_run(self):
        with mock.patch.dict(os.environ, {"NTFY_SERVER": "http://127.0.0.1:9"}):
            code, output = self.run_at("2026-11-29T07:00", "--test")
        self.assertEqual(code, 1)
        self.assertIn("Test notification: not sent", output)

    def test_preview_needs_a_daily_top_section(self):
        self.config.write_text(json.dumps({"feeds": [{"url": self.server.url + "/blog"}]}), encoding="utf-8")
        self.assertEqual(self.run_at("2026-11-28T10:00", "--preview-top", "7")[0], 2)


if __name__ == "__main__":
    unittest.main()
