"""Matching the names riders use for stations, streets and stops."""

from __future__ import annotations

import re
from functools import lru_cache

_ABBREV = [(re.compile(rf"\b(?:{p})\b"), r) for p, r in [
    ("street|str", "st"), ("avenue|ave|aves|avenues", "av"), ("lane", "ln"), ("road", "rd"), ("drive", "dr"),
    ("boulevard", "blvd"), ("place", "pl"), ("court", "ct"), ("terrace|terr", "ter"), ("square", "sq"),
    ("parkway|pky", "pkwy"), ("highway", "hwy"), ("turnpike|tpk", "tpke"), ("circle", "cir"),
    ("saint", "st"), ("mount", "mt"), ("fort", "ft"), ("junction", "jct"),
    ("north", "n"), ("south", "s"), ("east", "e"), ("west", "w"),
    ("transportation center|transit center|trans center|transportation ctr|trans ctr", "tc"),
    ("center|centre", "ctr"), ("university|univ", "u"), ("station|sta", ""),
    ("john f kennedy|j f kennedy|jfk", "kennedy"), ("(?:dr )?martin luther king(?: jr)?", "mlk"),
    # A numbered road is "US-46" or "RT-4" on the stop but "Route 46" to riders.
    (r"us(?= \d)|route|rte|sr(?= \d)|nj(?= \d)", "rt"),
]]


@lru_cache(maxsize=65536)
def normalize(name: str) -> str:
    s = name.lower().replace("&", " and ").replace("'", "").replace("’", "")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    for pat, rep in _ABBREV:
        s = pat.sub(rep, s)
    s = re.sub(r"\brt rt\b", "rt", s)
    return re.sub(r"\s+", " ", s).strip()


STREET_TYPES = {
    "st", "av", "rd", "blvd", "dr", "ln", "pk", "pike", "pkwy", "hwy", "ct", "pl", "way", "ter", "cir", "sq", "tpke",
}
JOINING_WORDS = {"and", "at", "the", "corner", "of", "stop", "near", "in"}
