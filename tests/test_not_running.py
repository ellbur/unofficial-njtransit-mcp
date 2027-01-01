"""Trips that advisories say won't run, marked in timetables."""

from datetime import date, datetime

import pytest
from conftest import BUS, RAIL
from njtransit_mcp import buses, not_running, trains
from njtransit_mcp.not_running import read_suspensions, read_trains
from transit_core import when

NEC = frozenset({"NEC"})
DAY = date(2026, 12, 28)


def read(text, headline="Northeast Corridor: Temporary Suspension"):
    return [(RAIL.stations[s.ends[0]].name, RAIL.stations[s.ends[1]].name, s.start.strftime("%m-%d %H:%M"), s.end.strftime("%m-%d %H:%M"))
            for s in read_suspensions(RAIL, "1", NEC, headline, text, DAY)]


def test_reading_suspensions():
    text = "Service will be suspended between Rahway Station and Trenton Transit Center from 9:30 AM until 11:00 AM."
    ends = ("Rahway", "Trenton Transit Center")
    # The day is in the headline, with the wrong year.
    assert read(text, "NEC: Monday, December 28, 2027") == [(*ends, "12-28 09:30", "12-28 11:00")]
    assert read("From 5:00 AM Saturday, January 9 until 3:00 AM Monday, January 11, crews will replace a bridge. During this time, "
                "there will be no train service between Rahway and Trenton Transit Center.") == [(*ends, "01-09 05:00", "01-11 03:00")]
    # Past midnight.
    assert read(text.replace("9:30 AM until 11:00 AM", "11:00 PM until 1:00 AM"), "NEC: December 28") == [(*ends, "12-28 23:00", "12-29 01:00")]


@pytest.mark.parametrize("text", [
    "Service will be suspended between Rahway and Trenton Transit Center from 9:30 AM until 11:00 AM.",  # no day
    "On December 28, service will be suspended between Rahway and Trenton Transit Center until further notice.",
    "Service will be suspended between Rahway and Trenton Transit Center nightly from 9:30 PM until 11:00 PM, December 28.",
    "On December 28, service will be suspended between Rahway and Camden from 9:30 AM until 11:00 AM.",  # not on the line
    "On December 28, delays are likely between Rahway and Trenton Transit Center from 9:30 AM until 11:00 AM.",
])
def test_wording_that_is_left_alone(text):
    assert read(text) == []


def test_reading_lists_of_trains():
    text = ("Effective immediately.\nOn weekdays, the following trains will not operate:\nTrain #1613 (4:02 PM departure from Hoboken)\n"
            "On weekends, the following trains will not operate:\nTrain #2121\nThe following trains will run late:\nTrain #2125")
    assert read_trains(text) == {"1613": "weekday", "2121": "weekend"}


def notice(advisories, headline, text):
    advisories("rail", [(headline, "Dec 27, 2026 01:00:00 PM", "x")])
    advisories.pages["/node/100"] = f"<article><p>{text}</p></article>".encode()


def test_suspended_trains_in_results(advisories):
    notice(advisories, "Northeast Corridor: Temporary Suspension on Monday, December 28, 2026",
           "Service will be suspended between Rahway and Trenton Transit Center from 9:00 AM until 9:40 AM. "
           "Shuttle buses will run between Rahway and Trenton Transit Center.")
    r = trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)
    by = {t["train"]: t for t in r["trips"]}
    assert by["3833"]["cancelled"] and "NOT RUNNING ALL THE WAY, only to Rahway" in by["3833"]["summary"] and "Shuttle buses" in by["3833"]["suspension"]
    assert "9 AM until 9:40 AM" in by["3833"]["summary"].replace(":00", "")
    # A rider who gets off before it isn't affected.
    r = trains.schedule("NYP", "Rahway", "today", "8am", None, None, 5)
    assert not any(t.get("cancelled") or "suspension" in t for t in r["trips"])
    # Nor is another day.
    assert not any(t.get("cancelled") for t in trains.schedule("NYP", "Trenton", "tomorrow", "8am", None, None, 5)["trips"])
    # On a station's board it leaves, but goes only so far.
    d = {x["train"]: x for x in trains.departures("NYP", 10, None, None)["departures"]}
    assert d["3833"]["runs_only_to"] == "Rahway" and not d["3833"].get("cancelled")
    # A change of trains isn't planned through it.
    r = trains.schedule("NYP", "Princeton", "today", "8am", None, None, 5)
    assert all(t.get("cancelled") for t in r["trips"] if "3833" in [g["train"] for g in t.get("legs", [])]) or not r["trips"]


def test_trains_in_a_notice(advisories):
    notice(advisories, "Northeast Corridor: Temporary Schedule", "On weekdays, the following trains will not operate:<br/>Train #3833<br/>")
    r = trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)
    assert [(t["train"], bool(t.get("cancelled"))) for t in r["trips"]] == [("3833", True), ("3835", False)]


def bus_off(advisories, text):
    advisories("bus", [(f"Bus route 161, the {text}, will not operate due to operator availability.", "Dec 28, 2026 07:30:00 AM", "BUS 161 - Dec 28")])
    r = buses.schedule("26229", "27328", "today", "8am", None, "161", 9)
    return [t["depart"] for t in r["trips"] if t.get("cancelled")]


def test_cancelled_bus(advisories):
    assert bus_off(advisories, "8:40 AM departure from Port Authority Bus Terminal to Paterson") == ["8:40 AM"]
    d = buses.departures("26229", "161", 9)["departures"]
    assert [(x["summary"][:10], x["depart"]) for x in d if x.get("cancelled")] == [("CANCELLED:", "8:40 AM")]
    assert bus_off(advisories, "8:55 AM arrival into Paterson") == ["8:10 AM"]
    assert bus_off(advisories, "8:41 AM departure from Port Authority Bus Terminal to Paterson") == []  # no such bus
    assert bus_off(advisories, "8:20 AM departure from Paterson to New York") == []  # the other way


def one_train(advisories, text):
    advisories("rail", [(text, "Dec 28, 2026 07:30:00 AM", "x")])


@pytest.mark.parametrize("words", ["will be cancelled at Rahway due to mechanical issues", "will terminate at Rahway Station due to a signal issue",
                                   "is cancelled between Rahway and Trenton due to a mechanical issue"])
def test_a_partly_cancelled_train(advisories, words):
    one_train(advisories, f"NEC train #3833, the 8:10 AM departure from PSNY, the 9:28 AM arrival into Trenton, {words}. Please take train #3835.")
    r = trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)
    t = next(t for t in r["trips"] if t["train"] == "3833")
    assert t["cancelled"] and t["runs_only_to"] == "Rahway" and "NOT RUNNING ALL THE WAY, only to Rahway" in t["summary"] and "#3835" in t["summary"]
    # It's still a good train as far as Rahway.
    t = next(t for t in trains.schedule("NYP", "Rahway", "today", "8am", None, None, 5)["trips"] if t["train"] == "3833")
    assert "cancelled" not in t and "CANCELLED" not in t["summary"]
    d = {x["train"]: x for x in trains.departures("NYP", 10, None, None)["departures"]}["3833"]
    assert d["runs_only_to"] == "Rahway" and "cancelled" not in d
    assert trains.train_status("3833")["runs_only_between"] == ["New York Penn Station", "Rahway"]


def test_a_train_that_begins_late_in_its_way(advisories):
    one_train(advisories, "NEC train #3833, the 8:10 AM departure from PSNY, will originate at Newark Penn Station due to a mechanical issue.")
    t = next(t for t in trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)["trips"] if t["train"] == "3833")
    assert t["cancelled"] and t["runs_only_from"] == "Newark Penn Station"
    t = next(t for t in trains.schedule("Newark Penn", "Trenton", "today", "8am", None, None, 5)["trips"] if t["train"] == "3833")
    assert "cancelled" not in t


def test_cancelled_at_a_place_not_on_its_line(advisories):
    one_train(advisories, "NEC train #3833, the 8:10 AM departure from PSNY, will be cancelled at Hoboken due to a mechanical issue.")
    t = next(t for t in trains.schedule("NYP", "Trenton", "today", "8am", None, None, 5)["trips"] if t["train"] == "3833")
    assert t["cancelled"] and "at least in part" in t["status"]


def test_times_an_alert_changes(advisories):
    notice(advisories, "Northeast Corridor: Service Changes – Tuesday, December 29, 2026",
           "From 5:00 AM Tuesday, December 29 until 3:00 AM Wednesday, December 30, crews will work.<br/>"
           "Northeast Corridor trains departing New York will operate 23 minutes later than usual.<br/>"
           "Raritan Valley Line trains will operate on their normal schedules except for Train 5123, which will depart six minutes later.")
    r = trains.schedule("NYP", "Trenton", "tomorrow", "8am", None, None, 2)
    assert all(t["times_differ"] and t["summary"].startswith("USUAL TIMES, NOT THAT DAY'S") for t in r["trips"])
    assert [c["nj_transit_says"] for c in r["times_changed"]] == ["Northeast Corridor trains departing New York will operate 23 minutes later than usual."]
    for r in (trains.schedule("NYP", "Trenton", "today", "8am", None, None, 2), trains.schedule("NYP", "Long Branch", "tomorrow", "8am", None, None, 2)):
        assert r["trips"] and "times_changed" not in r and not any("times_differ" in t for t in r["trips"])


def test_latest_train_that_arrives_in_time():
    r = trains.schedule("NYP", "Trenton", "today", None, None, "9:30 AM", 5)
    assert "3833" in r["latest_in_time"] and r["trips"][-1]["train"] == "3833"
