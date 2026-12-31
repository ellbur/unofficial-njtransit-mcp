"""Keep an agency's daily limit on requests, across restarts and every server on this machine.

Requests are counted by the hour in a small SQLite file. A limit covers the last 24 hours, not a
calendar day, so it holds whenever the agency starts its day.

As a limit fills up, stretch() says how many times longer to share each answer, so that riders get
data a few minutes old and not none. It stays up for days after a busy one, since the next is
likely to be busy too, and going back to the usual time each morning would only fill it again.

SQLite needs file locks, which a cloud storage bucket mounted as a folder doesn't have. There, each
server counts in a file on its own disk and writes totals to a JSON file of its own in the shared
folder, reading the others'. It writes a few requests ahead, so a server that dies has counted too many, not too few.
"""

from __future__ import annotations

import atexit
import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

from .cache import LiveDataError

log = logging.getLogger(__name__)
MAX_STRETCH = 10  # reached when a limit is 90% used
STRETCH_FROM, STRETCH_FULL = 0.5, 0.9
STRETCH_DAYS = 7  # for the most to wear off, after the traffic does
AHEAD = 20  # requests written to the shared folder before they're sent
OTHERS_SECONDS = 60  # how often to read other servers' totals
GONE_SECONDS = 15 * 60  # a server's file this old is taken over by the next to start


class DailyQuota:
    def __init__(self, path: Path, total: int, each: dict[str, int] | None = None, shared: Path | None = None):
        """At most total requests in 24 hours, and at most each[kind] of a kind. With shared, a folder
        that servers on other machines use too, path must be on this server's own disk, and new."""
        self.path, self.total, self.each, self.shared = path, total, each or {}, shared
        self.mine = shared / f"{uuid.uuid4().hex}.json" if shared else None
        self._others: dict[str, dict] | None = None  # {file name: what it says}
        self._read_at = 0.0
        self._ahead: dict[tuple[int, str], int] = {}
        if shared:
            atexit.register(self._settle)

    def _open(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.execute("CREATE TABLE IF NOT EXISTS sent (hour INTEGER, kind TEXT, n INTEGER, PRIMARY KEY (hour, kind))")
        # The highest stretch so far, as a power of MAX_STRETCH, and when it was that.
        db.execute("CREATE TABLE IF NOT EXISTS stretch (kind TEXT PRIMARY KEY, power REAL, at REAL)")
        return db

    def _used(self, db: sqlite3.Connection) -> dict[str, int]:
        # 25 hours, as the oldest is partly inside the last 24.
        since = int(time.time() // 3600) - 24
        elsewhere = self._elsewhere(db)  # first, as it can add to this server's own
        used = dict(db.execute("SELECT kind, SUM(n) FROM sent WHERE hour >= ? GROUP BY kind", (since,)))
        for d in elsewhere.values():
            for hour, kind, n in d["sent"]:
                if hour >= since:
                    used[kind] = used.get(kind, 0) + n
        return used

    def _elsewhere(self, db: sqlite3.Connection) -> dict[str, dict]:
        """What the other servers' files say. The first time, those of servers that are gone become part of this one's."""
        if not self.shared or (self._others is not None and time.time() - self._read_at < OTHERS_SECONDS):
            return self._others or {}
        self.shared.mkdir(parents=True, exist_ok=True)
        found, gone = {}, []
        for f in self.shared.glob("*.json"):
            if f == self.mine:
                continue
            try:
                age, d = time.time() - f.stat().st_mtime, json.loads(f.read_text())
            except FileNotFoundError:  # another server just took it over
                continue
            if self._others is None and age > GONE_SECONDS:
                gone.append(f)
                for hour, kind, n in d["sent"]:
                    db.execute("INSERT INTO sent VALUES (?, ?, ?) ON CONFLICT DO UPDATE SET n = n + excluded.n", (hour, kind, n))
                for kind, power, at in d["stretch"]:
                    if self._worn(power, at) > self._worn(*self._stored(db, kind)):
                        db.execute("INSERT OR REPLACE INTO stretch VALUES (?, ?, ?)", (kind, power, at))
            else:
                found[f.name] = d
        if gone:
            self._write(db)
            for f in gone:
                f.unlink(missing_ok=True)
        self._others, self._read_at = found, time.time()
        return found

    def _write(self, db: sqlite3.Connection) -> None:
        sent = [(h, k, max(n, self._ahead.get((h, k), 0))) for h, k, n in db.execute("SELECT hour, kind, n FROM sent")]
        self.mine.write_text(json.dumps({"sent": sent, "stretch": list(db.execute("SELECT kind, power, at FROM stretch"))}))

    def _settle(self) -> None:
        """On the way out, write what was really sent."""
        if self._ahead:
            self._ahead = {}
            try:
                with closing(self._open()) as db:
                    self._write(db)
            except (sqlite3.Error, OSError) as e:
                log.warning("The count of requests wasn't settled: %s", e)

    @staticmethod
    def _worn(power: float, at: float) -> float:
        return max(0, power - (time.time() - at) / 86400 / STRETCH_DAYS)

    @staticmethod
    def _stored(db: sqlite3.Connection, kind: str) -> tuple[float, float]:
        return db.execute("SELECT power, at FROM stretch WHERE kind = ?", (kind,)).fetchone() or (0, 0)

    def used(self) -> dict[str, int]:
        """{kind: requests in the last 24 hours}"""
        with closing(self._open()) as db:
            db.execute("BEGIN IMMEDIATE")
            used = self._used(db)
            db.execute("COMMIT")
            return used

    def _power(self, db: sqlite3.Connection, kind: str, used: dict[str, int]) -> tuple[float, float]:
        """The stretch as a power of MAX_STRETCH, 0 to 1: (what today's use calls for, what's left of an earlier one)."""
        full = max(sum(used.values()) / self.total, used.get(kind, 0) / self.each.get(kind, self.total))
        return min(1, max(0, (full - STRETCH_FROM) / (STRETCH_FULL - STRETCH_FROM))), self._worn(*self._stored(db, kind))

    def stretch(self, kind: str) -> float:
        """How many times longer than usual to share an answer: 1 to MAX_STRETCH."""
        try:
            with closing(self._open()) as db:
                db.execute("BEGIN IMMEDIATE")
                power = max(self._power(db, kind, self._used(db)))
                db.execute("COMMIT")
                return MAX_STRETCH ** power
        except (sqlite3.Error, OSError, ValueError):
            return 1  # take() says what's wrong

    def _check(self, used: dict[str, int], kind: str) -> None:
        if sum(used.values()) >= self.total or used.get(kind, 0) >= self.each.get(kind, self.total):
            log.warning("The daily request limit was reached: %s", used)
            raise LiveDataError(f"Live {kind} data is paused: this server's daily limit of requests, shared by all its "
                                "users, was reached. Try again in an hour or more.")

    def check(self, kind: str) -> None:
        """Raise LiveDataError if there's no request left."""
        self._run(kind, count=False)

    def take(self, kind: str) -> None:
        """Count a request that's about to be sent, or raise LiveDataError if there's none left."""
        self._run(kind, count=True)

    def _run(self, kind: str, count: bool) -> None:
        try:
            with closing(self._open()) as db:
                db.execute("BEGIN IMMEDIATE")  # so that two servers can't both take the last one
                used = self._used(db)
                self._check(used, kind)
                if count:
                    hour = int(time.time() // 3600)
                    db.execute("INSERT INTO sent VALUES (?, ?, 1) ON CONFLICT DO UPDATE SET n = n + 1", (hour, kind))
                    now, before = self._power(db, kind, used)
                    if now > before:
                        db.execute("INSERT OR REPLACE INTO stretch VALUES (?, ?, ?)", (kind, now, time.time()))
                    db.execute("DELETE FROM sent WHERE hour < ?", (hour - 48,))
                    if self.shared:
                        n = db.execute("SELECT n FROM sent WHERE hour = ? AND kind = ?", (hour, kind)).fetchone()[0]
                        if n > self._ahead.get((hour, kind), 0):
                            self._ahead = {k: v for k, v in self._ahead.items() if k[0] == hour} | {(hour, kind): n + AHEAD - 1}
                            self._write(db)
                db.execute("COMMIT")
        except (sqlite3.Error, OSError, ValueError, KeyError) as e:  # a request that can't be counted isn't sent
            log.error("Requests can't be counted in %s: %s", self.path, e)
            raise LiveDataError(f"Live {kind} data is paused: this server couldn't count its requests.") from e
