"""NJ Transit's advisories, from the RSS feeds on njtransit.com (no login needed).

Four feeds: rail, light rail, bus and customer notices. An item has a headline and a link to
a page with the text. What a rider needs from them:

- Some are about one train today: "NJCL train #7253, the 3:07 PM departure from PSNY, ... is
  cancelled due to ...". That's live status, and train tools mark the train with it.
- The rest are headlines naming a line or station ("Raritan Valley Line: ...", "Bay Street
  Station: ..."), or neither, for all of NJ Transit. Bus items name their route in the title,
  and one advisory is repeated for each of its routes.
- They stay up for as long as they apply, sometimes years, so each says when it was posted.
"""

from __future__ import annotations

import html
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from transit_core import when
from transit_core.bus import route_order
from transit_core.cache import LiveDataError, SharedCache
from transit_core.names import normalize

from .feeds import FEEDS, LINES, USER_AGENT

FEED_URL = "https://www.njtransit.com/rss/{}_feed.xml"
SOURCES = {"rail": "RailAdvisories", "light_rail": "LightRailAdvisories", "bus": "BusAdvisories",
           "all": "CustomerNotices"}
TTL, STALE = 120, 3600
TRAIN_ALERT_HOURS = 16  # an alert about one train is about the day it was posted
TIMEOUT = 15
cache = SharedCache(60, "advisory")


# "... will be cancelled at Newark Broad Street due to ...": the train runs as far as there.
_STOP_WORDS = r"(?=,|;|\.|$| due\b| because\b| and\b| instead\b| today\b| as\b)"
_PARTLY = [("to", re.compile(rf"\b(?:cancell?ed|terminat(?:e|es|ed|ing)|end(?:s|ing)?(?: its (?:trip|run))?) (?:at|in) (?!\d)(.+?){_STOP_WORDS}", re.I)),
           ("from", re.compile(rf"\b(?:originat(?:e|es|ed|ing)|begin(?:s|ning)? its (?:trip|run)) (?:at|in|from) (.+?){_STOP_WORDS}", re.I))]
_BETWEEN = re.compile(rf"\bcancell?ed between (.+?) and (.+?){_STOP_WORDS}", re.I)


@dataclass
class Alert:
    id: str
    mode: str  # "rail", "light_rail", "bus" or "all"
    headline: str
    posted: datetime | None
    url: str
    lines: set[str] = field(default_factory=set)  # line codes
    stations: set[str] = field(default_factory=set)  # station names
    routes: set[str] = field(default_factory=set)  # bus routes
    train: str = ""
    brief: bool = False  # a short-term alert: its page has only the headline

    @property
    def general(self) -> bool:
        return not (self.lines or self.stations or self.routes or self.train)

    @property
    def train_status(self) -> str | None:
        """What a one-train alert says happened: "cancelled", "up to 15 min late"."""
        if not self.train:
            return None
        if part := self.partly:
            return {"to": "cancelled from {} on", "from": "cancelled before {}",
                    "between": "cancelled between {} and {}"}[part[0]].format(*part[1:])
        if re.search(r"\bcancel", self.headline, re.I):
            return "cancelled"
        m = re.search(r"\b(?:up to )?\d+(?:-\d+)? min(?:ute)?s?\.?\s+late\b", self.headline, re.I)
        return m.group(0).replace(".", "") if m else "see alert"

    @property
    def partly(self) -> tuple[str, ...] | None:
        """For a train that runs only part of its way, ("to", the station it's cancelled at),
        ("from", the one it begins at) or ("between", two stations), as the alert names them."""
        if not self.train:
            return None
        if m := _BETWEEN.search(self.headline):
            return ("between", *m.groups())
        return next(((kind, m.group(1)) for kind, pat in _PARTLY if (m := pat.search(self.headline))), None)

    def to_dict(self) -> dict:
        d = {"id": self.id, "mode": self.mode, "headline": self.headline}
        if self.posted:
            d["posted"] = f"{self.posted:%b} {self.posted.day}, {self.posted.year}"
            if when.now() - self.posted < timedelta(days=1):
                d["posted"] += f", {when.fmt_time(self.posted)}"
        if self.train:
            d |= {"train": self.train, "train_status": self.train_status}
        if self.lines:
            d["lines"] = sorted(LINES[x].name for x in self.lines)
        if self.stations:
            d["stations"] = sorted(self.stations)
        if self.routes:
            some = sorted(self.routes, key=route_order)
            d["routes"] = ", ".join(some) if len(some) <= 25 else f"{len(some)} routes"
        return d


# How headlines write a line's name, besides Line.alert_words and its full name.
_ABBREVIATIONS = [(re.compile(rf"(?<![A-Za-z&]){p}(?![A-Za-z&])"), codes) for p, codes in [
    ("NEC", ["NEC"]), ("NJCL", ["NJCL"]), ("RVL", ["RARV"]), ("M&E", ["MNE", "MNEG"]), ("MOBO|MBL", ["BNTN"]),
    ("PVL", ["PASC"]), ("ACL|ACRL", ["ATLC"]), ("PJL", ["MNBNP"]), ("HBLR", ["HBLR"]), ("NLR", ["NLR"]),
    ("BCL|ML|MBC", ["MNBN"]),
]]


def _lines_named(text: str) -> set[str]:
    low = text.lower()
    found = {c for c, line in LINES.items()
             if any(w in low for w in (line.alert_words or (line.name.lower().removesuffix(" line"),)))}
    for pat, codes in _ABBREVIATIONS:
        if pat.search(text):
            found |= set(codes)
    return found


def _stations_named(text: str, names: dict[str, str]) -> set[str]:
    """Stations a headline is about: "Bay Street Station: ...", "Hudson-Bergen Light Rail: 8th
    Street Station Elevator Outage ...". A name in passing ("Union") isn't enough."""
    out = set()
    for part in text.split(":")[:-1] + re.findall(r":\s*(.+?\b(?:Station|Terminal))\b", text):
        part = re.sub(r"\([^)]*\)", "", re.split(r"\s+[-–]\s+", part)[0])
        for name in [part, *re.split(r"\s*(?:/|&|\band\b)\s*", part)]:
            if hit := names.get(normalize(name)):
                out.add(hit)
    return out


def _parse_date(s: str) -> datetime | None:
    try:
        return datetime.strptime(s.strip(), "%b %d, %Y %I:%M:%S %p").replace(tzinfo=when.TZ)
    except ValueError:
        return None


def parse(mode: str, xml: bytes, station_names: dict[str, str]) -> list[Alert]:
    out: dict[str, Alert] = {}
    for item in ET.fromstring(xml).iter("item"):
        def text(tag):
            return re.sub(r"\s+", " ", html.unescape(item.findtext(tag) or "")).strip()

        headline, url = text("description"), text("link")
        if not headline:
            continue
        number = re.search(r"/node/(\d+)", url)
        train = re.search(r"\btrain\s*#?\s*(\d{2,4})\b", headline, re.I) if mode != "bus" else None
        # One-train alerts all link to the same page.
        key = number.group(1) if number and not train else f"{mode}-{train.group(1) if train else len(out)}"
        a = out.get(key)
        if a is None:
            a = out[key] = Alert(key, mode, headline, _parse_date(text("pubDate")), url,
                                 train=train.group(1).lstrip("0") if train else "", brief=text("advisoryAlert") in ("0", "1") and mode != "all")
            if mode != "bus":
                a.lines = _lines_named(headline)
                a.stations = _stations_named(headline, station_names)
        if m := re.match(r"BUS\s+(\S+)\s+-", text("title")):
            a.routes.add(m.group(1))
    return list(out.values())


def _get(url: str) -> bytes:
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.read()
    except (urllib.error.URLError, OSError) as e:
        raise LiveDataError(f"NJ Transit's advisories couldn't be read ({e}).") from e


def _load(mode: str) -> list[Alert]:
    names = {}
    # Two stations can share a name (Jersey Avenue): rail's advisories mean the rail one.
    for s in sorted(FEEDS.get("rail").stations.values(), key=lambda s: mode in {LINES[x].mode for x in s.lines}):
        names[normalize(s.name)] = names[normalize(re.sub(r"\s*\(.*", "", s.name))] = s.name
        if m := re.fullmatch(r"(.+) Penn Station", s.name):
            names[normalize(f"Penn Station {m.group(1)}")] = s.name
    try:
        return parse(mode, _get(FEED_URL.format(SOURCES[mode])), names)
    except ET.ParseError as e:
        raise LiveDataError(f"NJ Transit's advisories couldn't be read ({e}).") from e


def current() -> tuple[list[Alert], str | None]:
    """(every alert, newest first; a note naming any feed that couldn't be read)."""
    def one(mode):
        try:
            return cache.get(mode, lambda: _load(mode), TTL, STALE)
        except LiveDataError as e:
            return e

    with ThreadPoolExecutor(len(SOURCES)) as pool:
        results = dict(zip(SOURCES, pool.map(one, SOURCES)))
    failed = [m for m, r in results.items() if isinstance(r, Exception)]
    oldest_train = when.now() - timedelta(hours=TRAIN_ALERT_HOURS)
    out, seen = [], {}
    everything = [a for m, r in results.items() if m not in failed for a in r]
    for a in sorted(everything, key=lambda a: a.posted.timestamp() if a.posted else 0, reverse=True):
        words = (a.mode, " ".join(re.findall(r"\w+", a.headline.lower())))
        if a.train and (a.posted is None or a.posted < oldest_train):
            continue
        if words in seen:  # often posted both as an alert and as an advisory, which has the text
            if out[seen[words]].brief and not a.brief:
                out[seen[words]] = a
            continue
        seen[words] = len(out)
        out.append(a)
    note = f"NJ Transit's {' and '.join(m.replace('_', ' ') for m in failed)} advisories couldn't be read just now." if failed else None
    return out, note


def details(a: Alert) -> str | None:
    """The full text of an advisory, from its page."""
    if a.brief or not re.fullmatch(r"https://www\.njtransit\.com/node/\d+", a.url):
        return None
    try:
        return cache.get(a.url, lambda: page_text(_get(a.url).decode("utf-8", "replace")), 6 * 3600, 24 * 3600)
    except LiveDataError:
        return None


def page_text(page: str) -> str | None:
    m = re.search(r"<article\b.*?</article>", page, re.S)
    if not m:
        return None
    s = re.sub(r"<(script|style|svg)\b.*?</\1>", "", m.group(0), flags=re.S)
    s = re.sub(r'<a\b[^>]*href="(https?://[^"]+|/[^"]+)"[^>]*>(.*?)</a>', lambda a: f"{a.group(2)} ("
               + ("https://www.njtransit.com" if a.group(1)[0] == "/" else "") + f"{a.group(1)})", s, flags=re.S)
    s = html.unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br[^>]*>|</(?:p|li|div|h\d|tr)>", "\n", s)))
    s = re.sub(r"\s*\n\s*", "\n", s).strip()
    s = re.split(r"\n(?:Customers are encouraged to subscribe|For more information|The translated version|"
                 r"Thank you for your patience|We appreciate your patience)", s)[0]
    return s if len(s) <= 9000 else s[:9000] + " ... (cut short; see url)"


def cancelled(alerts: list[Alert]) -> frozenset[str]:
    """Numbers of trains NJ Transit says are cancelled today, all the way."""
    return frozenset(t for t, a in by_train(alerts).items() if a.train_status == "cancelled")


def by_train(alerts: list[Alert]) -> dict[str, Alert]:
    return {a.train: a for a in reversed(alerts) if a.train}  # the newest, if there are several


_MATTERS_AT_STATION = re.compile(r"elevator|escalator|stair|platform|clos|track|faregate", re.I)


def for_trip(alerts: list[Alert], lines: set[str], stations: set[str]) -> list[Alert]:
    """Alerts a rider on these lines should know about: about a line, getting around the
    stations where they get on, change or get off, or everything (if recent). Alerts about one
    train are shown on the train instead."""
    recent = when.now() - timedelta(days=45)
    modes = {LINES[x].mode for x in lines}
    out = []
    for a in alerts:
        if a.mode == "bus" or a.train or "fare-pay" in a.headline.lower():
            continue
        if a.stations:
            hit = bool(a.stations & stations) and bool(_MATTERS_AT_STATION.search(a.headline))
        elif a.lines:
            hit = bool(a.lines & lines)
        else:
            hit = (a.mode in modes or a.mode == "all") and a.posted is not None and a.posted > recent
        if hit:
            out.append(a)
    return out


def headline_days(a: Alert) -> list[date]:
    """The dates a headline gives in full, like "Thursday, December 24, 2026"."""
    days = []
    for m in re.finditer(r"([A-Z][a-z]+ \d{1,2}), (\d{4})", a.headline):
        try:
            days.append(datetime.strptime(" ".join(m.groups()), "%B %d %Y").date())
        except ValueError:
            pass
    return days


def another_day(a: Alert, day: date) -> bool:
    """Whether an alert is only about other dates: later ones, or a range that's over. One
    date in the past may be when something began."""
    days = headline_days(a)
    if len(days) == 1 and re.search(r"\b(?:through|until)\b", a.headline, re.I):  # it only says when it ends
        return days[0] < day
    return bool(days) and (min(days) > day or len(days) > 1 and max(days) < day)


def notices(alerts: list[Alert], day: date, mode: str) -> list[Alert]:
    """Notices about a whole mode (holiday service) whose headline gives dates that include
    day. The bus ones are listed under most routes."""
    out = []
    for a in sorted(alerts, key=lambda a: a.mode != mode):
        whole = a.general if mode != "bus" else a.mode == "all" and a.general or len(a.routes) >= 50
        days = headline_days(a)
        if whole and a.mode in (mode, "all") and days and min(days) <= day <= max(days):
            out.append(a)
    return out


def about_day(alerts: list[Alert], day: date, mode: str = "rail") -> tuple[Alert, str | None] | None:
    """(a notice about day, what it says about it), from the first that says anything."""
    found = notices(alerts, day, mode)
    for a in found:
        if said := day_statement(details(a) or "", day, mode):
            return a, said
    return (found[0], None) if found else None


_DAY = (r"(?:[A-Z][a-z]+day,? )?((?:January|February|March|April|May|June|July|August|September|October|November|December)"
        r" \d{1,2})(?:, \d{4})?")
_DATED = re.compile(rf"{_DAY}(?:,? (?:through|to|until|-|–) {_DAY})?(?: \([^)]*\))?\s*:\s*(.*)")
_SECTION = re.compile(r"((?:Light )?Rail|Bus|Access Link|[A-Z][A-Za-z ]{2,40})(?: Service)?:\s*")


def day_statement(text: str, day: date, mode: str) -> str | None:
    """What a holiday notice says about one day for one mode. Its text has a part for each day
    ("Friday, December 25 (Christmas Day): Most bus routes ..."), sometimes under a heading
    for each mode ("Rail:")."""
    def on(s: str) -> date | None:
        try:
            d = datetime.strptime(f"{s} {day.year}", "%B %d %Y").date()
        except ValueError:
            return None
        return min((d.replace(year=y) for y in (day.year - 1, day.year, day.year + 1)), key=lambda x: abs(x - day))

    section, open_, said = None, False, []
    for line in text.split("\n"):
        if m := _DATED.fullmatch(line):
            first = on(m.group(1))
            last = on(m.group(2)) if m.group(2) else first
            open_ = bool(first and last and first <= day <= last) and section in (None, mode)
            if open_ and m.group(3):
                said.append(m.group(3))
        elif m := _SECTION.fullmatch(line):
            section, open_ = m.group(1).lower().replace(" ", "_"), False
        elif open_:
            said.append(line)
    return " ".join(said)[:900] or None


def for_routes(alerts: list[Alert], routes: set[str]) -> list[Alert]:
    return [a for a in alerts if a.routes & routes]
