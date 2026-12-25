"""Make njtransit_mcp/towns.json from Census Bureau boundary files (public domain).

NJ Transit's bus feed doesn't say what town a stop is in, and corners like "Main St at Broad
St" exist all over the state. Run once with the cousub zips for NJ (34), NY (36) and PA (42)
from https://www2.census.gov/geo/tiger/GENZ2024/shp/ :

    python tools/make_towns.py cb_2024_34_cousub_500k.zip cb_2024_36_... cb_2024_42_...
"""

import io
import json
import struct
import sys
import zipfile
from pathlib import Path

# Outside New Jersey, only where its buses go: Rockland, Orange, New York; Philadelphia,
# Bucks, Northampton.
COUNTIES = {"34": None, "36": {"087", "071", "061"}, "42": {"101", "017", "095"}}
STATES = {"34": "", "36": " NY", "42": " PA"}


def records(path):
    with zipfile.ZipFile(path) as z:
        base = next(n[:-4] for n in z.namelist() if n.endswith(".shp"))
        shp, dbf = z.read(base + ".shp"), z.read(base + ".dbf")
    n, head, size = struct.unpack("<IHH", dbf[4:12])
    fields, at, off = [], 32, 1
    while dbf[at] != 0x0D:
        name = dbf[at:at + 11].split(b"\0")[0].decode()
        fields.append((name, off, dbf[at + 16]))
        off += dbf[at + 16]
        at += 32
    pos = 100
    for i in range(n):
        row = dbf[head + i * size:head + (i + 1) * size]
        rec = {k: row[o:o + ln].decode("utf-8", "replace").strip() for k, o, ln in fields}
        length = struct.unpack(">i", shp[pos + 4:pos + 8])[0] * 2
        body = shp[pos + 8:pos + 8 + length]
        pos += 8 + length
        parts, points = struct.unpack("<ii", body[36:44])
        starts = list(struct.unpack(f"<{parts}i", body[44:44 + 4 * parts])) + [points]
        xy = struct.unpack(f"<{points * 2}d", body[44 + 4 * parts:44 + 4 * parts + 16 * points])
        rings = [[(xy[2 * p], xy[2 * p + 1]) for p in range(a, b)] for a, b in zip(starts, starts[1:])]
        yield rec, rings


towns = []
for path in sys.argv[1:]:
    for rec, rings in records(path):
        st = rec["STATEFP"]
        if st not in COUNTIES or (COUNTIES[st] is not None and rec["COUNTYFP"] not in COUNTIES[st]):
            continue
        if rec["NAME"] == "County subdivisions not defined":
            continue
        # A borough and the township around it often share a name.
        flat = []
        for ring in rings:
            pts = [(round(x * 10000), round(y * 10000)) for x, y in ring]
            flat.append([c for i, p in enumerate(pts) if i == 0 or p != pts[i - 1] for c in p])
        name = {"Manhattan": "New York", "City of Orange": "Orange"}.get(rec["NAME"], rec["NAME"])
        kind = rec["NAMELSAD"].removeprefix(rec["NAME"]).strip()
        towns.append({"name": name + STATES[st], "kind": kind, "county": rec.get("NAMELSADCO", ""), "rings": flat})
twice = {t["name"] for t in towns if sum(1 for x in towns if x["name"] == t["name"]) > 1}
for t in towns:
    kinds = {x["kind"] for x in towns if x["name"] == t["name"]}
    counties = {x["county"] for x in towns if x["name"] == t["name"]}
    if t["name"] in twice:
        t["label"] = (f"{t['name']} {t['kind'].capitalize()}" if len(kinds) > 1 else t["name"])
        if len(counties) > 1:
            t["label"] += f" ({t['county']})"
out = [[t.get("label", t["name"]), t["rings"]] for t in towns]
dest = Path(__file__).parent.parent / "njtransit_mcp" / "towns.json"
dest.write_text(json.dumps(out, separators=(",", ":")))
print(len(out), "towns,", dest.stat().st_size, "bytes; shared names:", sorted(twice))
