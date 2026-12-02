"""Shared traffic helpers for the FIWARE + routing MCP servers.

Kept in sync with graph/agents/_direct_tools.py so the MCP path and the
in-process path classify and name congestion identically.
"""

import math
import re

from mcp_servers._conditions import MODERATE_RATIO, SLOW_RATIO


def summarize_traffic_entity(entity: dict) -> dict:
    """Compact congestion summary from a FIWARE Traffic entity (keyValues shape).

    With a live `avgSpeed`: congestion = clear / moderate / heavy by ratio to
    `speedLimit`. With no live speed: congestion='clear',
    basis='no_slowdowns_reported' (a confident "no delays reported", never a
    fabricated measurement — live_speed_kmh stays None).

    The bands are the ones the route answers use (_conditions.py): a city
    street with signals averages 50-70 % of its limit on a normal day, so
    "below half the limit" — the earlier bar — called most of the city heavy
    at midday. heavy = crawling (< SLOW_RATIO), moderate = slow but moving.
    """
    avg = entity.get("avgSpeed")
    limit = entity.get("speedLimit")
    ratio = (avg / limit) if (isinstance(avg, (int, float))
                              and isinstance(limit, (int, float)) and limit) else None
    if ratio is None:
        congestion, basis = "clear", "no_slowdowns_reported"
    elif ratio < SLOW_RATIO:
        congestion, basis = "heavy", "live_speed"
    elif ratio < MODERATE_RATIO:
        congestion, basis = "moderate", "live_speed"
    else:
        congestion, basis = "clear", "live_speed"
    return {
        "segment": entity.get("id"),
        "speed_limit_kmh": limit,
        "live_speed_kmh": round(avg, 1) if isinstance(avg, (int, float)) else None,
        "speed_ratio": round(ratio, 2) if ratio is not None else None,
        "congestion": congestion,
        "basis": basis,
    }


def street_label(segment_id: str) -> str:
    """'Traffic:WittenbergerStrasse' -> 'Wittenberger Straße': the feed's ids
    are CamelCase ASCII, and the agent should be able to say the street's name."""
    raw = str(segment_id or "").split(":", 1)[-1]
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw)
    for ascii_form, german in (("Strasse", "Straße"), ("strasse", "straße"),
                               ("Bruecke", "Brücke"), ("bruecke", "brücke"),
                               ("Universitaet", "Universität"), ("Rogaetzer", "Rogätzer"),
                               ("Lueneburger", "Lüneburger"), ("Pfaelzer", "Pfälzer")):
        spaced = spaced.replace(ascii_form, german)
    return spaced.strip()


def normalize_street_name(name: str) -> str:
    """'Gustav-Adolf-Straße' and 'GustavAdolfStrasse' both -> 'gustavadolfstrasse'."""
    if not name:
        return ""
    s = name.lower()
    s = s.replace("ß", "ss").replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")
    return re.sub(r"[^a-z0-9]", "", s)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres between two WGS84 points."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
