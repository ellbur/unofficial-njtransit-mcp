"""NJ Transit's live data: RailData (the DepartureVision boards) and BUSDATA (buses).

Both need a free developer login (https://developer.njtransit.com/registration), from the
environment (NJTRANSIT_USERNAME, NJTRANSIT_PASSWORD) or a file of those two lines. Without it
NoLogin is raised, and tools fall back to timetables and advisories.

What's peculiar to these APIs:

- Every call is a POST of a multipart form with a token. A token lasts 24 hours and only 10
  can be asked for in a day, so it's kept on disk and shared by every run of the server, and
  a server that keeps being refused stops asking before it uses them up.
- Errors come as {"errorMessage": ...}, sometimes with HTTP 500, sometimes with 200.
- Times are New York time as text, in a different format in each API.
- NJ Transit's terms: serve riders from our own server, not theirs; at most 40,000 requests a
  day (QUOTA counts them); don't say the data is real time when it's over a minute old.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import re
import secrets
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from transit_core import when
from transit_core.cache import LiveDataError, SharedCache
from transit_core.quota import DailyQuota

from .feeds import DATA_DIR, USER_AGENT, sign_text

log = logging.getLogger(__name__)
CREDENTIALS = Path(os.environ.get("NJTRANSIT_CREDENTIALS") or Path.home() / ".config/njtransit-mcp/credentials.env")
RAIL_URL = os.environ.get("NJTRANSIT_RAIL_API", "https://raildata.njtransit.com/api/TrainData")
BUS_URL = os.environ.get("NJTRANSIT_BUS_API", "https://pcsdata.njtransit.com/api/BUSDV2")
TIMEOUT = float(os.environ.get("NJTRANSIT_API_TIMEOUT", "12"))
BOARD_TTL = 30  # seconds an answer is shared; up to 10 times that on a busy day (see QUOTA)
OLDEST = 600  # if a new answer can't be had, one up to this old is better than none
SAY_AGE = 60  # NJ Transit's terms: don't call anything older real time
TOKEN_SECONDS = 23 * 3600
MAX_LOGINS_PER_DAY = 6  # of the 10 allowed
# NJ Transit's documents give several limits, and this is the lowest. The rail API's manual has the
# same for it alone, so trains stop a little sooner.
PER_DAY = int(os.environ.get("NJTRANSIT_DAILY_REQUESTS", "40000"))  # less, if servers elsewhere use the same login
# Set where DATA_DIR is a storage bucket, which can't hold a database: a folder in it for the counts.
_COUNTS = os.environ.get("NJTRANSIT_SHARED_COUNTS")
QUOTA = DailyQuota((Path(tempfile.mkdtemp(prefix="njtransit-")) if _COUNTS else DATA_DIR) / "requests.sqlite",
                   PER_DAY, {"train": PER_DAY * 9 // 10}, Path(_COUNTS) if _COUNTS else None)


class NoLogin(LiveDataError):
    def __init__(self):
        super().__init__("This server has no NJ Transit developer login, so there's no live data: times are the "
                         "published timetable, plus any alerts NJ Transit has posted.")


def credentials() -> tuple[str, str] | None:
    found = dict(os.environ)
    try:
        for line in CREDENTIALS.read_text().splitlines():
            k, eq, v = line.partition("=")
            if eq and not k.strip().startswith("#"):
                found.setdefault(k.strip().removeprefix("export "), v.strip().strip("'\""))
    except OSError:
        pass
    for k in ("NJTRANSIT_USERNAME", "NJTRANSIT_PASSWORD"):  # or the name of a file that has just that
        if k not in found and (path := found.get(f"{k}_FILE")):
            try:
                found[k] = Path(path).expanduser().read_text().strip()
            except (OSError, ValueError) as e:
                log.error("%s_FILE can't be read: %s", k, type(e).__name__)
    user, password = found.get("NJTRANSIT_USERNAME"), found.get("NJTRANSIT_PASSWORD")
    return (user, password) if user and password else None


_used: ContextVar[list[datetime] | None] = ContextVar("used", default=None)


def tells_age(tool):
    """For a tool that uses live data: its result says how old the oldest of it is, if over a minute."""
    @functools.wraps(tool)
    def run(*args, **kwargs) -> dict:
        used: list[datetime] = []
        reset = _used.set(used)
        try:
            out = tool(*args, **kwargs)
        finally:
            _used.reset(reset)
        if used and (age := (when.now() - min(used)).total_seconds()) > SAY_AGE:
            minutes = round(age / 60)
            out["live_data_age"] = (f"Some live data here is from {when.fmt_time(min(used))}, {minutes} minute{'s' * (minutes > 1)} ago, "
                                    "to stay within NJ Transit's limits or because newer data couldn't be had. Tell the rider.")
        return out
    return run


class Api:
    def __init__(self, name: str, url: str, login_method: str, max_per_minute: int = 60):
        self.name, self.url, self.login_method = name, url, login_method
        self.cache = SharedCache(max_per_minute, name)
        self.token_file = DATA_DIR / f"{name}-token.json"
        self._lock = threading.Lock()
        self._saved: dict = {}

    def _post(self, method: str, fields: dict[str, str]):
        QUOTA.take(self.name)
        boundary = secrets.token_hex(16)
        body = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                       for k, v in fields.items()) + f"--{boundary}--\r\n"
        req = urllib.request.Request(f"{self.url}/{method}", data=body.encode(), headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}", "Accept": "application/json",
            "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raw = e.read()
            if b"errorMessage" not in raw:
                raise LiveDataError(f"NJ Transit's {self.name} data isn't available (HTTP {e.code}).") from e
        except OSError as e:
            raise LiveDataError(f"NJ Transit's {self.name} data isn't available ({e}).") from e
        try:
            return json.loads(raw)
        except ValueError as e:
            raise LiveDataError(f"NJ Transit's {self.name} data couldn't be read.") from e

    def _token(self, refused: str | None = None) -> str:
        """The stored token, or a new one if it's old or was just refused."""
        login = credentials()
        if login is None:
            raise NoLogin()
        with self._lock:
            if (s := self._saved).get("user") == login[0] and s["token"] != refused and time.time() - s["at"] < TOKEN_SECONDS:
                return s["token"]
            try:
                saved = json.loads(self.token_file.read_text())
            except (OSError, ValueError):
                saved = {}
            now = time.time()
            if saved.get("user") == login[0] and saved.get("token") not in (None, refused) and now - saved["at"] < TOKEN_SECONDS:
                self._saved = saved
                return saved["token"]
            logins = [t for t in saved.get("logins", []) if now - t < 24 * 3600] if saved.get("user") == login[0] else []
            if len(logins) >= MAX_LOGINS_PER_DAY:
                raise LiveDataError(f"NJ Transit's {self.name} data is paused: it keeps refusing this server's login.")
            QUOTA.check(self.name)  # an attempt that can't be sent shouldn't count as a login
            saved = {"user": login[0], "logins": logins + [now]}
            self._save(saved)  # first, so that an attempt that fails is counted
            r = self._post(self.login_method, {"username": login[0], "password": login[1]})
            token = r.get("UserToken") if isinstance(r, dict) else None
            if not token or str(r.get("Authenticated")).lower() != "true":
                why = r.get("errorMessage") if isinstance(r, dict) else None
                raise LiveDataError(f"NJ Transit refused this server's {self.name} login" + (f": {why}" if why else "."))
            self._saved = saved | {"token": token, "at": now}
            self._save(self._saved)
            return token

    def _save(self, d: dict) -> None:
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_file.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            json.dump(d, fh)
        tmp.replace(self.token_file)

    def fetch(self, method: str, **params: str) -> Any:
        """NJ Transit's answer, asked for now. Tools use call, which shares answers."""
        token = self._token()
        r = self._post(method, {"token": token, **params})
        error = r.get("errorMessage") if isinstance(r, dict) else None
        if r is None or (error and "token" in error.lower()):
            r = self._post(method, {"token": self._token(refused=token), **params})
            error = r.get("errorMessage") if isinstance(r, dict) else None
        if error:
            raise LiveDataError(f"NJ Transit's {self.name} data isn't available: {error}")
        return r

    def call(self, method: str, **params: str):
        return self.call_at(method, **params)[0]

    def call_at(self, method: str, **params: str) -> tuple[Any, datetime]:
        """(NJ Transit's answer, when it was given, which can be minutes ago)"""
        ttl = BOARD_TTL * QUOTA.stretch(self.name)
        r, at = self.cache.get(json.dumps([method, params]), lambda: (self.fetch(method, **params), when.now()), ttl, stale=OLDEST - ttl)
        if (used := _used.get()) is not None:
            used.append(at)
        return r, at


rail = Api("train", RAIL_URL, "getToken")
bus = Api("bus", BUS_URL, "authenticateUser", max_per_minute=120)


def parse_time(s: str | None) -> datetime | None:
    for fmt in ("%d-%b-%Y %I:%M:%S %p", "%m/%d/%Y %I:%M:%S %p"):
        try:
            return datetime.strptime((s or "").strip(), fmt).replace(tzinfo=when.TZ)
        except ValueError:
            pass
    return None


def minutes_late(text: str | None) -> int:
    m = re.match(r"(\d+) min late", text or "")
    return int(m.group(1)) if m else 0


def late_text(minutes: int | None) -> str | None:
    if minutes is None:
        return None
    return "on time" if minutes < 1 else f"{minutes} min late"


# ---------------------------------------------------------------------------
# Trains
# ---------------------------------------------------------------------------

# RailData's station codes, by our station names. Secaucus's levels have separate boards.
STATION_CODES = {name: codes.split() for name, codes in (x.rsplit("=", 1) for x in """
Aberdeen-Matawan=AM;Absecon=AB;Allendale=AZ;Allenhurst=AH;Anderson Street=AS;Annandale=AN;Asbury Park=AP;Atco=AO
Atlantic City Rail Terminal=AC;Avenel=AV;Basking Ridge=BI;Bay Head=BH;Bay Street=MC;Belmar=BS;Berkeley Heights=BY
Bernardsville=BV;Bloomfield=BM;Boonton=BN;Bound Brook=BK;Bradley Beach=BB;Brick Church=BU;Bridgewater=BW
Broadway Fair Lawn=BF;Campbell Hall=CB;Chatham=CM;Cherry Hill=CY;Clifton=IF;Convent Station=CN;Cranford=XC
Delawanna=DL;Denville=DV;Dover=DO;Dunellen=DN;East Orange=EO;Edison=ED;Egg Harbor City=EH;Elberon=EL;Elizabeth=EZ
Emerson=EN;Essex Street=EX;Fanwood=FW;Far Hills=FH;Garfield=GD;Garwood=GW;Gillette=GI;Gladstone=GL;Glen Ridge=GG
Glen Rock Boro Hall=GK;Glen Rock Main Line=RS;Hackettstown=HQ;Hamilton=HL;Hammonton=HN;Harriman=RM;Hawthorne=HW
Hazlet=HZ;High Bridge=HG;Highland Avenue=HI;Hillsdale=HD;Hoboken Terminal=HB;Ho-Ho-Kus=UF;Jersey Avenue=JA
Lake Hopatcong=HP;Lebanon=ON;Lincoln Park=LP;Linden=LI;Lindenwold=LW;Little Falls=FA;Little Silver=LS
Long Branch=LB;Lyndhurst=LN;Lyons=LY;Madison=MA;Mahwah=MZ;Manasquan=SQ;Maplewood=MW
Meadowlands (MetLife Stadium)=XU;Metropark=MP;Metuchen=MU;Middletown NJ=MI;Middletown NY=MD;Millburn=MB;Millington=GO
Montclair Heights=HS;Montclair State University=UV;Montvale=ZM;Morris Plains=MX;Morristown=MR;Mount Arlington=HV
Mount Olive=OL;Mount Tabor=TB;Mountain Avenue=MS;Mountain Lakes=ML;Mountain Station=MT;Mountain View=MV
Murray Hill=MH;Nanuet=NN;Netcong=NT;Netherwood=NE;New Bridge Landing=NH;New Brunswick=NB;New Providence=NV
New York Penn Station=NY;Newark Liberty International Airport=NA;Newark Broad Street=ND;Newark Penn Station=NP
North Branch=OR;North Elizabeth=NZ;Oradell=OD;Orange=OG;Otisville=OS;Park Ridge=PV;Passaic=PS;Paterson=RN;Peapack=PC
Pearl River=PQ;Pennsauken Transit Center=PN;Perth Amboy=PE;Philadelphia 30th Street=PH;Plainfield=PF;Plauderville=PL
Point Pleasant Beach=PP;Port Jervis=PO;Princeton=PR;Princeton Junction=PJ;Radburn Fair Lawn=FZ;Rahway=RH
Ramsey Main Street=RY;Ramsey Route 17=17;Raritan=RA;Red Bank=RB;Ridgewood=RW;River Edge=RG;Roselle Park=RL
Rutherford=RF;Salisbury Mills-Cornwall=CW;Secaucus Junction=SE TS;Short Hills=RT;Sloatsburg=XG;Somerville=SM
South Amboy=CH;South Orange=SO;Spring Lake=LA;Spring Valley=SV;Stirling=SG;Suffern=SF;Summit=ST;Teterboro=TE
Towaco=TO;Trenton Transit Center=TR;Tuxedo=TC;Union=US;Upper Montclair=UM;Waldwick=WK;Walnut Street=WA
Watchung Avenue=WG;Watsessing Avenue=WT;Wayne/Route 23 Transit Center=23;Wesmont=WM;Westfield=WF;Westwood=WW
White House=WH;Wood-Ridge=WR;Woodbridge=WB;Woodcliff Lake=WL
""".strip().replace("\n", ";").split(";"))}
# Tracks as the boards number them -> as the signs at the station do (from the API's manual).
_TRACKS = {("ON", "Single"): "1", ("MP", "2"): "1", ("UV", "B"): "2", ("UV", "Single"): "1", ("NA", "0"): "A",
           ("TS", "4"): "E", ("TS", "2"): "F", ("TS", "3"): "H", ("TS", "1"): "G", ("ST", "Single"): "S"}


def station_codes(name: str) -> list[str]:
    return STATION_CODES.get(name) or STATION_CODES.get(re.sub(r"\s*\(.*", "", name)) or []


@dataclass
class LiveStop:
    code: str
    name: str
    arrive: datetime | None  # expected
    depart: datetime | None  # scheduled
    departed: bool
    status: str


@dataclass
class LiveTrain:
    train: str
    destination: str
    line: str
    scheduled: datetime | None
    late: int | None  # minutes
    status: str
    track: str
    message: str
    stops: list[LiveStop] = field(default_factory=list)

    @property
    def cancelled(self) -> bool:
        return "cancel" in self.status.lower()

    @property
    def operator(self) -> str | None:
        """Whose train it is, when it isn't NJ Transit's."""
        return {"A": "Amtrak", "S": "SEPTA"}.get(self.train[:1])

    def stop(self, codes: list[str]) -> LiveStop | None:
        return next((s for s in self.stops if s.code in codes), None)


def _stops(rows) -> list[LiveStop]:
    return [LiveStop(r.get("STATION_2CHAR") or "", (r.get("STATIONNAME") or "").strip(), parse_time(r.get("TIME")),
                     parse_time(r.get("DEP_TIME")), (r.get("DEPARTED") or "").upper() == "YES", r.get("STOP_STATUS") or "")
            for r in rows or []]


def _seconds_late(s) -> int | None:
    try:
        return max(0, round(int(s) / 60))
    except (TypeError, ValueError):
        return None


def _status(s: str | None, at: datetime) -> str:
    """What a board says of a train. "in 8 Min" and "BOARDING" aren't kept once they're old."""
    s = (s or "").strip()
    old = (when.now() - at).total_seconds() > SAY_AGE
    return "" if old and re.search(r"\bmin|board|all aboard|stand ?by", s, re.I) else s


def board(name: str) -> tuple[list[LiveTrain], list[str]]:
    """(the next trains on a station's live board with their stops, its messages)."""
    trains, messages = {}, []
    for code in station_codes(name):
        r, at = rail.call_at("getTrainSchedule", station=code)
        if not isinstance(r, dict):
            raise LiveDataError("NJ Transit's train data couldn't be read.")
        for m in r.get("STATIONMSGS") or []:
            text = re.sub(r"\s+", " ", m.get("MSG_TEXT") or "").strip()
            text = re.sub(r"(?<=\w)\?(?=s\b)", "'", text)  # "Saturday?s": it loses curly apostrophes
            if text and text not in messages:
                messages.append(text)
        for i in r.get("ITEMS") or []:
            number = (i.get("TRAIN_ID") or "").strip().lstrip("0")
            if not number or number[0] == "X":  # not in passenger service
                continue
            track = (i.get("TRACK") or "").strip()
            track = "Single" if len(track) > 1 and "Single".startswith(track) else track  # it can be cut to "Si"
            trains[number] = LiveTrain(
                number, re.sub(r"\s*(?:&#9992|✈|-SEC\b|&nbsp;?).*", "", (i.get("DESTINATION") or "")).strip(),
                (i.get("LINE") or "").strip(), parse_time(i.get("SCHED_DEP_DATE")), _seconds_late(i.get("SEC_LATE")),
                _status(i.get("STATUS"), at),
                _TRACKS.get((code, track), "" if track == "Single" else track), (i.get("INLINEMSG") or "").strip(),
                _stops(i.get("STOPS")))
    return sorted(trains.values(), key=lambda t: t.scheduled or datetime.max.replace(tzinfo=when.TZ)), messages


def train_stops(number: str) -> list[LiveStop]:
    r = rail.call("getTrainStopList", train=number)
    return _stops(r.get("STOPS")) if isinstance(r, dict) else []


def train_position(number: str) -> dict | None:
    r = rail.call("getVehicleData")
    for v in r if isinstance(r, list) else []:
        if (v.get("ID") or "").strip().lstrip("0") == number:
            at = parse_time(v.get("LAST_MODIFIED"))
            d = {"status": late_text(_seconds_late(v.get("SEC_LATE"))), "next_stop": v.get("NEXT_STOP"),
                 "direction": v.get("DIRECTION"), "reported_at": when.fmt_time(at) if at else None}
            for key, col in (("lat", "LATITUDE"), ("lon", "LONGITUDE")):
                try:
                    d[key] = float(v.get(col))
                except (TypeError, ValueError):
                    pass
            return {k: x for k, x in d.items() if x is not None}
    return None


# ---------------------------------------------------------------------------
# Buses
# ---------------------------------------------------------------------------


@dataclass
class LiveBus:
    route: str  # "163"
    sign: str  # "163T"
    toward: str
    gate: str
    scheduled: datetime | None  # at this stop
    expected: datetime | None  # None if the board only repeats the timetable
    crowding: str
    vehicle: str


# Nearly every bus says HALF_EMPTY, so it may only mean that there's room.
CROWDING = {"HALF_EMPTY": "not full", "FULL": "full"}


def _said(s: str | None) -> str:
    """A field of BUSDATA's, which writes "EMPTY" for one with nothing in it."""
    s = (s or "").strip()
    return "" if s == "EMPTY" else s


def _gate(s: str) -> str:
    """"212_1" -> "212", "B_3" -> "B-3". "MKT_E" and "Market_Broad_EB" aren't on any sign."""
    if m := re.fullmatch(r"(\d{3})_\d+", s):
        return m.group(1)
    return s.replace("_", "-") if re.fullmatch(r"\d+|[A-Z](?:_?\d+)?", s) else ""


def bus_board(stop_id: str) -> tuple[list[LiveBus], str | None]:
    """(buses due at a stop in the next three hours or so, NJ Transit's message there if any)."""
    r, at = bus.call_at("getBusDV", stop=stop_id, direction="", route="", IP="")
    if not isinstance(r, dict):
        raise LiveDataError("NJ Transit's bus data couldn't be read.")
    out = []
    for t in r.get("DVTrip") or []:
        route, header = _said(t.get("public_route")).upper(), _said(t.get("header"))
        sign, _, toward = header.partition(" ")
        if not (route and re.fullmatch(rf"{re.escape(route)}[A-Z]*", sign)):  # "13V CHANCELLOR & WOOLSEY"
            sign, toward = route, header
        scheduled, vehicle = parse_time(t.get("sched_dep_time")), _said(t.get("vehicle_id"))
        status, expected = _said(t.get("departurestatus")), None
        try:
            clock = datetime.strptime(_said(t.get("departuretime")), "%I:%M %p").time()
            expected = datetime.combine((scheduled or at).date(), clock, when.TZ)
            gap = expected - (scheduled or at)  # around midnight it's another day's
            expected += timedelta(days=(gap < timedelta(hours=-12)) - (gap > timedelta(hours=12)))
        except ValueError:
            if m := re.search(r"in (\d+) min", status, re.I):
                expected = at + timedelta(minutes=int(m.group(1)))
        # A bus with no vehicle and exactly its scheduled time isn't being tracked.
        if not vehicle and expected and scheduled and expected == scheduled.replace(second=0) and "aboard" not in status.lower():
            expected = None
        out.append(LiveBus(route, sign, sign_text(toward), _gate(_said(t.get("lanegate"))), scheduled, expected,
                           CROWDING.get(_said(t.get("passload")).upper(), ""), vehicle))
    message = r.get("message")
    message = message.get("message") if isinstance(message, dict) else message
    return out, _said(message) or None


def bus_trip(number: str, due: str) -> list[tuple[str, datetime | None]]:
    """[(stop number, scheduled time)] for the trip a vehicle is on. It's asked for once a day."""
    def fetch():
        r = bus.fetch("getTripStops", internal_trip_number=number, sched_dep_time=due)
        if not isinstance(r, list):
            raise LiveDataError("NJ Transit didn't give this bus's trip.")
        return [(x.get("StopID") or "", parse_time(x.get("SchedDepTime"))) for x in r if isinstance(x, dict)]

    return bus.cache.get(f"trip {number} {due[:10]}", fetch, 12 * 3600) if number else []


def bus_positions(lat: float, lon: float, radius_m: float) -> list[dict]:
    r = bus.call("getVehicleLocations", lat=f"{lat:.4f}", lon=f"{lon:.4f}", radius=str(round(radius_m * 3.281)), mode="BUS")
    # Over a wide area each bus comes several times.
    return list({v.get("VehicleID"): v for v in r}.values()) if isinstance(r, list) else []
