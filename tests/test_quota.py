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


def test_answers_are_shared_for_longer_as_it_fills(tmp_path, monkeypatch):
    q, now = DailyQuota(tmp_path / "q.sqlite", 1000, {"train": 100}), time.time()
    seen = []
    for _ in range(100):
        seen.append(q.stretch("train"))
        q.take("train")
    assert seen[50] == 1 and seen == sorted(seen) and 2 < seen[70] < 4 and seen[90] == 10
    assert q.stretch("bus") == 1
    # The next day is likely to be as busy. It wears off over a week.
    days = []
    for d in range(1, 9):
        monkeypatch.setattr(time, "time", lambda: now + d * 86400 + 7200)
        days.append(DailyQuota(q.path, 1000, {"train": 100}).stretch("train"))
    assert days == sorted(days, reverse=True) and days[0] > 6 and 1 < days[4] < 3 and days[-1] == 1


def test_servers_that_share_only_a_folder(tmp_path, monkeypatch):
    now, shared = time.time(), tmp_path / "shared"

    def server(n):
        return DailyQuota(tmp_path / str(n) / "q.sqlite", 100, shared=shared)

    a = server(1)
    for _ in range(25):
        a.take("bus")
    assert a.used() == {"bus": 25}
    b = server(2)  # while a runs: it sees what a may have sent
    assert b.used() == {"bus": 40}
    b.take("train")
    a._settle()
    c = server(3)
    assert c.used()["bus"] == 25
    # A day's last server takes over the files of those that are gone.
    monkeypatch.setattr(time, "time", lambda: now + 3600)
    d = server(4)
    assert d.used() == {"bus": 25, "train": 20} and len(list(shared.iterdir())) == 1
    for _ in range(55):
        d.take("bus")
    with pytest.raises(LiveDataError, match="daily limit"):
        d.take("bus")
    assert d.stretch("bus") == 10
    assert server(5).stretch("bus") == 10
    monkeypatch.setattr(time, "time", lambda: now + 27 * 3600)
    e = server(6)
    assert e.used() == {} and 5 < e.stretch("bus") < 10


def test_nothing_is_sent_that_others_cannot_see(tmp_path):
    (tmp_path / "shared").write_text("a file, not a folder")
    with pytest.raises(LiveDataError, match="couldn't count"):
        DailyQuota(tmp_path / "q.sqlite", 100, shared=tmp_path / "shared").take("bus")
