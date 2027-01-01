"""Buses toward a place a rider names, and buses from a whole town."""

from njtransit_mcp import buses
from test_live import bus_entry


def test_which_buses_go_there(njt):
    njt.bus_boards["26229"] = [bus_entry("161 PATERSON", "08:30", "08:10:00", "in 30 mins")]  # 20 minutes late
    r = buses.departures("Port Authority", None, 10, "Paterson")
    rows = {(d["route"], d["depart"]): d for d in r["departures"]}
    going = rows["161", "8:10 AM"]
    assert r["toward"] == "Paterson" and going["goes_there"] and going["get_off_at"].endswith("Paterson") and going["arrive"] == "8:55 AM"
    assert going["expected_arrive"] == "about 9:15 AM"
    # The 165 ends in Hackensack: on the way, so it's kept, and says where it stops short.
    short = rows["165", "8:15 AM"]
    assert not short["goes_there"] and "Same direction as Paterson, but ENDS SHORT OF IT at" in short["summary"] and "Hackensack" in short["gets_closest_at"]
    assert r["next_going_there"] == going["summary"] and r["next_that_ends_short"] == short["summary"]
    # A late bus is given by when it's due now, and both buses in one line: models passed over the
    # late one, and left out the one that ends short.
    assert going["summary"].startswith("Route 161 toward Paterson leaves at 8:30 AM (20 min late; the timetable says 8:10 AM)")
    assert r["answer"].startswith("The first bus that way is the 165 toward Westwood, leaving at 8:15 AM (timetable time, not live), ending at ")
    assert "Hackensack, before Paterson. The first all the way to Paterson is the 161" in r["answer"]
    # Going to Hackensack, the Paterson buses don't help and aren't dropped without a word.
    r = buses.departures("Port Authority", None, 10, "Hackensack")
    assert [d["route"] for d in r["departures"] if d["goes_there"]] == ["165"]
    assert len(r["departures"]) == 1 and "161 toward Paterson (2); 161P toward Paterson via Plank Rd (1)" in r["other_ways"]


def test_the_next_bus_that_way_may_not_be_one_that_goes_there():
    r = buses.departures("Port Authority", None, 1, "27340")  # only the 161P, last of the four
    assert r["next_going_there"].startswith("Route 161P") and r["next_that_ends_short"].startswith("Route 161 ")
    assert [d["route"] for d in r["departures"]] == ["161", "161P"]  # past count, so that one that goes there is shown


def test_signs_that_all_go_there_are_given_together():
    r = buses.departures("Port Authority", "161", 10, "Paterson")
    assert r["answer"].startswith("The first bus to Paterson is the 161 toward Paterson, leaving at 8:10 AM")
    assert "Also going there: 161P toward Paterson via Plank Rd, leaving at " in r["answer"] and "same direction" in r["how_to_read"]


def test_a_place_that_is_not_known_hides_nothing():
    plain = buses.departures("Port Authority", None, 10)
    r = buses.departures("Port Authority", None, 10, "Atlantis")
    assert r["departures"] == plain["departures"] and "going every way" in r["toward_note"]
    r = buses.departures("27328", None, 10, "Paterson")
    assert "already in Paterson" in r["toward_note"]


def test_none_goes_there():
    r = buses.departures("Port Authority", "165", 10, "Paterson")
    assert r["next_going_there"].startswith("None: no route 165 bus") and not r["departures"][0]["goes_there"]


def test_from_a_town():
    r = buses.schedule("Paterson", "Port Authority", "today", None, None, None, 5)
    assert r["boards_at"] == [{"stop": r["trips"][0]["board_at"], "buses": 1}] and r["trips"][0]["board_at"].endswith("Paterson")
    assert "is a town" in r["from_note"]
    for x in (buses.schedule("Paterson", None, "today", None, None, None, 5), buses.departures("Paterson", None, 5),
              buses.schedule("Paterson", "27340", "today", None, None, None, 5)):
        assert "many stops" in x["error"] and x["main_stops"][0]["name"].endswith("Paterson")

