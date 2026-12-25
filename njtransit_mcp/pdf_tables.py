"""Read NJ Transit's special bus timetables, which come only as PDFs.

They're all made the same way: a page has one or more tables, side by side, each for one
direction. A column is a main stop, with its town and name written sideways in the heading; a
row is a bus, starting with its route ("126 C"). Times have no colon, and PM is in bold:

    LINE NO.  HOBOKEN           NEW YORK CITY
              Hoboken Terminal  Port Authority Bus Terminal
    126 C     1130              1159
    126       -                 **1210**
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import date

from pdfminer.high_level import extract_pages
from pdfminer.layout import LTChar


@dataclass
class Row:
    route: str
    letters: str  # after the route: "C", a note at the foot of the page
    times: list[int | None]  # minutes after the day's midnight, by column; over 1440 after the next one


@dataclass
class Table:
    direction: str  # "TO NEW YORK"
    stops: list[tuple[str, str]]  # (town, stop) for each column
    rows: list[Row] = field(default_factory=list)


@dataclass
class _Word:
    text: str
    x0: float
    x1: float
    y: float
    bold: bool

    @property
    def x(self) -> float:
        return (self.x0 + self.x1) / 2


def _chars(page):
    stack = list(page)
    while stack:
        o = stack.pop()
        if isinstance(o, LTChar):
            yield o
        elif hasattr(o, "__iter__"):
            stack.extend(o)


def _lines(chars: list[tuple[float, float, float, float, str, bool]], gap: float) -> list[_Word]:
    """Words from characters given as (across, along start, along end, size, text, bold)."""
    out: list[_Word] = []
    rows: list[list] = []
    for c in sorted(chars, key=lambda c: c[0]):
        if rows and c[0] - rows[-1][-1][0] < c[3] * 0.25:
            rows[-1].append(c)
        else:
            rows.append([c])
    for row in rows:
        row.sort(key=lambda c: c[1])
        word = None
        for across, a, b, size, text, bold in row:
            # "39 1013" is a route and a time, however close.
            apart = word and text.isdigit() and word.text[-1:].isdigit() and a - word.x1 > size * 0.15
            if word and a - word.x1 < size * gap and not apart:
                word.text += (" " if a - word.x1 > size * 0.15 and not word.text.endswith(" ") else "") + text
                word.x1 = max(word.x1, b)
            elif text.strip():
                word = _Word(text, a, b, across, bold)
                out.append(word)
    for w in out:
        w.text = re.sub(r"\s+", " ", w.text).strip()
    return out


_TIME = re.compile(r"(\d{1,2})(\d\d)")
_ROUTE = re.compile(r"((?:GO)?\d{1,3})\s*([A-Za-z*#@&+, ]*)")


def _flat(page) -> list[tuple]:
    """The characters that aren't sideways, for _lines."""
    return [(-c.matrix[5], c.x0, c.x1, c.size, c.get_text(), "Bold" in c.fontname) for c in _chars(page)
            if abs(c.matrix[1]) < abs(c.matrix[0]) * 0.1]


def _page_tables(page) -> list[tuple[Table, list[tuple[Row, list[tuple[int, bool] | None]]]]]:
    side = [(c.matrix[4], c.y0, c.y1, c.x1 - c.x0, c.get_text(), False) for c in _chars(page)
            if abs(c.matrix[0]) < abs(c.matrix[1]) * 0.1]
    heads = _lines(side, 3)  # y is across the page, x0 is up it
    starts = sorted((h.y, h.x0) for h in heads if re.fullmatch(r"(?:(?:(?:(?:L?I)?N)?E)?N)?O", re.sub(r"\W", "", h.text).upper()))
    words = _lines(_flat(page), 0.6)
    out, read_ = [], set()
    for left, bottom in starts:
        # Tables side by side: this one goes on to the next one's LINE NO. at the same height.
        right = min((x for x, y in starts if x > left + 5 and abs(y - bottom) < 40), default=1e9)
        lower = max((y for x, y in starts if y < bottom - 40), default=-1e9)
        mine = [h for h in heads if left + 3 < h.y < right and abs(h.x0 - bottom) < 60]
        above = [w for w in words if left - 40 < w.x < right - 5 and -w.y > bottom]
        to = [w for w in above if re.match(r"(?:TO|FROM|VIA)\b", w.text)]
        title = min(to, key=lambda w: -w.y).text if to else ""
        # Rows, down from the heading.
        body: dict[float, list[_Word]] = {}
        for w in words:
            if left - 25 < w.x < right - 12 and lower < -w.y < bottom:
                key = next((k for k in body if abs(k - w.y) < 3), w.y)
                body.setdefault(key, []).append(w)
        rows = []
        for y in sorted(body):
            ws = sorted(body[y], key=lambda w: w.x0)
            n = next((n for n, w in enumerate(ws) if n and re.fullmatch(r"-+|–|\d{3,4}", w.text)), 0)
            first = ws[:n]
            m = _ROUTE.fullmatch(" ".join(w.text for w in first))
            cells = ws[n:]
            if m and cells and all(re.fullmatch(r"-+|–|\d{3,4}", w.text) for w in cells):
                rows.append((m.group(1), m.group(2).strip(), cells))
                read_.update(map(id, ws))
        if not rows or not mine:
            continue
        # Columns are where the cells are; each sideways line of the heading goes to the nearest.
        centers: list[list[float]] = []
        for x in sorted(w.x for _, _, cells in rows for w in cells):
            if centers and x - centers[-1][-1] < 5:
                centers[-1].append(x)
            else:
                centers.append([x])
        at = [sum(c) / len(c) for c in centers]
        names: list[list[_Word]] = [[] for _ in at]
        for h in sorted(mine, key=lambda h: h.y):
            names[min(range(len(at)), key=lambda i: abs(at[i] - h.y))].append(h)
        stops = [(ls[0].text, " ".join(x.text for x in ls[1:])) if len(ls) > 1 else ("", ls[0].text if ls else "") for ls in names]
        if not all(name for _, name in stops):
            raise ValueError("a column has no stop over it")
        table = Table(title, stops)
        cooked = []
        for route, letters, cells in rows:
            times: list[tuple[int, bool] | None] = [None] * len(at)
            for w in cells:
                if t := _TIME.fullmatch(w.text):
                    h, m_ = int(t.group(1)), int(t.group(2))
                    if not (1 <= h <= 12 and m_ < 60):
                        raise ValueError(f"{w.text} isn't a time")
                    times[min(range(len(at)), key=lambda i: abs(at[i] - w.x))] = (h % 12 * 60 + m_, w.bold)
            if any(times):
                cooked.append((Row(route, letters, []), times))
        out.append((table, cooked))
    # Every time on the page has to have found its place, or something was misread.
    if missed := [w.text for w in words if id(w) not in read_ and re.fullmatch(r"(?:1[0-2]|[1-9])[0-5]\d", w.text)]:
        raise ValueError(f"{len(missed)} times on a page weren't read: {', '.join(missed[:5])}")
    return out


_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _is_for(text: str, day: date, name: str) -> bool:
    """Whether a page's words say it's for day: "Thursday, December 31, 2026", whose month may
    be misspelled ("DECEMEBR"), or only "NEW YEAR'S EVE 2026"."""
    found = set()
    for month, d, y in re.findall(r"\b([A-Za-z]{3,9}) (\d{1,2})(?:st|nd|rd|th)?, ?(\d{4})", text):
        if month[:3].lower() in _MONTHS:
            found.add((int(y), _MONTHS.index(month[:3].lower()) + 1, int(d)))
    if found:
        return found == {(day.year, day.month, day.day)}

    def plain(s):
        return re.sub(r"[^a-z0-9 ]", "", s.lower())

    return f"{plain(name)} {day.year}" in plain(text)


def read(pdf: bytes, day: date, name: str) -> list[Table]:
    """The timetable's tables, with those that go on over several pages joined. ValueError if it
    isn't for day, or doesn't read as expected."""
    tables: dict[tuple, Table] = {}
    seen_pm: dict[tuple, bool] = {}
    for page in extract_pages(io.BytesIO(pdf), laparams=None):
        text = " ".join(w.text for w in _lines(_flat(page), 3))
        if not _is_for(text, day, name):
            raise ValueError(f"a page isn't for {name}, {day}")
        found = _page_tables(page)
        for table, rows in found:
            # Later pages repeat the heading, sometimes with its start cut off.
            key = next((k for k in tables if k[0] == table.direction and len(k[1]) == len(table.stops) and all(
                a.endswith(b) for old, new in zip(k[1], table.stops) for a, b in zip(old, new))), (table.direction, tuple(table.stops)))
            t = tables.setdefault(key, table)
            for row, times in rows:
                last = None
                for cell in times:
                    if cell is None:
                        row.times.append(None)
                        continue
                    minutes, pm = cell
                    at = minutes + (720 if pm else 0)
                    # AM again after the PM rows is the next morning.
                    if not pm and minutes < 360 and seen_pm.get(key):
                        at += 1440
                    if last is not None and at < last - 5:
                        at += 1440
                    last = at
                    row.times.append(at)
                    if pm:
                        seen_pm[key] = True
                t.rows.append(row)
    if not any(t.rows for t in tables.values()):
        raise ValueError("no timetable in it")
    return list(tables.values())
