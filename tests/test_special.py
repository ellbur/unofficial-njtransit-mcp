"""Special holiday timetables: reading a PDF made like NJ Transit's, and using its times."""

from datetime import date

import pytest

from conftest import bus_zip
from njtransit_mcp import alerts, buses, feeds, holidays, pdf_tables, special
from transit_core import bus

EVE = date(2026, 12, 31)


def make_pdf(texts) -> bytes:
    """A one-page PDF of (x, y, text, bold, sideways)."""
    def show(x, y, text, bold, side):
        text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        return f"BT /F{2 if bold else 1} 8 Tf {'0 1 -1 0' if side else '1 0 0 1'} {x} {y} Tm ({text}) Tj ET"

    content = "\n".join(show(*t) for t in texts).encode()
    objects = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
               b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]/Contents 4 0 R/Resources<</Font<</F1 5 0 R/F2 6 0 R>>>>>>",
               b"<</Length %d>>stream\n%s\nendstream" % (len(content), content),
               b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>", b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold>>"]
    out, at = b"%PDF-1.4\n", []
    for n, o in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (n, o)
    start = len(out)
    out += b"xref\n0 7\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size 7/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % start


def table(rows, stops, day="Thursday, December 31, 2026", x=50, to="TO PATERSON"):
    out = [(x, 740, to, True, False), (x, 720, day, True, False), (x + 5, 600, "LINE NO.", True, True)]
    for i, (town, name) in enumerate(stops):
        out += [(x + 40 + 40 * i, 600, town, True, True), (x + 50 + 40 * i, 600, name, True, True)]
    for n, (route, *times) in enumerate(rows):
        out.append((x, 590 - 12 * n, route, False, False))
        out += [(x + (45 if t == "-" else 40) + 40 * i, 590 - 12 * n, t.strip("*"), "*" in t, False) for i, t in enumerate(times)]
    return out


NY, PATERSON = ("NEW YORK CITY", "Port Authority Bus Terminal"), ("PATERSON", "Main St. at Broadway")
ROWS = [("161", "810", "855"), ("161 P", "1130", "*1220*"), ("161", "*1155*", "1240")]


def test_reads_a_timetable():
    pdf = make_pdf(table(ROWS, [NY, PATERSON]) + table([("161", "-", "700"), ("161", "615", "705")], [PATERSON, NY], x=330, to="TO NEW YORK"))
    out, back = pdf_tables.read(pdf, EVE, "New Year's Eve")
    assert out.direction == "TO PATERSON" and out.stops == [NY, PATERSON] and back.stops == [PATERSON, NY]
    assert [(r.route, r.letters, r.times) for r in out.rows] == [
        ("161", "", [490, 535]), ("161", "P", [690, 740]), ("161", "", [1435, 1480])]  # PM is bold; the last ends after midnight
    assert [r.times for r in back.rows] == [[None, 420], [375, 425]]


@pytest.mark.parametrize("day, fine", [("THURSDAY, DECEMEBR 31, 2026", True), ("December 31st, 2026", True), ("NEW YEAR'S EVE 2026", True),
                                       ("Wednesday, December 31, 2025", False), ("NEW YEAR'S EVE 2025", False)])
def test_only_the_right_day(day, fine):
    pdf = make_pdf(table(ROWS, [NY, PATERSON], day))
    if fine:
        assert pdf_tables.read(pdf, EVE, "New Year\u2019s Eve")
    else:
        with pytest.raises(ValueError):
            pdf_tables.read(pdf, EVE, "New Year\u2019s Eve")


def test_a_time_out_of_place_is_an_error():
    with pytest.raises(ValueError, match="weren't read"):
        pdf_tables.read(make_pdf(table(ROWS, [NY, PATERSON]) + [(300, 300, "915", False, False)]), EVE, "New Year's Eve")


def test_special_times_are_used_and_kept(monkeypatch, tmp_path):
    feed = feeds.BusFeed(bus.build(bus_zip(), feeds._bus_route, feeds._bus_trip, feeds._bus_stop), "test", 1.0)
    monkeypatch.setattr(buses, "FEEDS", type("F", (), {"get": lambda self, kind, day=None: feed})())
    monkeypatch.setattr(feeds, "DATA_DIR", tmp_path)
    url = "https://content.njtransit.com/NYE161.pdf"
    asked = []

    def get(u):
        asked.append(u)
        if u == url:
            return make_pdf(table(ROWS, [NY, PATERSON]))
        return {holidays.GUIDE: b'<a href="/eve">New Year\'s Eve 12/31/26</a>'}.get(u) or (
            f"<h1>New Year's Eve 12/31/2026</h1><table><tr><td>161</td><td></td><td>Web Special</td><td><a href=\"{url}\">x</a></td></tr>"
            "<tr><td>165</td><td></td><td>Weekday</td><td></td></tr></table>").encode()

    monkeypatch.setattr(alerts, "_get", lambda u: get(u) if "rss" not in u else b"<rss/>")
    r = buses.schedule("PABT", "Main St at Broadway, Paterson", "2026-12-31", "6am", None, "161", 9)
    assert [(t["depart"], t["arrive"]) for t in r["trips"]] == [
        ("8:10 AM", "8:55 AM"), ("11:30 AM", "12:20 PM"), ("11:55 PM", "12:40 AM (next day)")]
    assert r["trips"][1]["route"] == "161P" and "special timetable" in r["special_service"] and "warning" not in r
    assert r["special_timetables"] == {"161": url}
    # The 161P's stop on the way isn't in the PDF.
    between = [i for i in feed.estimated]
    assert len(between) == 1 and 690 * 60 < feed.st_time[between[0]] < 740 * 60
    assert [d["route"] for d in buses.schedule("PABT", None, "2026-12-31", "6am", None, "165", 9)["departures"]] == ["165"]
    # Kept on disk: another start doesn't download it again.
    assert special.tables(EVE, "New Year's Eve", {url})[url][1][0].stops == [NY, PATERSON] and asked.count(url) == 1

    def trips():
        monkeypatch.setattr(special, "CHECK_SECONDS", 0)
        monkeypatch.setattr(special, "keep_seconds", lambda day: 0)
        holiday = holidays.on(EVE)
        special.services(feed, holiday)
        special._jobs[id(feed), EVE].join()
        feed._service.clear()
        monkeypatch.undo_checks()
        return buses.schedule("PABT", "Main St at Broadway, Paterson", "2026-12-31", "6am", None, "161", 9)

    # NJ Transit changes the PDF: the new times replace the old. Then it can't be read: no times.
    monkeypatch.undo_checks = lambda: monkeypatch.setattr(special, "CHECK_SECONDS", 9e9) or monkeypatch.setattr(
        special, "keep_seconds", lambda day: 9e9)
    pdfs = {"now": make_pdf(table([("161", "915", "1000")], [NY, PATERSON]))}
    monkeypatch.setattr(alerts, "_get", lambda u: b"<rss/>" if "rss" in u else pdfs["now"] if u == url else get(u))
    assert [t["depart"] for t in trips()["trips"]] == ["9:15 AM"]
    pdfs["now"] = b"%PDF-1.4 nonsense"
    r = trips()
    assert r["trips"] == [] and r["times_not_known"][0]["see"] == url and "couldn't read" in r["times_not_known"][0]["why"]
    assert "times_not_known" in r["note"]


def test_checks_more_often_as_the_day_gets_close():
    def days(d):
        return special.keep_seconds(d) / 86400

    assert days(date(2027, 12, 31)) == 60  # it's December 28, 2026 here
    assert days(date(2027, 1, 17)) == 5 and days(date(2027, 1, 1)) == 1 and days(date(2026, 12, 28)) == 0.25


def test_observed_holidays():
    for d, name in [((2027, 1, 18), "Martin"), ((2027, 2, 15), "Pres"), ((2027, 3, 26), "Good"), ((2027, 5, 31), "Mem"), ((2027, 7, 5), "Ind"),
                    ((2026, 9, 7), "Labor"), ((2026, 11, 26), "Thanks"), ((2027, 12, 24), "Christmas"), ((2027, 12, 31), "New")]:
        assert holidays.observed(date(*d)).startswith(name)
    assert holidays.observed(date(2027, 1, 4)) is None and holidays.observed(date(2027, 7, 4)) is None
