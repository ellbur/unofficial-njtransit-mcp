"""Live data and alerts laid over the timetable, against a stand-in for NJ Transit's APIs."""

import re
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest
from conftest import BUS, NOW, board_item, clock, stop_row
from njtransit_mcp import alerts, buses, holidays, live, server, trains
from transit_core import when
from transit_core.cache import LiveDataError

CANCELLED = ("NEC train #3833, the 8:10 AM departure from PSNY, scheduled to arrive into Trenton at 9:28 AM is cancelled "
             "due to engineer availability.")


def test_without_a_login():
    r = trains.next_trains("NYP", "Trenton", 5)
    assert "no NJ Transit developer login" in r["live_note"]
    assert r["source"] == "published timetable"
    # The 7:55 left five minutes ago; the 7:45 is past mentioning.
    assert [(t["train"], t.get("likely_departed")) for t in r["trips"]] == [("3829", True), ("3833", None), ("3835", None)]


def test_delay_track_and_expected_arrival(njt):
    njt.boards["NY"] = [board_item("3833", "8:10", late=12, track="7", stops=[
        stop_row("NY", "New York", "8:22", "8:10"), stop_row("TR", "Trenton", "9:37", "9:28")]), board_item("3835", "8:40")]
    t = trains.next_trains("NYP", "Trenton", 2)["trips"]
    t = {x["train"]: x for x in t}
    assert t["3833"]["status"] == "12 min late" and t["3833"]["track"] == "7"
    assert t["3833"]["expected_depart"] == "8:22 AM" and t["3833"]["expected_arrive"] == "9:37 AM"
    assert t["3835"]["status"] == "no delay reported yet" and "expected_depart" not in t["3835"]


def test_late_train_missing_from_the_board_is_kept(njt):
    njt.boards["NY"] = [board_item("3833", "8:10"), board_item("3835", "8:40")]
    njt.stop_lists["3831"] = [stop_row("NY", "New York", "8:05", "7:45", status="Late")]
    njt.stop_lists["3829"] = [stop_row("NY", "New York", "7:55", "7:55", departed=True)]
    r = trains.next_trains("NYP", "Trenton", 5)
    by = {t["train"]: t for t in r["trips"]}
    assert by["3831"]["on_live_board"] is False and by["3831"]["expected_depart"] == "8:05 AM"
    assert by["3829"]["likely_departed"]
    assert "board_note" in r


def test_cancelled_on_the_board(njt):
    njt.boards["NY"] = [board_item("3833", "8:10", status="CANCELLED"), board_item("3835", "8:40")]
    r = trains.next_trains("NYP", "Raritan", 3)
    # The trip through the cancelled train is planned another way.
    assert all("3833" not in [g["train"] for g in t["legs"]] for t in r["trips"] if "legs" in t)
    r = trains.next_trains("NYP", "Trenton", 1)
    assert [(t["train"], t.get("cancelled")) for t in r["trips"] if not t.get("likely_departed")] == [("3833", True), ("3835", None)]


def test_cancelled_by_an_alert_without_a_login(advisories):
    advisories("rail", [(CANCELLED, "Dec 28, 2026 06:30:00 AM", "x")])
    r = trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)
    assert [(t["train"], t.get("cancelled")) for t in r["trips"]] == [("3833", True), ("3835", None)]
    assert "CANCELLED" in r["trips"][0]["summary"]
    r = trains.next_trains("NYP", "Raritan", 3)
    assert r["other_cancelled_trains"] and "3833" not in str(r["trips"])
    # Tomorrow's 3833 isn't cancelled.
    assert not trains.schedule("NYP", "Trenton", "tomorrow", "8am", None, None, 1)["trips"][0].get("cancelled")


def test_connection_at_risk(njt):
    def trip(late, arrives):
        live.rail.cache.clear()
        njt.boards["NY"] = [board_item("3833", "8:10", late=late, stops=[stop_row("NP", "Newark Penn", arrives, "8:28")])]
        njt.boards["NP"] = [board_item("5123", "8:40", dest="Raritan", line="Raritan Valley")]
        return trains.next_trains("NYP", "Raritan", 1)["trips"][0]

    t = trip(11, "8:39")
    assert t["changes"][0]["connection_at_risk"] and "may be missed" in t["summary"]
    t = trip(15, "8:43")
    assert t["changes"][0]["connection_missed"] and "will probably be missed" in t["summary"]
    assert t["legs"][0]["expected_arrive"] == "8:43 AM"
    if "if_missed" in t["changes"][0]:  # never a train that leaves before the rider gets there
        assert not re.search(r"leaves .* at 8:4[0-4] AM", t["changes"][0]["if_missed"])


def test_worse_delay_further_on(njt):
    njt.boards["NY"] = [board_item("3833", "8:10", late=4, stops=[
        stop_row("NY", "New York", "8:14", "8:10"), stop_row("TR", "Trenton", "9:48", "9:28")])]
    t = next(t for t in trains.next_trains("NYP", "Trenton", 1)["trips"] if t["train"] == "3833")
    assert t["status"] == "4 min late, and expected about 20 min late at Trenton Transit Center"


def test_the_trip_that_arrives_first(njt):
    njt.boards["NY"] = [board_item("3833", "8:10", stops=[stop_row("TR", "Trenton", "10:30", "9:28")]), board_item("3835", "8:40")]
    first = trains.next_trains("NYP", "Trenton", 2)["arrives_first"]
    assert "train 3835" in first and "The first to leave, the 8:10 AM, arrives at 10:30 AM" in first
    live.rail.cache.clear()
    njt.boards["NY"] = [board_item("3833", "8:10"), board_item("3835", "8:40")]
    assert "arrives_first" not in trains.next_trains("NYP", "Trenton", 2)  # the first to leave is the first there

    def trip(n, arrive, **k):
        t = NOW.replace(hour=9, minute=arrive)
        return (SimpleNamespace(legs=[None] * n), [{"_expected_arrive": t}]), {"summary": f"{n} legs.", "depart": "8:30 AM"} | k

    def said(*trips):
        return trains._arrives_first(*zip(*trips)).get("arrives_first")

    assert said(trip(2, 3), trip(1, 16)) == ("Of these trips, this one arrives first, at 9:03 AM: 2 legs. "
                                             "The next direct train, the 8:30 AM, arrives at 9:16 AM, 13 min later.")
    assert said(trip(2, 13), trip(1, 16)) is None  # hardly sooner
    assert said(trip(2, 3), trip(2, 16)) is None  # no direct train to prefer it to
    assert said(trip(2, 3, changes=[{"connection_missed": True}]), trip(1, 16)) is None
    assert said(trip(1, 3, cancelled=True), trip(2, 10), trip(1, 16)).startswith("Of these trips, this one arrives first, at 9:10")
    assert said(trip(2, 3, legs=[{"times_differ": True}]), trip(1, 16)) is None


def test_cancelled_only_past_the_riders_station(njt, advisories):
    advisories("rail", [(CANCELLED.replace("is cancelled", "will be cancelled at Newark Penn Station"), "Dec 28, 2026 06:30:00 AM", "x")])
    njt.boards["NY"] = [board_item("3833", "8:10", late=3), board_item("3835", "8:40")]

    def train(to):
        return next(t for t in trains.next_trains("NYP", to, 2)["trips"] if t.get("train") == "3833")

    t = train("Newark Penn")
    assert t["alert_effect"] == ("The alert cuts this train only past Newark Penn Station: the trip from New York Penn Station "
                                 "to Newark Penn Station is NOT affected.")
    assert t["alert_effect"] in t["summary"] and "3 min late" in t["summary"] and not t.get("cancelled")
    t = train("Trenton")
    assert t["cancelled"] and "alert_effect" not in t
    live.rail.cache.clear()
    njt.boards["NY"][0]["STATUS"] = "CANCELLED"  # the board is newer than the alert
    assert "alert_effect" not in train("Newark Penn")


def test_train_leaving_this_minute(monkeypatch):
    for seconds in (0, 0.5, 40):
        monkeypatch.setattr(when, "now", lambda: NOW.replace(hour=8, minute=10) + timedelta(seconds=seconds))
        assert "3833" in [t["train"] for t in trains.next_trains("NYP", "Trenton", 2)["trips"]]


def test_after_midnight_means_tonight():
    r = trains.schedule("NYP", "Trenton", "today", "12:15 AM", None, None, 3)  # asked at 8 AM
    assert r["date"] == "2026-12-29" and "coming night" in r["date_note"]
    assert buses.schedule("PABT", None, None, "12:15 AM", None, None, 3)["date"] == "2026-12-29"
    r = trains.schedule("NYP", "Trenton", "today", "6 AM", None, None, 3)
    assert r["date"] == "2026-12-28" and "date_note" not in r


def test_board_marks_amtrak_and_skips_empty_trains(njt):
    njt.boards["NY"] = [board_item("A86", "8:12", dest="Boston", line="REGIONAL"), board_item("X100", "8:13"),
                        board_item("3833", "8:10"), board_item("3999", "8:20", late=3)]
    rows = trains.departures("NYP", 10, None, None)["departures"]
    by = {r.get("train"): r for r in rows}
    assert by["A86"]["operator"] == "Amtrak" and "X100" not in by
    assert "Extra" in by["3999"]["summary"]
    assert {r["line"] for r in trains.departures("Newark Penn", 10, "Raritan", None)["departures"]} == {"Raritan Valley Line"}
    assert {r["train"] for r in trains.departures("NYP", 10, None, "Long Branch")["departures"]} == {"3235"}


def test_train_status(njt, advisories):
    njt.stop_lists["3831"] = [stop_row("NY", "New York", "7:47", "7:45", departed=True), stop_row("NP", "Newark Penn", "8:09", "8:03")]
    njt.vehicles = [{"ID": "3831", "SEC_LATE": "360", "NEXT_STOP": "Newark Penn", "LAST_MODIFIED": clock("7:59"),
                     "LATITUDE": "40.7", "LONGITUDE": "-74.1"}]
    r = trains.train_status("train 3831")
    assert r["status"] == "6 min late" and r["stops_source"] == "live" and r["stops"][0]["departed"]
    assert "next runs" not in trains.train_status("9999")["note"]


def test_login_is_saved_renewed_and_not_repeated(njt):
    live.rail.call("getVehicleData")
    live.rail.cache.clear()
    live.rail.call("getVehicleData")
    assert njt.count("getToken") == 1
    assert live.rail.token_file.stat().st_mode & 0o777 == 0o600
    njt.good_token = "t2"  # the old one is refused: log in again, once
    live.rail.cache.clear()
    live.rail.call("getVehicleData")
    assert njt.count("getToken") == 2


def test_login_in_files_of_its_own(tmp_path):
    (tmp_path / "user").write_text("someone\n")
    (tmp_path / "password").write_text("se=cret\n")
    live.CREDENTIALS.write_text(f"NJTRANSIT_USERNAME_FILE={tmp_path}/user\nNJTRANSIT_PASSWORD_FILE={tmp_path}/password\n")
    assert live.credentials() == ("someone", "se=cret")
    (tmp_path / "password").unlink()
    assert live.credentials() is None


def test_refused_login_stops_before_the_daily_limit(njt):
    njt.refuse_login = True
    for _ in range(12):
        r = trains.next_trains("NYP", "Trenton", 1)
        assert "refus" in r["live_note"] and "secret" not in str(r) and "someone" not in str(r)
    assert njt.count("getToken") == live.MAX_LOGINS_PER_DAY


def test_daily_limit(njt, monkeypatch):
    monkeypatch.setattr(live.QUOTA, "each", {"train": 3})
    for _ in range(3):
        live.rail.cache.clear()
        r = trains.next_trains("NYP", "Trenton", 1)
    assert len(njt.calls) == 3 and live.QUOTA.used() == {"train": 3}  # the login counts
    assert "daily limit" in r["live_note"] and r["trips"]  # still has the timetable
    live.bus.call("getVehicleLocations")  # buses have what's left of the total
    monkeypatch.setattr(live.QUOTA, "total", 5)
    live.bus.cache.clear()
    with pytest.raises(LiveDataError, match="daily limit"):
        live.bus.call("getVehicleLocations")
    assert len(njt.calls) == 5


def test_old_data_is_better_than_none_and_says_its_age(njt, monkeypatch):
    clock = [0]
    monkeypatch.setattr(time, "monotonic", lambda: 1e6 + clock[0])
    monkeypatch.setattr(when, "now", lambda: NOW + timedelta(seconds=clock[0]))
    njt.boards["NY"] = [board_item("3833", "8:10", late=12, status="in 22 Min"), board_item("3835", "8:40")]
    njt.bus_boards["26229"] = [bus_entry("161 PATERSON", "08:14", "08:10:00", "in 14 mins")]
    r = trains.next_trains("NYP", "Trenton", 2)
    assert "live_data_age" not in r and "in 22 Min" in str(r)
    buses.departures("PABT", None, 10)
    monkeypatch.setattr(live.QUOTA, "total", 1)  # used up
    clock[0] = 300
    r = trains.next_trains("NYP", "Trenton", 2)
    assert "from 8:00 AM, 5 minutes ago" in r["live_data_age"] and "live_note" not in r
    assert "12 min late" in str(r) and "in 22 Min" not in str(r)
    r = buses.departures("PABT", None, 10)
    assert next(d for d in r["departures"] if d["route"] == "161")["expected"] == "8:14 AM" and "live_data_age" in r
    clock[0] = 700
    r = trains.next_trains("NYP", "Trenton", 2)
    assert "daily limit" in r["live_note"] and "live_data_age" not in r


def bus_entry(header, expected, sched, status=None, vehicle="5", **k):
    """As the real API answers: "EMPTY" is a field with nothing in it."""
    return {"public_route": re.match(r"\d+", header).group(0), "header": header, "departuretime": f"{expected} AM",
            "departurestatus": status or f"{expected} AM", "lanegate": k.get("gate", "EMPTY"), "vehicle_id": vehicle,
            "passload": k.get("load", "HALF_EMPTY"), "remarks": "EMPTY", "sched_dep_time": f"12/28/2026 {sched} AM",
            "timing_point_id": "EMPTY", "message": None}


def test_live_buses(njt):
    njt.bus_boards["26229"] = [bus_entry("161 PATERSON", "08:14", "08:10:00", "in 14 mins", gate="311_2"),
                               bus_entry("190 NWRK PENN STA", "08:03", "08:03:00", "in 3 mins", gate="Market_EB"),
                               bus_entry("199T PATERSON", "09:00", "09:00:00", vehicle="EMPTY", load="no data")]
    r = buses.departures("PABT", None, 10)
    by = {d["route"]: d for d in reversed(r["departures"])}
    assert by["161"]["status"] == "4 min late" and by["161"]["gate"] == "311" and by["161"]["crowding"] == "not full"
    assert by["161"]["vehicle"] == "5"
    assert "not on the live board" in by["165"]["status"]  # the board reaches 9:00
    assert by["190"]["status"] == "on the live board; not in the timetable" and "gate" not in by["190"]
    assert by["190"]["toward"] == "Newark Penn Station"
    assert "not tracked yet" in by["199T"]["status"] and "vehicle" not in by["199T"] and "crowding" not in by["199T"]
    assert "EMPTY" not in str(r)


def test_a_bus_nobody_tracks_is_only_scheduled(njt):
    njt.bus_boards["26229"] = [bus_entry("161 PATERSON", "08:10", "08:10:00", "in 10 mins", vehicle="EMPTY", load="N/A", gate="B_3")]
    d = next(d for d in buses.departures("PABT", None, 10)["departures"] if d["route"] == "161")
    assert d["status"] == "scheduled" and "expected" not in d and d["gate"] == "B-3"


def test_a_bus_waiting_at_its_first_stop_is_not_early(njt):
    njt.bus_boards["26229"] = [bus_entry("161 PATERSON", "08:01", "08:10:00", "in 1 mins")]
    d = next(d for d in buses.departures("PABT", None, 10)["departures"] if d["route"] == "161")
    assert d["status"] == "on time" and d["expected"] == "8:10 AM"
    live.bus.cache.clear()  # it's there, so it's off the board, which has later ones
    njt.bus_boards["26229"] = [bus_entry("199 PATERSON", "09:00", "09:00:00")]
    d = next(d for d in buses.departures("PABT", None, 10)["departures"] if d["route"] == "161")
    assert "waiting here already" in d["status"]


def test_a_bus_at_two_stops_of_a_terminal_is_listed_once():
    c = BUS.resolve_stop("PABT")
    deps = BUS.departures(c, NOW, NOW + timedelta(hours=2))
    dt, ti, p = deps[0]
    other = next(q for q in range(len(BUS.st_stop)) if BUS.st_stop[q] != BUS.st_stop[p])
    twice = [(dt, ti, p), (dt + timedelta(minutes=3), ti, other)]
    assert buses._once(BUS, twice) == twice[1:]
    assert buses._once(BUS, twice, BUS.st_stop[p]) == twice[:1]


def test_live_bus_around_midnight(njt):
    e = bus_entry("161 PATERSON", "12:04", "08:10:00") | {"sched_dep_time": "12/28/2026 11:58:00 PM"}
    njt.bus_boards["26229"] = [e]
    b = live.bus_board("26229")[0][0]
    assert b.expected - b.scheduled == timedelta(minutes=6)


def test_bus_vehicles(njt):
    v = {"VehicleLat": "40.918", "VehicleLong": "-74.17", "VehicleID": "7", "VehicleRoute": "161", "VehicleDestination": "",
         "VehiclePassengerLoad": "HALF_EMPTY", "VehicleScheduledDeparture": "12/28/2026 7:10:00 AM"}
    njt.vehicles = [v, dict(v), {"VehicleLat": "40.9", "VehicleLong": "-74.1", "VehicleRoute": "165", "VehicleID": "8"}]
    r = buses.vehicles("161")
    assert len(r["vehicles"]) == 1 and r["vehicles"][0]["near"].endswith("Paterson") and "toward" not in r["vehicles"][0]
    assert "doesn't say where" in r["note"]


def test_where_a_bus_is_going(njt):
    def stops(*calls):
        return [{"StopID": s, "SchedDepTime": f"12/28/2026 {t}:00 AM"} for s, t in calls]

    def bus(n):
        return {"VehicleLat": "40.918", "VehicleLong": "-74.17", "VehicleID": n, "VehicleRoute": "161", "VehicleInternalTripNumber": n}

    # Nearly at the same place: one arriving, one yet to leave, and one on a trip the timetable doesn't have.
    njt.bus_trips = {"1": stops(("26229", "9:10"), ("27340", "9:50"), ("27328", "9:55")),
                     "2": stops(("27329", "8:20"), ("26229", "9:05")), "3": stops(("27329", "7:00"), ("26229", "7:45"))}
    njt.vehicles = [bus(n) for n in ("1", "2", "3", "4")]
    r = buses.vehicles("161")
    got = {v["vehicle"]: v for v in r["vehicles"]}
    waiting, other = r["not_on_a_trip_yet"]  # it isn't heading to Paterson, though that's its next trip
    assert waiting["sign"] == "161P" and waiting["next_trip_toward"].startswith("Paterson") and waiting["next_trip_starts"] == "9:10 AM"
    assert "1" not in got and "toward" not in waiting and waiting["next_trip_from"].startswith("Port Authority")
    assert other["next_trip_toward"] == "New York"
    assert "sign" not in got["3"] and got["3"]["toward"].startswith("Port Authority")
    assert "toward" not in got["4"] and "doesn't say where" in r["note"]
    n = njt.count("getTripStops")
    assert buses.vehicles("161")["vehicles"] == r["vehicles"] and njt.count("getTripStops") == n  # kept


def test_alerts_are_matched_and_deduplicated(advisories):
    advisories("rail", [("Newark Broad Street Station: Elevator Out of Service", "Dec 20, 2026 01:00:00 PM", "x"),
                        ("Raritan Valley Line: Trains Delayed", "Dec 11, 2026 01:00:00 PM", "x"),
                        (CANCELLED, "Dec 26, 2026 06:30:00 AM", "x"),
                        ("NJ TRANSIT Rail Service for the Holidays", "Dec 15, 2026 01:00:00 PM", "x")])
    advisories("bus", [("Bus Detour for Route Nos. 161 &amp; 165", "Dec 23, 2026 02:52:57 PM", "BUS 161 - Dec 23")])
    found, note = alerts.current()
    assert note is None
    assert not [a for a in found if a.train]  # two days old
    assert [a.routes for a in found if a.mode == "bus"] == [{"161"}]
    r = trains.schedule("Newark Penn", "Raritan", "monday", None, None, None, 1)
    assert [a["headline"][:14] for a in r["service_alerts"]] == ["NJ TRANSIT Rai", "Raritan Valley"]
    assert "special_service" not in r
    assert server._service_alerts("161", None, None, None)["count"] == 1
    assert server._service_alerts(None, "Newark Broad", None, None)["alerts"][0]["stations"] == ["Newark Broad Street"]


def test_alerts_that_cannot_be_read(monkeypatch):
    def down(url):
        raise live.LiveDataError("down")

    monkeypatch.setattr(alerts, "_get", down)
    r = trains.next_trains("NYP", "Trenton", 1)
    assert r["trips"] and "couldn't be read" in r["alerts_note"]


def test_after_midnight(monkeypatch):
    late = datetime(2026, 12, 29, 0, 30, tzinfo=when.TZ)
    monkeypatch.setattr(when, "now", lambda: late)
    r = trains.next_trains("NYP", "Trenton", 2)
    assert "next_trip" in r and r["next_trip"]["when"].startswith("Tue Dec 29, 7:45")
    assert NOW < late < NOW + timedelta(days=1)


NOTICE = """<article><p>Holiday Service</p><p>Rail:</p><p>Thursday, December 31:</p><p>Early trains.</p>
<p>After 6:30 PM, extra trains.</p><p>Bus:</p>
<p>Wednesday, December 30 through Thursday, December 31 (New Year's Eve): Most bus routes will operate on a Sunday schedule.</p>
<p>Friday, January 1: Most buses will operate on a Saturday schedule.</p></article>"""


def test_holiday_known_only_from_an_alert(advisories):
    advisories("all", [("NJ TRANSIT Holiday Service - Tuesday, December 29, 2026, to Friday, January 1, 2027", "Dec 15, 2026 01:00:00 PM", "x")])
    advisories.pages["/node/100"] = NOTICE.encode()
    r = buses.schedule("PABT", "stop 27328", "2026-12-30", None, None, None, 5)
    assert r["trips"] == [] and "Sunday schedule" in r["times_not_known"][0]["why"] and "times_not_known" in r["note"]
    r = buses.schedule("PABT", None, "2026-12-30", None, None, None, 5)
    assert r["departures"] == [] and "later_service" not in r and "No " not in r["note"]
    assert "times_not_known" not in buses.schedule("PABT", "stop 27328", "2026-12-29", None, None, None, 5)  # it says nothing of the 29th
    r = trains.schedule("NYP", "Trenton", "2026-12-31", None, None, None, 1)
    assert "Early trains. After 6:30 PM, extra trains." in r["special_service"] and "Sunday" not in r["special_service"]


GUIDE = """<a href="/eve"><b>New Year&#8217;s Eve</b> 12/31/26</a> <a href="/after">Day After 12/30/2026</a>
<a href="/old">Christmas Day 12/29/2026</a> <a href="https://elsewhere.example/">Trap 12/28/2026</a>"""
ROW = "<tr><td>{}</td><td>Somewhere</td><td>{}</td><td>{}</td></tr>"


def guide(advisories, eve, after="<h1>Day After 12/30/26</h1>All other NJT lines will run their regular Saturday service on 12/30/26."):
    advisories.pages |= {"/holiday-service-guide": GUIDE.encode(), "/eve": f"<h1>New Year's Eve 12/31/2026</h1><table>{eve}</table>".encode(),
                         "/after": after.encode(), "/old": b"<h1>Christmas Day 12/25/2025</h1>"}


def test_holiday_guide_changes_each_route(advisories):
    special_row = ROW.format("165", "Web Special", '<a href="https://content.njtransit.com/NYE165.pdf">x</a>')
    guide(advisories, ROW.format("161", "No Service", "") + special_row)  # not one ordinary schedule: not believed
    r = buses.schedule("PABT", None, "2026-12-31", None, None, None, 9)
    assert r["departures"] == [] and r["times_not_known"][0]["routes"] == "161, 165"
    alerts.cache.clear()
    BUS._service.clear()
    guide(advisories, ROW.format("161", "Weekday", "") + special_row)  # and the PDF can't be had
    r = buses.schedule("PABT", None, "2026-12-31", None, None, None, 9)
    assert {d["route"] for d in r["departures"]} == {"161", "161P"} and "weekday schedule on 161" in r["holiday_service"]
    assert [(x["routes"], x["see"]) for x in r["times_not_known"]] == [("165", "https://content.njtransit.com/NYE165.pdf")]


def test_holiday_with_another_days_schedule(advisories):
    guide(advisories, "")
    r = buses.schedule("PABT", None, "2026-12-30", None, None, None, 9)
    assert r["departures"] == [] and "a Saturday schedule on 161, 165" in r["holiday_service"]  # the made-up buses run on weekdays
    assert holidays.on(date(2026, 12, 29)) is None and holidays.on(date(2026, 12, 28)) is None
    assert BUS.runs_like(date(2026, 12, 30)) == {"161": date(2027, 1, 2), "165": date(2027, 1, 2)}
