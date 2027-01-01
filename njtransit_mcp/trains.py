"""What the train and light rail tools do.

The timetable says which trips to list; live data and alerts are laid over them by train
number. So a train missing from a live board is still listed, with what's known about it,
and everything still works, less exactly, with no live data at all.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta

from transit_core import when
from transit_core.cache import LiveDataError
from transit_core.gtfs import AmbiguousStation, Journey, Leg, Station, StationNotFound, meters
from transit_core.names import normalize
from transit_core.when import fmt_time, fmt_time_on

from . import alerts, live, not_running
from .feeds import FEEDS, LINES, resolve_lines, town_at

RECENT_MIN = 10  # next_trains also lists direct trains that left this recently
LATE_LOOKBACK = timedelta(minutes=60)  # a train due this long ago may still be coming
GRACE = timedelta(minutes=2)  # one expected longer ago than this has gone
WORTH_SAYING = timedelta(minutes=5)  # how much sooner a trip must arrive for arrives_first
MAX_CHECKS = 4  # single-train lookups per answer
MAX_BOARDS = 4  # stations' live boards per answer
ALERT_LIMIT = 8  # alerts attached to a trip


def station_error(e: Exception) -> dict:
    if isinstance(e, AmbiguousStation):
        out = {"error": str(e), "candidates": e.candidates}
        rail = FEEDS.get("rail")
        stations = [s for s in rail.stations.values() if s.name in e.candidates]
        if idle := [s.name for s in stations if not serves(rail, s, when.now().date())]:
            out["no_trains_there_today"] = idle
        return out
    if isinstance(e, StationNotFound):
        return {"error": str(e), "suggestions": e.suggestions}
    return {"error": str(e)}


def serves(feed, station: Station, day: date) -> bool:
    on = feed.services_on(day)
    return any(t.service_id in on for t, _ in feed.at_station[station.stop_id])


def _resolve(feed, name: str) -> Station:
    try:
        return feed.resolve(name)
    except StationNotFound as e:
        # A town whose stations have other names, like Hackensack.
        there = [s for s in feed.stations.values() if normalize(town_at(s.lat, s.lon)) == normalize(name)]
        if len(there) == 1:
            return there[0]
        if there:
            raise AmbiguousStation(name, sorted(s.name for s in there)) from None
        try:
            lines = resolve_lines(name)
        except ValueError:
            raise e from None
        on = sorted(s.name for s in feed.stations.values() if s.lines & set(lines))
        raise ValueError(f"'{name}' is a line, not a station. Its stations: {', '.join(on)}.") from None


def outside_warning(feed, day: date) -> dict:
    if day < when.now().date():
        return {"warning": f"{day.isoformat()} is in the past."}
    if feed.covers(day):
        return {}
    start, end = feed.feed_range()
    return {"warning": f"{day.isoformat()} is outside the published timetable ({start} to {end}), so results may be "
                       "empty or wrong."}


# ---------------------------------------------------------------------------
# One train, or a trip with changes, as the tools show it
# ---------------------------------------------------------------------------


def _late(minutes: int | None) -> timedelta:
    return timedelta(minutes=minutes or 0)


def _live_status(minutes: int | None, depart: datetime | None, started: bool = False) -> str | None:
    """"5 min late", "on time". Boards say 0 for a train that hasn't started and isn't due for hours,
    when nobody knows yet."""
    if minutes is not None and minutes < 1 and not started and depart and depart - when.now() > timedelta(minutes=30):
        return "no delay reported yet"
    return live.late_text(minutes)


def _later(text: str | None, minutes: int | None, arrive_late: float, where: str) -> str | None:
    """A train's status, with how late it will be further on, if that's worse."""
    if text and arrive_late >= (minutes or 0) + 5:
        return f"{text}, and expected about {round(arrive_late)} min late at {where}"
    return text


class Overlay:
    """What live boards and alerts say about trains in the timetable."""

    def __init__(self, feed, use_live: bool = True):
        self.feed = feed
        self.error: str | None = None
        self.messages: list[str] = []
        self.boards: dict[str, dict[str, live.LiveTrain]] = {}
        self.checks = 0
        self.alerts, self.alerts_note = alerts.current()
        self.train_alerts = alerts.by_train(self.alerts)
        self.use_live = use_live
        self.off = not_running.NotRunning(feed, self.alerts)
        self.retimed: dict[str, list[str]] = {}  # {alert id: what it says about trains in this answer}

    def not_running(self, *days: date) -> frozenset[str]:
        """Numbers of trains that NJ Transit has said won't run."""
        return alerts.cancelled(self.alerts).union(*(self.off.trains(d) for d in days))

    def board(self, station: str) -> dict[str, live.LiveTrain] | None:
        """A station's live board by train number; None if there isn't one."""
        if not self.use_live or not any(LINES[x].mode == "rail" for x in self.feed.stations[station].lines):
            return None
        if station not in self.boards:
            if self.error or len(self.boards) >= MAX_BOARDS:
                return None
            try:
                trains, messages = live.board(self.feed.stations[station].name)
            except LiveDataError as e:
                self.error = str(e)
                return None
            self.boards[station] = {t.train: t for t in trains}
            self.messages += [m for m in messages if m not in self.messages]
        return self.boards[station]

    def is_today(self, leg: Leg) -> bool:
        return abs(leg.depart - when.now()) < timedelta(hours=5)

    def alert(self, leg: Leg) -> alerts.Alert | None:
        a = self.train_alerts.get(leg.trip.train) if leg.trip.train else None
        return a if a and a.posted and abs(leg.depart - a.posted) < timedelta(hours=alerts.TRAIN_ALERT_HOURS) else None

    def look_up(self, train: str) -> list[live.LiveStop]:
        if self.error or self.checks >= MAX_CHECKS:
            return []
        self.checks += 1
        try:
            return live.train_stops(train)
        except LiveDataError:
            return []

    def leg(self, leg: Leg, whole: bool = True) -> dict:
        """What's known about the part of a train's trip that a rider takes: see _leg. If service on
        that part is suspended then, it's marked cancelled. For a train just leaving a station, with
        whole False, only if it can't leave: otherwise suspension says how far it goes."""
        off = self.off.suspension(leg)
        d = {} if off and (whole or off[1] == leg.i) else self._leg(leg, whole)
        if off and not d.get("cancelled"):
            s, k = off
            d |= {"suspension": s.text}
            if whole or k == leg.i:
                d |= {"_expected": leg.depart, "_expected_arrive": leg.arrive, "cancelled": True,
                      "status": f"suspended between {s.names[0]} and {s.names[1]} then"}
            if k != leg.i:
                d["runs_only_to"] = self.feed.stations[leg.trip.times[k].station].name
        if changed := self.off.retimed(leg):
            d["times_differ"] = True
            for r in changed:
                if r.said not in (said := self.retimed.setdefault(r.alert_id, [])):
                    said.append(r.said)
            if off and any(r.rerouted and r.alert_id == off[0].alert_id for r in changed):  # it goes on, but another way
                d.pop("runs_only_to", None)
                d["rerouted"] = True
        if whole and not d.get("cancelled") and (part := self.part(leg)):  # and the rider's stations are both in it
            name = lambda k: self.feed.stations[leg.trip.times[k].station].name
            d["alert_effect"] = (f"The alert cuts this train only {f'past {name(part[1])}' if part[0] == 0 else f'before {name(part[0])}'}: "
                                 f"the trip from {name(leg.i)} to {name(leg.j)} is NOT affected.")
        return d

    def part(self, leg: Leg) -> tuple[int, int] | None:
        """The positions of the first and last stations a partly cancelled train runs between."""
        a = self.alert(leg)
        if not a or not a.partly:
            return None
        kind, *said = a.partly
        where = [not_running._station(self.feed, frozenset({leg.trip.line}), s) for s in said]
        at = {t.station: k for k, t in enumerate(leg.trip.times)}
        where = [at.get(s.stop_id) if s else None for s in where]
        end = len(leg.trip.times) - 1
        if None in where:
            return None
        if kind == "between":
            lo, hi = sorted(where)
            kind, where = ("from", [hi]) if lo == 0 and hi < end else ("to", [lo])
        lo, hi = (0, where[0]) if kind == "to" else (where[0], end)
        return (lo, hi) if lo < hi and (lo, hi) != (0, end) else None

    def stuck(self, leg: Leg) -> bool:
        """Whether a train can't take a rider this far, though it isn't cancelled all the way."""
        if self.off.suspension(leg):
            return True
        a, part = self.alert(leg), self.part(leg)
        return bool(part and (leg.i < part[0] or leg.j > part[1]) or not part and a and a.partly and "cancel" in a.headline.lower())

    def _leg(self, leg: Leg, whole: bool = True) -> dict:
        """Live fields for a train at its rider's stations: status, track, expected_depart,
        expected_arrive, cancelled, on_live_board; and _expected and _expected_arrive, datetimes, for sorting."""
        d: dict = {"_expected": leg.depart, "_expected_arrive": leg.arrive}
        a = self.alert(leg)
        if a:
            d["alert"] = a.headline
            part, name = self.part(leg), lambda k: self.feed.stations[leg.trip.times[k].station].name
            if part:
                lo, hi = part
                if leg.i < lo:
                    return d | {"status": f"begins at {name(lo)} (NJ Transit alert)", "runs_only_from": name(lo), "cancelled": True}
                if leg.j > hi:
                    d |= {"status": f"cancelled from {name(hi)} on (NJ Transit alert)", "runs_only_to": name(hi)}
                    if whole or leg.i >= hi:
                        return d | {"cancelled": True}
            elif a.partly:
                if "cancel" in a.headline.lower():
                    return d | {"status": "cancelled, at least in part (NJ Transit alert)", "cancelled": True}
            elif a.train_status != "see alert":
                d["status"] = a.train_status + " (NJ Transit alert)"
            if a.train_status == "cancelled":
                d["cancelled"] = True
                return d
        if n := self.off.trains(leg.day).get(leg.trip.train):
            return d | {"alert": n.headline, "alert_id": n.id, "status": "not running (NJ Transit alert)", "cancelled": True}
        if not leg.trip.train or not self.is_today(leg):
            return d
        st = leg.trip.times
        board = self.board(st[leg.i].station)
        if board is None:
            return d
        here = live.station_codes(self.feed.stations[st[leg.i].station].name)
        there = live.station_codes(self.feed.stations[st[leg.j].station].name)
        t = board.get(leg.trip.train)
        if t is not None:
            stops, late = t.stops, t.late
            if t.cancelled:
                return d | {"status": "cancelled", "cancelled": True}
            if t.track:
                d["track"] = t.track
            if t.message:
                d["message"] = t.message
            if t.status:
                d["board_status"] = t.status  # "BOARDING", "in 8 Min"
        else:
            # NJ Transit's board leaves out trains that have gone, trains past the first 19,
            # and sometimes a late train that hasn't come. Ask about the train itself.
            last = max((x.scheduled for x in board.values() if x.scheduled), default=None)
            if last is None or leg.depart > last:
                return d
            stops, late = self.look_up(leg.trip.train), None
            mine = next((s for s in stops if s.code in here), None)
            if mine is None:
                if leg.depart > when.now():
                    d.setdefault("status", "scheduled, but not on the live board; check before relying on it")
                return d
            if "cancel" in mine.status.lower():
                return d | {"status": "cancelled", "cancelled": True}
            if mine.departed:
                return d | {"_departed": True}
            d["on_live_board"] = False
            if mine.arrive:
                late = max(0, round((mine.arrive - leg.depart).total_seconds() / 60))
        if late is not None:
            d["_expected"], d["_expected_arrive"] = leg.depart + _late(late), leg.arrive + _late(late)
        end = next((s for s in stops if s.code in there), None)
        if end and end.arrive and abs(end.arrive - leg.arrive) < timedelta(hours=5):
            # A minute early is the usual dwell or rounding, not news.
            d["_expected_arrive"] = leg.arrive if timedelta(0) < leg.arrive - end.arrive < timedelta(minutes=2) else end.arrive
        started = any(s.departed for s in stops)
        d["status"] = _later(_live_status(late, leg.depart, started), late, (d["_expected_arrive"] - leg.arrive).total_seconds() / 60,
                             self.feed.stations[st[leg.j].station].name) or d.get("status") or "running"
        if d["_expected"] - leg.depart >= timedelta(minutes=1):
            d["expected_depart"] = fmt_time(d["_expected"])
        if abs(d["_expected_arrive"] - leg.arrive) >= timedelta(minutes=1):
            d["expected_arrive"] = fmt_time(d["_expected_arrive"])
        return d

    def result(self) -> dict:
        out: dict = {}
        if self.error:
            out["live_note"] = self.error
        if self.retimed:
            out["times_changed"] = [{"alert_id": i, "nj_transit_says": " ".join(said)} for i, said in self.retimed.items()]
            out["times_changed_note"] = ("Trips marked times_differ have the ordinary timetable's times, and NJ Transit says trains will run at "
                                         "other times then. Tell the rider so, with what it says, before giving any of these times.")
        if self.messages:
            out["station_messages"] = self.messages[:8]
        if self.alerts_note:
            out["alerts_note"] = self.alerts_note
        return out


def name_train(leg_or_trip) -> str:
    trip = getattr(leg_or_trip, "trip", leg_or_trip)
    label = LINES[trip.line].name
    return f"{label} train {trip.train}" if trip.train else label


def leg_dict(feed, leg: Leg, day: date | None, extra: dict | None = None) -> dict:
    t = leg.trip
    d = {}
    if t.train:
        d["train"] = t.train
    d |= {
        "line": LINES[t.line].name,
        "final_stop": t.toward,
        "board_at": feed.stations[t.times[leg.i].station].name,
        "depart": fmt_time_on(leg.depart, day),
        "get_off_at": feed.stations[t.times[leg.j].station].name,
        "arrive": fmt_time_on(leg.arrive, day),
        "duration_min": round((leg.arrive - leg.depart).total_seconds() / 60),
    }
    d |= {k: v for k, v in (extra or {}).items() if k[0] != "_"}
    return d


def _brief(d: dict) -> str:
    return d["suspension"].partition(" It says: ")[0] if "suspension" in d else d["alert"]  # the rest is beside the summary


_USUAL = "USUAL TIMES, NOT THAT DAY'S (see times_changed): "


def _status_text(d: dict) -> str:
    if d.get("rerouted") and d.get("cancelled"):
        return f" DOESN'T MAKE THIS TRIP THEN: {_brief(d)} It runs another way: see times_changed."
    if "runs_only_from" in d:
        return f" NOT RUNNING HERE, only from {d['runs_only_from']} on: {_brief(d)}"
    if "runs_only_to" in d and d.get("cancelled"):
        return f" NOT RUNNING ALL THE WAY, only to {d['runs_only_to']}: {_brief(d)}"
    if "suspension" in d and d.get("cancelled"):
        return f" NOT RUNNING: {_brief(d)}"
    if d.get("cancelled"):
        return " CANCELLED."
    parts = []
    if d.get("status") and not d["status"].startswith("scheduled"):
        parts.append(d["status"])
    if d.get("expected_depart"):
        parts.append(f"expected to leave at {d['expected_depart']}")
    if d.get("expected_arrive"):
        parts.append(f"expected to arrive at {d['expected_arrive']}")
    if d.get("track"):
        parts.append(f"track {d['track']}")
    return (f" Live: {', '.join(parts)}." if parts else "") + (
        f" It runs only to {d['runs_only_to']}: {_brief(d)}" if "runs_only_to" in d else "") + (
        f" {d['alert_effect']}" if "alert_effect" in d else "")


def journey_dict(feed, j: Journey, day: date | None, extras: list[dict] | None = None) -> dict:
    extras = extras or [{} for _ in j.legs]
    legs = [leg_dict(feed, g, day, x) for g, x in zip(j.legs, extras)]
    if len(legs) > 1:
        for d in legs:
            del d["duration_min"]
    if len(legs) == 1:
        d = legs[0]
        s = (f"{name_train(j.legs[0])} (final stop {d['final_stop']}) leaves {d['board_at']} at {d['depart']}, "
             f"arrives at {d['get_off_at']} at {d['arrive']}.")
        return {"summary": (_USUAL if d.get("times_differ") else "") + s + _status_text(d), **d}
    s = ""
    changes = []
    known = alerts.current()[0] if j.depart < when.now() + timedelta(hours=alerts.TRAIN_ALERT_HOURS) else []
    off = frozenset(alerts.cancelled(known))
    for n, (g, d) in enumerate(zip(j.legs, legs)):
        what = f"{name_train(g)} (final stop {d['final_stop']})"
        if n == 0:
            s = f"Leave {d['board_at']} at {d['depart']} on {what}"
        else:
            before = legs[n - 1]
            wait = round((g.depart - j.legs[n - 1].arrive).total_seconds() / 60)
            at = before["get_off_at"]
            change = {"at": at, "wait_min": wait}
            x, y = extras[n - 1], extras[n]
            there = x.get("_expected_arrive", j.legs[n - 1].arrive)
            spare = y.get("_expected", g.depart) - there
            if x and y and not (x.get("cancelled") or y.get("cancelled")) and spare < timedelta(minutes=2):
                change["connection_missed" if spare < timedelta(0) else "connection_at_risk"] = True
            tight = wait < feed.comfortable_minutes(j.legs[n - 1].trip.times[j.legs[n - 1].j].station) and d["board_at"] == at
            s += f", get off at {at} at {before['arrive']}"
            if d["board_at"] != at:
                change["walk_to"] = d["board_at"]
                s += f", walk to {d['board_at']}"
            s += f", take the {d['depart']} {what} ({wait} min to change)"
            if tight:
                change["tight"] = True
            if tight or "connection_missed" in change or "connection_at_risk" in change:
                station = feed.stations[g.trip.times[g.i].station]
                end = j.legs[-1].trip.times[j.legs[-1].j].station
                after = max(g.depart + timedelta(minutes=1), there + timedelta(minutes=2))
                later = feed.journeys(station, feed.stations[end], after, after + timedelta(hours=5), 1, off)
                if later:
                    change["if_missed"] = (f"the next leaves {at} at {fmt_time_on(later[0].depart, day)}, "
                                           f"arriving {fmt_time_on(later[0].arrive, day)}")
            changes.append(change)
    out = {
        "summary": f"{s}, arrive at {legs[-1]['get_off_at']} at {legs[-1]['arrive']}.",
        "depart": legs[0]["depart"], "arrive": legs[-1]["arrive"],
        "duration_min": round((j.arrive - j.depart).total_seconds() / 60),
        "changes": changes, "legs": legs,
    }
    for d in legs:
        if text := _status_text(d):
            out["summary"] += f" {d['line']} {d.get('train', '')}:".replace(" :", ":") + text.replace(" Live:", "")
    if any(d.get("cancelled") for d in legs):
        out["cancelled"] = True
    if risky := next((c for c in changes if "connection_missed" in c or "connection_at_risk" in c), None):
        sure = "connection_missed" in risky
        out["summary"] += f" With the current delay, the change at {risky['at']} {'will probably' if sure else 'may'} be missed" + (
            f": {risky['if_missed']}." if "if_missed" in risky else ".")
    elif any(d.get("times_differ") for d in legs):
        out["summary"] = _USUAL + out["summary"] + (" The change is planned from those times, so it won't work as shown, and that day's "
                                                    "trains may run through without it.")
        for c in changes:
            c.pop("tight", None), c.pop("if_missed", None)
            c["not_as_shown"] = True
    elif tight_ones := [c for c in changes if c.get("tight")]:
        c = tight_ones[0]
        out["summary"] += f" The change at {c['at']} is tight" + (f": if it's missed, {c['if_missed']}." if "if_missed" in c else ".")
    return out


# ---------------------------------------------------------------------------
# Alerts for a trip
# ---------------------------------------------------------------------------


def trip_alerts(feed, legs: list[Leg], stations: list[Station], known: list[alerts.Alert], day: date) -> dict:
    lines = {g.trip.line for g in legs} or (set.intersection(*(s.lines for s in stations)) or
                                            set.union(*(s.lines for s in stations)))
    names = {s.name for s in stations} | {feed.stations[g.trip.times[i].station].name for g in legs for i in (g.i, g.j)}
    # Alerts about one train are on the train itself.
    found = alerts.for_trip(known, lines, names)
    if not found:
        return {}
    out = {"service_alerts": [a.to_dict() for a in found[:ALERT_LIMIT]]}
    if len(found) > ALERT_LIMIT:
        out["more_alerts"] = len(found) - ALERT_LIMIT
    if about := alerts.about_day(found, day):
        a, said = about
        rail = any(LINES[x].mode == "rail" for x in lines)
        out["special_service"] = f"NJ Transit has special service on {day.isoformat()}" + (
            f': "{said}" (trains; from alert {a.id})' if said and rail else
            f": get service_alerts(alert_id='{a.id}') before relying on these times.")
    return out


# Where riders usually use another railroad, which this server has no times for.
_PATH = {"Exchange Place", "Newport", "Hoboken Terminal", "Harborside", "Essex Street (Hudson-Bergen Light Rail)"}


def tip(origin: Station, dest: Station) -> dict:
    ends = {origin.name, dest.name}
    if "Philadelphia 30th Street" in ends and not any("ATLC" in s.lines and s.name not in
                                                      ("Philadelphia 30th Street", "Pennsauken Transit Center") for s in (origin, dest)):
        return {"tip": "NJ Transit's own way to Philadelphia is roundabout except along the Atlantic City Line. Riders "
                       "usually take the Northeast Corridor to Trenton and SEPTA's Trenton Line from there (separate "
                       "ticket), or Amtrak. This server has neither's times."}
    if ends & _PATH and ends & {"Newark Penn Station", "Newark Liberty International Airport", "New York Penn Station"}:
        return {"tip": "PATH trains (separate fare) are often quicker between Jersey City or Hoboken and Newark Penn "
                       "Station or Manhattan. This server doesn't have their times."}
    return {}


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def find_station(query: str) -> dict:
    feed = FEEDS.get("rail")
    found = [{"name": s.name, "stop_id": s.stop_id, "lines": sorted(LINES[x].name for x in s.lines)}
             for s in feed.search(query)]
    try:
        best = feed.resolve(query)
        found.sort(key=lambda d: d["stop_id"] != best.stop_id)
    except ValueError:
        pass
    if not found:
        try:
            _resolve(feed, query)
        except ValueError as e:
            return {"query": query, "stations": [], "note": str(e)}
    return {"query": query, "stations": found}


def _line_filter(line: str | None) -> set[str] | None:
    return set(resolve_lines(line)) if line and line.strip() else None


def schedule(from_station, to_station, date_, depart_after, depart_before, arrive_by, max_results) -> dict:
    try:
        day = when.parse_date(date_)
        after, before, by = (when.parse_clock(x) for x in (depart_after, depart_before, arrive_by))
        day, tonight = when.coming_night(day, after)
        feed = FEEDS.get("rail", day)
        origin, dest = _resolve(feed, from_station), _resolve(feed, to_station)
    except (ValueError, RuntimeError) as e:
        return station_error(e)
    if origin.stop_id == dest.stop_id:
        return {"error": "Origin and destination are the same station."}
    ws, we = when.window(day, after, before)
    deadline = None
    if by:
        deadline = datetime.combine(day, by, when.TZ)
        if deadline < ws and (after or by < dtime(4, 0)):  # out in the evening, back after midnight
            deadline += timedelta(days=1)
        ws = ws if after else max(ws, deadline - timedelta(hours=5))
        we = min(we, deadline)
    result: dict = {
        "from": origin.name, "to": dest.name, "date": day.isoformat(),
        "weekday": when.WEEKDAYS[day.weekday()].capitalize(), "window": when.fmt_window(ws, we),
        **({"arrive_by": when.fmt_when(deadline)} if deadline else {}),
        **({"date_note": tonight} if tonight else {}), **outside_warning(feed, day),
    }
    max_results = max(1, min(max_results, 60))
    over = Overlay(feed, use_live=False)
    found = plan(feed, over, origin, dest, ws, we, 200 if deadline else max_results + 1)
    if deadline:
        found = [j for j in found if j.arrive <= deadline]
        kept = found[-min(max_results, 8):]  # the ones arriving closest to the deadline
        if len(found) > len(kept):
            result["earlier_available"] = len(found) - len(kept)
    else:
        kept = found[:max_results]
        if len(found) > max_results:
            result["more_available"] = True
    trips = [journey_dict(feed, j, day, [over.leg(g) for g in j.legs]) for j in kept]
    if deadline and (good := [t for t in trips if not t.get("cancelled")]):
        result["latest_in_time"] = good[-1]["summary"]
        result["trips_order"] = "Earliest first. The last is the latest that arrives in time."
    result["trips"] = trips
    if not kept:
        result |= _nothing(feed, origin, dest, ws, we, day, max_results)
    result |= cancelled_here(feed, over, origin, dest, ws, we, result["trips"])
    result |= trip_alerts(feed, [g for j in kept for g in j.legs], [origin, dest], over.alerts, day) | over.result() | tip(origin, dest)
    result["schedule_source"] = feed.summary()
    return result


def plan(feed, over: Overlay, origin, dest, start, end, limit, cancelled: frozenset[str] = frozenset()) -> list[Journey]:
    """Trips avoiding cancelled trains, plus the direct trains that are cancelled, so a rider
    who knows of one learns it isn't coming."""
    now = when.now()
    if start < now + timedelta(hours=alerts.TRAIN_ALERT_HOURS):  # cancellations are for today only
        cancelled |= alerts.cancelled(over.alerts)
    cancelled = cancelled.union(*(over.off.trains(d) for d in {start.date(), end.date()}))
    for _ in range(4):  # around numbered trains on suspended track, too; light rail's are only marked
        found = feed.journeys(origin, dest, start, end, limit, cancelled)
        stuck = {g.trip.train for j in found for g in j.legs if g.trip.train and over.stuck(g)}
        if not stuck:
            break
        cancelled |= stuck
    if not cancelled:
        return found
    until = found[-1].depart if len(found) >= limit else end
    missing = [j for j in feed.direct(origin, dest, start, until) if j.legs[0].trip.train in cancelled]
    today = [j for j in missing if over.leg(j.legs[0]).get("cancelled")]
    if len(today) < len(missing):  # the same train another day isn't cancelled
        found += [j for j in missing if j not in today]
    return sorted(found + today, key=lambda j: (j.depart, j.arrive))


def cancelled_here(feed, over: Overlay, origin, dest, start, end, trips: list[dict]) -> dict:
    """Alerts about cancelled trains leaving origin that aren't in trips. A trip with a change
    that needed one is planned another way, and a rider expecting it should know why."""
    listed = {g.get("train") for t in trips for g in [t, *t.get("legs", [])]}
    useful = {dest.name} | {c["at"] for t in trips for c in t.get("changes", [])[:1]}
    out = []
    for g in feed.departures(origin, start, min(end, start + timedelta(hours=6))):
        if not g.trip.train or g.trip.train in listed or g.trip.train not in over.not_running(g.day):
            continue
        if not useful & {feed.stations[s.station].name for s in g.trip.times[g.i + 1:]}:
            continue
        x = over.leg(g)
        if x.get("cancelled") and x.get("alert"):
            out.append(x["alert"] if "alert_id" not in x else
                       f"{name_train(g)}, the {fmt_time(g.depart)} from {origin.name}, isn't running (alert {x['alert_id']}).")
    return {"other_cancelled_trains": out} if out else {}


def _nothing(feed, origin, dest, ws, we, day, limit) -> dict:
    """Why there are no trips: the next one there is, and the closest station trains reach."""
    out: dict = {"note": "No trains make this trip in this window."}
    for s in (origin, dest):
        if s.lines == {"MRL"}:
            out["note"] = (f"The timetable has no trains to {s.name} then, but that doesn't mean there are none: trains for "
                           "games and concerts often aren't in it. See service_alerts(line='Meadowlands'). They run "
                           "from Secaucus Junction, sometimes Hoboken, so plan the rest of the trip to there.")
            return out
        if feed.covers(day) and not serves(feed, s, day):
            out["note"] = f"No trains stop at {s.name} on {day:%A}, {day.isoformat()}."
            out["nearby_stations"] = [
                x.name for m, x in sorted(((meters(s.lat, s.lon, x.lat, x.lon), x) for x in feed.stations.values()
                                           if x is not s), key=lambda t: t[0])
                if m < 5000 and serves(feed, x, day)][:3]
    for k in range(8):
        d = day + timedelta(days=k)
        f = FEEDS.get("rail", d)
        start = we if k == 0 else datetime.combine(d, dtime(3, 30), when.TZ)
        end = datetime.combine(d + timedelta(days=1), dtime(3, 30), when.TZ)
        if start < end and (js := f.journeys(origin, dest, start, end, 8)):
            # Skip one that waits hours for the morning's first train.
            quickest = min(j.arrive - j.depart for j in js)
            j = next(j for j in js if j.arrive - j.depart <= quickest * 1.5 + timedelta(minutes=20))
            out["next_trip"] = {"date": j.depart.date().isoformat(), "when": when.fmt_when(j.depart),
                                **journey_dict(f, j, j.depart.date())}
            break
    else:
        if feed.covers(day):
            out["note"] += " None do in the next week either."
    for stop in reversed(feed.stops_between(origin, dest)):
        if js := feed.direct(origin, stop, ws, we):
            out["partial_service"] = {"trains_reach": stop.name,
                                      "trips": [journey_dict(feed, j, day) for j in js[:limit]]}
            out["note"] += (f" Trains do run as far as {stop.name}, the closest station on the way (see "
                            "partial_service). service_alerts may say how to go on from there.")
            break
    return out


@live.tells_age
def next_trains(from_station, to_station, count) -> dict:
    try:
        feed = FEEDS.get("rail")
        origin, dest = _resolve(feed, from_station), _resolve(feed, to_station)
    except (ValueError, RuntimeError) as e:
        return station_error(e)
    if origin.stop_id == dest.stop_id:
        return {"error": "Origin and destination are the same station."}
    now, count = when.now(), max(1, min(count, 20))
    end = datetime.combine(now.date() + timedelta(days=1 if now.hour >= 3 else 0), dtime(3, 30), when.TZ)
    over = Overlay(feed)
    # From a while back: a train that was due 20 minutes ago may be running 25 late. Without
    # live data there's no telling, so those are listed as likely gone.
    minute = now.replace(second=0, microsecond=0)  # one leaving this minute is still ahead
    earlier = feed.direct(origin, dest, now - LATE_LOOKBACK, minute - timedelta(seconds=1))
    ahead = plan(feed, over, origin, dest, minute, end, count + 3)
    cancelled = frozenset(g.trip.train for j in ahead for g in j.legs if g.trip.train and over.leg(g).get("cancelled"))
    if cancelled - over.not_running(now.date(), end.date()):  # the live board knows of more: plan around them
        ahead = plan(feed, over, origin, dest, minute, end, count + 3, cancelled)
    gone, coming = [], []
    for j in earlier + ahead:
        x = [over.leg(g) for g in j.legs]
        first = x[0]
        if first.get("_departed") or first["_expected"] < now - (GRACE if "status" in first else timedelta(0)):
            if j.depart >= now - timedelta(minutes=RECENT_MIN) and not first.get("cancelled"):
                gone.append((j, x))
        elif not (first.get("cancelled") and j.depart < now):
            coming.append((first["_expected"], j, x))
    coming.sort(key=lambda t: t[0])
    listed = []
    for _, j, x in coming:
        listed.append((j, x))
        if sum(1 for _, y in listed if not any(e.get("cancelled") for e in y)) >= count:
            break
    trips = []
    for j, x in gone[-2:]:
        d = journey_dict(feed, j, now.date(), x)
        d["likely_departed"] = True
        d["summary"] = "Has likely left: " + d["summary"]
        trips.append(d)
    dicts = [journey_dict(feed, j, now.date(), x) for j, x in listed]
    trips += dicts
    extra = _extra_trains(feed, over, origin, dest, now, trips)
    trips += extra
    result = {"from": origin.name, "to": dest.name, "as_of": fmt_time(now),
              "source": "live boards and timetable" if over.boards else "published timetable",
              **({} if extra else _arrives_first(listed, dicts)), "trips": trips, **outside_warning(feed, now.date())}
    if any(t.get("on_live_board") is False for t in trips):
        result["board_note"] = ("Trains marked on_live_board: false are missing from the live board, but haven't left "
                                f"{origin.name} yet according to NJ Transit's data on the train itself.")
    if not listed:
        result |= _nothing(feed, origin, dest, now, end, now.date(), count)
    result |= cancelled_here(feed, over, origin, dest, now, end, trips)
    result |= trip_alerts(feed, [g for j, _ in listed + gone[-2:] for g in j.legs], [origin, dest], over.alerts, now.date())
    result |= tip(origin, dest)
    return result | over.result()


def _arrives_first(listed: list[tuple[Journey, list[dict]]], dicts: list[dict]) -> dict:
    """The trip that gets there first, when a rider could miss it: it needs a change and a direct
    train gets there later, or it leaves after one it overtakes. Models answering "the next train"
    gave the next direct one and left out a quicker trip with a change."""
    if any(d.get("times_differ") or any(g.get("times_differ") for g in d.get("legs", [])) for d in dicts):
        return {}
    usable = [(x[-1]["_expected_arrive"], len(j.legs), d) for (j, x), d in zip(listed, dicts)
              if not d.get("cancelled") and not any("connection_missed" in c for c in d.get("changes", []))]
    if not usable:
        return {}
    arrive, legs, best = min(usable, key=lambda t: t[:2])
    other, what = (next((t for t in usable if t[1] == 1), None), "next direct train") if legs > 1 else (usable[0], "first to leave")
    if not other or other[0] - arrive < WORTH_SAYING:
        return {}
    return {"arrives_first": f"Of these trips, this one arrives first, at {fmt_time(arrive)}: {best['summary']} "
                             f"The {what}, the {other[2]['depart']}, arrives at {fmt_time(other[0])}, "
                             f"{round((other[0] - arrive).total_seconds() / 60)} min later."}


def _extra_trains(feed, over: Overlay, origin, dest, now, listed: list[dict]) -> list[dict]:
    """NJ Transit trains on the live board that go to dest but aren't in the timetable."""
    have = {t.get("train") for t in listed} | {g.get("train") for t in listed for g in t.get("legs", [])}
    there = live.station_codes(dest.name)
    out = []
    for t in (over.boards.get(origin.stop_id) or {}).values():
        if t.train in have or t.operator or t.cancelled or feed.train(t.train, now.date()):
            continue
        end = t.stop(there)
        if end and t.scheduled:
            out.append({
                "summary": f"Extra train {t.train} to {t.destination} leaves {origin.name} at {fmt_time(t.scheduled)}"
                           + (f" ({live.late_text(t.late)})" if t.late is not None else "") + ", not in the timetable.",
                "train": t.train, "line": t.line, "final_stop": t.destination, "board_at": origin.name,
                "depart": fmt_time(t.scheduled), "get_off_at": dest.name,
                **({"expected_arrive": fmt_time(end.arrive)} if end.arrive else {}),
                **({"track": t.track} if t.track else {}), "status": _live_status(t.late, t.scheduled) or t.status,
                "not_in_timetable": True,
            })
    return out


@live.tells_age
def departures(station, count, line, toward) -> dict:
    try:
        feed = FEEDS.get("rail")
        st = _resolve(feed, station)
        lines = _line_filter(line)
        via = feed.resolve(toward) if toward and toward.strip() else None
    except (ValueError, RuntimeError) as e:
        return station_error(e)
    now, count = when.now(), max(1, min(count, 40))
    over = Overlay(feed)
    rows, seen = [], set()
    for g in feed.departures(st, now - LATE_LOOKBACK, now + timedelta(hours=6)):
        if lines and g.trip.line not in lines:
            continue
        if via and via.stop_id not in {x.station for x in g.trip.times[g.i + 1:]}:
            continue
        if len(rows) >= count + 6 and g.depart > now:
            break
        seen.add(g.trip.train)
        # Without live data, a train whose time has passed has gone.
        x = over.leg(g, whole=False)
        if x.get("_departed") or x["_expected"] < now - (GRACE if "status" in x else timedelta(0)):
            continue
        d = {}
        if g.trip.train:
            d["train"] = g.trip.train
        d |= {"line": LINES[g.trip.line].name, "final_stop": g.trip.toward, "depart": fmt_time_on(g.depart, now.date())}
        d |= {k: v for k, v in x.items() if k[0] != "_" and k != "expected_arrive"}
        rows.append((x["_expected"], {"summary": (_USUAL if d.get("times_differ") else "") + f"{name_train(g)} to {g.trip.toward} leaves at {d['depart']}."
                                      + _status_text(d), **d}))
    if not (lines or via):
        for t in (over.boards.get(st.stop_id) or {}).values():
            if t.train in seen or not t.scheduled or feed.train(t.train, now.date()):
                continue
            expected = t.scheduled + _late(t.late)
            who = f"{t.operator} train" if t.operator else "Extra NJ Transit train"
            d = {"train": t.train, "line": t.line, "final_stop": t.destination, "depart": fmt_time(t.scheduled)}
            if t.operator:
                d["operator"] = t.operator
                d["ticket_note"] = f"{t.operator}'s train: NJ Transit tickets usually aren't accepted."
            if t.track:
                d["track"] = t.track
            d["status"] = "cancelled" if t.cancelled else _live_status(t.late, t.scheduled, any(s.departed for s in t.stops)) or t.status
            if expected > t.scheduled:
                d["expected_depart"] = fmt_time(expected)
            rows.append((expected, {"summary": f"{who} {t.train} to {t.destination} leaves at {d['depart']}."
                                    + _status_text(d), **d}))
    rows.sort(key=lambda r: r[0])
    result = {"station": st.name, "as_of": fmt_time(now),
              "source": "live board and timetable" if over.boards else "published timetable",
              "departures": [d for _, d in rows[:count]], **outside_warning(feed, now.date())}
    if via:
        result["toward"] = via.name
    if not rows:
        result["note"] = "No departures like that in the next six hours."
    lines_here = lines or st.lines
    found = alerts.for_trip(over.alerts, lines_here, {st.name})
    if found:
        result["service_alerts"] = [a.to_dict() for a in found[:ALERT_LIMIT]]
        if len(found) > ALERT_LIMIT:
            result["more_alerts"] = len(found) - ALERT_LIMIT
    return result | over.result()


@live.tells_age
def train_status(number: str) -> dict:
    n = re.sub(r"\D", "", number).lstrip("0")
    if not n:
        return {"error": f"'{number}' isn't a train number. Light rail trains have none; use station_departures."}
    now = when.now()
    try:
        feed = FEEDS.get("rail")
    except RuntimeError as e:
        return {"error": str(e)}
    out: dict = {"train": n, "as_of": fmt_time(now)}
    # After midnight a train may belong to yesterday's timetable.
    days = [now.date() - timedelta(days=1), now.date()] if now.hour < 4 else [now.date()]
    trip, day = next(((t, d) for d in days if (t := feed.train(n, d))), (None, now.date()))
    if trip:
        out |= {"line": LINES[trip.line].name, "final_stop": trip.toward}
    known, note = alerts.current()
    a = alerts.by_train(known).get(n)
    if a:
        out["alert"] = a.headline
        out["status"] = a.train_status
        if trip and (part := Overlay(feed, use_live=False).part(Leg(trip, day, 0, len(trip.times) - 1))):
            served = [feed.stations[t.station].name for t in trip.times[part[0]:part[1] + 1]]
            out["runs_only_between"] = [served[0], served[-1]]
    stops, pos = [], None
    try:
        stops = live.train_stops(n)
        pos = live.train_position(n)
        if pos:
            out["position"] = pos
            if out.get("status") != "cancelled" and pos.get("status"):
                out["status"] = pos["status"]
        elif not a:
            out["position_note"] = "It isn't reporting a position: not running yet, finished, or not running today."
    except LiveDataError as e:
        out["live_note"] = str(e)
    if stops:
        ours = {c: n for n, codes in live.STATION_CODES.items() for c in codes}

        def late(s):
            return (s.arrive - s.depart).total_seconds() / 60 if s.arrive and s.depart else 0

        def said(s):  # "OnTime" stays on one that's expected late, and "BOARDING" on one it has left
            return "" if s.departed or s.status == "OnTime" and late(s) >= 1 else {"OnTime": "on time"}.get(s.status, s.status)

        def off(s):  # past where a partly cancelled train ends, or before it begins
            return "runs_only_between" in out and ours.get(s.code) not in served

        def expected(s):
            if not s.arrive or "cancel" in s.status.lower() or out.get("status") == "cancelled" or off(s):
                return None
            return fmt_time(s.depart if s.depart and -2 < late(s) < 1 else s.arrive)

        ahead = [s for s in stops if not s.departed]
        if ahead and pos and out.get("status") == pos.get("status"):
            worst = max(ahead, key=late)
            out["status"] = _later(out["status"], live.minutes_late(out["status"]), late(worst), ours.get(worst.code, worst.name))
        out["stops"] = [{k: v for k, v in {
            "station": ours.get(s.code, s.name), "scheduled": fmt_time(s.depart) if s.depart else None,
            "expected": expected(s), "departed": s.departed, "status": "cancelled here" if off(s) else said(s)}.items()
            if v not in (None, "")} for s in stops]
        out["stops_source"] = "live"
    elif trip:
        out["stops"] = [{"station": feed.stations[t.station].name, "scheduled": fmt_time(when.service_dt(day, t.dep))}
                        for t in trip.times]
        out["stops_source"] = "published timetable"
    else:
        later = next((d for k in range(1, 8) if feed.train(n, d := now.date() + timedelta(days=k))), None)
        out["note"] = f"No NJ Transit train {n} is in today's timetable." + (
            f" It next runs on {later:%A}, {later.isoformat()}." if later else "")
    if note:
        out["alerts_note"] = note
    return out
