"""Download timetables, keep them on disk, and notice new ones.

Each kind of feed ("rail", "bus") comes from its own URL and is cached as one file, already
converted to the form its class loads. A new timetable can be published before it starts, so
the one it replaces is kept and used until then.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable

from .gtfs import ServiceCalendar
from .when import now

log = logging.getLogger(__name__)
RETRY_SECONDS = 900  # after a failed check


class FeedUnavailable(RuntimeError):
    pass


@dataclass
class Source:
    name: str  # for messages: "bus"
    url: str
    convert: Callable[[bytes], bytes]  # the download -> what's cached
    parse: Callable[[bytes, str, float], ServiceCalendar]
    format: int = 1  # bump when convert's output changes, so old caches are replaced


class FeedManager:
    def __init__(self, sources: dict[str, Source], data_dir: Path, max_age_hours: float, user_agent: str):
        self.sources = sources
        self.dir = data_dir
        self.max_age = max_age_hours * 3600
        self.user_agent = user_agent
        self._feeds: dict[Path, tuple[float, ServiceCalendar]] = {}
        self._tried: dict[str, float] = {}
        self._locks = {k: threading.Lock() for k in sources}

    def _path(self, kind: str, slot: str = "") -> Path:
        return self.dir / f"{kind}{slot}.zip"

    def _meta(self, kind: str) -> dict:
        try:
            return json.loads((self.dir / f"{kind}.json").read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, path: Path, data: bytes) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)

    def refresh(self, kind: str) -> bool:
        """Ask the agency for a newer feed and store it. Returns whether there was one. The
        check costs almost nothing when there's none: it sends the last download's ETag."""
        src, meta = self.sources[kind], self._meta(kind)
        headers = {"User-Agent": self.user_agent}
        if self._path(kind).exists() and meta.get("format") == src.format and meta.get("url") == src.url:
            if meta.get("etag"):
                headers["If-None-Match"] = meta["etag"]
        try:
            with urllib.request.urlopen(urllib.request.Request(src.url, headers=headers), timeout=120) as resp:
                blob, etag = resp.read(), resp.headers.get("ETag")
        except urllib.error.HTTPError as e:
            if e.code != 304:
                raise
            self._save_meta(kind, {**meta, "checked": time.time()})
            return False
        data = src.convert(blob)
        new = src.parse(data, src.url, time.time())  # don't replace a good feed with a broken one
        old = self._path(kind)
        if old.exists() and not new.covers(now().date()):
            current = self._load(kind)
            if current and current.covers(now().date()):
                self._write(self._path(kind, "_in_effect"), old.read_bytes())
        self._write(old, data)
        self._save_meta(kind, {"url": src.url, "etag": etag, "format": src.format, "checked": time.time()})
        log.info("Downloaded the %s timetable (%d bytes)", src.name, len(blob))
        return True

    def _save_meta(self, kind: str, meta: dict) -> None:
        self._write(self.dir / f"{kind}.json", json.dumps(meta).encode())

    def _load(self, kind: str, slot: str = ""):
        path = self._path(kind, slot)
        if not path.exists():
            return None
        mtime = path.stat().st_mtime
        hit = self._feeds.get(path)
        if hit is None or hit[0] != mtime:
            hit = self._feeds[path] = (mtime, self.sources[kind].parse(path.read_bytes(), self.sources[kind].url, mtime))
        return hit[1]

    def get(self, kind: str, day: date | None = None):
        """The timetable of this kind for day (default today)."""
        day = day or now().date()
        with self._locks[kind]:
            meta = self._meta(kind)
            due = time.time() - meta.get("checked", 0) > self.max_age or meta.get("format") != self.sources[kind].format
            if not due:
                feed = self._load(kind)
                end = feed.feed_range()[1] if feed else None
                due = feed is None or (end is not None and end < now().date())
            if due and time.time() - self._tried.get(kind, 0) > RETRY_SECONDS:
                self._tried[kind] = time.time()
                try:
                    self.refresh(kind)
                except Exception as e:  # noqa: BLE001 - the cached feed still works
                    log.exception("Couldn't refresh the %s timetable", self.sources[kind].name)
                    if not self._path(kind).exists():
                        raise FeedUnavailable(f"The {self.sources[kind].name} timetable couldn't be downloaded ({e}).") from e
            feed = self._load(kind)
            if feed is None:
                raise FeedUnavailable(f"The {self.sources[kind].name} timetable isn't downloaded yet; try again later.")
            if not feed.covers(day):
                before = self._load(kind, "_in_effect")
                if before is not None and before.covers(day):
                    return before
            return feed


def data_dir(env: str, default: str) -> Path:
    return Path(os.environ.get(env) or Path.home() / ".cache" / default)
