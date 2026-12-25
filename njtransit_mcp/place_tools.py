"""Finding stops by place: landmarks, addresses, streets, coordinates, towns."""

from __future__ import annotations

import os
import re
from collections import Counter

from transit_core import geocode, places
from transit_core.bus import route_order, street_parts
from transit_core.gtfs import meters
from transit_core.names import normalize

from .feeds import FEEDS, LINES, USER_AGENT

# West, north, east, south: New Jersey, Manhattan, Port Jervis's line and Philadelphia.
GEOCODER = geocode.Geocoder((-75.65, 41.50, -73.85, 38.90), USER_AGENT,
                            os.environ.get("NJTRANSIT_GEOCODER_URL", geocode.PUBLIC_URL))
STOP_ID_NOTE = ("A stop's stop_id works as the stop in its mode's tools: train_schedule, next_trains and "
                "station_departures for train; bus_schedule and bus_departures for bus.")
_index: tuple[tuple, places.StopIndex] | None = None


def index() -> places.StopIndex:
    global _index
    rail, bus = FEEDS.get("rail"), FEEDS.get("bus")
    if _index is None or _index[0] != (id(rail), id(bus)):
        x = places.StopIndex(["train", "bus"])
        for s in rail.stations.values():
            x.add("train", s.stop_id, s.name, s.lat, s.lon, sorted(LINES[c].name for c in s.lines))
        for c in bus.corners:
            streets = street_parts(bus.stops[c.stops[0]]["name"])
            x.add("bus", c.stop_id, c.name, c.lat, c.lon, sorted(c.routes, key=route_order), streets, c.town)
        _index = ((id(rail), id(bus)), x)
    return _index[1]


def _search(query: str) -> list[geocode.Place]:
    """The map doesn't know "downtown Newark", and finds a Newark Street instead: use the town."""
    m = re.match(r"(?:downtown|central|center of|centre of)\s+(.+)", query.strip(), re.I)
    if m and (areas := [p for p in GEOCODER.search(m.group(1)) if p.is_area]):
        return areas
    return GEOCODER.search(query)


def _bound(corner_id: str) -> str | None:
    """Which way a corner's buses go, when it's known for all its stops: "eastbound only"."""
    bus = FEEDS.get("bus")
    i = bus.stop_index.get(corner_id)
    if i is None:
        return None
    ways = {m.group(1) if (m := re.search(r"for (\w+bound) buses", bus.where(s) or "")) else None
            for s in bus.corners[bus.corner_of[i]].stops}
    if None in ways:
        return None
    return " and ".join(sorted(ways)) + (" only" if len(ways) == 1 else "")


def _stop_dict(s: places.Located, m: float | None = None) -> dict:
    d = s.to_dict(m)
    if s.mode == "bus" and (way := _bound(s.stop_id)):
        d["buses_go"] = way
    return d


def _anchor(place, lat, lon, result: dict) -> tuple[float, float] | None:
    if lat is not None and lon is not None:
        return lat, lon
    if not place:
        return None
    found = _search(place)
    if not found:
        raise ValueError(f"No place in NJ Transit's region matches '{place}'. Try a more specific name, an address "
                         "with its town, or coordinates.")
    result["place"] = found[0].to_dict()
    if len(found) > 1:
        result["other_places"] = [p.to_dict()["address"] + f" ({p.kind})" for p in found[1:]]
    result["attribution"] = geocode.ATTRIBUTION
    return found[0].lat, found[0].lon


def find_place(query: str) -> dict:
    result: dict = {"query": query}
    try:
        found = _search(query)
        result["places"] = [p.to_dict() for p in found]
        if found:
            result["attribution"] = geocode.ATTRIBUTION
    except geocode.GeocoderError as e:
        result["places_error"] = f"{e} Stops can still be found by name, street or coordinates."
    named = index().named(query)
    if named:
        result["stops_named_like_it"] = [s.to_dict() for s in named]
        result["note"] = STOP_ID_NOTE
    elif not result.get("places"):
        result["note"] = "Nothing found. Try a more specific name, an address with its town, or coordinates."
    return result


def stops_near(lat, lon, place, radius_m, modes, limit) -> dict:
    result: dict = {}
    try:
        point = _anchor(place, lat, lon, result)
    except (geocode.GeocoderError, ValueError) as e:
        return {"error": str(e)}
    if point is None:
        return {"error": "Give lat and lon, or a place."}
    lat, lon = point
    radius = max(50, min(radius_m, 3000))
    x = index()
    near = x.near(lat, lon, radius, modes)
    result |= {"lat": lat, "lon": lon, "radius_m": radius, "stops": [_stop_dict(s, m) for m, s in near[:limit]]}
    if radius != radius_m:
        result["radius_note"] = f"radius_m must be 50 to 3000, so this is {radius}."
    if len(near) > limit:
        result["more_nearby"] = len(near) - limit
    routes: dict[str, dict] = {}
    for m, s in near:
        if s.mode == "bus":
            for r in s.lines:
                if r not in routes:
                    way = _bound(s.stop_id)
                    routes[r] = {"route": r, "nearest_stop": s.name, "stop_id": s.stop_id, "distance_m": round(m),
                                 "walk_min": places.walk_minutes(m), **({"buses_go": way} if way else {})}
    if routes:
        result["bus_routes"] = list(routes.values())
    for mode, key in (("train", "nearest_train_station"), ("bus", "nearest_bus_stop")):
        if (not modes or mode in modes) and not any(s.mode == mode for _, s in near):
            hit = x.nearest(lat, lon, mode)
            if hit and hit[0] <= 25_000:
                result[key] = hit[1].to_dict(hit[0])
    result["note"] = STOP_ID_NOTE + (" walk_min is an estimate from the straight-line distance. buses_go is the way buses run "
                                     "there: with only one, the other way's stop is nearby, often on the next street.")
    return result


def stops_on_street(street, town, place, lat, lon, radius_m, limit) -> dict:
    result: dict = {"street": street}
    try:
        point = _anchor(place, lat, lon, result)
    except (geocode.GeocoderError, ValueError) as e:
        return {"error": str(e)}
    matched, stretches = index().on_street(street, ["bus"])
    if town:
        want = normalize(town)
        towns = sorted({s.town for st in stretches for s in st})
        stretches = [[s for s in st if normalize(s.town).startswith(want)] for st in stretches]
        if not any(stretches) and towns:
            result["towns_with_this_street"] = towns[:40]
    if point:
        stretches = [[s for s in st if meters(*point, s.lat, s.lon) <= radius_m] for st in stretches]
    stretches = [st for st in stretches if st]
    if point:
        stretches.sort(key=lambda st: min(meters(*point, s.lat, s.lon) for s in st))
    if not stretches:
        result |= {"stretches": [], "note": f"No bus stops on '{street}'{' there' if town or point else ''}."}
        return result
    core = places.street_core(matched)

    def cross(s: places.Located) -> str:
        return " & ".join(sorted(v for k, v in s.streets.items() if k != matched and places.street_core(k) != core)) or s.name

    result["stretches"] = []
    for st in stretches[:5]:
        entry = {
            "towns": list(dict.fromkeys(s.town for s in st if s.town)), "from": cross(st[0]), "to": cross(st[-1]),
            "runs": places.direction(st), "stop_count": len(st),
            "routes": sorted({r for s in st for r in s.lines}, key=route_order),
            "stops": [{"cross_street": cross(s), "name": s.name, "stop_id": s.stop_id, "routes": s.lines,
                       **({"buses_go": way} if (way := _bound(s.stop_id)) else {})} for s in st[:limit]],
        }
        if len(st) > limit:
            entry["stops_not_listed"] = len(st) - limit
        result["stretches"].append(entry)
    if len(stretches) > 5:
        result["other_stretches"] = [{"towns": sorted({s.town for s in st}), "stop_count": len(st)} for st in stretches[5:25]]
        result["note"] = "This street name is in many towns; pass town for one that isn't listed in full. " + STOP_ID_NOTE
    else:
        result["note"] = STOP_ID_NOTE
    return result


_AREA_RADIUS = {"neighbourhood": 700, "quarter": 700, "suburb": 1200, "city_district": 1500, "hamlet": 1000,
                "village": 1500, "town": 2000}


def transit_in_area(place, modes) -> dict:
    try:
        found = GEOCODER.search(place, outline=True)
    except geocode.GeocoderError as e:
        return {"error": str(e)}
    if not found:
        return {"error": f"No place in NJ Transit's region matches '{place}'."}
    p = next((x for x in found if x.is_area), found[0])
    result: dict = {"place": p.to_dict()}
    if others := [x for x in found if x is not p]:
        result["other_places"] = [x.to_dict()["address"] + f" ({x.kind})" for x in others]
    result["attribution"] = geocode.ATTRIBUTION
    south, north, west, east = p.bbox or (-90, 90, -180, 180)
    if p.geometry:
        result["boundary"] = "its outline"

        def test(lat, lon):
            return south <= lat <= north and west <= lon <= east and geocode.contains(p.geometry, lat, lon)
    elif p.bbox and meters(south, west, north, east) >= 300:
        result["boundary"] = "its bounding box"

        def test(lat, lon):
            return south <= lat <= north and west <= lon <= east
    else:
        radius = _AREA_RADIUS.get(p.kind, 800)
        result["boundary"] = f"{radius} m around its center (the map has no outline for it)"

        def test(lat, lon):
            return meters(p.lat, p.lon, lat, lon) <= radius
    x = index()
    inside = x.inside(test, modes)
    if not modes or "train" in modes:
        # A station named for the place but just over its line is still what a rider means.
        named = [s for s in x.named(p.name, ["train"]) if s not in inside and meters(p.lat, p.lon, s.lat, s.lon) <= 3000]
        result["stations"] = [s.to_dict() for s in inside if s.mode == "train"]
        result["stations"] += [{**s.to_dict(), "just_outside": True} for s in named]
        if not result["stations"] and (hit := x.nearest(p.lat, p.lon, "train")) and hit[0] <= 25_000:
            result["nearest_train_station"] = hit[1].to_dict(hit[0])
    if not modes or "bus" in modes:
        counts = Counter(r for s in inside if s.mode == "bus" for r in s.lines)
        result["bus_routes"] = [{"route": r, "stops_in_area": n}
                                for r, n in sorted(counts.items(), key=lambda kv: (-kv[1], route_order(kv[0])))]
    result["note"] = "For particular stops, use stops_near or stops_on_street. " + STOP_ID_NOTE
    return result
