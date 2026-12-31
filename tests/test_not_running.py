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
