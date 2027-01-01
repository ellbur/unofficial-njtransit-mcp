"""What the bus tools do."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta

from transit_core import when
from transit_core.bus import NO_DROPOFF, TOWN, route_order
from transit_core.cache import LiveDataError
from transit_core.gtfs import AmbiguousStation, StationNotFound, meters
from transit_core.places import walk_minutes
from transit_core.names import normalize
from transit_core.when import fmt_time, fmt_time_on

from . import alerts, holidays, live, not_running
from .feeds import FEEDS
from .trains import outside_warning, station_error

AHEAD_DAYS = 7
NEAR_M = 400  # a bus this close to a stop is about there
MAX_TRIPS = 40  # buses on a route whose trips are looked up
MAX_STOP_BOARDS = 6  # live boards per answer: a corner or terminal is several stops
NEARBY_METERS = 600  # how far to look for a stop near the one asked for
ALERT_LIMIT = 5
LATE_LOOKBACK = timedelta(minutes=45)
# A bus that isn't going to a place heads that way if it gets CLOSER by this much of the way, and
# is going STRAIGHT enough toward it: metres closer for each metre from here. Or its next TOGETHER
# stops are those of a bus that is going there. Measured on nine stops and towns: with less, buses
# that go off at an angle are listed (the 80 from Journal Square, for Newark).
CLOSER, STRAIGHT, TOGETHER = 0.25, 0.75, 3


def corner_dict(feed, corner) -> dict:
    stops = []
    for i in corner.stops:
        row = feed.stops[i]
        s = {"stop_id": row["stop_id"], "name": row["name"], "routes": feed.routes_label(row["routes"].split())}
        if where := feed.where(i):
            s["where"] = where
        stops.append(s)
    return {"name": corner.name, "stop_id": corner.stop_id, "routes": feed.routes_label(corner.routes), "stops_here": stops}


def find_stop(query, route) -> dict:
    try:
        feed = FEEDS.get("bus")
        r = feed.resolve_route(route)[0] if route else None
    except (ValueError, RuntimeError) as e:
        return {"error": str(e)}
    found = feed.search_stops(query, r)
    out = {"query": query, "stops": [corner_dict(feed, c) for c in found]}
    if not found:
        out["note"] = ("No bus stop matches. Add the town (\"Main St at Broad St, Paterson\"), or use find_place and "
                       "stops_near.")
    return out


def route_alerts(routes: set[str], day: date) -> dict:
    known, note = alerts.current()
    # day_notes covers the holiday notice on its days, and it's noise on others.
    about = alerts.about_day(known, day, "bus")
    found = [a for a in alerts.for_routes(known, routes) if not alerts.another_day(a, day)
             and not (about and about[1] and a is about[0])]
    out = {}
    if found:
        out["service_alerts"] = [a.to_dict() for a in found[:ALERT_LIMIT]]
        if len(found) > ALERT_LIMIT:
            out["more_alerts"] = len(found) - ALERT_LIMIT
    if note:
        out["alerts_note"] = note
    return out


_LEVELS = {"Sunday": "a Sunday schedule", "Saturday": "a Saturday schedule", "Weekday": "a weekday schedule",
           "No Service": "no service"}


def day_notes(feed, day: date, routes: set[str]) -> dict:
    """What's different about day for these routes: a holiday, whose times are already in the
    results where they're known (see holidays.py), and the routes whose times aren't."""
    if warning := outside_warning(feed, day):
        return warning
    if not holidays.ordinary(feed, day):  # NJ Transit has put the day in its data
        h = holidays.on(day)
        name = h.name if h else holidays.observed(day)
        if not name:
            return {}
        levels = {_LEVELS.get(h.level(r) or "") for r in routes} if h else set()
        kind = f" ({next(iter(levels))} on these routes)" if len(levels) == 1 and None not in levels else ""
        return {"holiday_service": f"{name}: buses run holiday service{kind}, and these times are NJ Transit's timetable for that day."}
    out = {}
    unknown = feed.service(day).unknown
    why: dict[str, dict[str, str]] = {}
    for r in sorted(routes & set(unknown), key=route_order):
        why.setdefault(unknown[r][0], {})[r] = unknown[r][1]
    if why:
        out["times_not_known"] = [{"routes": feed.routes_label(rs), "why": reason,
                                   "see": rs if len(set(rs.values())) > 1 else next(iter(rs.values()))}
                                  for reason, rs in why.items()]
    about = alerts.about_day(alerts.current()[0], day, "bus")
    said = about[1] if about else None
    h = holidays.on(day)
    if h is None:
        if said and not why:
            out["warning"] = f"For {day.isoformat()} NJ Transit says: \"{said}\" (alert {about[0].id})."
        return out
    groups: dict[str, set[str]] = {}
    for r in routes - set(unknown):
        groups.setdefault(h.level(r) or "", set()).add(r)
    parts = [f"{_LEVELS[k]} on {feed.routes_label(v) if len(v) <= 15 else f'{len(v)} routes'}"
             for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1])) if k in _LEVELS]
    if parts:
        out["holiday_service"] = (f"{h.name}: NJ Transit's holiday guide says {'; '.join(parts)}. The times here already "
                                  f"follow it. {h.url}")
    if special := {r for k, v in groups.items() if k not in _LEVELS for r in v}:
        out["special_service"] = (
            f"The times here for {f'route {feed.routes_label(special)}' if len(special) <= 15 else f'{len(special)} routes'} "
            f"are from the special timetable made for {h.name}; ones marked estimated are between its main stops, so tell "
            "the rider to be early.")
        if len(special) <= 15:
            out["special_timetables"] = {r: h.timetable(r) or h.url for r in sorted(special, key=route_order)}
    if said and h.usual not in holidays.kinds_in(said):
        out["warning"] = (f"NJ Transit contradicts itself about {day.isoformat()}. These times follow its holiday guide "
                          f"({h.usual} service on most routes), but alert {about[0].id} says: \"{said}\"")
    return out


def _find(feed, query: str, route: str | None):
    """A stop on route; if there's no such stop on it, the error says which routes are there."""
    try:
        return feed.resolve_stop(query, route)
    except StationNotFound as e:
        if route:
            try:
                there = feed.resolve_stop(query)
            except ValueError:
                raise e from None
            raise ValueError(f"Route {route} doesn't stop at {there.name}. Routes that do: "
                             f"{feed.routes_label(there.routes)}.") from None
        raise


def _town(feed, query: str) -> str | None:
    """The town a query names, unless it's what riders call a stop ("New York")."""
    return None if normalize(query) in feed.ALIASES else feed.town_named(query)


def _name_a_stop(feed, town: str) -> dict:
    return {"error": f"{town} is a town with many stops. Name one: main_stops has its busiest. Or use find_place and stops_near for "
                     "one close to the rider, or bus_schedule with a to_stop, which looks at all of the town's stops.",
            "main_stops": [{"name": c.name, "stop_id": c.stop_id, "routes": feed.routes_label(c.routes)} for c in feed.main_corners(town)]}


def bus_dict(feed, ti: int, p: int, depart: datetime, day: date | None) -> dict:
    trip, stop = feed.trips[ti], feed.st_stop[p]
    d = {"route": trip.sign, "toward": trip.toward, "depart": fmt_time_on(depart, day),
         "board_stop_id": feed.stops[stop]["stop_id"], "board_stop": feed.stops[stop]["name"]}
    if where := feed.where(stop):
        d["board_stop_where"] = where
    if p in feed.estimated:
        d["estimated"] = True
    if trip.note:
        d["fare_note"] = "exact fare only" if trip.note == "exact fare" else trip.note
    return d


def _off(feed, day: date) -> dict[tuple[int, date], alerts.Alert]:
    """{(trip, the day it leaves): the alert} for buses NJ Transit says won't run around day."""
    known, _ = alerts.current()
    return {(ti, d): a for d in (day - timedelta(days=1), day) for ti, a in not_running.buses(feed, known, d).items()}


def _mark_off(feed, d: dict, off: dict, ti: int, p: int, depart: datetime) -> dict:
    """d, marked cancelled if it's one of those."""
    start = (depart - timedelta(seconds=feed.st_time[p])).date()  # its service day
    if a := off.get((ti, start)):
        d |= {"cancelled": True, "status": "cancelled (NJ Transit alert)", "alert": a.headline}
        d["summary"] = "CANCELLED: " + d["summary"]
    return d


def ride_dict(feed, r, origin, dest, day) -> dict:
    d = bus_dict(feed, r.trip, r.board, r.depart, day)
    at = d["board_at"] = feed.corners[feed.corner_of[feed.st_stop[r.board]]].name if feed.is_town(origin) else origin.name
    d["get_off_at"] = dest.name
    last = feed.stops[feed.st_stop[r.alight]]
    d["get_off_stop_id"], d["get_off_stop"] = last["stop_id"], last["name"]
    if dest.stop_id.startswith(TOWN):  # its first stop there: say how far into town it goes
        d["get_off_at"] = f"{last['name']}, {dest.name}"
        end = max(q for q in range(r.alight, feed.trip_first[r.trip] + feed.trip_count[r.trip])
                  if feed.stops[feed.st_stop[q]]["town"] == dest.name)
        if end != r.alight:
            row = feed.stops[feed.st_stop[end]]
            d["last_stop_in_town"] = {"stop": row["name"], "stop_id": row["stop_id"], "arrive": fmt_time_on(
                r.arrive + timedelta(seconds=feed.st_time[end] - feed.st_time[r.alight]), day)}
    d["arrive"] = fmt_time_on(r.arrive, day)
    if r.alight in feed.estimated:
        d["arrive_estimated"] = True
    d["duration_min"] = round((r.arrive - r.depart).total_seconds() / 60)
    return {"summary": f"Route {d['route']} toward {d['toward']} leaves {at} at {d['depart']}, arrives at "
                       f"{d['get_off_at']} at {d['arrive']}.", **d}


def _nearby(feed, origin, dest, ws, we, r, sign, day) -> list[dict]:
    """For each route that goes near dest but not to it: its next trip and the closest stop."""
    out = {}
    for m, x in feed.rides_near(origin, dest, ws, we, NEARBY_METERS, r, sign):
        t, row = feed.trips[x.trip], feed.stops[feed.st_stop[x.alight]]
        e = out.setdefault((t.route, row["stop_id"]), {
            "route": t.sign, "toward": t.toward, "get_off_at": row["name"], "get_off_stop_id": row["stop_id"],
            "distance_m": round(m), "walk_min": walk_minutes(m), "next_depart": fmt_time_on(x.depart, day),
            "arrive": fmt_time_on(x.arrive, day), "buses_in_window": 0})
        e["buses_in_window"] += 1
    return sorted(out.values(), key=lambda e: (-e["buses_in_window"], e["distance_m"]))[:6]


def _days_ahead(start: datetime):
    for k in range(AHEAD_DAYS + 1):
        d = start.date() + timedelta(days=k)
        midnight = datetime.combine(d, dtime(0, 0), when.TZ)
        yield d, FEEDS.get("bus", d), max(start, midnight), midnight + timedelta(days=1)


def _same_corner(feed, corner):
    if corner.stop_id.startswith(TOWN):
        return feed.town_corner(corner.name) if feed.town_named(corner.name) else None
    i = feed.stop_index.get(corner.stop_id)
    return feed.corners[feed.corner_of[i]] if i is not None else None


def service_ahead(corner, routes: set[str], after: datetime, sign: str | None = None) -> list[dict]:
    """Each of these routes' next bus from corner after `after`, by direction, and the days it
    runs there in the next week."""
    found: dict[tuple[str, str], dict] = {}
    unknown: dict[str, list[str]] = {}
    for d, f, ws, we in _days_ahead(after):
        for r in routes & set(f.service(d).unknown):
            unknown.setdefault(r, []).append(d.isoformat())
        c = _same_corner(f, corner)
        for dt, ti, p in f.departures(c, ws, we) if c else ():
            t = f.trips[ti]
            if t.route not in routes or (sign and t.sign != sign) or dt.date() != d:
                continue
            e = found.setdefault((t.route, t.direction), {"route": sign or t.route, "toward": t.toward, "next_bus": when.fmt_when(dt),
                                                          "board_stop_id": f.stops[f.st_stop[p]]["stop_id"], "_days": set()})
            if d > after.date() and not f.runs_like(d):  # whole days only, and not holidays
                e["_days"].add(d.weekday())
    for k in range(1, AHEAD_DAYS + 1):  # a holiday's weekday, from the next ordinary week
        d = after.date() + timedelta(days=k)
        if not FEEDS.get("bus", d).runs_like(d):
            continue
        while (f := FEEDS.get("bus", d)).runs_like(d):
            d += timedelta(weeks=1)
        midnight = datetime.combine(d, dtime(0, 0), when.TZ)
        c = _same_corner(f, corner)
        for dt, ti, _ in f.departures(c, midnight, midnight + timedelta(days=1)) if c else ():
            t = f.trips[ti]
            if dt.date() == d and (t.route, t.direction) in found and (not sign or t.sign == sign):
                found[t.route, t.direction]["_days"].add(d.weekday())
    out = []
    for _, e in sorted(found.items(), key=lambda kv: (route_order(kv[0][0]), kv[0][1])):
        if dark := unknown.get(re.match(r"[A-Z]*\d+", e["route"]).group(0) if e["route"] not in unknown else e["route"]):
            e["times_not_known_on"] = dark
        e["runs_here"] = when.days_label(e.pop("_days")) + ", judging by the next week"
        out.append({"summary": f"Route {e['route']} toward {e['toward']}: next bus {e['next_bus']}; runs here {e['runs_here']}.", **e})
    for r in sorted(routes - {k[0] for k in found}, key=route_order):
        out.append({"summary": f"Route {sign or r}: no bus from this stop in the next {AHEAD_DAYS} days"
                               + (", but its times aren't known on some of them." if r in unknown else "."),
                    "route": sign or r, "next_bus": None, **({"times_not_known_on": unknown[r]} if r in unknown else {})})
    return out


def _next_ride(origin, dest, route, sign, after: datetime) -> dict | None:
    for d, f, ws, we in _days_ahead(after):
        o, t = _same_corner(f, origin), _same_corner(f, dest)
        if o and t and (rides := f.rides_from_town(o.name, t, ws, we, route, sign) if f.is_town(o) else f.rides(o, t, ws, we, route, sign)):
            r = ride_dict(f, rides[0], o, t, None)
            return {**r, "summary": f"{when.fmt_when(rides[0].depart)}: {r['summary']}", "date": rides[0].depart.date().isoformat()}
    return None


def _by_route(feed, deps, day) -> list[dict]:
    groups: dict[tuple[str, str], list[datetime]] = {}
    for dt, ti, _ in deps:
        t = feed.trips[ti]
        groups.setdefault((t.sign, t.toward), []).append(dt)
    return [{"route": r, "toward": toward, "buses": len(ts), "first": fmt_time_on(ts[0], day), "last": fmt_time_on(ts[-1], day)}
            for (r, toward), ts in sorted(groups.items(), key=lambda kv: (route_order(kv[0][0]), kv[0][1]))]


_NOT_KNOWN = ("Routes in times_not_known may run here in this window, but their times that day aren't known, so they're "
              "left out. Say so and give the link; don't use another day's times.")


def schedule(from_stop, to_stop, date_, depart_after, depart_before, route, max_results) -> dict:
    try:
        day = when.parse_date(date_)
        after, before = when.parse_clock(depart_after), when.parse_clock(depart_before)
        day, tonight = when.coming_night(day, after)
        feed = FEEDS.get("bus", day)
        r, sign = feed.resolve_route(route) if route else (None, None)
        start_town = _town(feed, from_stop)
        origin = feed.town_corner(start_town) if start_town else _find(feed, from_stop, r)
        dest = prefer = None
        if to_stop and to_stop.strip():
            town = _town(feed, to_stop)
            dest = feed.town_corner(town) if town else _find(feed, to_stop, r)
            prefer = feed.stop_numbered(to_stop)
    except (ValueError, RuntimeError) as e:
        return station_error(e)
    if dest is origin:
        return {"error": "Origin and destination are the same stop."}
    if start_town and (dest is None or set(dest.stops) <= set(origin.stops)):
        return _name_a_stop(feed, start_town)
    ws, we = when.window(day, after, before)
    max_results = max(1, min(max_results, 80))
    result = {"from": origin.name, **({"to": dest.name} if dest else {"routes": feed.routes_label(origin.routes)}),
              "date": day.isoformat(), "weekday": when.WEEKDAYS[day.weekday()].capitalize(),
              "window": when.fmt_window(ws, we), **({"date_note": tonight} if tonight else {}),
              **day_notes(feed, day, {r} if r else (origin.routes & dest.routes if dest else None) or origin.routes)}
    if r and r not in origin.routes:
        result["note"] = f"Route {r} doesn't stop at {origin.name}."
        return result
    deps = [] if start_town else _once(feed, feed.departures(origin, ws, we, r, sign), feed.stop_numbered(from_stop))
    hidden = feed.service(day).unknown if feed.covers(day) else {}
    hidden = {x: hidden[x] for x in ({r} if r else (origin.routes & dest.routes if dest else None) or origin.routes) if x in hidden}
    off = _off(feed, day)
    if dest is None:
        result["departures"] = []
        for dt, ti, p in deps[:max_results]:
            d = bus_dict(feed, ti, p, dt, day)
            result["departures"].append(_mark_off(
                feed, {"summary": f"Route {d['route']} toward {d['toward']} leaves at {d['depart']}.", **d}, off, ti, p, dt))
        if len(deps) > max_results:
            result["more_available"] = len(deps) - max_results
        result["by_route"] = _by_route(feed, deps, day)
        idle = ({r} if r else origin.routes) - {feed.trips[ti].route for _, ti, _ in deps} - set(hidden)
        if hidden:
            result["note"] = _NOT_KNOWN
        if idle:
            result["note"] = (result.get("note", "") + f" No {sign or feed.routes_label(idle)} buses leave {origin.name} in this window in any direction; "
                              "later_service has the next one and the days it runs.").strip()
            result["later_service"] = service_ahead(origin, idle, we, sign)
        result |= route_alerts({r} if r else origin.routes, day)
        if feed.stop_numbered(from_stop) is not None and len({feed.st_stop[p] for _, _, p in deps}) > 1:
            result["stops_note"] = ("This is every stop at the corner or terminal, not just the numbered one: board_stop_id "
                                    "says which each bus leaves from.")
    else:
        rides = (feed.rides_from_town(start_town, dest, ws, we, r, sign, prefer) if start_town else
                 feed.rides(origin, dest, ws, we, r, sign, prefer))
        if start_town and rides:
            result["from_note"] = (f"{start_town} is a town. This is every bus to {dest.name} from anywhere in it, each at the busiest of its "
                                   "stops there: boards_at counts them. Tell the rider which stop (board_at) each leaves from.")
            at: dict[str, int] = {}
            for x in rides:
                name = feed.corners[feed.corner_of[feed.st_stop[x.board]]].name
                at[name] = at.get(name, 0) + 1
            result["boards_at"] = [{"stop": k, "buses": n} for k, n in sorted(at.items(), key=lambda kv: -kv[1])]
        result["trips"] = [_mark_off(feed, ride_dict(feed, x, origin, dest, day), off, x.trip, x.board, x.depart)
                           for x in rides[:max_results]]
        if len(rides) > max_results:
            result["more_available"] = len(rides) - max_results
        if len(rides) < 3 and not dest.stop_id.startswith(TOWN) and (near := _nearby(feed, origin, dest, ws, we, r, sign, day)):
            result["routes_stopping_nearby"] = near
        shared = {r} if r else origin.routes & dest.routes
        if not rides and not (origin.routes & dest.routes):
            result["note"] = "No bus goes directly between these stops" + (
                ", but routes_stopping_nearby has some that stop a short walk away." if "routes_stopping_nearby" in result else
                ". This tool doesn't plan changes: look for a corner or terminal both ends' routes serve, or a train.")
            result["routes_at_origin"] = feed.routes_label(origin.routes)
            result["routes_at_destination"] = feed.routes_label(dest.routes)
        elif not rides:
            nxt = _next_ride(origin, dest, r, sign, we)
            result["note"] = (f"No {sign or r or ''} bus goes from {origin.name} to {dest.name} in this window.".replace("  ", " ")
                              + ("" if nxt or not feed.covers(day) else f" None does in the next {AHEAD_DAYS} days: routes "
                                 f"{feed.routes_label(shared)} serve both, but maybe only in the other direction.")
                              + (" routes_stopping_nearby has buses that stop a short walk away."
                                 if "routes_stopping_nearby" in result else ""))
            if nxt:
                result["next_trip"] = nxt
            if hidden:
                result["note"] = _NOT_KNOWN + (" next_trip is the next one whose time is known." if nxt else "")
        if rides and hidden:
            result["note"] = _NOT_KNOWN
        result |= route_alerts({feed.trips[x.trip].route for x in rides} or shared, day)
    result["schedule_source"] = feed.summary()
    return result


def _once(feed, deps, number: int | None = None) -> list[tuple[datetime, int, int]]:
    """Departures with a bus that calls at two stops of a terminal listed once: at the stop the rider
    named, or the last, which it can't have left before the others."""
    last: dict[int, tuple] = {}
    out = []
    for x in reversed(deps):
        dt, ti, p = x
        kept = last.get(ti)
        if kept and kept[0] - dt < timedelta(minutes=20) and feed.st_stop[p] != feed.st_stop[kept[2]]:
            if feed.st_stop[p] != number:
                continue
            out.remove(kept)
        last[ti] = x
        out.append(x)
    return sorted(out, key=lambda x: x[0])


def _holds(feed, ti: int, p: int) -> bool:
    """Whether a bus waits at this stop for its time: where its trip starts, and terminals."""
    return p == feed.trip_first[ti] or feed.hub_of(feed.stops[feed.st_stop[p]]) is not None


def _live(feed, corner, deps, every, all_stops: bool = False) -> tuple[dict[int, live.LiveBus], list[tuple[str, live.LiveBus]], str | None, list[str], set[int]]:
    """Match NJ Transit's live boards for the stops at corner to timetable departures: deps are the
    ones to show, and every has the same buses at the corner's other stops too.
    Returns ({stop-time position: live bus}, [(stop id, bus)] not matched, error, messages,
    the positions that should have been on a board and weren't)."""
    order: list[int] = []
    soon = when.now() + timedelta(minutes=75)
    for dt, _, p in deps:
        if dt <= soon and feed.st_stop[p] not in order:
            order.append(feed.st_stop[p])
    if all_stops:  # buses the timetable can't tell about today
        order += [s for s in corner.stops if s not in order]
    matched, extra, messages, missing = {}, [], [], set()
    for s in order[:MAX_STOP_BOARDS]:
        stop_id = feed.stops[s]["stop_id"]
        try:
            board, message = live.bus_board(stop_id)
        except LiveDataError as e:
            return matched, extra, str(e), messages, missing
        if message and message not in messages:
            messages.append(message)
        for b in board:
            best = None
            for dt, ti, p in every:
                if feed.st_stop[p] != s or p in matched or b.scheduled is None:
                    continue
                t = feed.trips[ti]
                if b.route != re.sub(r"(?<=\d)[A-Z]+$", "", t.route.upper()) and b.route != t.route.upper():
                    continue
                off = abs(dt - b.scheduled)
                rank = (b.sign != t.sign.upper(), off)
                if off <= timedelta(minutes=1) and (best is None or rank < best[0]):
                    best = (rank, p)
            if best:
                matched[best[1]] = b
            else:
                extra.append((stop_id, b))
        until = max((b.scheduled for b in board if b.scheduled), default=None)
        missing |= {p for dt, _, p in deps if until and dt < until and feed.st_stop[p] == s and p not in matched}
    return matched, extra, None, messages, missing


class _Toward:
    """Which buses from a corner go to a place, and which only head that way."""

    def __init__(self, feed, corner, dest, prefer: int | None, every):
        self.feed, self.corner, self.dest, self.prefer = feed, corner, dest, prefer
        self.there = set(dest.stops)
        self.sample = dest.stops[::max(1, len(dest.stops) // 50)]
        self.every = every
        self.along = {tuple(self._after(ti, p)[:TOGETHER]) for _, ti, p in every if self._arrives(ti, p) is not None}

    def _meters(self, stop: int) -> float:
        a = self.feed.stops[stop]
        return min(meters(a["lat"], a["lon"], self.feed.stops[s]["lat"], self.feed.stops[s]["lon"]) for s in self.sample)

    def _end(self, ti: int) -> int:
        return self.feed.trip_first[ti] + self.feed.trip_count[ti]

    def _after(self, ti: int, p: int) -> list[int]:
        return [self.feed.st_stop[q] for q in range(p + 1, self._end(ti))]

    def _arrives(self, ti: int, p: int) -> int | None:
        here, hits = set(self.corner.stops), []
        for q in range(p + 1, self._end(ti)):
            if self.feed.st_stop[q] in here:
                break
            if self.feed.st_stop[q] in self.there and not self.feed.st_flags[q] & NO_DROPOFF:
                hits.append(q)
        return next((q for q in hits if self.feed.st_stop[q] == self.prefer), hits[0] if hits else None)

    def about(self, ti: int, p: int, depart: datetime, expected: datetime, day: date) -> dict | None:
        """Fields for a bus that goes there or heads that way; None for one going another way."""
        feed, name = self.feed, self.dest.name
        q = self._arrives(ti, p)
        if q is not None:
            row = feed.stops[feed.st_stop[q]]
            arrive = depart + timedelta(seconds=feed.st_time[q] - feed.st_time[p])
            d = {"goes_there": True, "get_off_at": f"{row['name']}, {name}" if feed.is_town(self.dest) else name,
                 "get_off_stop_id": row["stop_id"], "arrive": fmt_time_on(arrive, day)}
            late = expected - depart
            if abs(late) > timedelta(minutes=1):
                d["expected_arrive"] = "about " + fmt_time_on(arrive + late, day)
            return d
        ahead = range(p + 1, self._end(ti))
        if not ahead:
            return None
        if not self._that_way(ti, p):
            return None
        away, q = min((self._at(feed.st_stop[q]), q) for q in ahead)
        row = feed.corners[feed.corner_of[feed.st_stop[q]]]
        return {"goes_there": False, "gets_closest_at": row.name, "closest_km": round(away / 1000, 1),
                "closest_arrive": fmt_time_on(depart + timedelta(seconds=feed.st_time[q] - feed.st_time[p]), day)}

    def _that_way(self, ti: int, p: int) -> bool:
        def to(s):
            return meters(s["lat"], s["lon"], self.dest.lat, self.dest.lon)

        here = self.feed.stops[self.feed.st_stop[p]]
        best = min((self.feed.stops[s] for s in self._after(ti, p)), key=to)
        closer, moved = to(here) - to(best), meters(here["lat"], here["lon"], best["lat"], best["lon"])
        if closer >= CLOSER * to(here) and closer >= STRAIGHT * moved:
            return True
        return tuple(self._after(ti, p)[:TOGETHER]) in self.along and closer >= 0.1 * to(here)

    def _at(self, stop: int) -> float:
        known = self.__dict__.setdefault("_known", {})
        if stop not in known:
            known[stop] = self._meters(stop)
        return known[stop]

    def like(self, sign: str, toward: str) -> tuple[int, int] | None:
        """A timetable trip with a live bus's sign and destination, for one that isn't in the timetable."""
        return next(((ti, p) for _, ti, p in self.every if self.feed.trips[ti].sign.upper() == sign.upper()
                     and normalize(self.feed.trips[ti].toward) == normalize(toward)), None)


def _toward(feed, corner, toward: str) -> tuple[object | None, int | None, str]:
    """(the place, its stop if it was named by number, why there's none)."""
    town = _town(feed, toward)
    try:
        dest = feed.town_corner(town) if town else feed.resolve_stop(toward)
    except ValueError as e:
        names = f" It could be: {'; '.join(e.candidates[:6])}." if isinstance(e, AmbiguousStation) else ""
        return None, None, (f"'{toward}' isn't a bus stop or town this server knows, so these are buses going every way.{names} Use each one's "
                            "toward to pick, or name a corner with its town, a terminal or a town.")
    if set(dest.stops) & set(corner.stops):
        return None, None, f"{corner.name} is already in {dest.name}, so these are buses going every way."
    return dest, feed.stop_numbered(toward), ""


@live.tells_age
def departures(stop, route, count, toward=None) -> dict:
    try:
        feed = FEEDS.get("bus")
        r, sign = feed.resolve_route(route) if route else (None, None)
        if town := _town(feed, stop):
            return _name_a_stop(feed, town)
        corner = _find(feed, stop, r)
    except (ValueError, RuntimeError) as e:
        return station_error(e)
    now, count = when.now(), max(1, min(count, 40))
    result: dict = {"stop": corner.name, "routes": feed.routes_label(corner.routes), "as_of": fmt_time(now),
                    **day_notes(feed, now.date(), {r} if r else corner.routes)}
    if r and r not in corner.routes:
        return result | {"note": f"Route {r} doesn't stop at {corner.name}."}
    every = feed.departures(corner, now - LATE_LOOKBACK, now + timedelta(hours=6), r, sign)
    deps = _once(feed, every, feed.stop_numbered(stop))
    hidden = {x for x in ({r} if r else corner.routes) if x in feed.service(now.date()).unknown}
    matched, extra, error, messages, missing = _live(feed, corner, deps, every, bool(hidden)) if deps or hidden else ({}, [], None, [], set())
    rows, off, way, others, unsure = [], _off(feed, now.date()), None, {}, []
    if toward and toward.strip():
        dest, prefer, why = _toward(feed, corner, toward)
        if dest:
            result["toward"] = dest.name
            way = _Toward(feed, corner, dest, prefer, feed.departures(corner, now - LATE_LOOKBACK, now + timedelta(hours=6)))
        else:
            result["toward_note"] = why

    def heading(d: dict, ti: int, p: int, dt: datetime, expected: datetime) -> bool:
        """Add what way says about a bus to d. False if it's going another way."""
        if way is None:
            return True
        found = way.about(ti, p, dt, expected, now.date())
        if found is None:
            key = (d["route"], d["toward"])
            others[key] = others.get(key, 0) + 1
            return False
        d |= found
        if found["goes_there"]:
            d["summary"] += f" Goes to {way.dest.name}: arrives at {d['get_off_at']} {d.get('expected_arrive') or 'at ' + d['arrive']}."
        else:
            d["summary"] += (f" Same direction as {way.dest.name}, but ENDS SHORT OF IT at {d['gets_closest_at']}, {d['closest_km']} km away: "
                             "right for a rider getting off by then.")
        return True

    for dt, ti, p in deps:
        b = matched.get(p)
        expected = b.expected if b and b.expected else None
        if expected and expected < dt and (not b.vehicle or _holds(feed, ti, p)):
            # A board's time is when the bus gets there, and it won't leave a terminal before its time.
            # Without a vehicle it's only a guess from the trip before.
            expected = dt if b.vehicle else None
        known, expected = expected is not None, expected or dt
        if expected < now - timedelta(minutes=1):
            continue
        d = bus_dict(feed, ti, p, dt, now.date())
        if known:
            minutes = round((expected - dt.replace(second=0)).total_seconds() / 60)
            d["expected"] = fmt_time(expected)
            d["status"] = "on time" if abs(minutes) <= 1 else f"{abs(minutes)} min {'late' if minutes > 0 else 'early'}"
            if not b.vehicle:
                d["status"] += ", but that's a guess: no bus is assigned yet"
        else:
            d["status"] = "scheduled" if p not in missing else (
                "scheduled, but not on the live board: it may be waiting here already, or not be running" if _holds(feed, ti, p)
                else "scheduled, but not on the live board: it may have left early, or not be running")
        if b:
            d |= {k: v for k, v in (("gate", b.gate), ("crowding", b.crowding), ("vehicle", b.vehicle)) if v}
        # When it will really leave comes first. Given "5:35 PM, expected 5:48 PM", Haiku sometimes passed
        # over the late bus for a later one that was on time.
        s = f"Route {d['route']} toward {d['toward']} leaves at {_leaves(d)}"
        if "expected" not in d:
            s += " (timetable time, not live)"
        elif d["expected"] == d["depart"]:
            s += f" ({d['status']})"
        else:
            s += f" ({d['status']}; the timetable says {d['depart']})"
            d = {"expected": d["expected"], **d}
        if "gate" in d:
            s += f", gate {d['gate']}"
        d = {"summary": s + ".", **d}
        if heading(d, ti, p, dt, expected):
            rows.append((expected, _mark_off(feed, d, off, ti, p, dt)))
    listed = {(d.get("vehicle"), d["route"]) for _, d in rows}
    for stop_id, b in extra:
        leaves = b.expected or b.scheduled
        if (b.vehicle, b.sign) in listed and b.vehicle or leaves and any(
                d["route"] == b.sign and normalize(d["toward"]) == normalize(b.toward) and d["board_stop_id"] != stop_id
                and abs(at - leaves) < timedelta(minutes=5) for at, d in rows):
            continue  # the same bus at another bay
        if leaves and leaves >= now - timedelta(minutes=1) and (not r or b.route == re.sub(r"(?<=\d)[A-Z]+$", "", r)) and (
                not sign or b.sign == sign.upper()):
            d = {"route": b.sign, "toward": b.toward, "expected": fmt_time(leaves), "board_stop_id": stop_id,
                 "status": "on the live board" + ("" if b.expected else ", not tracked yet") + "; not in the timetable"}
            d |= {k: v for k, v in (("gate", b.gate), ("crowding", b.crowding)) if v}
            d = {"summary": f"Route {b.sign} toward {b.toward} expected at {d['expected']}.", **d}
            if way and not (same := way.like(b.sign, b.toward)):
                unsure.append(d)
            elif not way:
                rows.append((leaves, d))
            else:
                if heading(d, *same, leaves, leaves):
                    rows.append((leaves, d))
    rows.sort(key=lambda x: x[0])
    result["source"] = "live boards and timetable" if matched or extra else "published timetable"
    number = feed.stop_numbered(stop)
    mine = [x for x in rows if number is not None and x[1]["board_stop_id"] == feed.stops[number]["stop_id"]]
    if not way and mine and len(mine) < len(rows) and not feed.hub_of(feed.stops[number]):
        # A number is one sign, but tools also use it for the whole corner: show the rest apart.
        rest = [x for x in rows if x not in mine]
        result["other_side_of_corner"] = [d for _, d in rest[:3]]
        result["stops_note"] = (f"departures are from stop {feed.stops[number]['stop_id']} itself. other_side_of_corner has "
                                "the next few from the corner's other stops, which mostly go other ways.")
        rows = mine
    shown_rows = rows[:count]
    if way:
        result |= _toward_result(way, rows, others, unsure, corner, r, sign, now)
        have = sum(1 for _, d in shown_rows if d["goes_there"])
        shown_rows += [x for x in rows[count:] if x[1]["goes_there"]][:max(0, 3 - have)]
    result["departures"] = [d for _, d in shown_rows]
    if error:
        result["live_note"] = error
    if messages:
        result["stop_messages"] = messages
    routes = {r} if r else corner.routes
    if hidden:
        result["note"] = _NOT_KNOWN + (" Live buses are still listed." if extra else "")
        if not rows:
            result["later_service"] = service_ahead(corner, routes, now + timedelta(hours=6), sign)
    elif not rows and way:
        result["note"] = f"No bus from this stop goes to {way.dest.name}, or heads that way, in the next six hours."
    elif not rows:
        result["note"] = "No buses from this stop in the next six hours; later_service has the next ones."
        result["later_service"] = service_ahead(corner, routes, now + timedelta(hours=6), sign)
    else:
        shown = {re.match(r"[A-Z]*\d+", d["route"]).group(0) for _, d in rows[:count] if re.match(r"[A-Z]*\d+", d["route"])}
        routes = {x for x in routes if x in shown} or routes
    return result | route_alerts(routes, now.date())


def _leaves(d: dict) -> str:
    return d.get("expected") or d["depart"]


def _brief(d: dict) -> str:
    """A bus in a few words, by when it's due now."""
    arrive = d.get("expected_arrive") or d.get("arrive")
    return (f"{d['route']} toward {d['toward']}, leaving at {_leaves(d)}" + (
        " (timetable time, not live)" if "expected" not in d else f" ({d['status']})" if "late" in d.get("status", "") else "")
            + (f", arriving {arrive}" if arrive and d.get("goes_there") else ""))


def _toward_result(way: _Toward, rows, others, unsure, corner, route, sign, now) -> dict:
    name = way.dest.name
    running = [d for _, d in rows if not d.get("cancelled")]
    going = next((d for d in running if d["goes_there"]), None)
    short = next((d for d in running if not d["goes_there"]), None)
    out = {}
    signs = {}
    for d in running:
        if d["goes_there"]:
            signs.setdefault((d["route"], d["toward"]), d)
    first = list(signs.values())[:4]
    rest = f" Also going there: {'; '.join(map(_brief, first[1:]))}." if first[1:] else ""
    if short and going and running.index(short) < running.index(going):
        # Haiku saw the bus that ends short, and left it out as not what was asked for, or warned riders off it.
        out["answer"] = (f"The first bus that way is the {_brief(short)}, ending at {short['gets_closest_at']}, before {name}. "
                         f"The first all the way to {name} is the {_brief(going)}.{rest}")
        out["how_to_read"] = (f"Tell the rider both buses in answer: 'toward {name}' is usually a direction, and both go that way. Say where "
                              f"the first one ends. If they said {name} is where they get off, leave it out. If they get off "
                              "before that, call this again with that stop or town as toward to see which buses serve it.")
    elif going and len(first) > 1:
        # It also took a sign naming a nearer place for the other direction, or for a branch that wouldn't do.
        out["answer"] = f"The first bus to {name} is the {_brief(going)}.{rest}"
        out["how_to_read"] = (f"All the buses in answer stop in {name} and go the same direction, whatever place their sign names. Lead with "
                              "the first even if the rider named another sign or direction, then give the one they named. Stops "
                              f"in {name} differ by bus: say where each goes if it matters.")
    elif short:
        out["how_to_read"] = (f"Some of these go to {name} (goes_there true) and some only head that way (false). For a rider going to {name}, "
                              f"give next_going_there, not the others. If {name} is only the direction and they get off before it, the others "
                              "are as good if they serve the rider's stop: call this again with that stop or town as toward to see "
                              "which do. If you can't tell which they mean, give both and say where the other ends.")
    if going:
        out["next_going_there"] = going["summary"]
    else:
        nxt = _next_ride(corner, way.dest, route, sign, now + timedelta(hours=6))
        out["next_going_there"] = (f"None in the next six hours. The next: {nxt['summary']}" if nxt else
                                   f"None: no {f'route {sign or route} bus' if route else 'bus'} goes directly from {corner.name} to {name} in the "
                                   f"next {AHEAD_DAYS} days.")
    if short:
        out["next_that_ends_short"] = short["summary"]
    if others:
        rest = sorted(others.items(), key=lambda kv: (route_order(kv[0][0]), kv[0][1]))
        out["other_ways"] = "Not listed, because they go other ways: " + "; ".join(f"{s} toward {t} ({n})" for (s, t), n in rest[:30]) + (
            f"; and {len(rest) - 30} more" if len(rest) > 30 else "") + "."
    if unsure:
        out["direction_not_known"] = unsure[:6]
    return out


@dataclass
class _Trip:
    sign: str | None
    toward: str
    starts: datetime | None
    stops: list[int]

    @property
    def waiting(self) -> bool:
        return self.starts is not None and self.starts > when.now()

    def to_dict(self) -> dict:
        return ({"sign": self.sign} if self.sign else {}) | {"toward": self.toward}


def _trip_of(feed, route: str, v: dict) -> _Trip | None:
    """The trip a bus is on, from NJ Transit's list of the trip's stops: a position doesn't say where
    the bus is going. Guessing it from the timetable alone was wrong for a third of buses."""
    try:
        calls = live.bus_trip(v.get("VehicleInternalTripNumber") or "", v.get("VehicleScheduledDeparture") or "")
    except LiveDataError:
        return None
    if not calls:
        return None
    last, starts = calls[-1][0], calls[0][1]
    stops = [feed.stop_index[i] for i, _ in calls if i in feed.stop_index]
    fits = []
    if starts and last in feed.stop_index:
        for day in {starts.date(), starts.date() - timedelta(days=1)}:
            secs = (starts - when.service_dt(day, 0)).total_seconds()
            for ti in feed.trips_on(day, route):
                p, n = feed.trip_first[ti], feed.trip_count[ti]
                gap = abs(feed.st_time[p] - secs)
                if gap <= 90 and feed.st_stop[p + n - 1] == feed.stop_index[last]:
                    fits.append((abs(n - len(calls)), gap, ti))
    if fits:
        t = feed.trips[min(fits)[2]]
        return _Trip(t.sign.upper(), t.toward, starts, stops)
    if last not in feed.stop_index:
        return None
    return _Trip(None, feed.corners[feed.corner_of[feed.stop_index[last]]].name, starts, stops)


@live.tells_age
def vehicles(route) -> dict:
    try:
        feed = FEEDS.get("bus")
        r, sign = feed.resolve_route(route)
    except (ValueError, RuntimeError) as e:
        return {"error": str(e)}
    spots = [(c.lat, c.lon) for c in feed.corners if r in c.routes]
    lat, lon = ((min(x) + max(x)) / 2 for x in zip(*spots))
    radius = max(meters(lat, lon, *s) for s in spots) + 1000
    try:
        found = live.bus_positions(lat, lon, radius)
    except LiveDataError as e:
        return {"route": r, "error": str(e), "note": "bus_schedule still has its timetable."}
    out, waiting = [], []
    mine = [v for v in found if (v.get("VehicleRoute") or "").strip().upper() == r]
    with ThreadPoolExecutor(6) as pool:
        going = list(pool.map(lambda v: _trip_of(feed, r, v), mine[:MAX_TRIPS])) + [None] * len(mine[MAX_TRIPS:])
    for v, trip in zip(mine, going):
        if sign and trip and trip.sign and trip.sign != sign:
            continue
        try:
            at = (float(v["VehicleLat"]), float(v["VehicleLong"]))
        except (KeyError, TypeError, ValueError):
            continue
        near = min((feed.corners[feed.corner_of[i]] for i in trip.stops) if trip and trip.stops else
                   (c for c in feed.corners if r in c.routes), key=lambda c: meters(*at, c.lat, c.lon))
        by = meters(*at, near.lat, near.lon) < 2 * NEAR_M
        load = (v.get("VehiclePassengerLoad") or "").strip().upper()
        d = {"vehicle": v.get("VehicleID"), **(trip.to_dict() if trip else {}), "near": near.name if by else "not near any of its stops", "lat": at[0], "lon": at[1]}
        if load in live.CROWDING:
            d["crowding"] = live.CROWDING[load]
        if trip and trip.waiting:
            d["next_trip_toward"], d["next_trip_starts"] = d.pop("toward"), fmt_time(trip.starts)
            if trip.stops:
                d["next_trip_from"] = feed.corners[feed.corner_of[trip.stops[0]]].name
            waiting.append(d)
        else:
            out.append(d)
    note = ("No buses on this route are reporting a position now." if not waiting else "No buses on this route are on a trip now.") if not out else (
        "NJ Transit's data doesn't say where the buses without toward are going." if any("toward" not in d for d in out) else None)
    if sign and any("sign" not in d for d in out + waiting):
        note = f"Buses without sign are on route {r}, but may not be {sign}." + (f" {note}" if note else "")
    return {"route": sign or r, "as_of": fmt_time(when.now()), "vehicles": out,
            **({"not_on_a_trip_yet": waiting, "not_on_a_trip_yet_note": (
                "These haven't begun their next trip, so don't count them as heading anywhere: they may be finishing another trip, "
                "often the other way, or parked.")} if waiting else {}),
            **({"note": note} if note else {})}
