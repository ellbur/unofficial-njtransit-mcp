"""Trips in the timetable that NJ Transit's advisories say won't run, or will run at other times.

An advisory's wording is only used where it can be read exactly: a suspension needs two stations on
its line, and a day and times. Anything else ("until further notice", "nightly") is left for the
rider to read, since a trip wrongly marked is worse than an alert they have to open.
"""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache

from transit_core import when
from transit_core.names import normalize
from transit_core.when import fmt_time, fmt_when

from . import alerts
from .feeds import LINES

_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_DATE = rf"(?:(?:Mon|Tues|Wednes|Thurs|Fri|Satur|Sun)day,? )?(?:{_MONTHS}) \d{{1,2}}(?:, \d{{4}})?"
_TIME = r"(?:\d{1,2}(?::\d\d)? ?[AP]\.?M\.?|noon|midnight)"
_SPAN = re.compile(rf"\b(?:from|between|beginning|starting)(?: at)?(?: approximately| about)? ({_TIME})(?:,? (?:on )?({_DATE}))?,? "
                   rf"(?:and )?(?:continuing )?(?:until|to|through|and)(?: approximately| about)? ({_TIME})(?:,? (?:on )?({_DATE}))?", re.I)
_END = r"(?=,|;|\.|$| from\b| on\b| until\b| beginning\b| starting\b| due\b| for\b| while\b| during\b| through\b| in both\b)"
_SUSPENDED = re.compile(rf"(?:\bsuspended|\bno (?:\w+ ){{0,3}}service(?: will operate)?) between (.+?) and (.+?){_END}", re.I)
_REPEATS = re.compile(r"\b(?:night(?:s|ly)|daily|each|every|week(?:day|night|end)s?|overnight)\b", re.I)


@dataclass(frozen=True)
class Suspension:
    alert_id: str
    lines: frozenset[str]
    ends: tuple[str, str]  # the stations it's between, by stop_id
    names: tuple[str, str]
    start: datetime
    end: datetime
    said: str

    @property
    def text(self) -> str:
        until = fmt_time(self.end) if self.end - self.start < timedelta(hours=20) else fmt_when(self.end)
        return (f"NJ Transit has suspended service between {self.names[0]} and {self.names[1]} from {fmt_when(self.start)} "
                f"until {until}. It says: \"{self.said}\" (alert {self.alert_id})")


def _date(s: str, near: date) -> date | None:
    """A date, in the year that makes its weekday right: headlines get the year wrong around New Year's."""
    m = re.match(rf"(?:(\w+day),? )?((?:{_MONTHS}) \d{{1,2}})", s, re.I)
    found = []
    for y in (near.year - 1, near.year, near.year + 1):
        try:
            d = datetime.strptime(f"{m.group(2)} {y}", "%B %d %Y").date()
        except ValueError:
            continue
        if not m.group(1) or when.WEEKDAYS[d.weekday()] == m.group(1).lower():
            found.append(d)
    return min(found, key=lambda d: abs(d - near), default=None)


def _station(feed, lines: frozenset[str], said: str):
    """The station on these lines that a phrase names: "Waterfront Entertainment Center Station"."""
    words = set(normalize(re.sub(r"\bstations?\b", "", said, flags=re.I)).split())
    on = [(set(normalize(re.sub(r"\s*\(.*", "", s.name)).split()), s) for s in feed.stations.values() if s.lines & lines]
    exact = [s for w, s in on if w == words]
    inside = [s for w, s in on if len(w) > 1 and w < words] + [s for w, s in on if words and words < w]
    for found in (exact, inside):
        if found:
            return found[0] if len(found) == 1 else None
    return None


def _span(m: re.Match, day: date | None, near: date) -> tuple[datetime, datetime] | None:
    first = _date(m.group(2), near) if m.group(2) else day
    if first is None:
        return None
    last = _date(m.group(4), near) if m.group(4) else first
    if last is None:
        return None
    start, end = (datetime.combine(d, when.parse_clock(t.replace(".", "")), when.TZ) for d, t in ((first, m.group(1)), (last, m.group(3))))
    if end <= start and not m.group(4):
        end += timedelta(days=1)
    return (start, end) if start < end else None


def read_suspensions(feed, alert_id: str, lines: frozenset[str], headline: str, text: str, near: date) -> list[Suspension]:
    in_headline = {_date(s, near) for s in re.findall(_DATE, headline)}
    day = next(iter(in_headline)) if len(in_headline) == 1 else None
    out = []
    for paragraph in text.split("\n"):
        span = None
        sentences = re.split(r"(?<=[a-z\d)M]\.) +(?=[A-Z])", paragraph)
        for n, s in enumerate(sentences):
            m = _SPAN.search(s)
            if m and not _REPEATS.search(s):
                span = _span(m, day, near)
            elif dates := {_date(x, near) for x in re.findall(_DATE, s)}:
                day = next(iter(dates)) if len(dates) == 1 else None
            where = _SUSPENDED.search(s)
            if not where or _REPEATS.search(s) or not (m or re.search(r"\b(?:this|that) time\b|\bthese hours\b", s, re.I)) or not span:
                continue
            a, b = _station(feed, lines, where.group(1)), _station(feed, lines, where.group(2))
            if a and b and a is not b:
                more = [x for x in sentences[n + 1:] if re.search(r"\bbus|shuttle|honor|instead", x, re.I)]
                out.append(Suspension(alert_id, lines, (a.stop_id, b.stop_id), (a.name, b.name), *span, " ".join([s.strip(), *more[:1]])[:500]))
    return out


_MINUTES = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty)[ -]minutes? (?:later|earlier)"
_RETIMED = re.compile(rf"\b{_MINUTES}\b|\b(?:later|earlier) than (?:usual|normal|scheduled|the regular)", re.I)
_REROUTED = re.compile(r"\bservice will operate between .+? and |\bcustomers travell?ing .+?\b(?:change trains|connect|transfer)\b", re.I)


@dataclass(frozen=True)
class Retiming:
    """Trains that will run at other times than the timetable's, in the notice's own words. They aren't
    worked out: "up to 25 minutes later", with exceptions, doesn't give a time to tell anyone."""
    alert_id: str
    lines: frozenset[str]
    trains: frozenset[str]  # only these, if any
    start: datetime
    end: datetime
    said: str
    rerouted: bool


def read_retimings(alert_id: str, lines: frozenset[str], headline: str, text: str, near: date) -> list[Retiming]:
    """What a notice with dates says about trains running earlier or later. Parts of a notice are about
    the line they, or the closest part before, name."""
    days = [d for s in re.findall(_DATE, headline) if (d := _date(s, near))]
    m = _SPAN.search(text)
    span = _span(m, days[0] if len(days) == 1 else None, near) if m and not _REPEATS.search(text[max(0, m.start() - 80):m.end() + 80]) else None
    if not span:
        if not days:
            return []
        span = when.service_dt(min(days), 0), when.service_dt(max(days) + timedelta(days=1), 0)
    out, about = [], lines
    for paragraph in text.split("\n"):
        for s in re.split(r"(?<=[a-z\d)M]\.) +(?=[A-Z])|(?<=[a-z)]:)\s*(?=[A-Z])", paragraph):
            about = frozenset(alerts._lines_named(s)) & lines or about
            rerouted = bool(_REROUTED.search(s))
            if not (_RETIMED.search(s) or rerouted):
                continue
            # "Train 9145 operates 11 minutes earlier", "trains will operate on their normal schedules except for Train 6909".
            one = not re.search(r"\btrains\b(?! from| at)", s, re.I) or re.search(r"\bnormal (?:\w+ )?schedule", s, re.I)
            only = frozenset(re.findall(r"\bTrain #?(\d{2,4})\b", s)) if one and not rerouted else frozenset()
            out.append(Retiming(alert_id, about, only, *span, s.strip().rstrip(":.") + ".", rerouted))
    return out


def read_trains(text: str) -> dict[str, str]:
    """{train number: "weekday" or "weekend"} for a list of trains that won't run: "On weekends, the
    following trains will not operate:", then "Train #2121 (5:13 PM departure from Hoboken)"."""
    out, scope = {}, None
    for line in text.split("\n"):
        if m := re.match(r"Trains? #?(\d{2,4})\b", line):
            if scope:
                out[m.group(1).lstrip("0")] = scope
        else:
            kinds = {k.lower() for k in re.findall(r"\b(weekday|weekend)s?\b", line, re.I)}
            off = re.search(r"\btrains?\b.*\bnot (?:operate|run)\b[^.]*:$", line, re.I)
            scope = next(iter(kinds)) if off and len(kinds) == 1 else None
    return out


@lru_cache(maxsize=8)
def _read(feed, notices: tuple, near: date) -> tuple[list[Suspension], dict[str, tuple[str, str]], list[Retiming]]:
    spans, trains, retimed = [], {}, []
    for alert_id, lines, headline, text in notices:
        if lines:
            spans += read_suspensions(feed, alert_id, lines, headline, text, near)
            trains |= {n: (scope, alert_id) for n, scope in read_trains(text).items()}
            retimed += read_retimings(alert_id, lines, headline, text, near)
    return spans, trains, retimed


class NotRunning:
    """What current advisories say won't run."""

    def __init__(self, feed, known: list[alerts.Alert]):
        about = [a for a in known if a.mode in ("rail", "light_rail", "all") and a.lines and not a.train]
        with ThreadPoolExecutor(6) as pool:  # each notice's page is kept for six hours
            texts = list(pool.map(lambda a: alerts.details(a) or "", about))
        self.by_id = {a.id: a for a in about}
        self.spans, self._trains, self._retimed = _read(feed, tuple((a.id, frozenset(a.lines), a.headline, t) for a, t in zip(about, texts)),
                                         when.now().date())

    def trains(self, day: date) -> dict[str, alerts.Alert]:
        """{number: the notice} for trains that don't run on day."""
        kind = "weekend" if day.weekday() >= 5 else "weekday"
        return {n: self.by_id[i] for n, (scope, i) in self._trains.items() if scope == kind}

    def retimed(self, leg) -> list[Retiming]:
        """What notices say about a train running at another time, or another way, when it takes leg."""
        found = [r for r in self._retimed if leg.trip.line in r.lines and r.start <= leg.depart < r.end
                 and (not r.trains or leg.trip.train in r.trains)]
        return found if any(_RETIMED.search(r.said) for r in found) else []

    def suspension(self, leg) -> tuple[Suspension, int] | None:
        """(a suspension on a train's way from leg.i to leg.j, the position it can't get past)."""
        at = {t.station: k for k, t in enumerate(leg.trip.times)}
        for s in self.spans:
            if leg.trip.line not in s.lines or not all(x in at for x in s.ends):
                continue
            lo, hi = sorted(at[x] for x in s.ends)
            lo, hi = max(lo, leg.i), min(hi, leg.j)
            if lo < hi:
                enters, leaves = (when.service_dt(leg.day, t) for t in (leg.trip.times[lo].dep, leg.trip.times[hi].arr))
                if enters < s.end and leaves > s.start:
                    return s, lo
        return None


# "Bus route 13, the 6:51 PM departure from Clifton to Irvington, will not operate due to ..."
_BUS = re.compile(rf"Bus route (\w+), the ({_TIME}) (departure|arrival) (?:from|into|in|to|at) (.+?)(?: (?:to|from) (.+?))?,? "
                  r"(?:will not (?:operate|run)|(?:is|has been|was) cancell?ed)", re.I)


def _place(stop: dict, said: str) -> bool:
    words = set(normalize(said).split()) - {"the"}
    return bool(words) and words <= set(normalize(f"{stop['name']} {stop['town']}").split())


def buses(feed, known: list[alerts.Alert], day: date) -> dict[int, alerts.Alert]:
    """{trip: the alert} for buses that won't run on day. One that could be either of two trips isn't
    here: its alert is still listed."""
    out = {}
    for a in known:
        m = _BUS.match(a.headline) if a.mode == "bus" and a.posted else None
        if not m or abs((a.posted.date() - day).days) > 1:
            continue
        due = datetime.combine(a.posted.date(), when.parse_clock(m.group(2)), when.TZ)
        if due < a.posted - timedelta(hours=8):  # posted in the evening about the morning
            due += timedelta(days=1)
        leaving = m.group(3).lower() == "departure"
        first, last = (m.group(4), m.group(5)) if leaving else (m.group(5), m.group(4))
        secs, fits = (due - when.service_dt(day, 0)).total_seconds(), []
        for ti in feed.trips_on(day, m.group(1).upper()):
            p, q = feed.trip_first[ti], feed.trip_first[ti] + feed.trip_count[ti] - 1
            stops = [(k, feed.stops[feed.st_stop[k]]) for k in range(p, q + 1)]
            here = first if leaving else last
            # Its first or last stop, or one in the place named, at that minute.
            ends = [(p if leaving else q, True)] + [(k, False) for k, s in stops if _place(s, here)]
            hit = next((whole for k, whole in ends if 0 <= feed.st_time[k] - secs < 60), None)
            if hit is not None:
                other = last if leaving else first
                there = other is None or any(_place(s, other) for _, s in stops) or bool(
                    leaving and set(normalize(other).split()) - {"the"} <= set(normalize(feed.trips[ti].toward).split()))
                # The far end must be ahead of a departure, not where the bus came from.
                fits.append((there + _place(stops[0][1], first or "") + _place(stops[-1][1], last or ""), hit, ti))
        fits = sorted((f for f in fits if f[0]), reverse=True)
        if fits and (len(fits) == 1 or fits[0][:2] > fits[1][:2]):
            out[fits[0][2]] = a
    return out
