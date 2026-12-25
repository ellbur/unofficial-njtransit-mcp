"""Timetables of trains and light rail, and trips on them.

StationFeed holds a small GTFS feed (tens of thousands of stop times) in memory; bus.BusFeed
handles the big ones. An agency subclasses StationFeed to say how its stops make up stations
and what riders call its lines, stations and trains.
"""

from __future__ import annotations

import csv
import io
import math
import re
import time
import zipfile
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher

from .names import JOINING_WORDS, normalize
from .when import TZ, service_dt

WEEKDAY_COLUMNS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class StationNotFound(ValueError):
    def __init__(self, query: str, suggestions: list[str], what: str = "station"):
        self.query = query
        self.suggestions = suggestions
        hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
        super().__init__(f"No {what} matches '{query}'.{hint}")


class AmbiguousStation(ValueError):
    def __init__(self, query: str, candidates: list[str], what: str = "stations"):
        self.query = query
        self.candidates = candidates
        super().__init__(f"'{query}' matches several {what}: {', '.join(candidates)}. Please pick one.")


def meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dy = (lat1 - lat2) * 111_000
    dx = (lon1 - lon2) * 111_000 * math.cos(math.radians((lat1 + lat2) / 2))
    return math.hypot(dx, dy)


def zip_rows(z: zipfile.ZipFile, fname: str) -> list[dict]:
    if fname not in z.namelist():
        return []
    with z.open(fname) as fh:
        return list(csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline="")))


def parse_time(s: str) -> int:
    h, m, sec = s.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + int(sec)


def _day(s: str) -> date:
    return datetime.strptime(s, "%Y%m%d").date()


class ServiceCalendar:
    """Which services run on a day, and the dates a feed covers. A feed may have only
    calendar_dates.txt (NJ Transit's does), only calendar.txt, or both."""

    def __init__(self, source: str = "", fetched_at: float | None = None):
        self.source = source
        self.fetched_at = fetched_at or time.time()
        self.calendar: list[tuple[str, date, date, list[bool]]] = []
        self.added: dict[date, set[str]] = defaultdict(set)
        self.removed: dict[date, set[str]] = defaultdict(set)
        self.feed_info: dict = {}
        self._active: dict[date, frozenset[str]] = {}

    def read_calendar(self, z: zipfile.ZipFile) -> None:
        for r in zip_rows(z, "calendar.txt"):
            days = [r.get(c) == "1" for c in WEEKDAY_COLUMNS]
            self.calendar.append((r["service_id"], _day(r["start_date"]), _day(r["end_date"]), days))
        for r in zip_rows(z, "calendar_dates.txt"):
            (self.added if r["exception_type"] == "1" else self.removed)[_day(r["date"])].add(r["service_id"])
        info = zip_rows(z, "feed_info.txt")
        self.feed_info = info[0] if info else {}

    def feed_range(self) -> tuple[date | None, date | None]:
        start, end = (self.feed_info.get(k) for k in ("feed_start_date", "feed_end_date"))
        if start and end:
            return _day(start), _day(end)
        days = [d for _, s, e, _ in self.calendar for d in (s, e)] + list(self.added)
        return (min(days), max(days)) if days else (None, None)

    def covers(self, day: date) -> bool:
        start, end = self.feed_range()
        return bool(start and end and start <= day <= end)

    def services_on(self, d: date) -> frozenset[str]:
        if d not in self._active:
            on = {sid for sid, s, e, days in self.calendar if s <= d <= e and days[d.weekday()]}
            self._active[d] = frozenset((on | self.added.get(d, set())) - self.removed.get(d, set()))
        return self._active[d]

    def summary(self) -> dict:
        start, end = self.feed_range()
        return {
            "valid_from": start.isoformat() if start else None,
            "valid_until": end.isoformat() if end else None,
            "downloaded_at": datetime.fromtimestamp(self.fetched_at, TZ).isoformat(timespec="minutes"),
        }


@dataclass(slots=True)
class Station:
    stop_id: str
    name: str
    lat: float
    lon: float
    members: list[str] = field(default_factory=list)  # the feed's stops here
    lines: set[str] = field(default_factory=set)


@dataclass(slots=True)
class StopTime:
    station: str
    arr: int  # seconds after the service day's midnight; can pass 24 hours
    dep: int
    pickup: bool
    dropoff: bool
    stop: str  # the feed's own stop, for platform or level


@dataclass(slots=True)
class Trip:
    trip_id: str
    line: str
    service_id: str
    toward: str
    train: str  # number riders know it by; empty when it has none (light rail)
    direction: str
    times: list[StopTime] = field(default_factory=list)


@dataclass(slots=True)
class Leg:
    trip: Trip
    day: date
    i: int  # boards at trip.times[i]
    j: int  # gets off at trip.times[j]

    @property
    def depart(self) -> datetime:
        return service_dt(self.day, self.trip.times[self.i].dep)

    @property
    def arrive(self) -> datetime:
        return service_dt(self.day, self.trip.times[self.j].arr)


@dataclass
class Journey:
    legs: list[Leg]

    @property
    def depart(self) -> datetime:
        return self.legs[0].depart

    @property
    def arrive(self) -> datetime:
        return self.legs[-1].arrive

    @property
    def key(self) -> tuple:
        return tuple((g.trip.trip_id, g.day, g.i, g.j) for g in self.legs)


@dataclass(slots=True)
class _Hop:
    """A trip's run from one stop to its next, in epoch seconds."""

    dep: int
    arr: int
    a: str
    b: str
    trip: Trip
    day: date
    i: int


# Reaching the destination this much sooner isn't worth another change of trains.
FEWER_CHANGES_WORTH = 10 * 60


class StationFeed(ServiceCalendar):
    KIND = "station"
    ALIASES: dict[str, str] = {}  # normalized query -> station name
    GROUPS: dict[str, list[str]] = {}  # normalized query -> the stations it could mean
    MAX_TRAINS = 3
    WALK_METERS = 250  # stations this close, on different lines, are a walkable change

    def __init__(self, blob: bytes, source: str = "", fetched_at: float | None = None):
        super().__init__(source, fetched_at)
        self.stations: dict[str, Station] = {}
        self.station_of: dict[str, str] = {}  # the feed's stop -> station id
        self.trips: list[Trip] = []
        self.walks: dict[str, list[tuple[str, int]]] = defaultdict(list)  # -> [(station, minutes)]
        self._hops: dict[date, list[_Hop]] = {}
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            self._load(z)
        self._names = {normalize(s.name): s for s in self.stations.values()}
        self.at_station: dict[str, list[tuple[Trip, int]]] = defaultdict(list)
        for t in self.trips:
            for i, st in enumerate(t.times):
                self.at_station[st.station].append((t, i))

    # -- what an agency says about its feed ------------------------------------

    def describe_stop(self, row: dict) -> tuple[str, str]:
        """(station id, station name) a stops.txt row belongs to."""
        return row["stop_id"], row["stop_name"].strip()

    def line_of(self, route: dict) -> str:
        return route["route_id"]

    def train_number(self, trip: dict, line: str) -> str:
        return re.sub(r"\D", "", trip.get("trip_short_name") or "")

    def toward_of(self, trip: dict, last: Station) -> str:
        return trip.get("trip_headsign") or last.name

    def line_label(self, line: str) -> str:
        return line

    def change_minutes(self, station: str) -> int:
        """Shortest time to change trains at a station. Trains are often timed to meet with
        only a couple of minutes, so allow that, and mark it with comfortable_minutes."""
        return 2

    def comfortable_minutes(self, station: str) -> int:
        """A change shorter than this is tight: a small delay breaks it."""
        return 5

    def extra_walks(self) -> list[tuple[str, str, int]]:
        """(station name, station name, minutes) for changes the distance alone won't find."""
        return []

    # -- loading ---------------------------------------------------------------

    def _load(self, z: zipfile.ZipFile) -> None:
        self.read_calendar(z)
        spots: dict[str, list[tuple[float, float]]] = defaultdict(list)
        for r in zip_rows(z, "stops.txt"):
            sid, name = self.describe_stop(r)
            s = self.stations.setdefault(sid, Station(sid, name, 0.0, 0.0))
            s.members.append(r["stop_id"])
            self.station_of[r["stop_id"]] = sid
            spots[sid].append((float(r["stop_lat"]), float(r["stop_lon"])))
        for sid, pts in spots.items():
            self.stations[sid].lat = sum(p[0] for p in pts) / len(pts)
            self.stations[sid].lon = sum(p[1] for p in pts) / len(pts)
        lines = {r["route_id"]: self.line_of(r) for r in zip_rows(z, "routes.txt")}
        rows = {r["trip_id"]: r for r in zip_rows(z, "trips.txt")}
        raw: dict[str, list[tuple[int, StopTime]]] = defaultdict(list)
        for r in zip_rows(z, "stop_times.txt"):
            arr, dep = r["arrival_time"] or r["departure_time"], r["departure_time"] or r["arrival_time"]
            if arr:
                raw[r["trip_id"]].append((int(r["stop_sequence"]), StopTime(
                    self.station_of[r["stop_id"]], parse_time(arr), parse_time(dep),
                    r.get("pickup_type") != "1", r.get("drop_off_type") != "1", r["stop_id"])))
        for tid, seq in raw.items():
            r = rows[tid]
            times: list[StopTime] = []
            for _, st in sorted(seq, key=lambda x: x[0]):
                if times and times[-1].station == st.station:  # two platforms of one station in a row
                    times[-1].dep, times[-1].pickup = st.dep, times[-1].pickup or st.pickup
                    continue
                times.append(st)
            if len(times) < 2:
                continue
            line = lines[r["route_id"]]
            self.trips.append(Trip(tid, line, r["service_id"], self.toward_of(r, self.stations[times[-1].station]),
                                   self.train_number(r, line), r.get("direction_id", ""), times))
            for st in times:
                self.stations[st.station].lines.add(line)
        self.stations = {k: s for k, s in self.stations.items() if s.lines}
        self._name_apart()
        self._link_walks()

    def _name_apart(self) -> None:
        """Different stations with one name (Essex Street in Hackensack and in Jersey City):
        add their lines."""
        same: dict[str, list[Station]] = defaultdict(list)
        for s in self.stations.values():
            same[s.name].append(s)
        for group in same.values():
            if len(group) > 1:
                for s in group:
                    s.name = f"{s.name} ({', '.join(sorted(self.line_label(x) for x in s.lines))})"

    def _link_walks(self) -> None:
        all_ = list(self.stations.values())
        for n, a in enumerate(all_):
            for b in all_[n + 1:]:
                if abs(a.lat - b.lat) < 0.01 and a.lines != b.lines:
                    m = meters(a.lat, a.lon, b.lat, b.lon)
                    if m <= self.WALK_METERS:
                        self._walk(a.stop_id, b.stop_id, max(3, round(m / 70) + 2))
        ids = {s.name: s.stop_id for s in all_}
        for a, b, minutes in self.extra_walks():
            if a in ids and b in ids:
                self._walk(ids[a], ids[b], minutes)

    def _walk(self, a: str, b: str, minutes: int) -> None:
        for x, y in ((a, b), (b, a)):
            self.walks[x] = [w for w in self.walks[x] if w[0] != y] + [(y, minutes)]

    # -- station names ---------------------------------------------------------

    def resolve(self, query: str) -> Station:
        """The station a rider's name means, or StationNotFound or AmbiguousStation."""
        q = query.strip()
        q = self.station_of.get(q, q)
        if q in self.stations:
            return self.stations[q]
        n = normalize(q)
        if not n:
            raise StationNotFound(query, [], self.KIND)
        if n in self.GROUPS:
            raise AmbiguousStation(query, self.GROUPS[n])
        alias = self.ALIASES.get(n)
        if alias and normalize(alias) in self._names:
            return self._names[normalize(alias)]
        if n in self._names:
            return self._names[n]
        words = set(n.split()) - JOINING_WORDS
        contains = [s for key, s in self._names.items() if words and words <= set(key.split())]
        if len(contains) == 1:
            return contains[0]
        if contains:
            raise AmbiguousStation(query, sorted(s.name for s in contains))
        scored = sorted(((SequenceMatcher(None, n, key).ratio(), s.name, s) for key, s in self._names.items()),
                        key=lambda x: (-x[0], x[1]))
        if scored[0][0] >= 0.8 and scored[0][0] - scored[1][0] > (0.05 if scored[0][0] >= 0.85 else 0.15):
            return scored[0][2]
        raise StationNotFound(query, [name for score, name, _ in scored[:4] if score >= 0.5], self.KIND)

    def search(self, query: str, limit: int = 8) -> list[Station]:
        n = normalize(query)
        group = {normalize(x) for x in self.GROUPS.get(n, [])}
        alias = normalize(self.ALIASES.get(n, ""))
        scored = []
        for key, s in self._names.items():
            score = SequenceMatcher(None, n, key).ratio() + (1 if n and n in key else 0)
            score += 3 if key in group else 2 if key == alias else 0
            scored.append((score, s))
        scored.sort(key=lambda x: (-x[0], x[1].name))
        return [s for score, s in scored[:limit] if score > 0.6 or not n]

    # -- departures and trips --------------------------------------------------

    def departures(self, station: Station, start: datetime, end: datetime) -> list[Leg]:
        """Every train leaving station in the window, each as a leg to its last stop."""
        out = []
        d = start.date() - timedelta(days=1)
        while d <= end.date():
            on = self.services_on(d)
            for t, i in self.at_station[station.stop_id]:
                if t.service_id in on and t.times[i].pickup and i < len(t.times) - 1:
                    leg = Leg(t, d, i, len(t.times) - 1)
                    if start <= leg.depart <= end:
                        out.append(leg)
            d += timedelta(days=1)
        return sorted(out, key=lambda g: (g.depart, g.trip.train, g.trip.trip_id))

    def direct(self, origin: Station, dest: Station, start: datetime, end: datetime,
               skip: frozenset[str] = frozenset()) -> list[Journey]:
        out = []
        for leg in self.departures(origin, start, end):
            if leg.trip.train in skip:
                continue
            for j in range(leg.i + 1, len(leg.trip.times)):
                st = leg.trip.times[j]
                if st.station == origin.stop_id:
                    break
                if st.station == dest.stop_id and st.dropoff:
                    out.append(Journey([Leg(leg.trip, leg.day, leg.i, j)]))
                    break
        return out

    def journeys(self, origin: Station, dest: Station, start: datetime, end: datetime, limit: int,
                 skip: frozenset[str] = frozenset()) -> list[Journey]:
        """Trips leaving origin in the window, with up to MAX_TRAINS trains, by departure.
        skip: numbers of trains not to use (cancelled ones).

        Direct trains are all listed. Trips with a change are listed beside them unless a
        direct train does about as well: on some lines most trains need a change (Raritan
        Valley riders change at Newark for New York), so showing trips with a change only
        when no direct train exists would hide most of the service.
        """
        direct = self.direct(origin, dest, start, end, skip)[:limit]
        out = {j.key: j for j in direct}
        hops = self._hops_between(start, end + timedelta(hours=6))
        if skip:
            hops = [h for h in hops if h.trip.train not in skip]
        starts = [h.dep for h in hops]
        t = int(start.timestamp())
        found = 0
        while found < limit and t <= end.timestamp():
            j = self._next_journey(hops, starts, origin.stop_id, dest.stop_id, t)
            if j is None or j.depart > end:
                break
            t = int(j.depart.timestamp()) + 60
            found += 1
            if len(j.legs) > 1 and any(
                d.depart >= j.depart - timedelta(minutes=5) and d.arrive <= j.arrive + timedelta(minutes=10)
                for d in direct
            ):
                continue
            out[j.key] = j
        # Leaving a little later for the same arrival isn't worth an extra change.
        listed = sorted(out.values(), key=lambda j: (j.depart, j.arrive))
        return [j for j in listed if not any(
            j is not k and len(k.legs) < len(j.legs) and k.arrive <= j.arrive
            and timedelta(0) <= j.depart - k.depart <= timedelta(minutes=20) for k in listed)]

    def _hops_between(self, start: datetime, end: datetime) -> list[_Hop]:
        lo, hi = start.timestamp(), end.timestamp()
        out = []
        d = start.date() - timedelta(days=1)
        while d <= end.date():
            out += [h for h in self._day_hops(d) if lo <= h.dep <= hi]
            d += timedelta(days=1)
        # A hop that takes no time goes after the one it follows, by position in its trip.
        out.sort(key=lambda h: (h.dep, h.arr, h.trip.trip_id, h.i))
        return out

    def _day_hops(self, d: date) -> list[_Hop]:
        if d not in self._hops:
            if len(self._hops) > 12:
                self._hops.clear()
            on = self.services_on(d)
            base = int(service_dt(d, 0).timestamp())
            self._hops[d] = [
                _Hop(base + a.dep, base + b.arr, a.station, b.station, t, d, i)
                for t in self.trips if t.service_id in on
                for i, (a, b) in enumerate(zip(t.times, t.times[1:]))
            ]
        return self._hops[d]

    def _next_journey(self, hops, starts, origin: str, dest: str, t: int) -> Journey | None:
        """The trip reaching dest soonest when at origin at t, leaving as late as it can."""
        n = self.MAX_TRAINS
        inf = float("inf")
        # ready[k][s]: when a rider can board at s after k trains, change time included.
        ready: list[dict[str, float]] = [{origin: t}] + [{} for _ in range(n)]
        for s, minutes in self.walks[origin]:
            ready[0][s] = t + minutes * 60
        on: list[set] = [set() for _ in range(n + 1)]
        best = [inf] * (n + 1)
        first = bisect_left(starts, t)
        last = first
        for x in range(first, len(hops)):
            h = hops[x]
            if h.dep > min(best) + FEWER_CHANGES_WORTH:
                break
            last = x + 1
            st = h.trip.times
            trip = (h.trip.trip_id, h.day)
            for k in range(1, n + 1):
                if trip not in on[k]:
                    if not st[h.i].pickup or ready[k - 1].get(h.a, inf) > h.dep:
                        continue
                    on[k].add(trip)
                if not st[h.i + 1].dropoff:
                    continue
                if h.b == dest:
                    best[k] = min(best[k], h.arr)
                    continue
                for s, wait in ((h.b, self.change_minutes(h.b)), *self.walks[h.b]):
                    at = h.arr + wait * 60
                    if at < ready[k].get(s, inf):
                        ready[k][s] = at
        soonest = min(best)
        if soonest == inf:
            return None
        trains = next(k for k in range(1, n + 1) if best[k] <= soonest + FEWER_CHANGES_WORTH)
        return self._latest_departure(hops[first:last], origin, dest, best[trains], trains, t)

    def _latest_departure(self, hops, origin: str, dest: str, arrive: float, trains: int, t: int) -> Journey | None:
        """Of the trips from origin after t reaching dest by `arrive`, the one leaving last."""
        # need[k][s]: (latest arrival at s that still makes it with k more trains, the hop to
        # board, the hop to get off after).
        need: list[dict[str, tuple[float, _Hop, _Hop]]] = [{} for _ in range(trains + 1)]
        off: list[dict[tuple, _Hop]] = [{} for _ in range(trains + 1)]
        for h in reversed(hops):
            st, trip = h.trip.times, (h.trip.trip_id, h.day)
            for k in range(1, trains + 1):
                if trip not in off[k]:
                    ok = st[h.i + 1].dropoff and h.arr <= arrive and (
                        h.b == dest or (k > 1 and h.b in need[k - 1] and h.arr <= need[k - 1][h.b][0]))
                    if not ok:
                        continue
                    off[k][trip] = h
                if not st[h.i].pickup:
                    continue
                for s, wait in ((h.a, self.change_minutes(h.a)), *self.walks[h.a]):
                    # No change time is needed where the trip begins.
                    by = h.dep - (0 if s == origin and s == h.a else wait * 60)
                    if s not in need[k] or by > need[k][s][0]:
                        need[k][s] = (by, h, off[k][trip])
        options = [(need[k][origin][0], -k) for k in range(1, trains + 1) if origin in need[k] and need[k][origin][0] >= t]
        if not options:
            return None
        k = -max(options)[1]
        legs, at = [], origin
        while k > 0:
            _, board, alight = need[k][at]
            legs.append(Leg(board.trip, board.day, board.i, alight.i + 1))
            at, k = alight.b, k - 1
            if at == dest:
                break
        return Journey(legs)

    def stops_between(self, origin: Station, dest: Station) -> list[Station]:
        """Stations between origin and dest in order, by the trip on any day that makes the
        most stops. Empty when no train ever goes there directly."""
        best: list[str] = []
        for t, i in self.at_station[origin.stop_id]:
            path = [st.station for st in t.times[i + 1:]]
            if dest.stop_id in path:
                path = path[:path.index(dest.stop_id)]
                if len(path) > len(best):
                    best = path
        return [self.stations[s] for s in best]

    def train(self, number: str, day: date) -> Trip | None:
        on = self.services_on(day)
        return next((t for t in self.trips if t.train == number and t.service_id in on), None)
