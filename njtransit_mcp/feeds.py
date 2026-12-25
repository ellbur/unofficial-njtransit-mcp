"""NJ Transit's timetables, with its names turned into the ones riders use.

What's peculiar to these feeds:

- They come in capitals and shorthand: "30TH ST. PHL.", "MSU", "PENN STATION LIGHT RAIL
  DEPARTURE", "13B BELLEVILLE BIG TREE GARAGE VIA BROAD ST STA-Exact Fare".
- stop_id, route_id and trip_id are renumbered with each feed. stop_code doesn't change and
  is the number on a bus stop's sign, so it's the stop_id used everywhere here.
- A rail trip's block_id is its train number. trip_short_name isn't there.
- Rail and light rail are in one feed, so a trip can change between them (the River Line and
  the Northeast Corridor at Trenton). Stations both serve are one station here, and so are
  Secaucus's two levels.
- There's no calendar.txt or feed_info.txt: only a list of dates for each service.
- The bus feed ignores holidays (the rail one doesn't); holidays.py makes up for it.
- Buses' stops have no town, and corners like Main St at Broad St are all over the state.
  towns.json has the towns' outlines, from the Census Bureau (tools/make_towns.py).
"""

from __future__ import annotations

import io
import json
import os
import re
import time
import zipfile
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

from transit_core import bus
from transit_core.feeds import FeedManager, Source, data_dir
from transit_core.gtfs import Station, StationFeed, meters
from transit_core.names import normalize

USER_AGENT = "njtransit-mcp/0.1"
_BASE = "https://content.njtransit.com/public/developers-resources"


# ---------------------------------------------------------------------------
# Lines
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Line:
    code: str
    name: str
    mode: str  # "rail" or "light_rail"
    aliases: tuple[str, ...] = ()
    alert_words: tuple[str, ...] = ()  # how NJ Transit's advisories write it


LINES = {x.code: x for x in [
    Line("NEC", "Northeast Corridor", "rail", ("northeast corridor", "ne")),
    Line("NJCL", "North Jersey Coast Line", "rail", ("north jersey coast", "coast", "nc", "shore")),
    Line("RARV", "Raritan Valley Line", "rail", ("raritan valley", "raritan", "rvl", "rv")),
    Line("MNE", "Morristown Line", "rail", ("morristown", "morris and essex", "m and e", "me", "midtown direct"),
         ("morris & essex", "morristown line")),
    Line("MNEG", "Gladstone Branch", "rail", ("gladstone", "morris and essex", "m and e"),
         ("morris & essex", "gladstone branch")),
    Line("BNTN", "Montclair-Boonton Line", "rail", ("montclair boonton", "montclair", "boonton", "mobo", "mbl")),
    Line("MNBN", "Main/Bergen County Line", "rail", ("main bergen county", "main", "bergen county", "bergen"),
         ("main line", "bergen county line", "main/bergen", "main-bergen", "main & bergen")),
    Line("MNBNP", "Port Jervis Line", "rail", ("port jervis",)),
    Line("PASC", "Pascack Valley Line", "rail", ("pascack valley", "pascack", "pvl")),
    Line("ATLC", "Atlantic City Line", "rail", ("atlantic city", "acl", "atlantic city rail")),
    Line("PRIN", "Princeton Shuttle (the Dinky)", "rail", ("princeton", "princeton shuttle", "dinky", "princeton branch"),
         ("princeton shuttle", "princeton branch", "dinky")),
    Line("MRL", "Meadowlands Rail Line", "rail", ("meadowlands", "metlife"), ("meadowlands", "metlife stadium")),
    Line("HBLR", "Hudson-Bergen Light Rail", "light_rail", ("hudson bergen", "hudson bergen light rail")),
    Line("NLR", "Newark Light Rail", "light_rail", ("newark light rail", "newark city subway", "city subway")),
    Line("RVLN", "River Line", "light_rail", ("river", "riverline", "river line light rail"), ("river line", "riverline")),
]}
# Route codes in the feed that riders don't tell apart from the line's main one.
_SAME_LINE = {"BNTNM": "BNTN", "NJCLL": "NJCL"}


def _line_key(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", s.lower().replace("&", " and "))
    return " ".join(w for w in s.split() if w not in ("the", "line", "lines", "train", "trains", "branch"))


def resolve_lines(query: str) -> list[str]:
    """Codes of the lines a rider's name means. "Morris & Essex" is two."""
    q = _line_key(query)
    found = [x.code for x in LINES.values()
             if q in {_line_key(x.code), _line_key(x.name), *(_line_key(a) for a in x.aliases)}]
    if not found:
        raise ValueError(f"No NJ Transit line matches '{query}'. The lines are: "
                         + ", ".join(f"{x.name} ({x.code})" for x in LINES.values()) + ".")
    return found


# ---------------------------------------------------------------------------
# Stations
# ---------------------------------------------------------------------------

# Stations whose name in the feed isn't what riders call them (the rest are just capitals).
# Feed stops given the same name here become one station.
_STATION_NAMES = {
    "30TH ST. PHL.": "Philadelphia 30th Street",
    "ABERDEEN-MATAWAN": "Aberdeen-Matawan",
    "ATLANTIC CITY": "Atlantic City Rail Terminal",
    "BERGENLINE AVE": "Bergenline Avenue",
    "BEVERLY/EDGEWATER PARK LIGHT RAIL STA": "Beverly/Edgewater Park",
    "BROAD STREET LIGHT RAIL STATION": "Newark Broad Street",
    "BROADWAY": "Broadway Fair Lawn",
    "BURLINGTON TOWNE CTR LIGHT RAIL STATION": "Burlington Towne Centre",
    "CONVENT": "Convent Station",
    "EDISON STATION": "Edison",
    "EGG HARBOR": "Egg Harbor City",
    "HOBOKEN": "Hoboken Terminal",
    "HOHOKUS": "Ho-Ho-Kus",
    "JERSEY AVE.": "Jersey Avenue",
    "LIBERTY STATE PARK-RIDE LIGHT RAIL STA": "Liberty State Park",
    "MEADOWLANDS RAIL STATION": "Meadowlands (MetLife Stadium)",
    "MLK DRIVE LIGHT RAIL STATION": "Martin Luther King Drive",
    "MSU": "Montclair State University",
    "NEWARK AIRPORT RAILROAD STATION": "Newark Liberty International Airport",
    "NEWARK BROAD ST": "Newark Broad Street",
    "NJPAC/CENTRE STREET LIGHT RAIL STATION": "NJPAC/Center Street",
    "PARK AVENUE NEWARK LIGHT RAIL STATION": "Park Avenue",
    "PENN STATION LIGHT RAIL ARRIVAL": "Newark Penn Station",
    "PENN STATION LIGHT RAIL DEPARTURE": "Newark Penn Station",
    "PENNSAUKEN TRANSIT CENTER LIGHT RAIL STA": "Pennsauken Transit Center",
    "POINT PLEASANT": "Point Pleasant Beach",
    "PRINCETON JCT.": "Princeton Junction",
    "RADBURN": "Radburn Fair Lawn",
    "RAMSEY": "Ramsey Main Street",
    "RAMSEY ROUTE 17 STATION": "Ramsey Route 17",
    "ROUTE 73/PENNSAUKEN LIGHT RAIL STATION": "Pennsauken-Route 73",
    "SECAUCUS LOWER LEVEL": "Secaucus Junction",
    "SECAUCUS UPPER LEVEL": "Secaucus Junction",
    "WALTER RAND TRANSPORTATION CTR": "Walter Rand Transportation Center",
    "WAYNE/ROUTE 23 TRANSIT CENTER [RR]": "Wayne/Route 23 Transit Center",
}

_NEWARK = ["Newark Penn Station", "Newark Broad Street", "Newark Liberty International Airport"]
_MONTCLAIR = ["Bay Street", "Walnut Street", "Watchung Avenue", "Upper Montclair", "Mountain Avenue",
              "Montclair Heights", "Montclair State University"]


class RailFeed(StationFeed):
    """Trains and light rail."""

    KIND = "NJ Transit train or light rail station"
    ALIASES = {normalize(k): v for k, v in {
        "New York": "New York Penn Station", "NYC": "New York Penn Station", "Manhattan": "New York Penn Station",
        "NY Penn": "New York Penn Station", "NYP": "New York Penn Station", "PSNY": "New York Penn Station",
        "Penn Station New York": "New York Penn Station", "New York City": "New York Penn Station",
        "Moynihan": "New York Penn Station", "Moynihan Train Hall": "New York Penn Station",
        "Newark Penn": "Newark Penn Station", "Penn Station Newark": "Newark Penn Station",
        "Broad Street": "Newark Broad Street", "Newark Broad": "Newark Broad Street",
        "EWR": "Newark Liberty International Airport", "Newark Airport": "Newark Liberty International Airport",
        "Airport": "Newark Liberty International Airport", "Newark Liberty": "Newark Liberty International Airport",
        "Secaucus": "Secaucus Junction", "Hoboken": "Hoboken Terminal",
        "Trenton": "Trenton Transit Center", "Trenton Station": "Trenton Transit Center",
        "Philadelphia": "Philadelphia 30th Street", "30th Street": "Philadelphia 30th Street",
        "Philly": "Philadelphia 30th Street", "30th Street Station": "Philadelphia 30th Street",
        "Atlantic City": "Atlantic City Rail Terminal", "Matawan": "Aberdeen-Matawan", "Aberdeen": "Aberdeen-Matawan",
        "MSU": "Montclair State University", "Montclair State": "Montclair State University",
        "MetLife Stadium": "Meadowlands (MetLife Stadium)", "MetLife": "Meadowlands (MetLife Stadium)",
        "Giants Stadium": "Meadowlands (MetLife Stadium)", "Meadowlands": "Meadowlands (MetLife Stadium)",
        "Princeton Jct": "Princeton Junction", "Point Pleasant": "Point Pleasant Beach",
        "Pennsauken": "Pennsauken Transit Center", "Walter Rand": "Walter Rand Transportation Center",
        "WRTC": "Walter Rand Transportation Center", "Camden": "Walter Rand Transportation Center",
        "Wayne": "Wayne/Route 23 Transit Center", "Route 23": "Wayne/Route 23 Transit Center",
        "Tonnelle": "Tonnelle Avenue", "Hohokus": "Ho-Ho-Kus", "Fair Lawn": "Radburn Fair Lawn",
        "Pavonia": "Newport", "Pavonia Newport": "Newport", "Pavonia/Newport": "Newport",
        "MLK": "Martin Luther King Drive", "Convent": "Convent Station", "Egg Harbor": "Egg Harbor City",
    }.items()}
    GROUPS = {normalize(k): v for k, v in {
        "Newark": _NEWARK, "Penn Station": ["New York Penn Station", "Newark Penn Station"],
        "Penn": ["New York Penn Station", "Newark Penn Station"], "Montclair": _MONTCLAIR,
        "Ramsey": ["Ramsey Main Street", "Ramsey Route 17"], "Middletown": ["Middletown NJ", "Middletown NY"],
        "Glen Rock": ["Glen Rock Main Line", "Glen Rock Boro Hall"],
        "Burlington": ["Burlington Towne Centre", "Burlington South"],
        "Fair Lawn": ["Radburn Fair Lawn", "Broadway Fair Lawn"],
    }.items()}

    def describe_stop(self, row):
        name = row["stop_name"].strip()
        pretty = _STATION_NAMES.get(name)
        if pretty is None:
            pretty = title(re.sub(r"\s+(?:LIGHT RAIL|HBLR|RAIL)? ?(?:STATION|STA)$", "", name)
                           if "LIGHT RAIL" in name or "HBLR" in name else name)
        shared = pretty in _STATION_NAMES.values()
        # Merged stops share an id; the rest go by stop_code, which doesn't change.
        return (_MERGED_IDS.get(pretty) or row["stop_code"]) if shared else row["stop_code"], pretty

    def line_of(self, route):
        code = route["route_short_name"]
        return _SAME_LINE.get(code, code)

    def train_number(self, trip, line):
        # Light rail's block_id is a vehicle's day, not something riders see. The live API
        # leaves off the zeros in front ("0088" is train 88).
        return (trip.get("block_id") or "").lstrip("0") if LINES[line].mode == "rail" else ""

    def toward_of(self, trip, last: Station):
        # Trains end where they say. Light rail signs can add a branch: "Grove St via Penn".
        m = re.match(r"(?:NLR|HBLR|RvLN)\s+(.*)", trip.get("trip_headsign") or "")
        if m and " VIA " in m.group(1):
            return f"{last.name} via {title(m.group(1).split(' VIA ')[1])}"
        return last.name

    def line_label(self, line):
        return LINES[line].name

    def change_minutes(self, station):
        return _CHANGE_MINUTES.get(self.stations[station].name, (2, 5))[0]

    def comfortable_minutes(self, station):
        return _CHANGE_MINUTES.get(self.stations[station].name, (2, 5))[1]

    def extra_walks(self):
        # PATH and the light rail link the two Newark stations, but on foot it's a mile.
        return []


# One id for each station made of several stops: the rail one's stop_code.
_MERGED_IDS = {
    "Secaucus Junction": "95168", "Newark Penn Station": "95107", "Newark Broad Street": "95106",
    "Hoboken Terminal": "95063", "Trenton Transit Center": "95148", "Pennsauken Transit Center": "95183",
}
_STATION_NAMES |= {
    "HOBOKEN TERMINAL LIGHT RAIL STATION": "Hoboken Terminal",
    "NEWARK PENN STATION": "Newark Penn Station",
    "TRENTON TRANSIT CENTER": "Trenton Transit Center",
    "TRENTON TRANSIT CENTER LIGHT RAIL STATION": "Trenton Transit Center",
    "PENNSAUKEN TRANSIT CENTER": "Pennsauken Transit Center",
}
# (shortest, comfortable) minutes to change at big stations: other levels, light rail across the
# street, or a track posted at the last minute. Elsewhere trains are timed to meet: at Newark
# Broad Street the train from New York is 2 minutes ahead of the one to Montclair.
_CHANGE_MINUTES = {
    "New York Penn Station": (6, 10), "Secaucus Junction": (4, 8), "Newark Penn Station": (4, 7),
    "Hoboken Terminal": (4, 8), "Trenton Transit Center": (4, 8), "Pennsauken Transit Center": (4, 7),
}


# ---------------------------------------------------------------------------
# Names in capitals
# ---------------------------------------------------------------------------

_KEEP = {"NJ", "NY", "PA", "US", "RT", "CR", "SR", "MLK", "JFK", "NJPAC", "II", "III", "IV", "VI", "VII", "PATH", "YMCA",
         "WRTC", "PABT", "NJIT", "NW", "NE", "SW", "SE", "N", "S", "E", "W", "JCP", "L", "AC", "GW", "VA", "UMDNJ", "NJT"}
_LOWER = {"AT", "OF", "AND", "THE", "TO", "VIA", "ON", "IN"}


def title(s: str) -> str:
    """"MCBRIDE AVE AT 7TH ST" -> "McBride Ave at 7th St"."""
    def word(m: re.Match) -> str:
        w = m.group(0)
        up = w.upper()
        if up in _KEEP:
            return up
        if up in _LOWER and m.start() > 0:
            return up.lower()
        if re.fullmatch(r"\d+(?:ST|ND|RD|TH)", up):
            return up.lower()
        if re.match(r"\d", up):
            return up
        out = w[0].upper() + w[1:].lower()
        return "Mc" + out[2:].capitalize() if re.match(r"Mc[a-z]{3}", out) else out

    return re.sub(r"[A-Za-z0-9']+", word, re.sub(r"\s+", " ", s).strip())


_OFFSET = re.compile(r"^(.*?)\s*(\d[\d,]*)\s*'\s*([NSEW])\.?\s+OF\s+(.*)$", re.I)
_POINTS = {"N": "north", "S": "south", "E": "east", "W": "west"}


def bus_stop_name(raw: str) -> str:
    """"MAIN ST 200'N OF PLEASANT AVE#" -> "Main St, 200 ft north of Pleasant Ave"."""
    s = re.sub(r"\s*#+\s*$", "", raw).replace(".", "")
    s = re.sub(r"\s+", " ", s).strip()
    m = _OFFSET.match(s)
    if m:
        return f"{title(m.group(1))}, {m.group(2)} ft {_POINTS[m.group(3).upper()]} of {title(m.group(4))}"
    return title(s)


# Shorthand on bus signs, where it would puzzle a rider.
_SIGN_WORDS = {
    "NWRK": "Newark", "NWK": "Newark", "FRHLD": "Freehold", "MAL": "Mall", "ML": "Mall", "CTR": "Center", "STA": "Station",
    "JRSY": "Jersey", "ELIZ": "Elizabeth", "CMDN": "Camden", "CAMDN": "Camden", "VOORHS": "Voorhees",
    "TM": "Terminal", "HOSP": "Hospital", "PLZ": "Plaza", "EXP": "Express", "CROS": "Cross", "UPR": "Upper", "BERLN": "Berlin",
    "BELMWR": "Bellmawr", "TERM": "Terminal", "UNIV": "University", "PK": "Park", "PT": "Point", "HTS": "Heights",
}
_SIGN_PHRASES = [("GS PLAZA", "GARDEN STATE PLAZA"), ("ATL-CAPE CC", "ATLANTIC CAPE COMMUNITY COLLEGE"),
                 ("NWRK-PENN", "NEWARK PENN"), ("HACKENSACK HACKENSACK", "HACKENSACK"), ("ST_BARNABAS", "ST BARNABAS"),
                 ("MONTCLAIR ST_U", "MONTCLAIR STATE UNIVERSITY"), ("CENTRA_ST", "CENTRASTATE"),
                 ("SER_PL", "SERVICE PLAZA"), ("BLK HRSE_PK", "BLACK HORSE PIKE")]


def sign_text(s: str) -> str:
    for short, full in _SIGN_PHRASES:
        s = s.replace(short, full)
    return title(re.sub(r"\b[A-Z]+\b", lambda m: _SIGN_WORDS.get(m.group(0), m.group(0)), s))


# ---------------------------------------------------------------------------
# Buses
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _towns() -> list[tuple[str, tuple, list]]:
    out = []
    for name, rings in json.loads((Path(__file__).parent / "towns.json").read_text()):
        xs, ys = [x for r in rings for x in r[::2]], [y for r in rings for y in r[1::2]]
        out.append((name, (min(xs), min(ys), max(xs), max(ys)), [list(zip(r[::2], r[1::2])) for r in rings]))
    return out


def town_at(lat: float, lon: float) -> str:
    x, y = lon * 10000, lat * 10000
    for name, (x0, y0, x1, y1), rings in _towns():
        if x0 <= x <= x1 and y0 <= y <= y1:
            inside = False
            for ring in rings:
                for (ax, ay), (bx, by) in zip(ring, ring[1:]):
                    if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                        inside = not inside
            if inside:
                return name
    return ""


def _bus_route(r: dict) -> dict:
    return {"route_id": r["route_short_name"], "name": r["route_short_name"], "description": r.get("route_long_name", "")}


def _bus_trip(t: dict, route: dict) -> dict:
    """The sign, "13B BELLEVILLE BIG TREE GARAGE VIA BROAD ST STA-Exact Fare", is the branch
    of the route, where it goes, and how to pay. The last part is often cut short."""
    head = t.get("trip_headsign", "")
    note = ""
    m = re.search(r"-\s*(Ex(?:a(?:c(?:t(?: F(?:a(?:r(?:e)?)?)?)?)?)?)?|Free Fare)?\s*$", head)
    if m and (m.group(1) or head.endswith("-")):
        note = "free" if (m.group(1) or "").startswith("Free") else "exact fare" if m.group(1) else ""
        head = head[:m.start()]
    sign, _, toward = head.strip().partition(" ")
    if not re.match(rf"{re.escape(re.match(r'[A-Z]*[0-9]*', route['name']).group(0))}[A-Z]*$", sign):
        sign, toward = route["name"], head.strip()
    return {"sign": sign, "toward": sign_text(toward), "note": note}


def _bus_stop(s: dict) -> dict:
    lat, lon = float(s["stop_lat"]), float(s["stop_lon"])
    return {"stop_id": s["stop_code"], "name": bus_stop_name(s["stop_name"]), "town": town_at(lat, lon),
            "lat": lat, "lon": lon}


class BusFeed(bus.BusFeed):
    KIND = "NJ Transit bus stop"
    ALIASES = {normalize(k): v for k, v in {
        "Port Authority": "26229", "PABT": "26229", "Port Authority Bus Terminal": "26229", "New York": "26229",
        "Midtown Bus Terminal": "26229", "Port Authority New York": "26229",
        "Journal Square": "20883", "Journal Sq": "20883", "JSQ": "20883",
        "George Washington Bridge": "32640", "George Washington Bridge Bus Terminal": "32640",
        "Walter Rand": "15031", "Camden Transportation Center": "15031", "Newark Penn": "31890",
        "Paterson Bus Terminal": "27270", "Penn Station": "31890", "Trenton Station": "30562", "Metropark": "30536",
        "EWR": "18789", "Newark Liberty Airport": "18789", "Newark Liberty International Airport": "18789",
    }.items()}
    # Terminals, by where they are and what their lanes and gates are called.
    HUBS = [(name, lat, lon, meters_, re.compile(pattern, re.I)) for name, lat, lon, meters_, pattern in [
        ("Newark Penn Station", 40.7346, -74.1639, 160, r"penn station|bus lane|under bridge|raymond plaza"),
        ("Hoboken Terminal", 40.7349, -74.0291, 300, r"hoboken terminal"),
        ("Walter Rand Transportation Center, Camden", 39.9432, -75.1204, 250, r"wrtc"),
        ("Atlantic City Bus Terminal", 39.3600, -74.4330, 1000, r"ac bus terminal"),
        ("Trenton Transit Center", 40.2184, -74.7546, 200, r"transit center|wallenberg"),
        ("Metropark Station, Woodbridge", 40.5686, -74.3294, 250, r"metropark"),
        ("Princeton Junction Station, West Windsor", 40.3164, -74.6236, 250, r"princeton junction"),
        ("Hackensack Bus Terminal", 40.8840, -74.0420, 500, r"hackensack bus terminal"),
        ("Wildwood Bus Terminal", 38.9880, -74.8170, 1500, r"wildwood bus terminal"),
        ("Newark Airport", 40.6900, -74.1770, 2500, r"^terminal [abc]$|newark airport"),
    ]]

    def __init__(self, *args):
        super().__init__(*args)
        self._service: dict[date, tuple[float, object]] = {}
        self.special: dict[date, dict[str, str]] = {}  # see special.py

    def service(self, day):
        """How day's buses differ from the data: a holidays.Service."""
        from . import holidays  # which reads pages the way alerts.py does, and that needs this module

        hit = self._service.get(day)
        if hit is None or hit[0] < time.monotonic():
            found = holidays.service(self, day)
            hit = self._service[day] = (time.monotonic() + (300 if found.final else 5), found)
        return hit[1]

    def runs_like(self, day):
        return self.service(day).like

    def hub_of(self, stop):
        return next((name for name, lat, lon, m, pattern in self.HUBS
                     if abs(stop["lat"] - lat) < 0.03 and pattern.search(stop["name"])
                     and meters(lat, lon, stop["lat"], stop["lon"]) <= m), None)


def _slim(blob: bytes) -> bytes:
    """The rail feed without shapes.txt, which is 90% of it and unused."""
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(blob)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for n in src.namelist():
            if n != "shapes.txt":
                dst.writestr(n, src.read(n))
    return out.getvalue()


DATA_DIR = data_dir("NJTRANSIT_DATA_DIR", "njtransit-mcp")


def manager() -> FeedManager:
    return FeedManager(
        {
            "rail": Source("train and light rail", os.environ.get("NJTRANSIT_RAIL_GTFS_URL", f"{_BASE}/rail_data.zip"),
                           _slim, RailFeed),
            "bus": Source("bus", os.environ.get("NJTRANSIT_BUS_GTFS_URL", f"{_BASE}/bus_data.zip"),
                          lambda b: bus.build(b, _bus_route, _bus_trip, _bus_stop), BusFeed),
        },
        # NJ Transit puts out a feed every few weeks with no notice, sometimes a day after it
        # starts, so look daily; it's one small request when nothing is new.
        DATA_DIR, float(os.environ.get("NJTRANSIT_GTFS_MAX_AGE_HOURS", "24")), USER_AGENT,
    )
FEEDS = manager()
