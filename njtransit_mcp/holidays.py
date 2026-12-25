"""What each bus route runs on a holiday.

NJ Transit's bus timetable data has no holidays: Christmas on a Friday is an ordinary Friday in
it. The Holiday Service Guide on njtransit.com says what really runs, with a page for each
day and a row for each route: "163 | Sunday | Regular Sunday-See Printed Timetable", "23 | No
Service", or "126 | Web Special" with a PDF of a timetable made for that day. So a route that
runs a Sunday schedule gets a nearby Sunday's times, and special.py reads the PDFs.
"""

from __future__ import annotations

import html
import logging
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from urllib.parse import urljoin

from transit_core import when
from transit_core.cache import LiveDataError

from . import alerts, special

log = logging.getLogger(__name__)
GUIDE = "https://www.njtransit.com/holiday-service-guide"
TTL, STALE = 6 * 3600, 7 * 24 * 3600
RETRY_SECONDS = 300  # after a failure: the pages are asked for on every bus question
_failed: dict[str, float] = {}
KINDS = ("Sunday", "Saturday", "Weekday")


@dataclass
class Holiday:
    name: str
    day: date
    url: str
    levels: dict[str, str] = field(default_factory=dict)  # route -> what the guide says
    timetables: dict[str, str] = field(default_factory=dict)  # route -> its PDF
    others: str | None = None  # what it says about every route it doesn't list

    def level(self, route: str) -> str | None:
        """A route's service: "Sunday", "No Service", "Web Special"; None if it isn't said."""
        base = re.match(r"\d+", route)  # the guide has the 163 but not the 163S
        return self.levels.get(route) or (self.levels.get(base.group(0)) if base else None) or self.others

    def timetable(self, route: str) -> str | None:
        base = re.match(r"\d+", route)
        return self.timetables.get(route) or (self.timetables.get(base.group(0)) if base else None)

    @property
    def usual(self) -> str:
        """What most routes run."""
        return self.others or Counter(v for v in self.levels.values() if v in KINDS).most_common(1)[0][0]


def _text(fragment: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def _date_in(s: str) -> date | None:
    """The date in "New Year's Day 1/1/27"."""
    m = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b", s)
    try:
        return date(int(m.group(3)) % 100 + 2000, int(m.group(1)), int(m.group(2))) if m else None
    except ValueError:
        return None


def parse_guide(page: str) -> dict[date, tuple[str, str]]:
    """{day: (its name, its page)} from the guide's links."""
    out = {}
    for url, text in re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', page, re.S):
        name, url = _text(text), urljoin(GUIDE, html.unescape(url))
        if (d := _date_in(name)) and url.startswith("https://www.njtransit.com/"):
            out[d] = (re.sub(r"\s*\d+/\d+/\d+.*", "", name), url)
    return out


def parse_day(page: str, name: str, day: date, url: str) -> Holiday | None:
    title = re.search(r"<h1\b.*?</h1>", page, re.S)
    if not title or _date_in(_text(title.group(0))) != day:
        return None  # last year's page, say
    h = Holiday(name, day, url)
    for row in re.findall(r"<tr\b.*?</tr>", page, re.S):
        cells = re.findall(r"<t[dh]\b.*?</t[dh]>", row, re.S)
        if len(cells) < 3 or _text(cells[0]).lower().startswith("line"):
            continue
        route, level = _text(cells[0]).upper(), _text(cells[2])
        if not route or not level:
            continue
        h.levels[route] = next((k for k in (*KINDS, "No Service") if k.lower() == level.lower()), level)
        if m := re.search(r'href="(https://[a-z.]*njtransit\.com/[^"]+)"', row):
            h.timetables[route] = html.unescape(m.group(1))
    # "All other NJT lines will run their regular Saturday service on 12/26/26".
    if m := re.search(r"\ball other\b[^.<]*?\bregular (Sunday|Saturday|weekday)\b", page, re.I):
        h.others = m.group(1).capitalize()
    return h if h.others or any(v in KINDS for v in h.levels.values()) else None


def _page(url: str, parse):
    if _failed.get(url, 0) > time.monotonic():
        return None
    try:
        return alerts.cache.get(f"holiday {url}", lambda: parse(alerts._get(url).decode("utf-8", "replace")), TTL, STALE)
    except LiveDataError as e:
        log.warning("The holiday guide couldn't be read: %s", e)
        _failed[url] = time.monotonic() + RETRY_SECONDS
        return None


def days() -> dict[date, tuple[str, str]]:
    return _page(GUIDE, parse_guide) or {}


def on(day: date) -> Holiday | None:
    if day not in (known := days()):
        return None
    name, url = known[day]
    return _page(url, lambda page: parse_day(page, name, day, url))


def kind_of(day: date) -> str:
    return {5: "Saturday", 6: "Sunday"}.get(day.weekday(), "Weekday")


def ordinary(feed, day: date) -> bool:
    """Whether the timetable has nothing special on day: the same services as on that weekday
    in the weeks around it. If NJ Transit ever puts holidays in the data, use the data."""
    return feed.services_on(day) in [feed.services_on(day + timedelta(weeks=k)) for k in (-2, -1, 1, 2)]


def _like(feed, day: date, kind: str) -> date | None:
    """The closest day with an ordinary schedule of this kind, day itself if it can be."""
    if kind_of(day) == kind:
        return day
    known = days()
    near = (day + timedelta(days=s * k) for k in range(1, 22) for s in (1, -1))
    return next((d for d in near if kind_of(d) == kind and d not in known and feed.covers(d)), None)


def runs_like(feed, day: date) -> tuple[dict[str, date | str | None], bool]:
    """({route: the day whose timetable it runs on this one, or the service made for it from its
    PDF, or None for no service}, whether that's final), for the routes that don't run day's own."""
    h = on(day)
    if h is None or not feed.covers(day) or not ordinary(feed, day):
        return {}, True
    like = {k: _like(feed, day, k) for k in KINDS}
    out = {}
    for route in feed.routes:
        level = h.level(route)
        if level == "No Service":
            out[route] = None
        elif level in KINDS and like[level] not in (None, day):
            out[route] = like[level]
    made = special.services(feed, h)
    return out | (made or {}), made is not None


def prepare(feed, wait: float = 0) -> None:
    """Start reading the special timetables for coming holidays, before anyone asks."""
    for day in days():
        if day >= when.now().date() and (h := on(day)) and feed.covers(day) and ordinary(feed, day):
            special.services(feed, h, wait)
