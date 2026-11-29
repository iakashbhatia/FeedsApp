#!/usr/bin/env python3
"""Watch RSS/Atom feeds and send a push notification for each new item.

Feeds are listed in feeds.json. Items that have already been announced are
remembered in state/seen.json. Notifications go out through ntfy
(https://ntfy.sh). Standard library only, Python 3.9+.

feeds.json can also set up a daily top list for a run of dates, such as
re:Invent week: once a day the most important new items arrive as a ranked set
of notifications. rank_top() explains how items are ranked.

Environment variables:
  NTFY_TOPIC   required  ntfy topic to publish to (treat it like a password)
  NTFY_SERVER  optional  ntfy server, default https://ntfy.sh
  NTFY_TOKEN   optional  ntfy access token, for protected topics
"""

from __future__ import annotations

import argparse
import functools
import gzip
import hashlib
import html
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from datetime import time as dtime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USER_AGENT = "Mozilla/5.0 (compatible; feed-notifier/1.0)"
DEFAULT_SERVER = "https://ntfy.sh"
DEFAULT_MAX_INDIVIDUAL = 10
MAX_SEEN = 2000  # item ids remembered per feed
MAX_TITLE_BYTES = 250
MAX_SUMMARY_BYTES = 400
MAX_MESSAGE_BYTES = 3000  # ntfy turns messages over 4096 bytes into attachments
FETCH_ATTEMPTS = 3
PUBLISH_ATTEMPTS = 4
TIMEOUT_SECONDS = 30
MAX_TOP_COUNT = 20  # longest daily top list
MAX_PER_PRODUCT = 3  # most picks about the same product in one top list
MAX_POOL = 5000  # most items held for the daily top list
TOP_GAP_SECONDS = 1.0  # between top-list notifications, so phones keep them in order

sleep = time.sleep  # swapped out in tests


def clock() -> datetime:  # swapped out in tests
    return datetime.now(timezone.utc)


class ConfigError(Exception):
    """The configuration or environment is unusable; nothing was attempted."""


class RequestFailed(Exception):
    """An HTTP request did not succeed after retries."""


class FeedError(Exception):
    """A feed was fetched but could not be understood."""


# --------------------------------------------------------------------------
# Configuration and state
# --------------------------------------------------------------------------


@dataclass
class Feed:
    name: str
    url: str
    site: str = ""
    max_individual: int = DEFAULT_MAX_INDIVIDUAL
    top_weight: int = 0


@dataclass
class DailyTop:
    """A ranked list of the most important new items, sent once a day from `start` to `end`."""

    label: str
    start: date
    end: date
    send_at: dtime
    zone: tzinfo
    count: int = 10
    pause_regular_alerts: bool = True
    focus: tuple = ()

    @property
    def title(self) -> str:
        return self.label or "Daily"

    def send_time(self, day: date) -> datetime:
        return datetime.combine(day, self.send_at, tzinfo=self.zone)

    def opens(self) -> datetime:
        return datetime.combine(self.start, dtime(0, 0), tzinfo=self.zone)

    def window_open(self, now: datetime) -> bool:
        """New items are gathered from midnight on the first day until the send time on the last day."""
        return self.opens() <= now < self.send_time(self.end)

    def due_day(self, now: datetime) -> Optional[date]:
        """The day of the latest send time that has passed, if that day is one of the list's days."""
        local = now.astimezone(self.zone)
        day = local.date() if local.time() >= self.send_at else local.date() - timedelta(days=1)
        day = min(day, self.end)
        return day if day >= self.start else None


def _require_http_url(value: str, what: str) -> str:
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ConfigError(f"{what} must be an http(s) URL, got {value!r}")
    return value


def _whole_number(value: object, what: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ConfigError(f"{what} must be a whole number from {low} to {high}")
    return value


def load_config(path: Path) -> tuple[list[Feed], Optional[DailyTop]]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"{path} not found") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from None

    entries = raw.get("feeds") if isinstance(raw, dict) else raw
    if not isinstance(entries, list) or not entries:
        raise ConfigError(f'{path} must contain a non-empty "feeds" list')

    feeds: list[Feed] = []
    seen_urls: set[str] = set()
    for number, entry in enumerate(entries, 1):
        where = f"{path} feed #{number}"
        if not isinstance(entry, dict) or not str(entry.get("url", "")).strip():
            raise ConfigError(f'{where} needs a "url"')
        url = _require_http_url(str(entry["url"]).strip(), f"{where} url")
        if url in seen_urls:
            raise ConfigError(f"{where} repeats {url}")
        seen_urls.add(url)

        site = str(entry.get("site", "")).strip()
        if site:
            _require_http_url(site, f"{where} site")

        max_individual = entry.get("max_individual", DEFAULT_MAX_INDIVIDUAL)
        if isinstance(max_individual, bool) or not isinstance(max_individual, int) or max_individual < 0:
            raise ConfigError(f'{where} "max_individual" must be a whole number, 0 or more')

        top_weight = _whole_number(entry.get("top_weight", 0), f'{where} "top_weight"', -100, 100)

        name = str(entry.get("name", "")).strip() or urllib.parse.urlparse(url).netloc
        feeds.append(
            Feed(
                name=name,
                url=url,
                site=site,
                max_individual=max_individual,
                top_weight=top_weight,
            )
        )

    daily = _parse_daily_top(raw.get("daily_top"), path) if isinstance(raw, dict) else None
    return feeds, daily


def _parse_daily_top(raw: object, path: Path) -> Optional[DailyTop]:
    if raw is None:
        return None
    where = f'{path} "daily_top"'
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be an object")
    if raw.get("enabled", True) is False:
        return None

    days = {}
    for key in ("start", "end"):
        if key not in raw:
            raise ConfigError(f'{where} needs "{key}", a date like 2026-11-29')
        try:
            days[key] = date.fromisoformat(str(raw[key]).strip())
        except ValueError:
            raise ConfigError(f'{where} "{key}" must be a date like 2026-11-29, got {raw[key]!r}') from None
    if days["end"] < days["start"]:
        raise ConfigError(f'{where} "end" is before "start"')

    send_at = str(raw.get("send_at", "18:00")).strip()
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", send_at)
    if not match:
        raise ConfigError(f'{where} "send_at" must be a 24-hour time like 18:00, got {send_at!r}')

    zone_name = str(raw.get("timezone", "UTC")).strip()
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError(f'{where} "timezone" {zone_name!r} is not a time zone name like America/Los_Angeles') from None

    pause = raw.get("pause_regular_alerts", True)
    if not isinstance(pause, bool):
        raise ConfigError(f'{where} "pause_regular_alerts" must be true or false')

    focus = raw.get("focus", [])
    if not isinstance(focus, list) or not all(isinstance(term, str) and term.strip() for term in focus):
        raise ConfigError(f'{where} "focus" must be a list of words or phrases')

    return DailyTop(
        label=str(raw.get("label", "")).strip(),
        start=days["start"],
        end=days["end"],
        send_at=dtime(int(match[1]), int(match[2])),
        zone=zone,
        count=_whole_number(raw.get("count", 10), f'{where} "count"', 1, MAX_TOP_COUNT),
        pause_regular_alerts=pause,
        focus=tuple(term.strip() for term in focus),
    )


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "feeds": {}}
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON ({exc}); delete it to start fresh") from None
    if not isinstance(state, dict) or not isinstance(state.get("feeds"), dict):
        raise ConfigError(f"{path} has an unexpected shape; delete it to start fresh")
    return state


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def top_state(state: dict) -> dict:
    """The daily top list's part of the state, created or repaired as needed."""
    data = state.get("daily_top")
    if not isinstance(data, dict):
        data = state["daily_top"] = {}
    for key, empty, kind in (("last_day", "", str), ("pool", [], list), ("collected", {}, dict)):
        if not isinstance(data.get(key), kind):
            data[key] = empty
    if not isinstance(data.get("pending"), dict):
        data["pending"] = None
    return data


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------


def _retry_after(error: urllib.error.HTTPError) -> Optional[float]:
    value = (error.headers.get("Retry-After") or "").strip() if error.headers else ""
    return float(value) if value.isdigit() else None


def http_send(request: urllib.request.Request, *, attempts: int, what: str) -> bytes:
    """Send a request, retrying on rate limits, server errors and network failures."""
    problem = "no attempt made"
    for attempt in range(1, attempts + 1):
        delay = float(2**attempt)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                body = response.read()
                if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
                    body = gzip.decompress(body)
                return body
        except urllib.error.HTTPError as exc:
            problem = f"HTTP {exc.code} {exc.reason}"
            if exc.code != 429 and exc.code < 500:
                break  # our request is wrong; retrying will not help
            delay = _retry_after(exc) or delay
        except (OSError, http.client.HTTPException) as exc:
            problem = str(getattr(exc, "reason", exc)) or type(exc).__name__
        if attempt < attempts:
            sleep(min(delay, 60.0))
    raise RequestFailed(f"{what}: {problem}")


def fetch_feed(url: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8",
        },
    )
    return http_send(request, attempts=FETCH_ATTEMPTS, what="fetch failed")


# --------------------------------------------------------------------------
# Feed parsing
# --------------------------------------------------------------------------


@dataclass
class Item:
    id: str
    title: str
    link: str
    published: Optional[datetime]
    summary: str
    links: list = field(default_factory=list)  # web links found in the item's text


_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_SPACE_RE = re.compile(r"\s+")
_HREF_RE = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)
_CORE_NAMESPACES = ("", "http://www.w3.org/2005/Atom", "http://purl.org/rss/1.0/")


def clean_text(value: str) -> str:
    """Turn feed markup into one line of plain text."""
    text = _TAG_RE.sub(" ", value or "")
    text = html.unescape(text)
    text = _TAG_RE.sub(" ", text)  # markup that was escaped twice
    return _SPACE_RE.sub(" ", text).strip()


def clip(text: str, max_bytes: int) -> str:
    """Shorten text to at most max_bytes of UTF-8 without splitting a character."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    return raw[: max_bytes - 3].decode("utf-8", "ignore").rstrip() + "…"


def _hrefs(markup: str) -> list[str]:
    """The http(s) links in a piece of HTML, in order, without repeats."""
    links: list[str] = []
    for raw in _HREF_RE.findall(html.unescape(markup or "")):
        url = raw.strip()
        if urllib.parse.urlparse(url).scheme in ("http", "https") and url not in links:
            links.append(url)
    return links


def _split(tag: object) -> tuple[str, str]:
    if not isinstance(tag, str):  # comments and processing instructions
        return "", ""
    if tag.startswith("{"):
        namespace, _, local = tag[1:].partition("}")
        return namespace, local.lower()
    return "", tag.lower()


def _children(element: ET.Element, name: str) -> list[ET.Element]:
    """Direct children called `name`, core RSS/Atom elements before extensions."""
    core, extension = [], []
    for child in element:
        namespace, local = _split(child.tag)
        if local == name:
            (core if namespace in _CORE_NAMESPACES else extension).append(child)
    return core + extension


def _text(element: ET.Element, *names: str) -> str:
    for name in names:
        for child in _children(element, name):
            text = "".join(child.itertext()).strip()
            if text:
                return text
    return ""


def _link(element: ET.Element) -> str:
    fallback = ""
    for child in _children(element, "link"):
        href = (child.get("href") or "").strip()
        if href:  # Atom style
            if child.get("rel", "alternate") == "alternate":
                return href
            fallback = fallback or href
        elif (child.text or "").strip():  # RSS style
            return child.text.strip()
    return fallback


def _parse_date(value: str) -> Optional[datetime]:
    value = value.strip()
    if not value:
        return None
    parsed = None
    try:
        parsed = parsedate_to_datetime(value)  # RFC 822, used by RSS
    except (TypeError, ValueError, IndexError):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))  # Atom
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def parse_feed(data: bytes) -> list[Item]:
    """Return the feed's items in the order the feed lists them."""
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise FeedError(f"not valid XML ({exc})") from None

    if _split(root.tag)[1] not in ("rss", "feed", "rdf"):
        raise FeedError(f"not an RSS or Atom feed (root element <{_split(root.tag)[1]}>)")

    items: list[Item] = []
    ids: set[str] = set()
    for element in root.iter():
        if _split(element.tag)[1] not in ("item", "entry"):
            continue
        title = clean_text(_text(element, "title"))
        link = _link(element)
        date_text = _text(element, "pubdate", "published", "updated", "date")
        item_id = _text(element, "guid", "id") or link
        if not item_id:
            if not title:
                continue
            item_id = "sha1:" + hashlib.sha1(f"{title}|{date_text}".encode("utf-8")).hexdigest()
        if item_id in ids:
            continue
        ids.add(item_id)
        if link and urllib.parse.urlparse(link).scheme not in ("http", "https"):
            link = ""
        body = _text(element, "description", "summary", "content", "encoded")
        items.append(
            Item(
                id=item_id,
                title=title,
                link=link,
                published=_parse_date(date_text),
                summary=clean_text(body),
                links=_hrefs(body + " " + _text(element, "encoded")),
            )
        )
    return items


def oldest_first(items: list[Item]) -> list[Item]:
    """Order items for delivery. Feeds list newest first, so reverse; use dates when all have one."""
    ordered = list(reversed(items))
    if all(item.published for item in ordered):
        ordered.sort(key=lambda item: item.published)
    return ordered


# --------------------------------------------------------------------------
# Notifications
# --------------------------------------------------------------------------


class Notifier:
    gap = TOP_GAP_SECONDS  # pause between the notifications of a top list

    def __init__(self, server: str, topic: str, token: str = "") -> None:
        self.url = server.rstrip("/") + "/"
        self.topic = topic
        self.token = token

    def send(self, payload: dict) -> None:
        body = json.dumps({"topic": self.topic, **payload}).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        http_send(request, attempts=PUBLISH_ATTEMPTS, what="notification failed")


class DryRunNotifier:
    gap = 0.0

    def send(self, payload: dict) -> None:
        print("  would send: " + json.dumps(payload, ensure_ascii=False))


def make_notifier(dry_run: bool):
    if dry_run:
        return DryRunNotifier()
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        raise ConfigError(
            "NTFY_TOPIC is not set. In GitHub, add it under "
            "Settings > Secrets and variables > Actions > New repository secret."
        )
    server = os.environ.get("NTFY_SERVER", "").strip() or DEFAULT_SERVER
    _require_http_url(server, "NTFY_SERVER")
    return Notifier(server, topic, os.environ.get("NTFY_TOKEN", "").strip())


def _with_click(payload: dict, url: str) -> dict:
    if url:
        payload["click"] = url
    return payload


def item_payload(feed: Feed, item: Item) -> dict:
    message = feed.name
    if item.summary:
        message += " · " + clip(item.summary, MAX_SUMMARY_BYTES)
    payload = {"title": clip(item.title or "(untitled)", MAX_TITLE_BYTES), "message": message}
    return _with_click(payload, item.link or feed.site)


def digest_payload(feed: Feed, items: list[Item]) -> dict:
    lines: list[str] = []
    used = 0
    for item in items:
        line = "• " + clip(item.title or "(untitled)", 160)
        size = len(line.encode("utf-8")) + 1
        if used + size > MAX_MESSAGE_BYTES - 40:  # leave room for the "more" line
            break
        lines.append(line)
        used += size
    left_out = len(items) - len(lines)
    if left_out:
        lines.append(f"…and {left_out} more")
    payload = {"title": f"{feed.name}: {len(items)} new items", "message": "\n".join(lines)}
    return _with_click(payload, feed.site or (items[-1].link if items else ""))


def welcome_payload(feed: Feed, items: list[Item]) -> dict:
    message = "Set up and working. You will be notified about new items from here on."
    latest = max(items, key=lambda item: item.published) if all(i.published for i in items) else items[0]
    if latest.title:
        message += "\nLatest: " + clip(latest.title, 200)
    payload = {"title": f"Now watching {feed.name}", "message": message}
    return _with_click(payload, latest.link or feed.site)


def test_payload(daily: Optional[DailyTop], now: datetime) -> dict:
    message = "If you can see this on your phone, notifications are working."
    if daily and now < daily.send_time(daily.end):
        first = daily.send_time(daily.start)
        when = first.strftime("%I:%M %p").lstrip("0").replace(":00", "").lower()
        message += (
            f"\n{daily.title} top {daily.count}: once a day after {when} {first.tzname()}, "
            f"{_day_label(daily.start.isoformat())} to {_day_label(daily.end.isoformat())}."
        )
        if daily.pause_regular_alerts:
            message += " Regular alerts pause on those days."
    return {"title": "FeedsApp test", "message": message, "tags": ["white_check_mark"]}


def top_payload(config: DailyTop, entry: dict, pending: dict) -> dict:
    rank = entry["rank"]
    message = entry.get("feed_name", "")
    if entry.get("summary"):
        message += " · " + clip(entry["summary"], MAX_SUMMARY_BYTES)
    if rank == 1:
        message = (
            f"{config.title} top {pending['picked']} for {_day_label(pending['day'])}, "
            f"from {pending['from']} new items\n{message}"
        )
    payload = {
        "title": clip(f"#{rank} {entry.get('title') or '(untitled)'}", MAX_TITLE_BYTES),
        "message": message,
        "priority": 3 if rank == 1 else 2,  # only #1, sent last, makes a sound
    }
    return _with_click(payload, entry.get("link") or entry.get("site", ""))


# --------------------------------------------------------------------------
# The daily top list: gathering and ranking
# --------------------------------------------------------------------------


def _day_label(day: str) -> str:
    parsed = date.fromisoformat(day)
    return f"{parsed:%a %b} {parsed.day}"


def pool_entry(feed: Feed, item: Item, now: datetime) -> dict:
    return {
        "feed": feed.url,
        "feed_name": feed.name,
        "site": feed.site,
        "weight": feed.top_weight,
        "id": item.id,
        "title": clip(item.title, MAX_TITLE_BYTES),
        "link": item.link,
        "summary": clip(item.summary, MAX_SUMMARY_BYTES),
        "links": item.links[:10],
        "published": item.published.isoformat() if item.published else "",
        "gathered": now.isoformat(timespec="seconds"),
    }


def _pool_key(entry: dict) -> str:
    return f"{entry.get('feed', '')}\n{entry.get('id', '')}"


class TopCollector:
    """Gathers new items for the daily top list while its window is open."""

    def __init__(self, config: DailyTop, state: dict, now: datetime) -> None:
        self.config = config
        self.data = top_state(state)
        self.now = now

    def known(self, feed: Feed) -> set[str]:
        return set(self.data["collected"].get(feed.url, []))

    def add(self, feed: Feed, items: list[Item], current_ids: set[str]) -> int:
        collected = list(self.data["collected"].get(feed.url, []))
        already = set(collected)
        fresh = [item for item in items if item.id not in already]
        if fresh:
            self.data["pool"].extend(pool_entry(feed, item, self.now) for item in fresh)
            del self.data["pool"][:-MAX_POOL]
            self.data["collected"][feed.url] = _remember(collected, [item.id for item in fresh], current_ids)
        return len(fresh)


_LEAD_NEW_RE = re.compile(r"^\W*(?:introducing|announcing|new)\b", re.I)
_LAUNCH_RE = re.compile(r"\b(?:introduc(?:es|ing)|announc(?:es|ing)|launch(?:es|ing)?|unveil(?:s|ing)?)\b", re.I)
# A launch verb followed by a capitalised name ("announces API Portal", "Introducing Amazon Nova"):
# usually a new product or capability rather than a tweak to one.
_NAMED_LAUNCH_RE = re.compile(
    r"(?i:\b(?:introduc(?:es|ing)|announc(?:es|ing)|launch(?:es|ing)?|unveil(?:s|ing)?))\s+(?:(?i:the|a|an|new)\s+)?[A-Z]"
)
_MINOR_RE = re.compile(r"\b(?:console|dashboards?|ability to|configurable|metrics|sizes?)\b", re.I)
_GA_RE = re.compile(r"\bgeneral(?:ly)? availab", re.I)
_PREVIEW_RE = re.compile(r"\bpreview\b", re.I)
_REGION_RE = re.compile(
    r"(?<!cross-)(?<!multi-)\bregions?\b"
    r"|\b(?:govcloud|local zones?|wavelength zones?|sovereign cloud)\b"
    r"|\b(?:asia pacific|europe|south america|middle east|africa|canada(?: west| central)?"
    r"|mexico|israel|us east|us west|china)\s*\(",
    re.I,
)
_ROUNDUP_RE = re.compile(r"\bround-?up\b", re.I)
_PRICE_RE = re.compile(
    r"\b(?:pricing|price reductions?|lower prices?|reduc(?:es|ed|ing) prices?|price cuts?|savings plans?"
    r"|(?:at )?no (?:additional |extra )?cost|free tier)\b",
    re.I,
)
_LEAD_WORDS_RE = re.compile(
    r"^(?:\W*(?:introducing|announcing|new|now available|preview|general availability)\b\W*)+", re.I
)
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9.+]*", re.I)


@functools.lru_cache(maxsize=8)
def _focus_patterns(focus: tuple) -> tuple:
    """A term starting with a capital must match exactly ("Agent" is not "agents"); others match any case."""
    return tuple(
        re.compile(
            r"(?<![\w-])" + re.escape(term) + r"s?(?![A-Za-z_])",  # digits may follow: Trainium3
            0 if term[:1].isupper() else re.I,
        )
        for term in focus
    )


def score_entry(entry: dict, config: DailyTop, weight: int) -> tuple[int, list[str]]:
    """Points for how important an item looks, with the reasons."""
    title, summary = entry.get("title", ""), entry.get("summary", "")
    total = 0
    reasons: list[str] = []

    def add(points: int, reason: str) -> None:
        nonlocal total
        total += points
        reasons.append(f"{reason} {points:+d}")

    if weight:
        add(weight, entry.get("feed_name") or "feed")
    if _REGION_RE.search(title):
        add(-25, "Region expansion")
    if _LEAD_NEW_RE.search(title) or _LAUNCH_RE.search(title):
        add(12, "new launch")
    if _NAMED_LAUNCH_RE.search(title):
        add(4, "named launch")
    if _GA_RE.search(title):
        add(14, "generally available")
    if _PREVIEW_RE.search(title):
        add(6, "preview")
    if _PRICE_RE.search(title):
        add(5, "pricing")
    if config.label and config.label.lower() in title.lower():
        add(15, config.label)
    if _ROUNDUP_RE.search(title):
        add(-20, "roundup")
    if _MINOR_RE.search(title):
        add(-6, "minor change")
    patterns = _focus_patterns(config.focus)
    if any(pattern.search(title) for pattern in patterns):
        add(6, "focus")
    elif any(pattern.search(summary) for pattern in patterns):
        add(1, "focus in summary")
    return total, reasons


def product_key(title: str) -> str:
    """Roughly which product an item is about: 'amazon bedrock', 'aws lambda' and so on."""
    words = _WORD_RE.findall(_LEAD_WORDS_RE.sub("", title))
    if not words:
        return title.strip().lower()
    if words[0].lower() in ("amazon", "aws") and len(words) > 1:
        return f"{words[0]} {words[1]}".lower()
    return words[0].lower()


def _norm_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url.strip())
    host = parsed.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    return host + parsed.path.rstrip("/")


def _timestamp(value: str) -> float:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def rank_top(pool: list[dict], config: DailyTop, weights: dict) -> list[dict]:
    """Pick up to config.count items, most important first.

    Each item gets points (see score_entry): its feed's top_weight (the AWS
    News Blog covers the headline launches), +12 for a new launch and +4 more
    when a capitalised name follows the launch verb, +14 for general
    availability, +6 for a preview, +5 for pricing news, +15 when the title
    names the list itself (such as a re:Invent recap), +6 for a focus term in
    the title (+1 in the summary only), -6 for a minor change (console,
    dashboard, metrics, sizes...), -25 for a Region expansion and -20 for a
    roundup post. Ties go to the newer item. The same story from two
    feeds is picked once (one links to the other, or the titles match), and at
    most MAX_PER_PRODUCT picks are about one product.
    """
    scored = []
    for entry in pool:
        weight = weights.get(entry.get("feed"), entry.get("weight", 0))
        points, reasons = score_entry(entry, config, weight)
        scored.append((points, weight, _timestamp(entry.get("published", "")), entry, reasons))
    scored.sort(key=lambda row: (-row[0], -row[1], -row[2]))

    picks: list[dict] = []
    per_product: Counter = Counter()
    picked_pages: set[str] = set()  # the picked items' own pages
    linked_pages: set[str] = set()  # pages the picked items link to
    picked_titles: set[str] = set()
    for points, _, _, entry, reasons in scored:
        if len(picks) == config.count:
            break
        title = entry.get("title", "")
        page = _norm_url(entry["link"]) if entry.get("link") else ""
        links = {_norm_url(link) for link in entry.get("links", [])}
        title_key = " ".join(_WORD_RE.findall(title.lower()))
        if (page and page in linked_pages) or links & picked_pages or (title_key and title_key in picked_titles):
            continue  # the same story, already picked from another feed
        product = product_key(title)
        if per_product[product] >= MAX_PER_PRODUCT:
            continue
        picks.append(dict(entry, score=points, reasons=reasons))
        per_product[product] += 1
        linked_pages |= links
        if page:
            picked_pages.add(page)
        if title_key:
            picked_titles.add(title_key)
    return picks


# --------------------------------------------------------------------------
# The daily top list: sending
# --------------------------------------------------------------------------

_PENDING_FIELDS = ("feed", "feed_name", "site", "id", "title", "link", "summary")


def _start_list(config: DailyTop, data: dict, day: date, weights: dict) -> bool:
    """Rank what has been gathered and hold the picks as the list to send. False if nothing was gathered."""
    pool = data["pool"]
    picks = rank_top(pool, config, weights)
    if not picks:
        return False
    data["pending"] = {
        "day": day.isoformat(),
        "from": len(pool),
        "picked": len(picks),
        "keys": [_pool_key(entry) for entry in pool],
        "items": [
            dict({key: pick.get(key, "") for key in _PENDING_FIELDS}, rank=rank) for rank, pick in enumerate(picks, 1)
        ],
    }
    return True


def _send_list(config: DailyTop, data: dict, notifier) -> int:
    """Send what is left of the pending list, last place first so #1 lands on top. Returns how many went out."""
    pending = data["pending"]
    gap = getattr(notifier, "gap", 0.0)
    sent = 0
    for entry in sorted(pending["items"], key=lambda item: item["rank"], reverse=True):
        if sent and gap:
            sleep(gap)
        notifier.send(top_payload(config, entry, pending))
        pending["items"].remove(entry)
        sent += 1
    ranked = set(pending["keys"])
    data["pool"] = [entry for entry in data["pool"] if _pool_key(entry) not in ranked]
    data["last_day"] = pending["day"]
    data["pending"] = None
    return sent


def run_daily_top(config: DailyTop, state: dict, notifier, now: datetime, weights: dict) -> Optional[Result]:
    """Send the top list once its send time has passed. None when nothing was due."""
    data = top_state(state)
    pending = data["pending"]
    if pending and not config.start.isoformat() <= pending.get("day", "") <= config.end.isoformat():
        data["pending"] = None  # left over from other dates

    done: list[str] = []
    try:
        for _ in range(2):  # finish a list a failure interrupted, then a newer one if it is due
            if not data["pending"]:
                day = config.due_day(now)
                if day is None or day.isoformat() <= data["last_day"]:
                    break
                if not _start_list(config, data, day, weights):
                    data["last_day"] = day.isoformat()
                    done.append(f"{_day_label(day.isoformat())}: nothing new to rank")
                    continue
            pending = data["pending"]
            sent = _send_list(config, data, notifier)
            done.append(
                f"{_day_label(pending['day'])}: sent {sent} of {pending['picked']}, "
                f"picked from {pending['from']} new items"
            )
    except RequestFailed as exc:
        left = len(data["pending"]["items"]) if data["pending"] else 0
        done.append(f"{left} not sent yet; they go out on the next run")
        return Result(f"{config.title} top list", "; ".join(done), str(exc))
    return Result(f"{config.title} top list", "; ".join(done)) if done else None


def tidy_top_state(daily: Optional[DailyTop], state: dict, now: datetime) -> None:
    """Forget gathered items before a list's dates begin and after its last list went out."""
    if "daily_top" not in state:
        return
    if daily is None:
        del state["daily_top"]  # the list was turned off
        return
    data = top_state(state)
    early = now < daily.opens()
    over = not daily.window_open(now) and data["last_day"] >= daily.end.isoformat() and not data["pending"]
    if early or over:
        data["pool"], data["collected"] = [], {}
        if early:
            data["pending"] = None


def preview_top(feeds: list[Feed], config: DailyTop, days: int, now: datetime) -> int:
    """Print the list the last `days` days of items would make. Sends nothing and saves nothing."""
    cutoff = now - timedelta(days=days)
    pool: list[dict] = []
    problems = 0
    for feed in feeds:
        try:
            items = parse_feed(fetch_feed(feed.url))
        except (RequestFailed, FeedError) as exc:
            print(f"{feed.name}: {exc}", file=sys.stderr)
            problems += 1
            continue
        recent = [item for item in items if item.published and item.published >= cutoff]
        print(f"{feed.name}: read {len(items)} items, {len(recent)} from the last {days} days")
        pool.extend(pool_entry(feed, item, now) for item in recent)

    picks = rank_top(pool, config, {feed.url: feed.top_weight for feed in feeds})
    print(f"\n{config.title} top {len(picks)}, picked from {len(pool)} items:")
    rows = ["| # | Points | Title | Feed | Why |", "| --- | --- | --- | --- | --- |"]
    for rank, pick in enumerate(picks, 1):
        why = ", ".join(pick["reasons"]) or "no points"
        print(f"#{rank} [{pick['score']:+d}] {pick['title']}  ({pick['feed_name']}; {why})")
        title = pick["title"].translate(str.maketrans("|[]", "/()"))
        cell = f"[{title}]({pick['link']})" if pick.get("link") else title
        rows.append(f"| {rank} | {pick['score']:+d} | {cell} | {pick['feed_name']} | {why} |")

    picked = {_pool_key(pick) for pick in picks}
    others = [entry for entry in pool if _pool_key(entry) not in picked]
    if others:
        print("\nAlso considered:")
        weights = {feed.url: feed.top_weight for feed in feeds}
        scored = [(score_entry(e, config, weights.get(e["feed"], 0))[0], e["title"]) for e in others]
        for points, title in sorted(scored, key=lambda row: -row[0]):
            print(f"  [{points:+d}] {title}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        heading = f"### {config.title} top {len(picks)} from the last {days} days ({len(pool)} items)\n\n"
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(heading + "\n".join(rows) + "\n")
    return 1 if problems else 0


# --------------------------------------------------------------------------
# The check itself
# --------------------------------------------------------------------------


@dataclass
class Result:
    feed: str
    outcome: str
    error: str = ""


@dataclass
class Run:
    """How this run treats new items."""

    extra: bool = False  # an extra scheduled run: never sends regular alerts
    pause: bool = False  # regular alerts are held for the daily top list
    collector: Optional[TopCollector] = None  # set while the daily top list is gathering items


def plan_run(daily: Optional[DailyTop], state: dict, now: datetime, extra: bool = False) -> Run:
    if daily and daily.window_open(now):
        return Run(extra=extra, pause=daily.pause_regular_alerts, collector=TopCollector(daily, state, now))
    return Run(extra=extra)


def _remember(seen: list[str], new_ids: list[str], current_ids: set[str]) -> list[str]:
    """Append new ids, dropping the oldest ones that have left the feed once over the cap."""
    already = set(seen)
    merged = seen + [item_id for item_id in new_ids if item_id not in already]
    overflow = len(merged) - MAX_SEEN
    if overflow <= 0:
        return merged
    kept = []
    for item_id in merged:
        if overflow > 0 and item_id not in current_ids:
            overflow -= 1
            continue
        kept.append(item_id)
    return kept


def check_feed(feed: Feed, state: dict, notifier, run: Optional[Run] = None) -> Result:
    run = run or Run()
    first_run = feed.url not in state["feeds"]
    seen: list[str] = [] if first_run else list(state["feeds"][feed.url].get("seen", []))
    seen_ids = set(seen)
    try:
        items = parse_feed(fetch_feed(feed.url))
    except (RequestFailed, FeedError) as exc:
        return Result(feed.name, "failed", str(exc))
    if not items:
        return Result(feed.name, "feed is empty, nothing to do")

    # A feed lists only its latest items. If none of them is known, more may have come and gone.
    known = set(seen_ids) | (run.collector.known(feed) if run.collector else set())
    overflowed = not first_run and not any(item.id in known for item in items)

    current_ids = {item.id for item in items}
    new_items = oldest_first([item for item in items if item.id not in seen_ids])
    if run.collector and not first_run:
        run.collector.add(feed, new_items, current_ids)
    note = "; the feed listed only new items, so some may have been missed" if overflowed else ""
    label = run.collector.config.title if run.collector else "daily"

    delivered: list[Item] = []
    error = ""
    try:
        if first_run:
            notifier.send(welcome_payload(feed, items))
            delivered = new_items
            outcome = f"first run: {len(items)} existing items noted, confirmation sent"
        elif not new_items:
            outcome = "nothing new"
        elif run.pause:
            delivered = new_items
            outcome = f"{len(new_items)} new, held for the {label} top list"
        elif run.extra:
            outcome = f"{len(new_items)} new, left for the next regular check"
        elif len(new_items) > feed.max_individual:
            notifier.send(digest_payload(feed, new_items))
            delivered = new_items
            outcome = f"{len(new_items)} new, sent as one summary"
        else:
            for item in new_items:
                notifier.send(item_payload(feed, item))
                delivered.append(item)
            outcome = f"{len(new_items)} new, sent individually"
    except RequestFailed as exc:
        error = str(exc)
        if first_run:
            outcome = "first run: confirmation could not be sent; will try again next run"
        else:
            outcome = f"{len(delivered)} of {len(new_items)} new items sent; the rest will retry next run"

    if delivered:
        entry = state["feeds"].setdefault(feed.url, {})
        entry["name"] = feed.name
        entry["seen"] = _remember(seen, [item.id for item in delivered], current_ids)
    return Result(feed.name, outcome + note, error)


def report(results: list[Result]) -> None:
    in_actions = os.environ.get("GITHUB_ACTIONS") == "true"
    if not results:
        print("nothing to do on this run")
    for result in results:
        print(f"{result.feed}: {result.outcome}")
        if result.error:
            print(f"  error: {result.error}", file=sys.stderr)
            if in_actions:
                print(f"::error title={result.feed}::{result.error}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path and results:
        lines = ["| Feed | Result |", "| --- | --- |"]
        for result in results:
            detail = result.outcome + (f" ({result.error})" if result.error else "")
            lines.append(f"| {result.feed} | {detail} |")
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")


def main(argv: Optional[list[str]] = None) -> int:
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", type=Path, default=here / "feeds.json", help="feed list (default: feeds.json)")
    parser.add_argument("--state", type=Path, default=here / "state" / "seen.json", help="seen-item state file")
    parser.add_argument("--dry-run", action="store_true", help="print notifications instead of sending; state is not saved")
    parser.add_argument(
        "--extra",
        action="store_true",
        help="extra scheduled run: gather items for the daily top list and send it when due, but no regular alerts",
    )
    parser.add_argument("--test", action="store_true", help="send one test notification and stop")
    parser.add_argument(
        "--preview-top",
        type=int,
        metavar="DAYS",
        help="print the daily top list the last DAYS days of items would make; sends and saves nothing",
    )
    args = parser.parse_args(argv)

    try:
        feeds, daily = load_config(args.config)
        if args.test:
            notifier = make_notifier(args.dry_run)
        elif args.preview_top is not None:
            if daily is None:
                raise ConfigError(f'{args.config} has no "daily_top" section to preview')
            if args.preview_top < 1:
                raise ConfigError("--preview-top needs a number of days, 1 or more")
        else:
            state = load_state(args.state)
            notifier = make_notifier(args.dry_run)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if os.environ.get("GITHUB_ACTIONS") == "true":
            print(f"::error title=Setup::{exc}")
        return 2

    now = clock()
    if args.test:
        try:
            notifier.send(test_payload(daily, now))
        except RequestFailed as exc:
            report([Result("Test notification", "not sent", str(exc))])
            return 1
        report([Result("Test notification", "sent; check your phone")])
        return 0
    if args.preview_top is not None:
        return preview_top(feeds, daily, args.preview_top, now)

    before = json.dumps(state, sort_keys=True)
    results: list[Result] = []
    try:
        tidy_top_state(daily, state, now)
        run = plan_run(daily, state, now, extra=args.extra)
        if not (run.extra and run.collector is None):  # outside the list's dates an extra run has nothing to gather
            for feed in feeds:
                results.append(check_feed(feed, state, notifier, run))
        if daily:
            result = run_daily_top(daily, state, notifier, now, {feed.url: feed.top_weight for feed in feeds})
            if result:
                results.append(result)
    finally:
        if not args.dry_run and json.dumps(state, sort_keys=True) != before:
            save_state(args.state, state)

    report(results)
    return 1 if any(result.error for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
