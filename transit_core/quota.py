"""Keep an agency's daily limit on requests, across restarts and every server on this machine.

Requests are counted by the hour in a small SQLite file. A limit covers the last 24 hours, not a
calendar day, so it holds whenever the agency starts its day.

As a limit fills up, stretch() says how many times longer to share each answer, so that riders get
data a few minutes old and not none. It stays up for days after a busy one, since the next is
likely to be busy too, and going back to the usual time each morning would only fill it again.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from .cache import LiveDataError

log = logging.getLogger(__name__)
MAX_STRETCH = 10  # reached when a limit is 90% used
STRETCH_FROM, STRETCH_FULL = 0.5, 0.9
STRETCH_DAYS = 7  # for the most to wear off, after the traffic does


class DailyQuota:
    def __init__(self, path: Path, total: int, each: dict[str, int] | None = None):
        """At most total requests in 24 hours, and at most each[kind] of a kind."""
        self.path, self.total, self.each = path, total, each or {}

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
        return dict(db.execute("SELECT kind, SUM(n) FROM sent WHERE hour >= ? GROUP BY kind", (since,)))

    def used(self) -> dict[str, int]:
        """{kind: requests in the last 24 hours}"""
        with closing(self._open()) as db:
            return self._used(db)

    def _power(self, db: sqlite3.Connection, kind: str, used: dict[str, int]) -> tuple[float, float]:
        """The stretch as a power of MAX_STRETCH, 0 to 1: (what today's use calls for, what's left of an earlier one)."""
        full = max(sum(used.values()) / self.total, used.get(kind, 0) / self.each.get(kind, self.total))
        power, at = db.execute("SELECT power, at FROM stretch WHERE kind = ?", (kind,)).fetchone() or (0, 0)
        return (min(1, max(0, (full - STRETCH_FROM) / (STRETCH_FULL - STRETCH_FROM))),
                max(0, power - (time.time() - at) / 86400 / STRETCH_DAYS))

    def stretch(self, kind: str) -> float:
        """How many times longer than usual to share an answer: 1 to MAX_STRETCH."""
        try:
            with closing(self._open()) as db:
                return MAX_STRETCH ** max(self._power(db, kind, self._used(db)))
        except (sqlite3.Error, OSError):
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
                    db.execute("COMMIT")
        except (sqlite3.Error, OSError) as e:  # a request that can't be counted isn't sent
            log.error("Requests can't be counted in %s: %s", self.path, e)
            raise LiveDataError(f"Live {kind} data is paused: this server couldn't count its requests.") from e
