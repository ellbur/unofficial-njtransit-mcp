"""Find landmarks, addresses, neighborhoods and towns with a Nominatim (OpenStreetMap)
geocoder, limited to a region.

The public server at nominatim.openstreetmap.org asks for at most one request a second, a
User-Agent naming the app, and caching; this does all three.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

PUBLIC_URL = "https://nominatim.openstreetmap.org/search"
CACHE_SECONDS = 24 * 3600
MIN_INTERVAL = 1.0  # seconds between requests, per Nominatim's usage policy
ATTRIBUTION = "Place data © OpenStreetMap contributors (ODbL)"

# Nominatim address types that are areas a rider might mean as a whole.
AREA_KINDS = {
    "neighbourhood", "quarter", "suburb", "city_district", "borough", "hamlet", "village", "town",
    "city", "municipality", "county", "state_district", "district", "administrative",
}


class GeocoderError(RuntimeError):
    pass


@dataclass
class Place:
    name: str
    display_name: str
    kind: str  # Nominatim's addresstype, e.g. "neighbourhood", "town", "road", "amenity"
    category: str  # e.g. "amenity", "tourism", "place", "boundary", "building"
    lat: float
    lon: float
    bbox: tuple[float, float, float, float] | None  # south, north, west, east
    geometry: dict | None  # GeoJSON Polygon/MultiPolygon outline, when asked for and known

    @property
    def is_area(self) -> bool:
        return self.kind in AREA_KINDS or (self.category == "boundary" and self.geometry is not None)

    def to_dict(self) -> dict:
        d = {
            "name": self.name or self.display_name.split(",")[0],
            "address": self.display_name,
            "kind": self.kind,
            "lat": round(self.lat, 6),
            "lon": round(self.lon, 6),
        }
        if self.is_area:
            d["is_area"] = True
        return d


class Geocoder:
    """viewbox is west, north, east, south. Keep it to a few km past the outermost stops: any
    wider and a short name matches some distant village before what the rider means."""

    def __init__(self, viewbox: tuple[float, float, float, float], user_agent: str, url: str = PUBLIC_URL,
                 timeout: float = 10):
        self.viewbox, self.user_agent, self.url, self.timeout = viewbox, user_agent, url, timeout
        self._cache: dict[tuple, tuple[float, list[Place]]] = {}
        self._lock = threading.Lock()
        self._last_request = 0.0

    def search(self, query: str, limit: int = 5, outline: bool = False) -> list[Place]:
        """Places in the region matching query, best first. outline=True also fetches area
        outlines (simplified), for telling what's inside a town or neighborhood."""
        key = (query.strip().lower(), limit, outline)
        params = {"q": query, "format": "jsonv2", "limit": limit, "countrycodes": "us",
                  "viewbox": ",".join(str(v) for v in self.viewbox), "bounded": 1}
        if outline:
            params.update({"polygon_geojson": 1, "polygon_threshold": 0.0005})
        url = self.url + ("&" if "?" in self.url else "?") + urllib.parse.urlencode(params)
        with self._lock:  # also spaces requests MIN_INTERVAL apart
            hit = self._cache.get(key)
            if hit and hit[0] > time.time():
                return hit[1]
            wait = self._last_request + MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": self.user_agent, "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
            except (urllib.error.URLError, OSError, ValueError) as e:
                raise GeocoderError(f"Couldn't look up places ({e}).") from e
            places = [p for p in (_place(r) for r in data if isinstance(r, dict)) if p] if isinstance(data, list) else []
            places = in_named_state(query, places)
            if len(self._cache) > 1000:
                self._cache.clear()
            self._cache[key] = (time.time() + CACHE_SECONDS, places)
            return places


_STATES = {"NJ": "New Jersey", "NY": "New York", "PA": "Pennsylvania", "DE": "Delaware", "CT": "Connecticut",
           "MA": "Massachusetts", "MD": "Maryland", "DC": "District of Columbia", "VA": "Virginia", "FL": "Florida",
           "CA": "California", "IL": "Illinois", "RI": "Rhode Island", "TX": "Texas", "OH": "Ohio", "GA": "Georgia"}


def in_named_state(query: str, places: list[Place]) -> list[Place]:
    """places, without those outside the state the query ends with. The search ignores words it
    can't match, so in a region without Boston, "Boston, MA" finds a Boston Road."""
    m = re.search(r",\s*([A-Za-z .]+?)\s*(?:\d{5}(?:-\d{4})?)?$", query.strip())
    end = m.group(1).replace(".", "") if m else ""
    state = _STATES.get(end.upper()) or next((s for s in _STATES.values() if s.lower() == end.lower()), None)
    return [p for p in places if state in p.display_name] if state else places


def _place(r: dict) -> Place | None:
    try:
        lat, lon = float(r["lat"]), float(r["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    try:
        s, n, w, e = (float(v) for v in r.get("boundingbox") or ())
        bbox = (s, n, w, e)
    except ValueError:
        bbox = None
    geometry = r.get("geojson")
    if not (isinstance(geometry, dict) and geometry.get("type") in ("Polygon", "MultiPolygon")):
        geometry = None
    return Place(
        str(r.get("name") or ""),
        str(r.get("display_name") or ""),
        str(r.get("addresstype") or r.get("type") or ""),
        str(r.get("category") or r.get("class") or ""),
        lat,
        lon,
        bbox,
        geometry,
    )


def contains(geometry: dict, lat: float, lon: float) -> bool:
    """Whether a GeoJSON Polygon or MultiPolygon contains the point (even-odd rule, holes
    included)."""
    polygons = [geometry["coordinates"]] if geometry["type"] == "Polygon" else geometry["coordinates"]
    inside = False
    for rings in polygons:
        for ring in rings:
            for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
                if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
                    inside = not inside
    return inside
