"""A small made-up timetable with NJ Transit's kinds of names, and a stand-in for its live
APIs and advisories, so tests need no network, login or real timetable."""

from __future__ import annotations

import io
import json
import re
import threading
import zipfile
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from njtransit_mcp import alerts, feeds, holidays, live
from transit_core import bus, when

NOW = datetime(2026, 12, 28, 8, 0, tzinfo=when.TZ)  # a Monday

# code: (stop_id, name, lat, lon)
STATIONS = {
    "95105": ("105", "NEW YORK PENN STATION", 40.750, -73.992), "95167": ("37174", "SECAUCUS LOWER LEVEL", 40.761, -74.076),
    "95168": ("38187", "SECAUCUS UPPER LEVEL", 40.761, -74.075), "95107": ("107", "NEWARK PENN STATION", 40.734, -74.164),
    "95127": ("127", "RAHWAY", 40.606, -74.277), "95148": ("148", "TRENTON TRANSIT CENTER", 40.218, -74.754),
    "95125": ("125", "PRINCETON JCT.", 40.316, -74.623), "95124": ("124", "PRINCETON", 40.342, -74.659),
    "95129": ("129", "RARITAN", 40.571, -74.634), "95074": ("74", "LONG BRANCH", 40.297, -73.988),
    "95106": ("106", "NEWARK BROAD ST", 40.747, -74.172), "95063": ("63", "HOBOKEN", 40.735, -74.028),
    "95038": ("38", "SUMMIT", 40.716, -74.357),
    "30770": ("26326", "NEWARK PENN STATION", 40.734, -74.164), "30771": ("30771", "PENN STATION LIGHT RAIL DEPARTURE", 40.734, -74.164),
    "30780": ("30780", "GROVE STREET LIGHT RAIL STATION", 40.80, -74.20),
}
del STATIONS["30770"]
ROUTES = {"9": ("NEC", 2), "10": ("NJCL", 2), "14": ("RARV", 2), "15": ("PRIN", 2), "7": ("MNE", 2), "8": ("NLR", 0)}
# (route, train, [(station code, time)])
TRIPS = [
    ("9", "3833", [("95105", "8:10"), ("95168", "8:19"), ("95107", "8:28"), ("95127", "8:45"), ("95125", "9:15"), ("95148", "9:28")]),
    ("9", "3835", [("95105", "8:40"), ("95168", "8:49"), ("95107", "8:58"), ("95127", "9:15"), ("95125", "9:45"), ("95148", "9:58")]),
    ("9", "3831", [("95105", "7:45"), ("95168", "7:54"), ("95107", "8:03"), ("95127", "8:20"), ("95125", "8:50"), ("95148", "9:03")]),
    ("9", "3829", [("95105", "7:55"), ("95107", "8:13"), ("95148", "9:10")]),
    ("9", "0088", [("95148", "8:05"), ("95125", "8:18"), ("95107", "9:05"), ("95105", "9:23")]),
    ("10", "3235", [("95105", "8:25"), ("95107", "8:43"), ("95127", "9:00"), ("95074", "9:55")]),
    ("14", "5123", [("95107", "8:40"), ("95129", "9:35")]),
    ("14", "5125", [("95107", "9:10"), ("95129", "10:05")]),
    ("15", "4133", [("95125", "9:22"), ("95124", "9:27")]),
    ("15", "4135", [("95125", "9:52"), ("95124", "9:57")]),
    ("7", "6621", [("95105", "8:15"), ("95106", "8:35"), ("95038", "9:05")]),
    ("8", "342JC006", [("30771", "8:12"), ("30780", "8:32")]),
]
BUS_STOPS = [
    ("1", "26229", "PORT AUTHORITY BUS TERMINAL", 40.7566, -73.9911), ("2", "27328", "MAIN ST AT BROADWAY", 40.9180, -74.1700),
    ("3", "27329", "BROADWAY AT MAIN ST#", 40.9181, -74.1702), ("4", "12100", "MAIN ST AT BROADWAY", 40.8830, -74.0430),
    ("5", "27340", "MAIN ST 200'N OF WARD ST", 40.9200, -74.1700),
]


def _csv(header, rows):
    return "\n".join([header, *(",".join(str(x) for x in r) for r in rows)]) + "\n"


def _zip(files) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return out.getvalue()


# Service 1 runs on weekdays, for two weeks. Like the real feed, there's only calendar_dates.
_DATES = _csv("service_id,date,exception_type", [("1", d, 1) for d in
              (20261221, 20261222, 20261223, 20261224, 20261228, 20261229, 20261230, 20261231, 20270104)])


def rail_zip() -> bytes:
    times = []
    for n, (_, _, stops) in enumerate(TRIPS):
        for seq, (code, t) in enumerate(stops, 1):
            times.append((n, f"{t}:00", f"{t}:00", STATIONS[code][0], seq, 0, 0))
    return _zip({
        "calendar_dates.txt": _DATES,
        "routes.txt": _csv("route_id,route_short_name,route_long_name,route_type", [(r, s, s, t) for r, (s, t) in ROUTES.items()]),
        "stops.txt": _csv("stop_id,stop_code,stop_name,stop_lat,stop_lon", [(i, c, n, a, o) for c, (i, n, a, o) in STATIONS.items()]),
        "trips.txt": _csv("route_id,service_id,trip_id,trip_headsign,direction_id,block_id",
                          [(r, 1, n, "NLR GROVE STREET" if r == "8" else "X", 0, b) for n, (r, b, _) in enumerate(TRIPS)]),
        "stop_times.txt": _csv("trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type", times),
        "shapes.txt": "x\n",
    })


def bus_zip() -> bytes:
    trips = [("161", "161 PATERSON-Exact Fare", ["1", "2"], ["8:10", "8:55"]), ("161", "161 PATERSON-Exac", ["1", "2"], ["8:40", "9:25"]),
             ("161", "161P PATERSON via PLANK RD", ["1", "5", "2"], ["9:10", "9:50", "9:55"]), ("161", "161 NEW YORK", ["3", "1"], ["8:20", "9:05"]),
             ("165", "165 WESTWOOD", ["1", "4"], ["8:15", "8:50"])]
    return _zip({
        "calendar_dates.txt": _DATES,
        "routes.txt": _csv("route_id,route_short_name,route_long_name,route_type", [("1", "161", "", 3), ("2", "165", "", 3)]),
        "stops.txt": _csv("stop_id,stop_code,stop_name,stop_lat,stop_lon", BUS_STOPS),
        "trips.txt": _csv("route_id,service_id,trip_id,trip_headsign,direction_id,block_id",
                          [("1" if r == "161" else "2", 1, n, h, int("NEW YORK" in h), "") for n, (r, h, _, _) in enumerate(trips)]),
        "stop_times.txt": _csv("trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type",
                               [(n, f"{t}:00", f"{t}:00", s, i, 0, 0) for n, (_, _, ss, ts) in enumerate(trips)
                                for i, (s, t) in enumerate(zip(ss, ts), 1)]),
    })


RAIL = feeds.RailFeed(feeds._slim(rail_zip()), "test", 1.0)
BUS = feeds.BusFeed(bus.build(bus_zip(), feeds._bus_route, feeds._bus_trip, feeds._bus_stop), "test", 1.0)


class Feeds:
    sources = {"rail": None, "bus": None}

    def get(self, kind, day=None):
        return RAIL if kind == "rail" else BUS


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """The made-up timetable at 8 AM on a Monday, with no login and no advisories."""
    from njtransit_mcp import buses, place_tools, server, trains

    for m in (feeds, alerts, buses, place_tools, server, trains):
        monkeypatch.setattr(m, "FEEDS", Feeds())
    monkeypatch.setattr(when, "now", lambda: NOW)
    monkeypatch.setattr(live, "CREDENTIALS", tmp_path / "credentials.env")
    monkeypatch.delenv("NJTRANSIT_USERNAME", raising=False)
    monkeypatch.delenv("NJTRANSIT_PASSWORD", raising=False)
    monkeypatch.setattr(alerts, "_get", lambda url: b"<rss><channel></channel></rss>")
    for api in (live.rail, live.bus):
        api.cache.clear()
        monkeypatch.setattr(api, "token_file", tmp_path / f"{api.name}.json")
        monkeypatch.setattr(api, "_saved", {})
    monkeypatch.setattr(live.QUOTA, "path", tmp_path / "requests.sqlite")
    alerts.cache.clear()
    BUS._service.clear()
    BUS.special.clear()
    monkeypatch.setattr(feeds, "DATA_DIR", tmp_path)
    holidays._failed.clear()


@pytest.fixture
def advisories(monkeypatch):
    """advisories("rail", [(headline, posted, title)]) sets a feed's items."""
    pages: dict[str, bytes] = {}
    monkeypatch.setattr(alerts, "_get", lambda url: next((v for k, v in pages.items() if k in url), b"<rss/>"))

    def put(mode, items):
        rows = "".join(f"<item><title>{t}</title><description>{h}</description><link>https://www.njtransit.com/node/{100 + n}"
                       f"</link><advisoryAlert/><pubDate>{p}</pubDate></item>" for n, (h, p, t) in enumerate(items))
        pages["/" + alerts.SOURCES[mode]] = f"<rss><channel>{rows}</channel></rss>".encode()
        alerts.cache.clear()

    put.pages = pages
    return put


def clock(t: str) -> str:
    return datetime.strptime(f"2026-12-28 {t}", "%Y-%m-%d %H:%M").strftime("%d-%b-%Y %I:%M:%S %p")


class FakeNJT:
    """Answers like RailData and BUSDATA. boards and stop_lists are JSON by station and train."""

    def __init__(self):
        self.boards, self.stop_lists, self.vehicles, self.bus_boards, self.bus_trips = {}, {}, [], {}, {}
        self.calls: list[tuple[str, dict]] = []
        self.good_token = "t1"
        self.refuse_login = False

    def answer(self, method, form):
        self.calls.append((method, form))
        if method in ("getToken", "authenticateUser"):
            if self.refuse_login:
                return 200, {"Authenticated": "False", "UserToken": ""}
            return 200, {"Authenticated": "True", "UserToken": self.good_token}
        if form.get("token") != self.good_token:
            return 500, {"errorMessage": "Invalid token."}
        return 200, {
            "getTrainSchedule": lambda: {"STATIONMSGS": [], "ITEMS": self.boards.get(form["station"], [])},
            "getTrainStopList": lambda: {"STOPS": self.stop_lists.get(form["train"], [])},
            "getVehicleData": lambda: self.vehicles,
            "getBusDV": lambda: {"message": {"message": ""}, "DVTrip": self.bus_boards.get(form["stop"], [])},
            "getVehicleLocations": lambda: self.vehicles,
            "getTripStops": lambda: self.bus_trips.get(form["internal_trip_number"], []),
        }[method]()

    def count(self, method):
        return sum(1 for m, _ in self.calls if m == method)


@pytest.fixture
def njt(monkeypatch):
    fake = FakeNJT()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            form = dict(re.findall(r'name="(\w+)"\r\n\r\n(.*?)\r\n--', body, re.S))
            status, data = fake.answer(self.path.rsplit("/", 1)[1], form)
            raw = json.dumps(data).encode()
            self.send_response(status)
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for api in (live.rail, live.bus):
        monkeypatch.setattr(api, "url", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("NJTRANSIT_USERNAME", "someone")
    monkeypatch.setenv("NJTRANSIT_PASSWORD", "secret")
    yield fake
    server.shutdown()


def board_item(train, depart, dest="Trenton", late=0, track="1", status="", stops=(), line="Northeast Corridor"):
    return {"SCHED_DEP_DATE": clock(depart), "DESTINATION": dest, "TRACK": track, "LINE": line, "TRAIN_ID": train,
            "STATUS": status, "SEC_LATE": str(late * 60), "INLINEMSG": "", "STOPS": list(stops)}


def stop_row(code, name, expected, scheduled, departed=False, status="OnTime"):
    return {"STATION_2CHAR": code, "STATIONNAME": name, "TIME": clock(expected), "DEP_TIME": clock(scheduled),
            "DEPARTED": "YES" if departed else "NO", "STOP_STATUS": status}
