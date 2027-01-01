"""MCP server for NJ Transit: the tools' descriptions, which are what an agent reads. What
they do is in trains.py, buses.py, place_tools.py and alerts.py."""

from __future__ import annotations

import argparse
import logging
import os
import threading
from typing import Annotated, Literal

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

from . import alerts, buses, holidays, place_tools, trains
from .feeds import FEEDS, LINES, resolve_lines

log = logging.getLogger("njtransit_mcp")

INSTRUCTIONS = """\
An unofficial server, not run or endorsed by NJ Transit. It has NJ Transit timetables, live status and advisories: commuter trains, light rail (Hudson-Bergen,
Newark, River Line) and buses, in New Jersey and to New York, Philadelphia and Rockland and
Orange counties.

- Trains and light rail: train_schedule, next_trains, station_departures, train_status,
  find_station. Buses: bus_schedule, bus_departures, bus_vehicles, find_bus_stop.
  service_alerts covers all of them.
- To find stops from what a rider says: find_place (landmarks, addresses, towns ->
  coordinates), stops_near, stops_on_street, transit_in_area. Their stop_ids work as stops in
  the other tools. Check that a looked-up place is the one the rider meant (other_places).
- Many train trips need a change, and train_schedule and next_trains plan them, across trains
  and light rail. Whether one is needed can depend on the time of day (some Raritan Valley trains
  go straight to New York, others end at Newark), so ask the tools and don't assume. Give every
  change, with its station and time. For one marked tight, say so, and give if_missed.
- In alerts, eastbound means toward New York or Hoboken and westbound away from them. Alerts are
  all this server knows about accessibility: it can't say whether a station is step-free.
- Results with a tip name another railroad riders usually use for that trip. It isn't covered
  here, so pass the tip on and don't make up its times.
- Tell riders the train's number, line and final_stop, which is how station boards list it.
  depart and arrive are times at board_at and get_off_at, the rider's own stations.
- "Newark" is three stations: Newark Penn Station (Northeast Corridor, Coast, Raritan Valley),
  Newark Broad Street (Morris & Essex, Montclair-Boonton) and the airport. There's a Penn
  Station in both New York and Newark. "Hoboken" and "New York" trains leave from the same
  suburban stations, so check which the rider wants.
- When a name is ambiguous, tools return candidates: pick from context, or ask.
- Read status and cancelled on each trip. A cancelled train is listed so the rider knows
  about it; don't recommend it. suspension on a trip is an alert that stops service on part of the
  line for some hours: pass on the hours and any replacement bus. runs_only_to is where such a
  train ends. Without live data (live_note says so), results are the
  timetable plus NJ Transit's alerts: say times are scheduled, not live, and never say that
  a train is on time. live_data_age means the live data is some minutes old: tell the rider, and
  that tracks, delays and gates may have changed since.
- Trains marked on_live_board: false haven't left yet, though the station's board has dropped
  them. A train with likely_departed has probably gone.
- service_alerts in results are headlines for the lines and stations used, with the date they
  were posted; some have been up for months. For one that matters to the trip (holiday
  schedules, closures, buses replacing trains), get its text: service_alerts(alert_id=...).
- Bus stops are corners, in either order ("Main St at Broad St, Paterson"), terminals, or the
  number on the stop's sign. The same corner exists in many towns, so include the town.
  from_stop and to_stop in bus_schedule can be a whole town. On holidays, holiday_service in bus results says which
  kind of schedule the times follow: mention it. Times marked estimated are between a special
  timetable's main stops: say they're approximate. Pass on a warning. Routes in
  times_not_known are left out because their times that day aren't known: say so, give the link,
  and never fill in with an ordinary day's times. routes_stopping_nearby has buses that
  stop a short walk from where the rider asked.
  board_stop_id is the number on the sign of the stop the bus leaves from; board_stop_where is
  the side of the street, worked out from how the buses run. If it's missing, you can't tell.
- When a rider names where they're going, or just a direction ("the next bus toward Newark"), pass
  it to bus_departures as toward. "To Ridgewood" means a bus that gets there: goes_there. "Toward
  Newark" may only mean the direction, and a bus that ends short of it may serve the rider just as
  well: don't tell them not to take it, say where it ends. If they say where they get off, pass
  that place instead.
- Trips marked times_differ have ordinary times for a day when NJ Transit says trains run
  at others: lead with times_changed, call the times listed the usual ones, and don't give a
  connection planned from them.
- Bus routes have branches with a letter: bus 163T is a kind of 163, and may not go everywhere
  the 163 does. Bus tools find direct buses only; plan a change as two trips through a stop
  both routes serve (Port Authority, Newark Penn Station, Journal Square...).
- Some buses take exact fare only (fare_note). There's no fare information otherwise.
All times are New York time. The data was obtained from NJ Transit and is served from this
server, not by NJ Transit; it may not be real time, complete or accurate. Not covered: PATH,
the New York subway, SEPTA, PATCO, and Amtrak except where it's on a station's board.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True, idempotent_hint=True)
Mode = Literal["train", "bus"]
Station = Annotated[str, Field(description='A station, loosely named: "NY Penn", "Metropark", "EWR", "Hoboken"; or its stop_id.')]
Day = Annotated[str, Field(description='"today", "tomorrow", a weekday name (today, if it is that day), or YYYY-MM-DD.')]
After = Annotated[str | None, Field(description='Earliest departure: "7:30 AM", "17:00". Defaults to now for today, else the start of the day.')]
Before = Annotated[str | None, Field(description="Latest departure. Defaults to the end of the service day, 3:30 AM.")]
Stop = Annotated[str, Field(description='A corner with its town ("Bergenline Ave at 32nd St, Union City"), a terminal ("Port Authority"), or the number on the stop\'s sign.')]
Route = Annotated[str | None, Field(description='Only this bus route ("163"), or one branch of it ("163T").')]


async def _run(fn, *args) -> dict:
    return await anyio.to_thread.run_sync(lambda: fn(*args))


async def find_station(query: str) -> dict:
    """Look up NJ Transit train and light rail stations by (partial) name, with their lines."""
    return await _run(trains.find_station, query)


async def train_schedule(
    from_station: Station, to_station: Station, date: Day = "today", depart_after: After = None,
    depart_before: Before = None,
    arrive_by: Annotated[str | None, Field(description='Latest arrival, for "I need to be there by 9": lists the last trips that make it.')] = None,
    max_results: int = 12,
) -> dict:
    """Trains and light rail from one station to another on a given day, from the published
    timetable, with changes planned (up to three trains).

    Use for any future time or date, or "what times do trains run". Each trip has a summary,
    and either one train's details or changes and legs. trips are in order of departure;
    more_available means the window has more. If there are none, next_trip is the next one,
    and partial_service the closest station trains do reach. For trips in the next hour or so,
    use next_trains, which adds delays, tracks and cancellations.
    """
    return await _run(trains.schedule, from_station, to_station, date, depart_after, depart_before, arrive_by, max_results)


async def next_trains(from_station: Station, to_station: Station, count: int = 5) -> dict:
    """The next trains (or light rail) from one station to another right now, with changes
    planned, delays, tracks and cancellations. Use for "when's the next train".

    status is live ("5 min late", "on time") when there's live data; live_note says when there
    isn't, and then times are the timetable's, though trains NJ Transit has announced as
    cancelled or late are still marked. connection_at_risk marks a change the current delay
    may break, and connection_missed one it will: if_missed is then the train to plan on.
    likely_departed marks trains that left in the last few minutes. arrives_first, when it's
    there, is a trip that gets there sooner than the next direct train, or than the first to
    leave: tell the rider about both. alert_effect says an alert on a train doesn't affect this
    trip: recommend the train as usual.
    """
    return await _run(trains.next_trains, from_station, to_station, count)


async def station_departures(
    station: Station, count: int = 10,
    line: Annotated[str | None, Field(description='Only this line: "NEC", "Coast Line", "Hudson-Bergen Light Rail".')] = None,
    toward: Annotated[str | None, Field(description="Only trains that go on to this station.")] = None,
) -> dict:
    """The departure board of a train or light rail station: the next trains, where they end,
    tracks and delays. With live data it includes Amtrak and extra trains, marked as such."""
    return await _run(trains.departures, station, count, line, toward)


async def train_status(train_number: str) -> dict:
    """Where an NJ Transit train is, how late it is, whether it's cancelled, and its times at
    each stop. train_number is the number on boards and timetables, like 3837."""
    return await _run(trains.train_status, train_number)


async def service_alerts(
    line: Annotated[str | None, Field(description='A train or light rail line ("Raritan Valley", "NEC") or a bus route ("163").')] = None,
    station: Annotated[str | None, Field(description="A train or light rail station: elevators, platforms, construction there.")] = None,
    mode: Literal["rail", "light_rail", "bus"] | None = None,
    alert_id: Annotated[str | None, Field(description="An alert's id, for its full text.")] = None,
) -> dict:
    """NJ Transit's current alerts and advisories: delays and cancellations, holiday schedules,
    track work, detours, moved bus stops, elevators.

    Without arguments, lists train, light rail and general headlines (bus ones are counted: ask
    by route or mode). For a line or station, the newest few have their full text in details;
    otherwise ask for one by alert_id.
    """
    return await _run(_service_alerts, line, station, mode, alert_id)


def _service_alerts(line, station, mode, alert_id) -> dict:
    known, note = alerts.current()
    result: dict = {"alerts_note": note} if note else {}
    if alert_id:
        a = next((a for a in known if a.id == alert_id.strip()), None)
        if a is None:
            return {"error": f"There's no current alert {alert_id}."}
        text = alerts.details(a)
        return result | a.to_dict() | {"url": a.url, **({"details": text} if text else {
            "note": "The headline is all NJ Transit gives for this one."})}
    found = [a for a in known if not mode or a.mode in (mode, "all")]
    if line:
        codes, route = set(), None
        try:
            codes = set(resolve_lines(line))
        except ValueError as e:
            try:
                route = FEEDS.get("bus").resolve_route(line)[0]
            except (ValueError, RuntimeError):
                return {"error": f"{e} '{line}' isn't a bus route either."}
        if route:
            found = [a for a in found if route in a.routes]
        else:
            names = {s.name for s in FEEDS.get("rail").stations.values() if s.lines & codes}
            modes = {LINES[c].mode for c in codes}
            found = [a for a in found if a.lines & codes or a.stations & names or (a.general and a.mode in modes | {"all"})]
    if station:
        try:
            st = FEEDS.get("rail").resolve(station)
        except (ValueError, RuntimeError) as e:
            return trains.station_error(e)
        modes = {LINES[c].mode for c in st.lines} | {"all"}
        found = [a for a in found if st.name in a.stations
                 or (not a.stations and a.mode in modes and (a.lines & st.lines or a.general))]
        found.sort(key=lambda a: st.name not in a.stations)
        result["station"] = st.name
    if not (line or station or mode):
        n = sum(1 for a in found if a.mode == "bus")
        found = [a for a in found if a.mode != "bus"]
        result["bus_alerts"] = f"{n} bus alerts aren't listed: pass a route as line, or mode='bus'."
    rows = [a.to_dict() for a in found]
    if line or station:
        own = [(a, d) for a, d in zip(found, rows) if not a.general and (not station or a.stations)]
        for a, d in own[:3]:  # the newest; each is a page to read
            if text := alerts.details(a):
                d["details"] = text
    result |= {"count": len(rows), "alerts": rows[:60]}
    if not rows:
        result["note"] = "No current alerts for that."
    elif any("details" not in d and "train" not in d for d in rows):
        result["note"] = "For an alert's full text, pass its id as alert_id."
    return result


async def find_bus_stop(query: str, route: Route = None) -> dict:
    """Look up NJ Transit bus stops: a corner in either order ("Broad and Market, Newark"), a
    street, a terminal, or the number on the sign. Each result is a corner or terminal, with
    its separate stops, which side of the street each is on, and their routes."""
    return await _run(buses.find_stop, query, route)


async def bus_schedule(
    from_stop: Stop,
    to_stop: Annotated[str | None, Field(description="Where to get off, named like from_stop, or a town (\"Paterson\"). Leave out to list every bus from from_stop.")] = None,
    date: Day = "today", depart_after: After = None, depart_before: Before = None, route: Route = None,
    max_results: int = 15,
) -> dict:
    """Direct buses from one stop or town to another on a given day, from the published timetable; or,
    without to_stop, every bus leaving from_stop, with by_route counting them.

    This has no live times. For "the next bus", use bus_departures with toward: a late bus may
    still be coming. route also picks the right stop when a name is ambiguous. If no bus runs in the window,
    next_trip or later_service says when one does. Without a direct bus, it lists the routes at
    each end: it doesn't plan changes.
    """
    return await _run(buses.schedule, from_stop, to_stop, date, depart_after, depart_before, route, max_results)


async def bus_departures(
    stop: Stop, route: Route = None, count: int = 10,
    toward: Annotated[str | None, Field(description='Where the rider gets off: a town, terminal or corner. If they only name a direction ("toward Newark"), pass that; but if they also say where they get off ("toward Ridgewood, I live in Hackensack"), pass the place they get off.')] = None,
) -> dict:
    """The next buses from a stop or terminal, live where NJ Transit reports them: expected
    times, gates (at Port Authority) and how full the bus is. status "scheduled" is the
    timetable's time; live_note says when there's no live data at all.

    With toward, each bus says whether it goes there (goes_there, with its arrival), and ones
    that head that way without reaching it are kept and say where they stop short. Without it,
    nothing says which buses reach the rider's place: branches of one route often differ.
    """
    return await _run(buses.departures, stop, route, count, toward)


async def bus_vehicles(route: str) -> dict:
    """Where the buses on a route are right now, where each is going (sign, toward), and the stop
    it's near. not_on_a_trip_yet has buses that haven't begun their next trip: they aren't
    heading there yet. Needs live data."""
    return await _run(buses.vehicles, route)


async def find_place(query: str) -> dict:
    """Find a landmark, address, neighborhood or town where NJ Transit runs ("Prudential
    Center", "Rutgers Camden", "Montclair"), with coordinates, plus stations and stops named
    like it. Then use stops_near, stops_on_street or transit_in_area."""
    return await _run(place_tools.find_place, query)


async def stops_near(
    lat: float | None = None, lon: float | None = None,
    place: Annotated[str | None, Field(description="A landmark or address to look up, instead of lat and lon.")] = None,
    radius_m: int = 500, modes: list[Mode] | None = None, limit: int = 12,
) -> dict:
    """Train, light rail and bus stops within walking distance of a point, nearest first, with
    walking minutes; each bus route's closest stop; and the nearest station even if it's
    farther. mode "train" includes light rail."""
    return await _run(place_tools.stops_near, lat, lon, place, radius_m, modes, limit)


async def stops_on_street(
    street: str, town: Annotated[str | None, Field(description="Only in this town. Most street names are in several.")] = None,
    place: str | None = None, lat: float | None = None, lon: float | None = None, radius_m: int = 1500, limit: int = 40,
) -> dict:
    """Bus stops along a street in order, by cross street: "Bergenline Ave" in "Union City".
    With place or lat and lon, only stops within radius_m of there."""
    return await _run(place_tools.stops_on_street, street, town, place, lat, lon, radius_m, limit)


async def transit_in_area(place: str, modes: list[Mode] | None = None) -> dict:
    """What serves a town or neighborhood: the train and light rail stations in it, and its bus
    routes with how many stops each has there."""
    return await _run(place_tools.transit_in_area, place, modes)


TOOLS = [train_schedule, next_trains, station_departures, train_status, find_station, bus_schedule, bus_departures,
         bus_vehicles, find_bus_stop, service_alerts, find_place, stops_near, stops_on_street, transit_in_area]


def register(server: MCPServer, prefix: str = "") -> None:
    """Add these tools to a server. A server for several agencies gives each a prefix."""
    for fn in TOOLS:
        server.add_tool(fn, name=prefix + fn.__name__, annotations=READ_ONLY)


mcp = MCPServer(name="unofficial-njtransit", title="Unofficial NJ Transit: trains, light rail and buses",
                description="Unofficial. NJ Transit timetables, live status and advisories for trains, light rail and buses.",
                instructions=INSTRUCTIONS, version="0.1.0")
register(mcp)


def _prepare_advisories() -> None:
    try:
        trains.Overlay(FEEDS.get("rail"), use_live=False)
    except Exception:
        log.exception("Advisories couldn't be read ahead; they'll be read when asked for")


def _prepare_holidays() -> None:
    try:
        holidays.prepare(FEEDS.get("bus"))
    except Exception:
        log.exception("Coming holidays' timetables couldn't be prepared; they'll be read when asked for")


def main() -> None:
    p = argparse.ArgumentParser(description="NJ Transit MCP server")
    p.add_argument("--transport", choices=["stdio", "http"], default=os.environ.get("MCP_TRANSPORT", "stdio"))
    p.add_argument("--host", default=os.environ.get("HOST", "0.0.0.0"))
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    p.add_argument("--refresh-feeds", action="store_true",
                   help="download the newest timetables into the cache and exit (for a scheduled job)")
    args = p.parse_args()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    if args.refresh_feeds:
        for kind in FEEDS.sources:
            FEEDS.refresh(kind)
            log.info("%s timetable: %s", kind, FEEDS.get(kind).summary())
        holidays.prepare(FEEDS.get("bus"), wait=600)
        return
    # Load (and if needed download) the timetables now, so the first question is fast.
    for kind in FEEDS.sources:
        try:
            log.info("%s timetable: %s", kind, FEEDS.get(kind).summary())
        except RuntimeError as e:
            log.warning("%s", e)
    threading.Thread(target=_prepare_advisories, daemon=True).start()
    threading.Thread(target=_prepare_holidays, daemon=True).start()
    if args.transport == "stdio":
        anyio.run(mcp.run_stdio_async)
    else:
        anyio.run(lambda: mcp.run_streamable_http_async(host=args.host, port=args.port, streamable_http_path="/mcp",
                                                        stateless_http=True))


if __name__ == "__main__":
    main()
