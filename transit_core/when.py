"""Dates and times as riders say them, and as tools show them."""

from __future__ import annotations

import re
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("America/New_York")
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def now() -> datetime:
    return datetime.now(TZ)


def service_dt(service_date: date, secs: int) -> datetime:
    """A GTFS time (seconds, possibly past 24:00) on a service day."""
    return datetime(service_date.year, service_date.month, service_date.day, tzinfo=TZ) + timedelta(seconds=secs)


def fmt_time(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def fmt_time_on(dt: datetime, query_date: date | None) -> str:
    """fmt_time, marked "(next day)" when it falls after the day the rider asked about."""
    return fmt_time(dt) + (" (next day)" if query_date and dt.date() > query_date else "")


def fmt_when(dt: datetime) -> str:
    return f"{dt:%a %b} {dt.day}, {fmt_time(dt)}"


def fmt_window(start: datetime, end: datetime) -> str:
    """'Sat Oct 31, 5:00 AM – 12:00 PM', or with both dates when it runs past midnight: a
    bare "12:00 AM – 3:30 AM" reads as just the overnight hours when it means the whole day."""
    if end.date() == start.date():
        return f"{fmt_when(start)} – {fmt_time(end)}"
    return f"{fmt_when(start)} – {fmt_when(end)} (next day)"


def parse_date(s: str | None, today: date | None = None) -> date:
    today = today or now().date()
    if not s or not s.strip():
        return today
    t = re.sub(r"\s+", " ", s.strip().lower().replace(",", " "))
    if t in ("today", "tonight", "now"):
        return today
    if t == "tomorrow":
        return today + timedelta(days=1)
    m = re.fullmatch(r"(this |next |coming )?(mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)[a-z]*", t)
    if m:
        wd = next(i for i, w in enumerate(WEEKDAYS) if w.startswith(m.group(2)[:3]))
        delta = (wd - today.weekday()) % 7
        if m.group(1) == "next " and delta == 0:
            delta = 7
        return today + timedelta(days=delta)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            pass
    for fmt in ("%m/%d", "%b %d", "%B %d"):
        try:
            d = datetime.strptime(f"{t} {today.year}", f"{fmt} %Y").date()
            return d if d >= today - timedelta(days=1) else d.replace(year=today.year + 1)
        except ValueError:
            pass
    raise ValueError(f"Couldn't understand date '{s}'. Use YYYY-MM-DD, a weekday name, 'today' or 'tomorrow'.")


def parse_clock(s: str | None) -> dtime | None:
    if s is None or not str(s).strip():
        return None
    t = str(s).strip().lower().replace(".", "")
    if t in ("noon", "midnight"):
        return dtime(12 if t == "noon" else 0, 0)
    m = re.fullmatch(r"(\d{1,2})(?::?(\d{2}))?\s*(am|pm|a|p)?", t)
    if not m:
        raise ValueError(f"Couldn't understand time '{s}'. Use e.g. '07:30', '7:30 AM' or '19:30'.")
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap:
        h = h % 12 + (12 if ap.startswith("p") else 0)
    if h == 24 and mi == 0:
        return dtime(23, 59, 59)
    if not (0 <= h < 24 and 0 <= mi < 60):
        raise ValueError(f"Invalid time '{s}'.")
    return dtime(h, mi)


def window(day: date, after: dtime | None, before: dtime | None) -> tuple[datetime, datetime]:
    """Departure window on day: from after (default now if day is today, else midnight) to
    before (default the end of the service day, 3:30 the next morning)."""
    current = now()
    if after is None:
        after = current.time().replace(second=0, microsecond=0) if day == current.date() else dtime(0, 0)
    ws = datetime.combine(day, after, TZ)
    we = datetime.combine(day, before, TZ) if before else datetime.combine(day + timedelta(days=1), dtime(3, 30), TZ)
    if we < ws:  # e.g. 22:00 to 01:00
        we += timedelta(days=1)
    return ws, we


def coming_night(day: date, after: dtime | None) -> tuple[date, str | None]:
    """(day, None), or the next day and a note for the rider, if after is an hour like 12:15 AM that
    has passed: someone asking in the afternoon about "today after 12:15 AM" means tonight."""
    current = now()
    if after is None or day != current.date() or after >= dtime(4, 0) or current.time() < dtime(4, 0):
        return day, None
    day += timedelta(days=1)
    return day, f"{fmt_time(datetime.combine(day, after, TZ))} has passed today, so these are for the coming night, {fmt_when(datetime.combine(day, after, TZ))}."


def days_label(days: set[int]) -> str:
    """Weekdays (0 = Monday) as riders say them: "every day", "weekdays (Mon-Fri)", "Sat, Sun"."""
    if not days:
        return "no days"
    if len(days) == 7:
        return "every day"
    named = {frozenset(range(5)): "weekdays (Mon-Fri)", frozenset({5, 6}): "weekends (Sat, Sun)",
             frozenset(range(6)): "Mon-Sat"}
    return named.get(frozenset(days)) or ", ".join(WEEKDAYS[d][:3].capitalize() for d in sorted(days))
