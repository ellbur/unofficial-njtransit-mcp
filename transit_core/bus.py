"""Bus timetables.

A bus feed has millions of stop times, which as Python objects would take several hundred
MB. So `build` converts the download once into a compact zip: small CSVs for routes, trips
and stops, and the stop times as flat arrays of ints, which BusFeed loads in about a second.

Riders know a bus stop by its corner, and the stops on each side of the street are separate
stops, often named with the streets in either order. Stops are grouped by their set of
streets into a Corner, served by every route and direction there.
"""

from __future__ import annotations

import csv
import io
import json
import math
import re
import sys
import threading
import zipfile
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from typing import Callable

from .gtfs import AmbiguousStation, ServiceCalendar, StationNotFound, meters, parse_time, zip_rows
from .names import JOINING_WORDS, STREET_TYPES, normalize
from .when import service_dt

BUS_ROUTE_TYPES = {"3", "11"}
NO_PICKUP, NO_DROPOFF = 1, 2  # bits in st_flags
TOWN = "town:"  # starts the stop_id of a Corner that is a whole town
SAME_CORNER_METERS = 250  # stops with the same streets this close are one corner

# st_* have one entry per stop time, each trip's together and in order.
_ARRAYS = {
    "st_trip": "i", "st_stop": "i", "st_time": "i", "st_flags": "B",
    "trip_first": "i", "trip_count": "i",  # by trip: where its stop times are
    "stop_start": "i", "stop_pos": "i",  # by stop: positions of its stop times
}
ROUTE_FIELDS = ["route_id", "name", "description"]
TRIP_FIELDS = ["trip_id", "route_id", "service_id", "sign", "toward", "direction_id", "note"]
STOP_FIELDS = ["stop_id", "name", "town", "lat", "lon", "routes"]


def build(
    gtfs_zip: bytes,
    route: Callable[[dict], dict],
    trip: Callable[[dict, dict], dict],
    stop: Callable[[dict], dict],
) -> bytes:
    """The compact form of a GTFS zip. route, trip and stop turn the feed's rows into
    ROUTE_FIELDS, TRIP_FIELDS (given its route) and STOP_FIELDS (stop_id being the number on
    the sign), so an agency's naming is dealt with here, once per download."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(gtfs_zip)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:

        def write(fname: str, fields: list[str], rows: list[dict]) -> None:
            buf = io.StringIO()
            w = csv.DictWriter(buf, fields, extrasaction="ignore", restval="", lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
            dst.writestr(fname, buf.getvalue())

        routes = {r["route_id"]: route(r) for r in zip_rows(src, "routes.txt") if r["route_type"] in BUS_ROUTE_TYPES}
        write("routes.csv", ROUTE_FIELDS, list({r["route_id"]: r for r in routes.values()}.values()))
        index, trips = {}, []
        for t in zip_rows(src, "trips.txt"):
            if t["route_id"] in routes:
                index[t["trip_id"]] = len(trips)
                r = routes[t["route_id"]]
                trips.append({**t, **trip(t, r), "route_id": r["route_id"]})
        write("trips.csv", TRIP_FIELDS, trips)

        a = {name: array(code) for name, code in _ARRAYS.items()}
        a["trip_first"], a["trip_count"] = array("i", [-1]) * len(trips), array("i", [0]) * len(trips)
        stop_index: dict[str, int] = {}
        stop_routes: list[set[str]] = []
        prev, last_seq = -1, -1
        with src.open("stop_times.txt") as fh:
            reader = csv.reader(io.TextIOWrapper(fh, encoding="utf-8-sig", newline=""))
            cols = {c: i for i, c in enumerate(next(reader))}
            c_trip, c_stop, c_seq = cols["trip_id"], cols["stop_id"], cols["stop_sequence"]
            c_arr, c_dep = cols["arrival_time"], cols["departure_time"]
            c_pick, c_drop = cols.get("pickup_type"), cols.get("drop_off_type")
            for r in reader:
                ti = index.get(r[c_trip])
                if ti is None:
                    continue
                seq = int(r[c_seq])
                if ti != prev:
                    if a["trip_first"][ti] != -1:
                        raise ValueError("stop_times.txt doesn't list each trip's stops together")
                    a["trip_first"][ti], prev = len(a["st_time"]), ti
                elif seq <= last_seq:
                    raise ValueError("stop_times.txt isn't in stop_sequence order")
                last_seq = seq
                si = stop_index.get(r[c_stop])
                if si is None:
                    si = stop_index[r[c_stop]] = len(stop_routes)
                    stop_routes.append(set())
                stop_routes[si].add(trips[ti]["route_id"])
                a["st_trip"].append(ti)
                a["st_stop"].append(si)
                a["st_time"].append(parse_time(r[c_dep] or r[c_arr]))
                a["st_flags"].append((NO_PICKUP if c_pick is not None and r[c_pick] == "1" else 0)
                                     | (NO_DROPOFF if c_drop is not None and r[c_drop] == "1" else 0))
                a["trip_count"][ti] += 1

        # Positions by stop: a counting sort of st_stop.
        start = array("i", [0]) * (len(stop_routes) + 1)
        for si in a["st_stop"]:
            start[si + 1] += 1
        for i in range(len(stop_routes)):
            start[i + 1] += start[i]
        cursor, pos = array("i", start), array("i", [0]) * len(a["st_stop"])
        for p, si in enumerate(a["st_stop"]):
            pos[cursor[si]] = p
            cursor[si] += 1
        a["stop_start"], a["stop_pos"] = start, pos

        rows = {s["stop_id"]: s for s in zip_rows(src, "stops.txt")}
        write("stops.csv", STOP_FIELDS, [
            {**stop(rows[sid]), "routes": " ".join(sorted(stop_routes[i]))} for sid, i in stop_index.items()])
        for fname in ("calendar.txt", "calendar_dates.txt", "feed_info.txt"):
            if fname in src.namelist():
                dst.writestr(fname, src.read(fname))
        for name, arr in a.items():
            dst.writestr(f"{name}.bin", arr.tobytes())
        dst.writestr("byteorder", sys.byteorder)
    return out.getvalue()


@dataclass(slots=True)
class BusTrip:
    trip_id: str
    route: str
    service_id: str
    sign: str  # what the bus shows: "13B" for a branch of the 13
    toward: str
    direction: str
    note: str


@dataclass(slots=True)
class Corner:
    stop_id: str  # the lowest of its stops' numbers
    name: str
    town: str
    lat: float
    lon: float
    stops: list[int] = field(default_factory=list)  # stop indexes
    routes: set[str] = field(default_factory=set)
    words: frozenset[str] = frozenset()  # of its stops' names and town, for lookups
    plain: str = ""  # normalized name, for close matches


@dataclass(slots=True)
class BusRide:
    trip: int
    board: int  # stop-time positions
    alight: int
    depart: datetime
    arrive: datetime


_STOP_NUMBER = re.compile(r"(?:stop\s*(?:id|number|no\.?|#)?\s*)?#?\s*(\d{4,6})", re.IGNORECASE)


def route_order(name: str) -> tuple:
    m = re.match(r"(\d+)(.*)", name)
    return (0, int(m.group(1)), m.group(2)) if m else (1, 0, name)


def street_parts(name: str) -> list[str]:
    """The streets in a corner's name, the stop's own street first. A number on both sides
    of an "&" is one road: "US-1 & 9"."""
    base = re.sub(r"\s*\([^)]*\)", "", name)
    base = re.sub(r",\s*[\d,]+ ft (?:north|south|east|west) of ", " & ", base)
    base = re.sub(r"(\d) & (\d)", r"\1~\2", base)
    base = re.sub(r"\bpark & ride\b", "Park~Ride", base, flags=re.I)
    return [p.strip().replace("~", " & ") for p in re.split(r"\s+(?:&|and|at)\s+", base, flags=re.I) if p.strip()]


class BusFeed(ServiceCalendar):
    KIND = "bus stop"
    ALIASES: dict[str, str] = {}  # normalized query -> stop number

    def hub_of(self, stop: dict) -> str | None:
        """The terminal a stop is part of, if any. A terminal's lanes and gates are separate
        stops with their own names, but riders mean all of them."""
        return None

    def add_trips(self, service_id: str, trips: list[tuple[int, list[int], list[bool]]]) -> None:
        """Add buses that aren't in the download: (a trip it copies the route, sign and stops of, its
        time at each stop, which of them are estimates). They run on days whose runs_like names service_id."""
        with self._adding:
            for like, times, estimated in trips:
                ti, first = len(self.trips), len(self.st_time)
                a, n = self.trip_first[like], self.trip_count[like]
                self.st_trip.extend([ti] * n)
                self.st_stop.extend(self.st_stop[a:a + n])
                self.st_flags.extend(self.st_flags[a:a + n])
                self.st_time.extend(times)
                self.trip_first.append(first)
                self.trip_count.append(n)
                self.trips.append(replace(self.trips[like], trip_id=f"{service_id} {ti}", service_id=service_id))
                for k in range(n):
                    if estimated[k]:
                        self.estimated.add(first + k)
                    self._added_at[self.st_stop[first + k]].append(first + k)

    def is_added(self, trip: int) -> bool:
        return trip >= self._downloaded

    def positions(self, stop: int) -> list[int]:
        """The stop-time positions at a stop."""
        return [*self.stop_pos[self.stop_start[stop]:self.stop_start[stop + 1]], *self._added_at.get(stop, ())]

    def runs_like(self, day: date) -> dict[str, date | str | None]:
        """Routes that don't run day's timetable on day, for feeds that leave out holidays:
        {route: the day whose timetable it runs instead, a service_id from add_trips, or None for
        no service}."""
        return {}

    def __init__(self, blob: bytes, source: str = "", fetched_at: float | None = None):
        super().__init__(source, fetched_at)
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            swap = z.read("byteorder").decode() != sys.byteorder
            for name, code in _ARRAYS.items():
                arr = array(code)
                arr.frombytes(z.read(f"{name}.bin"))
                if swap:
                    arr.byteswap()
                setattr(self, name, arr)
            self.routes = {r["route_id"]: r for r in zip_rows(z, "routes.csv")}
            self.trips = [BusTrip(*(r[f] for f in TRIP_FIELDS)) for r in zip_rows(z, "trips.csv")]
            self.stops = zip_rows(z, "stops.csv")
            self.read_calendar(z)
        for s in self.stops:
            s["lat"], s["lon"] = float(s["lat"]), float(s["lon"])
        self.stop_index = {s["stop_id"]: i for i, s in enumerate(self.stops)}
        self._downloaded = len(self.trips)
        self._adding = threading.Lock()
        self._added_at: dict[int, list[int]] = defaultdict(list)
        self.estimated: set[int] = set()  # stop-time positions whose time is an estimate
        self._where: dict[int, str | None] = {}
        self._towns: dict[str, str] | None = None
        self._route_index = {r.lower(): r for r in self.routes}
        for t in self.trips:  # "13B" means the 13
            self._route_index.setdefault(t.sign.lower(), t.route)
        self._group_corners()

    def _group_corners(self) -> None:
        clusters: dict[frozenset[str], list[list[int]]] = defaultdict(list)
        hubs: dict[str, list[int]] = defaultdict(list)
        for i, s in enumerate(self.stops):
            if hub := self.hub_of(s):
                hubs[hub].append(i)
                continue
            streets = frozenset(normalize(p) for p in street_parts(s["name"])) or frozenset([s["stop_id"]])
            for c in clusters[streets]:
                if meters(s["lat"], s["lon"], self.stops[c[0]]["lat"], self.stops[c[0]]["lon"]) < SAME_CORNER_METERS:
                    c.append(i)
                    break
            else:
                clusters[streets].append([i])
        self.corners: list[Corner] = []
        self.corner_of = array("i", [0]) * len(self.stops)
        named = [(None, c) for group in clusters.values() for c in group] + list(hubs.items())
        for hub, c in named:
            rows = [self.stops[i] for i in c]
            names = Counter(r["name"] for r in rows).most_common()
            town = Counter(r["town"] for r in rows).most_common(1)[0][0]
            name = hub or min((n for n, k in names if k == names[0][1]), key=len)
            for i in c:
                self.corner_of[i] = len(self.corners)
            self.corners.append(Corner(
                min((r["stop_id"] for r in rows), key=lambda x: (len(x), x)),
                f"{name}, {town}" if town and not hub and not normalize(name).endswith(normalize(town)) else name, town,
                sum(r["lat"] for r in rows) / len(rows), sum(r["lon"] for r in rows) / len(rows), c,
                {x for r in rows for x in r["routes"].split()},
                frozenset(w for r in rows for w in normalize(f"{r['name']} {town} {hub or ''}").split()), normalize(name)))
        # The same streets can meet twice in a town, or a route have many stops named alike.
        same: dict[str, list[Corner]] = defaultdict(list)
        for corner in self.corners:
            same[corner.name].append(corner)
        for group in same.values():
            if len(group) > 1:
                for corner in group:
                    corner.name += f" (stop {corner.stop_id})"

    # -- routes ----------------------------------------------------------------

    def resolve_route(self, query: str) -> tuple[str, str | None]:
        """(route, branch sign or None) for a rider's name for it: "route 13", "the 163T"."""
        q = re.sub(r"^(?:(?:the|route|rt|bus|no|number)\b\.?\s*|#)+", "", query.strip().lower())
        q = re.sub(r"\s+(?:bus|route)$", "", q).strip()
        if q not in self._route_index:
            raise ValueError(f"No bus route matches '{query}'.")
        route = self._route_index[q]
        return route, (None if q == route.lower() else q.upper())

    def routes_label(self, routes) -> str:
        return ", ".join(sorted(routes, key=route_order))

    # -- stops -----------------------------------------------------------------

    def resolve_stop(self, query: str, route: str | None = None) -> Corner:
        q = query.strip()
        m = _STOP_NUMBER.fullmatch(q)
        number = m.group(1) if m else self.ALIASES.get(normalize(q))
        if number in self.stop_index:
            return self.corners[self.corner_of[self.stop_index[number]]]
        if m:
            raise ValueError(f"No {self.KIND} has the number {number}.")
        ranked = self._matches(q, route)
        if not ranked:
            raise StationNotFound(query, self._suggest(q, route), self.KIND)
        best = [c for extra, c in ranked if extra == ranked[0][0]]
        if len(best) > 1:
            raise AmbiguousStation(query, [c.name for c in best[:12]] + (["..."] if len(best) > 12 else []), "bus stops")
        return best[0]

    def stop_numbered(self, query: str) -> int | None:
        """The stop whose sign has this number, if that's what query is."""
        m = _STOP_NUMBER.fullmatch(query.strip())
        return self.stop_index.get(m.group(1)) if m else None

    def town_named(self, query: str) -> str | None:
        """The town query names, by itself ("Paterson", "Philadelphia, PA")."""
        if self._towns is None:
            self._towns = {normalize(t): t for t in {s["town"] for s in self.stops} if t}
            for n, t in list(self._towns.items()):
                self._towns.setdefault(re.sub(r" (?:nj|ny|pa)$", "", n), t)
        q = normalize(query)
        return self._towns.get(q) or self._towns.get(re.sub(r" (?:nj|ny|pa)$", "", q))

    def town_corner(self, town: str) -> Corner:
        """Every stop in a town, as somewhere to go."""
        stops = [i for i, s in enumerate(self.stops) if s["town"] == town]
        return Corner(TOWN + town, town, town, sum(self.stops[i]["lat"] for i in stops) / len(stops),
                      sum(self.stops[i]["lon"] for i in stops) / len(stops), stops,
                      {r for i in stops for r in self.stops[i]["routes"].split()})

    def is_town(self, corner: Corner) -> bool:
        return corner.stop_id.startswith(TOWN)

    def main_corners(self, town: str, limit: int = 8) -> list[Corner]:
        """A town's corners and terminals with the most buses, most first."""
        found = {self.corner_of[i] for i in self.town_corner(town).stops}
        return sorted((self.corners[k] for k in found), key=self.buses_at, reverse=True)[:limit]

    def buses_at(self, corner: Corner) -> int:
        """How many buses the timetable has at a corner, to compare it with others."""
        return sum(len(self.positions(s)) for s in corner.stops)

    def rides_from_town(self, town: str, dest: Corner, start: datetime, end: datetime, route: str | None = None,
                        sign: str | None = None, prefer: int | None = None) -> list[BusRide]:
        """Buses from anywhere in a town to dest, each boarded at the busiest of its stops there."""
        busy: dict[int, int] = {}
        best: dict[tuple[int, date], tuple[int, BusRide]] = {}
        here = self.town_corner(town)
        for dt, ti, p in self.departures(here, start, end, route, sign):
            k = self.corner_of[self.st_stop[p]]
            if k not in busy:
                busy[k] = self.buses_at(self.corners[k])
            key = (ti, (dt - timedelta(seconds=self.st_time[p])).date())
            if key not in best or busy[k] > best[key][0]:
                best[key] = (busy[k], BusRide(ti, p, p, dt, dt))
        out = []
        town_stops, there = set(here.stops), set(dest.stops)
        for _, r in best.values():
            last = self.trip_first[r.trip] + self.trip_count[r.trip]
            stops = [q for q in range(r.board + 1, last) if self.st_stop[q] in there and not self.st_flags[q] & NO_DROPOFF]
            if not stops or self.st_stop[stops[0]] in town_stops:
                continue
            q = next((q for q in stops if self.st_stop[q] == prefer), stops[0])
            out.append(BusRide(r.trip, r.board, q, r.depart, r.depart + timedelta(seconds=self.st_time[q] - self.st_time[r.board])))
        return sorted(out, key=lambda r: r.depart)

    def search_stops(self, query: str, route: str | None = None, limit: int = 10) -> list[Corner]:
        try:
            first = [self.resolve_stop(query, route)]
        except ValueError:
            first = []
        found = first + [c for _, c in self._matches(query, route) if c not in first]
        if not found:
            names = self._suggest(query, route, limit)
            found = [c for c in self.corners if c.name in names]
        return found[:limit]

    def _matches(self, query: str, route: str | None) -> list[tuple[int, Corner]]:
        """Corners with every word of query in their names or town, fewest other words first
        (street types don't count)."""
        words = set(normalize(query).split()) - JOINING_WORDS
        if not words:
            return []
        ranked = [(len(set(c.plain.split()) - words - STREET_TYPES - JOINING_WORDS), c) for c in self.corners
                  if words <= c.words and (not route or route in c.routes)]
        return sorted(ranked, key=lambda x: (x[0], x[1].name))

    def _suggest(self, query: str, route: str | None, limit: int = 4) -> list[str]:
        # "Kenedy Blvd at Sip Ave, Jersey City": only corners there.
        street, _, town = query.rpartition(",")
        town = self.town_named(town) if street else None
        n = normalize(street if town else query)
        matcher = SequenceMatcher(b=n)
        scored = []
        for c in self.corners:
            if (not route or route in c.routes) and (not town or c.town == town):
                matcher.set_seq1(c.plain)
                if matcher.quick_ratio() >= 0.6 and (score := matcher.ratio()) >= 0.6:
                    scored.append((score, c.name))
        return [name for _, name in sorted(scored, reverse=True)[:limit]]

    def where(self, stop: int) -> str | None:
        """Which side of the street a stop is on, and which way its buses go: "east side of
        Broad St, for northbound buses". It's worked out from the stops before and after:
        buses board on their right. None when the timetable doesn't show it."""
        if stop not in self._where:
            self._where[stop] = self._locate(stop)
        return self._where[stop]

    def _locate(self, stop: int) -> str | None:
        parts = street_parts(self.stops[stop]["name"])
        if len(parts) != 2:
            return None
        mine = normalize(parts[0])

        def on_my_street(i: int) -> bool:
            p = street_parts(self.stops[i]["name"])
            return bool(p) and normalize(p[0]) == mine

        k = math.cos(math.radians(self.stops[stop]["lat"]))
        dx = dy = 0.0
        seen: set[tuple[int, int]] = set()
        lo, hi = self.stop_start[stop], self.stop_start[stop + 1]
        for p in self.stop_pos[lo:min(hi, lo + 200)]:
            ti = self.st_trip[p]
            before = self.st_stop[p - 1] if p > self.trip_first[ti] else -1
            after = self.st_stop[p + 1] if p < self.trip_first[ti] + self.trip_count[ti] - 1 else -1
            if (before, after) in seen:
                continue
            seen.add((before, after))
            # Only stops on this street: a bus turning here is on another street at one end.
            for a, b in ((before, stop), (stop, after)):
                if -1 in (a, b) or not on_my_street(a if a != stop else b):
                    continue
                x = (self.stops[b]["lon"] - self.stops[a]["lon"]) * k
                y = self.stops[b]["lat"] - self.stops[a]["lat"]
                n = math.hypot(x, y)
                if n > 1e-5:
                    dx, dy = dx + x / n, dy + y / n
        n = math.hypot(dx, dy)
        if n < 0.5:  # no neighbours on this street, or buses both ways through one stop
            return None
        return f"{_compass(dy, -dx, 4)} side of {parts[0]}, for {_compass(dx, dy, 8)}bound buses"

    # -- schedule --------------------------------------------------------------

    def departures(self, corner: Corner, start: datetime, end: datetime, route: str | None = None,
                   sign: str | None = None) -> list[tuple[datetime, int, int]]:
        """(scheduled departure, trip index, stop-time position) for every bus leaving corner
        in the window, earliest first. Buses ending there aren't departures."""
        out = []
        d = start.date() - timedelta(days=1)
        while d <= end.date():
            on, base = self.services_on(d), service_dt(d, 0)
            instead = {r: frozenset([x]) if isinstance(x, str) else self.services_on(x) if x else frozenset()
                       for r, x in self.runs_like(d).items()}
            lo, hi = (start - base).total_seconds(), (end - base).total_seconds()
            for s in corner.stops:
                for p in self.positions(s):
                    if not lo <= self.st_time[p] <= hi or self.st_flags[p] & NO_PICKUP:
                        continue
                    ti = self.st_trip[p]
                    t = self.trips[ti]
                    if t.service_id not in instead.get(t.route, on) or (route and t.route != route) or (sign and t.sign != sign):
                        continue
                    if p < self.trip_first[ti] + self.trip_count[ti] - 1:
                        out.append((base + timedelta(seconds=self.st_time[p]), ti, p))
            d += timedelta(days=1)
        out.sort(key=lambda x: (x[0], self.trips[x[1]].sign))
        return out

    def trips_on(self, day: date, route: str) -> list[int]:
        """A route's trips that run on a service day."""
        like = self.runs_like(day)
        x = like.get(route) if route in like else day
        on = frozenset([x]) if isinstance(x, str) else self.services_on(x) if x else frozenset()
        return [i for i, t in enumerate(self.trips) if t.route == route and t.service_id in on]

    def rides(self, origin: Corner, dest: Corner, start: datetime, end: datetime, route: str | None = None,
              sign: str | None = None, prefer: int | None = None) -> list[BusRide]:
        """Buses going from origin to dest without a change, leaving in the window. They get
        off at dest's first stop, or at the stop prefer if the bus goes there: at an airport,
        the rider's terminal."""
        here, there = set(origin.stops), set(dest.stops)
        out = []
        for dt, ti, p in self.departures(origin, start, end, route, sign):
            for q in range(p + 1, self.trip_first[ti] + self.trip_count[ti]):
                s = self.st_stop[q]
                if s in here:
                    break  # back where it started: board here next time instead
                if s in there and not self.st_flags[q] & NO_DROPOFF:
                    if prefer is not None and s != prefer:
                        q = next((x for x in range(q + 1, self.trip_first[ti] + self.trip_count[ti])
                                  if self.st_stop[x] == prefer and not self.st_flags[x] & NO_DROPOFF), q)
                    out.append(BusRide(ti, p, q, dt, dt + timedelta(seconds=self.st_time[q] - self.st_time[p])))
                    break
        return out


    def rides_near(self, origin: Corner, dest: Corner, start: datetime, end: datetime, radius: float,
                   route: str | None = None, sign: str | None = None) -> list[tuple[float, BusRide]]:
        """Buses from origin to within radius meters of dest, but not to it: (meters from dest,
        ride to the closest stop), earliest first. A stop often has buses one way only, with
        the other way's around the corner."""
        close = {i: m for i, s in enumerate(self.stops)
                 if (m := meters(dest.lat, dest.lon, s["lat"], s["lon"])) <= radius and i not in set(origin.stops)}
        out = []
        for dt, ti, p in self.departures(origin, start, end, route, sign):
            best = min(((close[self.st_stop[q]], q) for q in range(p + 1, self.trip_first[ti] + self.trip_count[ti])
                        if self.st_stop[q] in close and not self.st_flags[q] & NO_DROPOFF), default=None)
            if best and self.st_stop[best[1]] not in dest.stops:
                q = best[1]
                out.append((best[0], BusRide(ti, p, q, dt, dt + timedelta(seconds=self.st_time[q] - self.st_time[p]))))
        return out


def _compass(x: float, y: float, points: int) -> str:
    names = ["north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest"]
    step = 360 / points
    return names[round(math.degrees(math.atan2(x, y)) % 360 / step) % points * (8 // points)]
