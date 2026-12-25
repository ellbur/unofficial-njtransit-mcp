"""Timetables made for one day, like New Year's Eve, which NJ Transit gives only as PDFs.

pdf_tables.py reads a PDF, but it lists only a route's main stops. So each bus in it is matched to
the ordinary bus most like it: on the same route, calling at the same main stops, taking about as
long, at about that time of day. The new bus gets that one's stops, with the PDF's times at the
main stops and estimates between them. Most are ordinary buses with nothing changed.

The PDFs and what was read from them are kept in the data directory. They're made for one date
and taken to be right for KEEP_DAYS.
"""

from __future__ import annotations

import json
import logging
import multiprocessing
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import asdict
from datetime import date
from difflib import SequenceMatcher
from pathlib import Path

from transit_core.bus import street_parts
from transit_core.cache import LiveDataError
from transit_core.names import normalize

from . import alerts, feeds, pdf_tables

log = logging.getLogger(__name__)
KEEP_DAYS = 60
WAIT_SECONDS = 20  # how long the first question about such a day waits for its timetables
RETRY_SECONDS = 6 * 3600  # for PDFs that couldn't be had or read
MAX_UNMATCHED = 0.1  # of a route's buses; with more, the PDF is only linked
_lock = threading.Lock()
_jobs: dict[tuple, threading.Thread] = {}
_tried: dict[tuple, float] = {}


# ---------------------------------------------------------------------------
# Getting the PDFs
# ---------------------------------------------------------------------------


def _folder(day: date) -> Path:
    return feeds.DATA_DIR / "special-timetables" / day.isoformat()


def _parse(path: str, day: date, name: str) -> list[dict]:
    """In a process of its own: it takes a second or two of work for each PDF."""
    return [asdict(t) for t in pdf_tables.read(Path(path).read_bytes(), day, name)]


def tables(day: date, name: str, urls: set[str]) -> dict[str, list[pdf_tables.Table]]:
    """{PDF's address: its tables}, from disk or NJ Transit. One that can't be had or read is left out."""
    folder = _folder(day)
    folder.mkdir(parents=True, exist_ok=True)
    out, todo = {}, []
    for url in sorted(urls):
        stem = re.sub(r"[^\w-]", "_", url.rsplit("/", 1)[-1].removesuffix(".pdf"))
        saved = folder / f"{stem}.json"
        try:
            data = json.loads(saved.read_text())
            if data["url"] == url and time.time() - saved.stat().st_mtime < KEEP_DAYS * 86400:
                out[url] = _tables(data["tables"])
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        todo.append((url, folder / f"{stem}.pdf", saved))
    if not todo:
        return out

    def download(job):
        url, pdf, _ = job
        try:
            pdf.write_bytes(alerts._get(url))
            return job
        except (LiveDataError, OSError) as e:
            log.warning("%s couldn't be downloaded: %s", url, e)

    with ThreadPoolExecutor(4) as pool:
        got = [job for job in pool.map(download, todo) if job]
    with ProcessPoolExecutor(2, mp_context=multiprocessing.get_context("spawn")) as pool:
        jobs = [(url, saved, pool.submit(_parse, str(pdf), day, name)) for url, pdf, saved in got]
        for url, saved, job in jobs:
            try:
                found = job.result(timeout=120)
            except Exception as e:  # whatever a strange PDF brings: its route keeps the link to it
                log.warning("%s couldn't be read: %s", url, e)
                continue
            saved.write_text(json.dumps({"url": url, "tables": found}))
            out[url] = _tables(found)
    return out


def _tables(data: list[dict]) -> list[pdf_tables.Table]:
    return [pdf_tables.Table(t["direction"], [tuple(s) for s in t["stops"]], [pdf_tables.Row(**r) for r in t["rows"]])
            for t in data]


# ---------------------------------------------------------------------------
# Matching them to ordinary buses
# ---------------------------------------------------------------------------


class _Names:
    """Whether a main stop, as a PDF names it, is a stop in the timetable."""

    def __init__(self, feed):
        self.feed = feed
        self.plain = [normalize(s["name"]) for s in feed.stops]
        self._known: dict[tuple, int] = {}

    def cost(self, town: str, name: str, stop: int) -> int | None:
        """0 for the same name, 1 for one that's close enough, None for another stop."""
        key = (town, name, stop)
        if key not in self._known:
            self._known[key] = self._compare(town, name, stop)
        c = self._known[key]
        return None if c < 0 else c

    def _compare(self, town: str, name: str, stop: int) -> int:
        a, b = normalize(name), self.plain[stop]
        if a == b:
            return 0
        x, y = ({normalize(p) for p in street_parts(n)} for n in (name, self.feed.stops[stop]["name"]))
        if len(x) > 1 and x == y:
            return 1
        hub = self.feed.hub_of(self.feed.stops[stop])
        if hub:
            words = set(normalize(f"{town} {name}").split())
            return 1 if set(normalize(hub.split(",")[0]).split()) <= words else -1
        if re.findall(r"\d+", a) != re.findall(r"\d+", b):  # 5th St isn't 15th St
            return -1
        return 1 if SequenceMatcher(None, a, b).ratio() >= 0.85 else -1


def _place(names: _Names, wanted: list[tuple[str, str]], pattern: tuple[int, ...]) -> tuple[int, list[int | None]]:
    """The best way to find the wanted stops, in order, along a bus's stops: (cost, the position
    of each, None if it isn't there). Leaving one out costs 10."""
    n = len(pattern)
    best: list[tuple[int, list[int | None]]] = [(0, [])] * (n + 1)  # using only the first i stops
    for town, name in wanted:
        new = []
        for i in range(n + 1):
            choice = (best[i][0] + 10, best[i][1] + [None])
            if i:
                if new[i - 1][0] < choice[0]:
                    choice = new[i - 1]
                c = names.cost(town, name, pattern[i - 1])
                if c is not None and best[i - 1][0] + c < choice[0]:
                    choice = (best[i - 1][0] + c, best[i - 1][1] + [i - 1])
            new.append(choice)
        best = new
    return best[n]


def match(feed, route: str, found: list[pdf_tables.Table], names: _Names | None = None) -> tuple[list[tuple[int, list[int], list[bool]]], int]:
    """([(the ordinary trip it's like, its time at each stop in seconds, which are estimates)], how
    many buses couldn't be matched)."""
    names = names or _Names(feed)
    patterns: dict[tuple[int, ...], list[int]] = defaultdict(list)
    for i, t in enumerate(feed.trips):
        if t.route == route and not feed.is_added(i):
            a = feed.trip_first[i]
            patterns[tuple(feed.st_stop[a:a + feed.trip_count[i]])].append(i)
    out, unmatched = [], 0
    for table in found:
        placed: dict[tuple, list] = {}
        for row in table.rows:
            if row.route != route:
                continue
            cols = tuple(c for c, t in enumerate(row.times) if t is not None)
            times = [row.times[c] for c in cols]
            if cols not in placed:
                placed[cols] = []
                skipped = [table.stops[c] for c in range(len(table.stops)) if c not in cols]
                for p, trips in patterns.items():
                    cost, at = _place(names, [table.stops[c] for c in cols], p)
                    have = [x for x in at if x is not None]
                    if len(have) < 2 or len(have) < 0.6 * len(cols):
                        continue
                    # Stops it makes that the PDF says this bus doesn't, and any past its ends.
                    cost += 10 * sum(any(names.cost(*s, x) == 0 for x in p[have[0]:have[-1] + 1]) for s in skipped)
                    cost += have[0] + len(p) - 1 - have[-1]
                    placed[cols].append((cost, at, trips))
            sign = route + "".join(ch for ch in row.letters if ch.isupper())
            best = None
            for cost, at, trips in placed[cols]:
                pairs = [(x, t) for x, t in zip(at, times) if x is not None]
                x0, t0 = pairs[0]
                for i in trips:
                    a = feed.trip_first[i]
                    began = feed.st_time[a + x0] / 60
                    off = sum(abs(feed.st_time[a + x] / 60 - began - (t - t0)) for x, t in pairs) / len(pairs)
                    score = cost + off + abs(began - t0) / 60 + (feed.trips[i].sign != sign) * 3
                    if best is None or score < best[0]:
                        best = (score, i, pairs)
            if best is None:
                unmatched += 1
            else:
                out.append((best[1], *_times(feed, best[1], best[2])))
    return out, unmatched


def _times(feed, trip: int, pairs: list[tuple[int, int]]) -> tuple[list[int], list[bool]]:
    """Times at every stop, from the printed ones: between two, each keeps its share of the time
    the ordinary bus takes. Nothing is an estimate if the bus is an ordinary one, unchanged."""
    a = feed.trip_first[trip]
    usual = [feed.st_time[a + k] for k in range(feed.trip_count[trip])]
    # Printed times are whole minutes, so an ordinary one that rounds to it is the same.
    if all(usual[x] // 60 == t for x, t in pairs):
        return usual, [False] * len(usual)
    known = [(x, t * 60) for x, t in pairs]
    out = []
    for k, u in enumerate(usual):
        before = next(((x, t) for x, t in reversed(known) if x <= k), None)
        after = next(((x, t) for x, t in known if x >= k), None)
        if before is None or after is None:
            x, t = before or after
            out.append(t + u - usual[x])
        elif before[0] == after[0]:
            out.append(before[1])
        else:
            (x, s), (y, e) = before, after
            span = usual[y] - usual[x]
            share = (u - usual[x]) / span if span else (k - x) / (y - x)
            out.append(round(s + share * (e - s)))
    at = {x for x, _ in pairs}
    return out, [k not in at for k in range(len(usual))]


# ---------------------------------------------------------------------------
# Putting them in the timetable
# ---------------------------------------------------------------------------


def _load(feed, h) -> None:
    done = dict(feed.special.get(h.day, {}))
    try:
        found = tables(h.day, h.name, {u for r, u in h.timetables.items() if r not in done})
        names = _Names(feed)
        for route, url in h.timetables.items():
            if route in done or route not in feed.routes or url not in found:
                continue
            buses, unmatched = match(feed, route, found[url], names)
            if not buses or unmatched > MAX_UNMATCHED * (len(buses) + unmatched):
                log.warning("Route %s's timetable for %s doesn't fit its stops: %d of %d buses matched", route, h.day,
                            len(buses), len(buses) + unmatched)
                continue
            service = f"special {h.day} {route}"
            feed.add_trips(service, buses)
            done[route] = service
    except Exception:
        log.exception("The special timetables for %s couldn't all be loaded", h.day)
    feed.special[h.day] = done
    _tried[id(feed), h.day] = time.monotonic()


def services(feed, h, wait: float = WAIT_SECONDS) -> dict[str, str] | None:
    """{route: its service for the day}, for the routes whose special timetable could be read;
    None while they're being read, which takes half a minute or so the first time."""
    if not h.timetables:
        return {}
    key = (id(feed), h.day)
    with _lock:
        job, done = _jobs.get(key), feed.special.get(h.day)
        missing = done is None or (set(h.timetables) & set(feed.routes) - set(done)
                                   and time.monotonic() - _tried.get(key, 0) > RETRY_SECONDS)
        if missing and not (job and job.is_alive()):
            job = _jobs[key] = threading.Thread(target=_load, args=(feed, h), daemon=True)
            job.start()
    if done is None:
        job.join(wait)
    return feed.special.get(h.day)
