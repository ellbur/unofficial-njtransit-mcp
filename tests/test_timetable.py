"""Names, trips and dates, from the timetable alone."""

from datetime import date

import pytest

from conftest import BUS, RAIL
from njtransit_mcp import buses, trains
from njtransit_mcp.feeds import bus_stop_name, resolve_lines, title, town_at
from transit_core import geocode, when
from transit_core.gtfs import AmbiguousStation, StationNotFound
from transit_core.names import normalize


@pytest.mark.parametrize("query, name", [
    ("NYP", "New York Penn Station"), ("new york", "New York Penn Station"), ("Newark Penn", "Newark Penn Station"),
    ("Princeton Jct", "Princeton Junction"), ("princeton", "Princeton"), ("Secaucus", "Secaucus Junction"),
    ("trenton", "Trenton Transit Center"), ("95127", "Rahway"), ("Rahwey", "Rahway"),
])
def test_station_names(query, name):
    assert RAIL.resolve(query).name == name


def test_ambiguous_and_unknown_stations():
    with pytest.raises(AmbiguousStation) as e:
        RAIL.resolve("Penn Station")
    assert "Newark Penn Station" in e.value.candidates
    with pytest.raises(StationNotFound):
        RAIL.resolve("Poughkeepsie")


def test_stops_that_are_one_station():
    assert len(RAIL.resolve("Secaucus").members) == 1 + ("37174" in RAIL.station_of and "38187" in RAIL.station_of)
    assert RAIL.resolve("Newark Penn").lines == {"NEC", "NJCL", "RARV", "NLR"}


def test_names_in_capitals():
    assert title("MCBRIDE AVE AT 7TH ST") == "McBride Ave at 7th St"
    assert title("US-1 & 9 AT RT-46") == "US-1 & 9 at RT-46"
    assert bus_stop_name("MAIN ST 200'N OF WARD ST#") == "Main St, 200 ft north of Ward St"


def test_lines():
    assert resolve_lines("Morris & Essex") == ["MNE", "MNEG"]
    assert resolve_lines("the NEC") == ["NEC"]
    assert resolve_lines("River Line") == ["RVLN"]
    with pytest.raises(ValueError):
        resolve_lines("Paoli")


def test_towns():
    assert town_at(40.9180, -74.1700) == "Paterson"
    assert town_at(40.7566, -73.9911) == "New York NY"
    assert town_at(35.0, -74.0) == ""


def test_train_numbers_lose_their_zeros():
    assert RAIL.train("88", date(2026, 12, 28)).line == "NEC"
    assert {t.train for t in RAIL.trips if t.line == "NLR"} == {""}


def test_direct_trip():
    r = trains.schedule("NYP", "Trenton", "monday", "8am", None, None, 10)
    assert [t["train"] for t in r["trips"]] == ["3833", "3835"]
    assert r["trips"][0]["summary"] == ("Northeast Corridor train 3833 (final stop Trenton Transit Center) leaves New York "
                                        "Penn Station at 8:10 AM, arrives at Trenton Transit Center at 9:28 AM.")
    assert r["schedule_source"]["valid_until"] == "2027-01-04"


def test_trip_with_a_change():
    r = trains.schedule("NYP", "Raritan", "monday", "8am", None, None, 10)
    first = r["trips"][0]
    assert first["changes"] == [{"at": "Newark Penn Station", "wait_min": 12}]
    assert [g["train"] for g in first["legs"]] == ["3833", "5123"]
    # The 8:43 arrival at Newark can't make the 8:40, but does the 9:10; the 8:40 train does too, later.
    assert [g["train"] for g in r["trips"][1]["legs"]] == ["3835", "5125"]


def test_two_changes_and_light_rail():
    r = trains.schedule("Raritan", "Princeton", "monday", None, None, None, 5)
    assert r["trips"] == [] and "note" in r
    r = trains.schedule("NYP", "Grove Street", "monday", "7am", None, None, 5)
    assert r["trips"][-1]["legs"][-1]["line"] == "Newark Light Rail"
    assert "train" not in r["trips"][-1]["legs"][-1]


def test_arrive_by():
    r = trains.schedule("NYP", "Trenton", "monday", "7am", None, "9:30am", 1)
    assert [t["train"] for t in r["trips"]] == ["3833"]
    assert r["earlier_available"] == 2


def test_no_service_says_when_there_is():
    r = trains.schedule("NYP", "Trenton", "2027-01-02", None, None, None, 5)
    assert r["trips"] == []
    assert r["next_trip"]["date"] == "2027-01-04"
    assert "warning" not in r
    assert "outside" in trains.schedule("NYP", "Trenton", "2027-03-01", None, None, None, 5)["warning"]


def test_errors_carry_candidates():
    assert trains.schedule("Penn Station", "Trenton", "today", None, None, None, 5)["candidates"]
    assert "error" in trains.schedule("NYP", "Trenton", "blursday", None, None, None, 5)


def test_bus_corners_and_towns():
    assert BUS.resolve_stop("Broadway and Main, Paterson").stop_id == "27328"
    assert BUS.resolve_stop("stop 27329").name == "Main St at Broadway, Paterson"
    with pytest.raises(AmbiguousStation):
        BUS.resolve_stop("Main St at Broadway")
    assert BUS.resolve_stop("Main St at Broadway", "165").town == "Hackensack"
    assert BUS.resolve_stop("PABT").stop_id == "26229"


def test_bus_routes_and_branches():
    assert BUS.resolve_route("route 161") == ("161", None)
    assert BUS.resolve_route("the 161p") == ("161", "161P")
    r = buses.schedule("PABT", "Main St at Broadway, Paterson", "monday", "8am", None, None, 10)
    assert [t["route"] for t in r["trips"]] == ["161", "161", "161P"]
    assert r["trips"][0]["toward"] == "Paterson"
    assert r["trips"][1]["fare_note"] == "exact fare only"  # the sign says "-Exac"
    assert len(buses.schedule("PABT", "stop 27328", "monday", "8am", None, "161P", 10)["trips"]) == 1


def test_bus_without_service():
    r = buses.schedule("PABT", None, "2026-12-26", None, None, "165", 5)
    assert r["departures"] == [] and r["later_service"][0]["next_bus"] == "Mon Dec 28, 8:15 AM"
    r = buses.schedule("stop 12100", "stop 27328", "monday", None, None, None, 5)
    assert "directly" in r["note"]
    r = buses.schedule("stop 27328", "PABT", "2026-12-26", None, None, None, 5)
    assert r["next_trip"]["date"] == "2026-12-28"


def test_dates():
    today = date(2026, 12, 28)
    assert when.parse_date("friday", today) == date(2027, 1, 1)
    assert when.parse_date("next monday", today) == date(2027, 1, 4)
    assert when.parse_date("jan 4", today) == date(2027, 1, 4)


def test_tight_change_says_what_happens_if_missed():
    # Trenton to Princeton: 8:05 arrives at Princeton Junction at 8:18, before any shuttle.
    r = trains.schedule("NYP", "Princeton", "monday", "8am", None, None, 1)
    c = r["trips"][0]["changes"][0]
    assert c == {"at": "Princeton Junction", "wait_min": 7}
    r = trains.schedule("Newark Penn", "Grove Street", "monday", "8am", None, None, 1)
    assert "legs" not in r["trips"][0]
    r = trains.schedule("Secaucus", "Grove Street", "monday", "7am", None, None, 1)
    c = r["trips"][0]["changes"][0]
    assert c["wait_min"] == 9 and "tight" not in c


def test_line_given_as_a_station():
    assert "is a line" in trains.schedule("Newark Light Rail", "Trenton", "monday", None, None, None, 1)["error"]


def test_station_without_trains_that_day():
    r = trains.schedule("NYP", "Princeton", "2027-01-02", None, None, None, 1)
    assert "No trains stop at New York Penn Station" in r["note"] or "No trains stop at Princeton" in r["note"]


def test_a_town_as_the_destination():
    r = buses.schedule("PABT", "Paterson", "monday", "9am", "10am", None, 5)
    assert r["to"] == "Paterson" and r["trips"][0]["get_off_at"].endswith(", Paterson")


def test_route_that_does_not_stop_there():
    r = buses.schedule("PABT", "Main St at Broadway, Paterson", "monday", None, None, "165", 5)
    assert r["error"].startswith("Route 165 doesn't stop at Main St at Broadway, Paterson. Routes that do: 161")
    assert "has the number 99999" in buses.departures("99999", None, 3)["error"]


def test_buses_that_stop_nearby():
    here, there = BUS.resolve_stop("PABT"), BUS.resolve_stop("stop 27328")
    far = BUS.corners[next(i for i, c in enumerate(BUS.corners) if c not in (here, there))]
    near = BUS.rides_near(here, far, *when.window(when.now().date(), None, None), 10_000_000)
    assert near and all(BUS.st_stop[r.alight] not in far.stops for _, r in near)


def test_names_riders_use():
    assert normalize("John F. Kennedy Boulevard") == normalize("JFK Blvd") == normalize("Kennedy Blvd")


def test_a_place_in_another_state():
    road = geocode._place({"lat": "40.9", "lon": "-73.8", "name": "Boston Road", "display_name": "Boston Road, New York, United States"})
    assert geocode.in_named_state("Boston, MA", [road]) == []
    assert geocode.in_named_state("Boston Road, NY", [road]) == geocode.in_named_state("Boston Road, Bronx", [road]) == [road]
