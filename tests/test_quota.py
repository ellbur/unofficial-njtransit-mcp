"""The daily limit on requests, across servers and restarts."""

import multiprocessing
import time

import pytest

from transit_core.cache import LiveDataError
from transit_core.quota import DailyQuota


def _take(path, tries, out):
    q, n = DailyQuota(path, 100), 0
    for _ in range(tries):
        try:
            q.take("bus")
            n += 1
        except LiveDataError:
            pass
    out.put(n)


def test_servers_share_the_limit(tmp_path):
    ctx = multiprocessing.get_context("spawn")
    out = ctx.Queue()
    jobs = [ctx.Process(target=_take, args=(tmp_path / "q.sqlite", 40, out)) for _ in range(4)]
    for j in jobs:
        j.start()
    assert sum(out.get(timeout=60) for _ in jobs) == 100
    for j in jobs:
        j.join()


def test_the_last_24_hours(tmp_path, monkeypatch):
    q, now = DailyQuota(tmp_path / "q.sqlite", 2), time.time()
    q.take("bus")
    q.take("bus")
    monkeypatch.setattr(time, "time", lambda: now + 23.9 * 3600)
    with pytest.raises(LiveDataError):
        q.take("bus")
    monkeypatch.setattr(time, "time", lambda: now + 25 * 3600)
    q.take("bus")


def test_nothing_is_sent_uncounted(tmp_path):
    (tmp_path / "q.sqlite").write_text("not a database" * 100)
    with pytest.raises(LiveDataError, match="couldn't count"):
        DailyQuota(tmp_path / "q.sqlite", 2).take("bus")
