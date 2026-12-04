"""
Routing MCP Server for the Magdeburg Campus Mobility Assistant.
Exposes route calculation (walking, cycling, driving), geocoding,
and place-to-coordinate resolution.

Routes come from the IMIQ ranked-routes API (GraphHopper-backed, whole-city
coverage) — ONE call returns all road modes. The IMIQ router provides
summaries only (distance / duration; no geometry / street list / turn-by-turn),
so each available mode's POLYLINE GEOMETRY for the map is fetched separately —
OpenRouteService and Valhalla are asked in parallel and the first answer wins
(ORS alone has had 15-30 s days) — a visual overlay only; IMIQ stays the
source of truth for distance and duration. Traffic data comes from the FIWARE sensor network
(radius check near the route), and public transit stays on the Neo4j NEXT_STOP
graph (see find_transit_route).
"""

import json
import math
import re
import sys
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fastmcp import FastMCP
from models import Coordinates
from clients.fiware_client import FIWAREClient
from clients.imiq_client import IMIQRoutingClient
from clients.ors_client import ORSClient
from clients.valhalla_client import ValhallaClient
from config import (
    IMIQ_ROUTING_URL,
    FIWARE_BASE_URL, FIWARE_API_KEY,
    ORS_API_KEY, ORS_BASE_URL, HTTP_TIMEOUT, VALHALLA_URL,
    NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD, NEO4J_DATABASE,
)
from mcp_servers._traffic_helpers import summarize_traffic_entity, haversine_m, street_label
from mcp_servers._conditions import (
    PARKING_NEAR_M,
    conditions_visible,
    mode_arguments,
    mode_conditions,
    normalize_mode,
    pack_ui,
    parking_brief,
    pick_parking,
    weather_brief,
)
from clients.ors_client import decode_geometry
from mcp_servers._place_resolver import (
    decide_place,
    is_self_reference,
    need_user_location,
    resolve_place,
    resolve_place_candidates,
)
from mcp_servers._geocode import (
    geocode_fallback,
    geocode_fallback_candidates,
    looks_like_street_address,
    short_label,
)
from neo4j_tools import Neo4jTransitGraph
from neo4j import Query

mcp = FastMCP("routing", instructions=(
    "Route calculation for Magdeburg (IMIQ city routing service). "
    "Supports walking, cycling, and driving routes between coordinates. "
    "Use resolve_place_to_coordinates() or geocode() to convert place names to coordinates first, "
    "then use the route tools with those coordinates. "
    "All coordinates must lie within Magdeburg (lat 52.05-52.20, lon 11.55-11.75)."
))

# ---------------------------------------------------------------------------
# Clients (module-level singletons). Geocoding lives in mcp_servers._geocode
# (IMIQ geocoder first, Nominatim backup).
# ---------------------------------------------------------------------------
_imiq = IMIQRoutingClient(IMIQ_ROUTING_URL)
_fiware = FIWAREClient(FIWARE_BASE_URL, FIWARE_API_KEY)

# ORS and Valhalla are used here ONLY to fetch route polyline geometry for the
# map overlay; IMIQ remains the source of truth for distance/duration. Both are
# asked in parallel and the first success wins (_route_geometry). With neither
# configured, route cards fall back to the dashed start->end straight line.
_ors = ORSClient(ORS_API_KEY, ORS_BASE_URL, HTTP_TIMEOUT)
_valhalla = ValhallaClient(VALHALLA_URL) if VALHALLA_URL else None
_GEOMETRY_ENABLED = bool(ORS_API_KEY) or _valhalla is not None

# Persistent worker pools. Enrichment/geometry calls are waited on with a
# DEADLINE, never joined: a `with ThreadPoolExecutor()` block blocks on exit
# until every submitted call has finished, so one slow provider (ORS at 30 s)
# used to hold the whole route answer hostage. Stragglers now finish in the
# background and are discarded. Two pools so the geometry race (submitted
# from an enrichment worker) can never deadlock on its own pool.
_ENRICH_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="route-enrich")
_GEOM_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="route-geom")

# ---------------------------------------------------------------------------
# Neo4j-first place resolution. The campus knowledge graph is the PRIMARY
# resolver (via the shared canonical resolver in _place_resolver.py, full-text
# based — no embedding model); the geocoder chain is only a LAST resort for
# genuine off-graph street addresses. `_neo4j` is kept solely for its driver:
# _run_read() issues the resolver's read-only Cypher through it.
# ---------------------------------------------------------------------------
_neo4j = Neo4jTransitGraph(NEO4J_URI, NEO4J_USERNAME, NEO4J_PASSWORD, NEO4J_DATABASE)

def _run_read(cypher: str, params: dict | None = None, timeout: float = 8.0) -> list[dict]:
    """Read-only Cypher via the routing server's own Neo4j driver — the read
    function the shared canonical place resolver runs through."""
    with _neo4j.driver.session(database=_neo4j.database) as session:
        result = session.run(Query(cypher, timeout=timeout), parameters=params or {})
        return [dict(record) for record in result]


def _resolve_via_neo4j(place_name: str) -> dict | None:
    """Resolve a place name to coordinates via the shared canonical resolver
    (Neo4j FIRST; curated campus nodes ranked before OSM imports). Returns
    ``{name, lat, lon, type}`` on a graph hit, or ``None`` when nothing matches
    — the caller then falls back to the geocoder chain (the last resort).

    This is the SAME resolver find_transit_route uses, so a place like "mensa"
    maps to ONE node across every tool instead of three disagreeing matches.
    """
    try:
        hit = resolve_place(_run_read, place_name)
    except Exception:
        # Resolution must never crash routing — fall back to the geocoder.
        return None
    if not hit or hit.get("lat") is None or hit.get("lon") is None:
        return None
    return {"name": hit.get("name"), "lat": hit["lat"], "lon": hit["lon"], "type": hit.get("type")}


# ---------------------------------------------------------------------------
# Disambiguation: resolve to a candidate SET, then decide (auto-pick nearest a
# spatial anchor, or report the candidates so the agent can ask "which one?").
# ---------------------------------------------------------------------------
def _anchor(lat, lon):
    """A validated (lat, lon) reference for picking the nearest branch, or None.
    Out-of-Magdeburg / non-numeric anchors are dropped (no bad auto-pick)."""
    if lat is None or lon is None:
        return None
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if _MGB_LAT_MIN <= lat_f <= _MGB_LAT_MAX and _MGB_LON_MIN <= lon_f <= _MGB_LON_MAX:
        return (lat_f, lon_f)
    return None


# A bare "lat, lon" pair handed over as a place name — the agent sometimes
# passes the user's own coordinates that way. Understood everywhere a place
# name is accepted, so a trip from the user's position never goes through
# name resolution (which cannot resolve an address label like "IMIQ office
# (Building 80), Niels-Bohr-Straße 1" and would pick a wrong origin).
_COORD_TEXT_RE = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def _coords_from_text(text):
    """(lat, lon) inside Magdeburg when `text` is a bare coordinate pair, else None."""
    m = _COORD_TEXT_RE.match(text or "")
    return _anchor(m.group(1), m.group(2)) if m else None


def _candidate_payload(c: dict) -> dict:
    """Shape one disambiguation candidate for the agent + map pin (drops the
    resolver's internal fields). `latitude`/`longitude` let api.py pin it."""
    out = {"name": c.get("name"), "type": c.get("type"),
           "latitude": c.get("lat"), "longitude": c.get("lon")}
    if c.get("district"):
        out["district"] = c["district"]
    if c.get("distance_m") is not None:
        out["distance_m"] = c["distance_m"]
    ns = c.get("nearest_stop") or {}
    if ns.get("name"):
        out["nearest_stop"] = ns["name"]
    return out


def _resolve_endpoint_decision(name: str, anchor=None) -> tuple:
    """Resolve ONE place name to a routing decision.

    Returns ``("resolved", {name, lat, lon, type, matched, alternatives})`` |
    ``("none", None)``.

    Street-address queries (suffix + house number) go straight to the
    geocoder — house numbers are geocoder territory, the graph knows streets.
    Everything else tries the Neo4j candidate set first, then the off-graph
    geocoder's candidate set through the SAME decision policy. Multiple
    branches always auto-pick (nearest to `anchor` when given, else best
    match); the runners-up ride along in `alternatives` so the agent can
    mention them — resolution never blocks on a "which one?" question."""
    if not name or not name.strip():
        return ("none", None)

    here = _coords_from_text(name)
    if here is not None:
        return ("resolved", {"name": "your location", "lat": here[0], "lon": here[1],
                             "type": "coordinates", "matched": "coordinates"})

    if looks_like_street_address(name):
        geo = geocode_fallback(name)
        if geo:
            return ("resolved", {"name": short_label(geo.get("label", "")) or name,
                                 "lat": geo["lat"], "lon": geo["lon"],
                                 "type": "geocoded", "matched": geo["source"]})
        # Fall through: not a geocodable address after all — try it as a name.

    try:
        cands = resolve_place_candidates(_run_read, name)
    except Exception:
        cands = []
    if cands:
        dec = decide_place(cands, anchor=anchor)
        if dec["status"] == "resolved":
            p = dec["place"]
            return ("resolved", {"name": p.get("name"), "lat": p["lat"], "lon": p["lon"],
                                 "type": p.get("type"), "matched": "neo4j",
                                 "alternatives": dec.get("alternatives") or []})

    geo_cands = geocode_fallback_candidates(name)
    if geo_cands:
        dec = decide_place(geo_cands, anchor=anchor)
        if dec["status"] == "resolved":
            p = dec["place"]
            return ("resolved", {"name": p.get("name") or short_label(p.get("label", "")) or name,
                                 "lat": p["lat"], "lon": p["lon"],
                                 "type": p.get("type") or "geocoded",
                                 "matched": p.get("source", "geocoder"),
                                 "alternatives": dec.get("alternatives") or []})
    return ("none", None)


# ---------------------------------------------------------------------------
# "Nearest X to me" — true nearest by REAL travel distance, not crow-flies.
# Magdeburg is split by the Elbe, so a branch closer as a straight line can be
# farther by road. Pull ALL branches of the name (via the brand grouping),
# shortlist the closest few by straight line, route to each, pick the genuine
# winner. _NEAREST_REFINE bounds the routing fan-out.
# ---------------------------------------------------------------------------
_NEAREST_REFINE = 4

_BRANCHES_Q = """
    MATCH (p:POI)
    WHERE p.latitude IS NOT NULL AND p.longitude IS NOT NULL
      AND (toLower(p.name) CONTAINS $q OR p.brand_key = $q OR p.type = $qtype)
    RETURN p.name AS name, p.type AS type, p.latitude AS lat,
           p.longitude AS lon, p.district AS district
    LIMIT 80
"""


def _all_branches(query: str) -> list[dict]:
    """Every POI matching a chain/name/type — by name substring, brand_key, or
    type. Wider than the resolver's top-N so 'nearest edeka' sees ALL Edekas,
    not just the best name matches. Coarse-deduped by location."""
    q = (query or "").strip().lower()
    if not q:
        return []
    qtype = "".join(w.capitalize() for w in q.split())  # 'fast food' -> 'FastFood'
    try:
        rows = _run_read(_BRANCHES_Q, {"q": q, "qtype": qtype}, 8.0)
    except Exception:
        return []
    out, seen = [], set()
    for r in rows:
        if r.get("lat") is None or r.get("lon") is None:
            continue
        key = (round(r["lat"], 4), round(r["lon"], 4))
        if key in seen:
            continue
        seen.add(key)
        out.append(dict(r))
    return out


def _nearest_online_parking(lat: float, lon: float, radius_m: int = PARKING_NEAR_M) -> dict:
    """Live FIWARE parking for a destination: the nearest garage with
    status=='Online' (an Offline sensor's `freeSpots` is meaningless), its
    fill `state` (ok / tight / full), and — when that garage is full or almost
    full — the nearest `alternative` that still has room.

    `within_radius` says whether the nearest garage is actually AT the
    destination (a short walk); a garage a kilometre away is not news and is
    only reported when the user asks where to park (see _conditions.py).
    Returns ``{found: False}`` when no garage reports live availability.
    Best-effort: any failure returns ``{found: False}``, never breaks routing.
    """
    try:
        res = _fiware.query_entities(entity_type="Parking", limit=50)
    except Exception:
        return {"found": False}
    if not isinstance(res, dict) or not res.get("success"):
        return {"found": False}
    garages = []
    for e in res.get("entities", []):
        if not isinstance(e, dict) or str(e.get("status")) != "Online":
            continue
        loc = e.get("location")
        plat = plon = None
        if isinstance(loc, str) and "," in loc:
            try:
                parts = loc.split(",")
                plat, plon = float(parts[0]), float(parts[1])
            except (ValueError, IndexError):
                continue
        elif isinstance(loc, dict):
            coords = loc.get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                plat, plon = coords[1], coords[0]
        if plat is None:
            continue
        garages.append({
            "name": e.get("name") or str(e.get("id", "")).split(":", 1)[-1],
            "free_spots": e.get("freeSpots"),
            "total_spots": e.get("totalSpots"),
            "distance_m": round(haversine_m(lat, lon, plat, plon)),
            "lat": plat,   # for the parking pin on the map (api.py route card)
            "lon": plon,
        })
    garages.sort(key=lambda g: g["distance_m"])
    picked = pick_parking(garages)
    if picked.get("found"):
        picked["within_radius"] = picked["distance_m"] <= radius_m
    return picked


# Outdoor air-quality pollutants we surface (µg/m³). CO2-only indoor sensors are skipped.
_AQ_POLLUTANTS = ("no2", "pm25", "pm10", "o3")


def _nearest_air_quality(lat: float, lon: float, radius_m: int = 3000) -> dict:
    """Nearest live FIWARE air-quality station to a point (e.g. a route midpoint).

    Considers only stations reporting at least one outdoor pollutant
    (NO2/PM2.5/PM10/O3). Returns
    ``{found: True, station, distance_m, pollutants:{...}}`` for the closest in
    range, else ``{found: False}``. Best-effort: failure returns
    ``{found: False}`` rather than breaking routing.
    """
    try:
        res = _fiware.query_entities(entity_type="AirQuality", limit=50)
    except Exception:
        return {"found": False, "radius_m": radius_m}
    if not isinstance(res, dict) or not res.get("success"):
        return {"found": False, "radius_m": radius_m}
    best = None
    for e in res.get("entities", []):
        if not isinstance(e, dict):
            continue
        loc = e.get("location")
        plat = plon = None
        if isinstance(loc, str) and "," in loc:
            try:
                parts = loc.split(",")
                plat, plon = float(parts[0]), float(parts[1])
            except (ValueError, IndexError):
                continue
        elif isinstance(loc, dict):
            coords = loc.get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                plat, plon = coords[1], coords[0]
        if plat is None:
            continue
        d = haversine_m(lat, lon, plat, plon)
        if d > radius_m:
            continue
        pollutants = {k: e.get(k) for k in _AQ_POLLUTANTS if e.get(k) not in (None, "", [], {})}
        if not pollutants:
            continue
        if best is None or d < best["distance_m"]:
            best = {
                "station": e.get("name") or str(e.get("id", "")).split(":", 1)[-1],
                "distance_m": round(d),
                "pollutants": pollutants,
            }
    if best:
        return {"found": True, **best}
    return {"found": False, "radius_m": radius_m}


def _wx_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _weather_condition(temp, raining, wind) -> str:
    """Qualitative weather hint for the route card from the live Weather entity.
    `rain` when a station reports rain now; `windy` is heuristic (wind > 25,
    which reads as windy in km/h and won't false-fire on m/s data); else
    `clear`."""
    if raining:
        return "rain"
    if wind is not None and wind > 25:
        return "windy"
    return "clear"


# The stations name their rain attributes differently, and neither publishes a
# `precipitation` attribute (reading only that one meant rain was never seen):
# a current RATE under rainIntensity / rain, and an accumulation over the last
# hour under rainHourly.
_RAIN_RATE_KEYS = ("precipitation", "rainIntensity", "rain")
_RAIN_LAST_HOUR_KEYS = ("rainHourly",)


def _rain_state(entity: dict) -> tuple:
    """(raining_now, rained_last_hour) from one Weather entity."""
    rates = [_wx_float(entity.get(k)) for k in _RAIN_RATE_KEYS]
    raining = any(r is not None and r > 0 for r in rates)
    recent = [_wx_float(entity.get(k)) for k in _RAIN_LAST_HOUR_KEYS]
    rained = any(r is not None and r > 0 for r in recent)
    return raining, (rained and not raining)


def _nearest_weather(lat: float, lon: float, radius_m: int = 6000) -> dict:
    """Nearest live FIWARE Weather station to a point (e.g. a route midpoint).

    Returns ``{found, station, temperature, raining, rained_last_hour,
    rain_known, wind, condition, distance_m}``. Campus weather is ~uniform, so if no station carries
    parseable coordinates we fall back to the first reporting station rather
    than returning nothing. Best-effort: failure returns ``{found: False}``.
    """
    try:
        res = _fiware.query_entities(entity_type="Weather", limit=50)
    except Exception:
        return {"found": False}
    if not isinstance(res, dict) or not res.get("success"):
        return {"found": False}
    best = None
    fallback = None
    for e in res.get("entities", []):
        if not isinstance(e, dict):
            continue
        temp = _wx_float(e.get("temperature"))
        if temp is None:
            continue
        raining, rained_last_hour = _rain_state(e)
        rec = {
            "station": e.get("name") or str(e.get("id", "")).split(":", 1)[-1],
            "temperature": temp,
            "raining": raining,
            "rained_last_hour": rained_last_hour,
            # Does this station measure rain at all? Without that, "not
            # raining" only means "no reading" and nobody may call it dry.
            "rain_known": any(_wx_float(e.get(k)) is not None for k in _RAIN_RATE_KEYS),
            "wind": _wx_float(e.get("windSpeed") or e.get("windspeed") or e.get("wind")),
        }
        if fallback is None:
            fallback = {**rec, "distance_m": None}
        loc = e.get("location")
        plat = plon = None
        if isinstance(loc, str) and "," in loc:
            try:
                parts = loc.split(",")
                plat, plon = float(parts[0]), float(parts[1])
            except (ValueError, IndexError):
                plat = plon = None
        elif isinstance(loc, dict):
            coords = loc.get("coordinates")
            if isinstance(coords, list) and len(coords) >= 2:
                plat, plon = coords[1], coords[0]
        if plat is None:
            continue
        d = haversine_m(lat, lon, plat, plon)
        if d > radius_m:
            continue
        if best is None or d < best["distance_m"]:
            best = {**rec, "distance_m": round(d)}
    chosen = best or fallback
    if not chosen:
        return {"found": False}
    chosen["condition"] = _weather_condition(
        chosen.get("temperature"), chosen.get("raining"), chosen.get("wind")
    )
    return {"found": True, **chosen}


def _dist_to_segment_m(lat: float, lon: float,
                       lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distance in metres from a point to the start→end segment (local
    equirectangular projection — fine at city scale)."""
    klat = 111_320.0
    klon = 111_320.0 * math.cos(math.radians((lat1 + lat2) / 2.0))
    x, y = (lon - lon1) * klon, (lat - lat1) * klat
    dx, dy = (lon2 - lon1) * klon, (lat2 - lat1) * klat
    seg2 = dx * dx + dy * dy
    t = 0.0 if seg2 == 0 else max(0.0, min(1.0, (x * dx + y * dy) / seg2))
    return math.hypot(x - t * dx, y - t * dy)


# A traffic segment counts as ON the route when most of its outline runs along
# the route line — a street that merely crosses the route touches it at one
# point and is left out, as is a parallel street a block away.
_ON_ROUTE_M = 35.0
_ON_ROUTE_SHARE = 0.6


def _live_traffic_segments() -> list | None:
    """Every FIWARE Traffic segment that currently reports a live speed, or
    None when the feed is unavailable. Best-effort."""
    try:
        res = _fiware.query_entities(entity_type="Traffic", q="avgSpeed>0", limit=200)
    except Exception:
        return None
    if not isinstance(res, dict) or not res.get("success"):
        return None
    return [e for e in res.get("entities", []) if isinstance(e, dict)]


def _segment_points(ent: dict) -> list:
    """[(lat, lon), ...] along a Traffic segment: its outline (a GeoJSON
    MultiLineString, [lon, lat]) when present, else its single location."""
    pts = []
    outline = ent.get("outline")
    if isinstance(outline, dict):
        for line in outline.get("coordinates") or []:
            for c in line or []:
                if isinstance(c, (list, tuple)) and len(c) >= 2:
                    try:
                        pts.append((float(c[1]), float(c[0])))
                    except (TypeError, ValueError):
                        pass
    if pts:
        return pts
    loc = ent.get("location")
    if isinstance(loc, str) and "," in loc:
        try:
            la, lo = loc.split(",")[:2]
            return [(float(la), float(lo))]
        except ValueError:
            return []
    return []


def _dist_to_path_m(lat: float, lon: float, path: list) -> float:
    return min(_dist_to_segment_m(lat, lon, a[0], a[1], b[0], b[1])
               for a, b in zip(path, path[1:]))


def _traffic_on_route(segments: list | None, path: list | None) -> dict | None:
    """Live congestion ON the driving route.

    `path` is the route polyline ([[lat, lon], ...]); `segments` the live
    Traffic entities. Only segments that actually run along the path count —
    the earlier corridor check (700-1500 m around the straight start-to-end
    line) reported slow side streets the trip never used, on almost every
    drive. Without a path (no geometry provider answered) there is nothing
    honest to say, so the result is None and no traffic claim is made.
    """
    if segments is None or not path or len(path) < 2:
        return None
    lats = [p[0] for p in path]
    lons = [p[1] for p in path]
    pad = 0.002   # ~200 m: cheap bounding-box reject before the exact test
    box = (min(lats) - pad, max(lats) + pad, min(lons) - pad, max(lons) + pad)

    on_route = []
    for ent in segments:
        pts = _segment_points(ent)
        if not pts:
            continue
        if not any(box[0] <= la <= box[1] and box[2] <= lo <= box[3] for la, lo in pts):
            continue
        near = sum(1 for la, lo in pts if _dist_to_path_m(la, lo, path) <= _ON_ROUTE_M)
        needed = 1 if len(pts) == 1 else max(2, math.ceil(len(pts) * _ON_ROUTE_SHARE))
        if near >= needed:
            on_route.append(summarize_traffic_entity(ent))

    worst = "clear"
    slowdowns = []
    for summ in on_route:
        cong = summ.get("congestion")
        if cong == "heavy":
            worst = "heavy"
        elif cong == "moderate" and worst != "heavy":
            worst = "moderate"
        if cong in ("heavy", "moderate"):
            slowdowns.append({
                "street": street_label(summ.get("segment")),
                "congestion": cong,
                "speed_ratio": summ.get("speed_ratio"),
            })
    slowdowns.sort(key=lambda sd: sd["speed_ratio"] if sd.get("speed_ratio") is not None else 9)
    return {
        "congestion": worst,
        "method": "on_route",
        "live_segments_on_route": len(on_route),
        "slowdowns": slowdowns,
    }

# ---------------------------------------------------------------------------
# Grounded bounds: Magdeburg bounding box.  Coordinates outside this box
# are rejected up-front — stops a swapped-lat/lon bug from computing a
# 110 km route through Saxony-Anhalt farmland.
# ---------------------------------------------------------------------------
_MGB_LAT_MIN, _MGB_LAT_MAX = 52.05, 52.20
_MGB_LON_MIN, _MGB_LON_MAX = 11.55, 11.75

# Per-mode route timeout (seconds) for get_all_routes parallel fan-out.
_ROUTE_MODE_TIMEOUT_S = 10


def _validate_magdeburg_coords(lat: float, lon: float) -> dict | None:
    """Reject coordinates outside the Magdeburg bounding box.

    Returns an error dict if out of range, None if OK.  Also catches the
    common swapped-lat/lon mistake (lon passed as lat): any non-numeric or
    NaN values also fail validation.
    """
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return {
            "error": "invalid_coords",
            "reason": "lat/lon must be numeric",
            "received": {"lat": lat, "lon": lon},
        }
    if lat_f != lat_f or lon_f != lon_f:  # NaN check
        return {"error": "invalid_coords", "reason": "NaN"}
    if not (_MGB_LAT_MIN <= lat_f <= _MGB_LAT_MAX and _MGB_LON_MIN <= lon_f <= _MGB_LON_MAX):
        return {
            "error": "coords_outside_magdeburg",
            "bounds": {
                "lat_min": _MGB_LAT_MIN, "lat_max": _MGB_LAT_MAX,
                "lon_min": _MGB_LON_MIN, "lon_max": _MGB_LON_MAX,
            },
            "received": {"lat": lat_f, "lon": lon_f},
            "hint": "Coordinates may be swapped (lon/lat) or outside Magdeburg.",
        }
    return None


def _validate_route_endpoints(start_lat: float, start_lon: float,
                              end_lat: float, end_lon: float) -> dict | None:
    """Validate both start and end coordinates; returns error dict or None."""
    err = _validate_magdeburg_coords(start_lat, start_lon)
    if err:
        err["which"] = "start"
        return err
    err = _validate_magdeburg_coords(end_lat, end_lon)
    if err:
        err["which"] = "end"
        return err
    return None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def geocode(place_name: str) -> str:
    """Convert a place name to geographic coordinates (in-house IMIQ geocoder
    first, OSM Nominatim as backup). Bounded to Magdeburg.

    Args:
        place_name: Place name to geocode, e.g. 'Hauptbahnhof', 'Alter Markt',
                    'Ernst-Reuter-Allee 22', 'Ausländerbehörde'

    Returns:
        JSON with latitude/longitude and the matched place label, or an error
        if not found. German place names resolve far better than English
        descriptions — retry with the German name on a miss.
    """
    if is_self_reference(place_name):
        return json.dumps(need_user_location("place"))
    hit = geocode_fallback(place_name)
    if hit:
        return json.dumps({
            "success": True,
            "place": place_name,
            "latitude": hit["lat"],
            "longitude": hit["lon"],
            "matched_name": short_label(hit.get("label", "")),
            "used_method": hit["source"],
        })
    return json.dumps({
        "success": False,
        "error": f"Could not geocode '{place_name}'",
        "hint": "If this is an English description, retry with the German "
                "name (e.g. \"Foreigners' Office\" -> 'Ausländerbehörde').",
    })


@mcp.tool()
def resolve_place_to_coordinates(place_name: str,
                                 near_lat: float | None = None,
                                 near_lon: float | None = None) -> str:
    """Resolve a campus/city place name to coordinates — Neo4j FIRST.

    Looks the name up in the Neo4j knowledge graph (stops, buildings incl.
    "Building NN" numbers + aliases, POIs by name/cuisine/properties,
    landmarks). Only if the graph has no confident match does it fall back to
    the city-wide geocoder — the LAST resort, for genuine off-graph street
    addresses.

    When a name matches SEVERAL distinct places (a chain with multiple
    branches — "Lidl", "World of Pizza"), the tool AUTO-PICKS: the branch
    nearest `near_lat`/`near_lon` when you pass the user's location, else the
    best match. The runners-up come back in `alternatives` — answer with the
    pick immediately (name its district/street) and at most mention the
    alternatives in one closing clause. Never ask "which one?" first.

    Args:
        place_name: Place name, e.g. 'mensa', 'Building 03', 'ENERCON', 'Lidl'.
        near_lat, near_lon: optional user location, to pick the nearest branch.

    Returns:
        Resolved: {"success": true, "place", "coordinates": [lat, lon], "latitude",
            "longitude", "used_method": "neo4j"|"imiq"|"nominatim", "matched_name"?,
            "type"?, "alternatives": [...]?}
        Not found: {"success": false, "error": "...", "tried": [...]}
    """
    anchor = _anchor(near_lat, near_lon)

    # The user's own position ("my location") is their coordinates, not a name.
    if is_self_reference(place_name):
        if anchor is None:
            return json.dumps(need_user_location("place"))
        return json.dumps({
            "success": True, "place": place_name,
            "coordinates": [anchor[0], anchor[1]],
            "latitude": anchor[0], "longitude": anchor[1],
            "used_method": "user_location", "matched_name": "your location",
        })

    # 0. Street addresses (suffix + house number) are geocoder territory —
    #    a single, inherently unambiguous hit; no graph query needed.
    if looks_like_street_address(place_name):
        geo = geocode_fallback(place_name)
        if geo:
            return json.dumps({
                "success": True,
                "place": place_name,
                "coordinates": [geo["lat"], geo["lon"]],
                "latitude": geo["lat"],
                "longitude": geo["lon"],
                "used_method": geo["source"],
                "matched_name": short_label(geo.get("label", "")),
            })
        # Fall through: not a geocodable address after all — try it as a name.

    # 1. Neo4j knowledge graph FIRST — as a candidate SET, then decide.
    try:
        cands = resolve_place_candidates(_run_read, place_name)
    except Exception:
        cands = []
    if cands:
        dec = decide_place(cands, anchor=anchor)
        if dec["status"] == "resolved":
            hit = dec["place"]
            out = {
                "success": True,
                "place": place_name,
                "coordinates": [hit["lat"], hit["lon"]],
                "latitude": hit["lat"],
                "longitude": hit["lon"],
                "used_method": "neo4j",
                "matched_name": hit.get("name"),
                "type": hit.get("type"),
            }
            if dec.get("alternatives"):
                out["alternatives"] = [_candidate_payload(c) for c in dec["alternatives"]]
            return json.dumps(out)

    # 2. Off-graph → the geocoder's candidate set through the SAME decision
    #    policy (IMIQ geocoder first, Nominatim backup): auto-pick near the
    #    anchor, else the best match — alternatives ride along.
    geo_cands = geocode_fallback_candidates(place_name)
    if geo_cands:
        dec = decide_place(geo_cands, anchor=anchor)
        if dec["status"] == "resolved":
            hit = dec["place"]
            out = {
                "success": True,
                "place": place_name,
                "coordinates": [hit["lat"], hit["lon"]],
                "latitude": hit["lat"],
                "longitude": hit["lon"],
                "used_method": hit.get("source", "geocoder"),
                "matched_name": hit.get("name") or short_label(hit.get("label", "")),
                "type": hit.get("type"),
                "note": "Not found in Neo4j; resolved by city-wide geocoder — "
                        "matched_name says what it matched.",
            }
            if dec.get("alternatives"):
                out["alternatives"] = [_candidate_payload(c) for c in dec["alternatives"]]
            return json.dumps(out)

    return json.dumps({
        "success": False,
        "error": f"Place '{place_name}' not found",
        "tried": ["neo4j", "imiq_geocoder", "nominatim"],
        "hint": "If this is an English description, retry with the German "
                "name (e.g. \"Foreigners' Office\" -> 'Ausländerbehörde').",
    })


def _single_mode_route(mode: str, start_lat: float, start_lon: float,
                       end_lat: float, end_lon: float, details: str = "") -> str:
    """Shared body for the three single-mode tools: validate, compute via
    IMIQ (with only this mode's enrichments), shape as a {"success": ...}
    payload like the tools always returned."""
    err = _validate_route_endpoints(start_lat, start_lon, end_lat, end_lon)
    if err:
        return json.dumps(err)

    start = Coordinates(lat=start_lat, lon=start_lon)
    end = Coordinates(lat=end_lat, lon=end_lon)
    routes = _compute_routes(start, end, want=(mode,), details=_parse_details(details))
    result = dict(routes.get(mode) or {})
    if not result.pop("available", False):
        return json.dumps({
            "success": False,
            "error": result.get("error", f"{mode.capitalize()} route calculation failed"),
        })
    result["success"] = True
    result["profile"] = mode
    # Endpoint echo — the UI card layer synthesizes a start→end map line from
    # these (the IMIQ router returns no route geometry).
    result["start"] = {"lat": start_lat, "lon": start_lon}
    result["end"] = {"lat": end_lat, "lon": end_lon}
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def get_walking_route(
    start_lat: float, start_lon: float,
    end_lat: float, end_lon: float,
    details: str = ""
) -> str:
    """Calculate a walking route between two coordinate points.

    The coordinates must come from a tool result or the user's shared
    location — never from memory. For places you only know by NAME use
    get_routes_for_places instead (it resolves the names itself).

    Both endpoints must lie within the Magdeburg bounding box
    (lat 52.05-52.20, lon 11.55-11.75). The router only offers walking for
    distances up to roughly ~3 km — beyond that it reports unavailable.

    Args:
        start_lat: Origin latitude
        start_lon: Origin longitude
        end_lat: Destination latitude
        end_lon: Destination longitude

        details: leave EMPTY unless the user explicitly asks about the
            weather for the trip — then 'weather'.

    Returns:
        JSON with distance and duration. `conditions` is present only when a
        live condition is worth mentioning (rain, cold, poor air); when it is
        absent, mention no weather or air at all.
    """
    return _single_mode_route("walking", start_lat, start_lon, end_lat, end_lon, details)


@mcp.tool()
def get_cycling_route(
    start_lat: float, start_lon: float,
    end_lat: float, end_lon: float,
    details: str = ""
) -> str:
    """Calculate a cycling route between two coordinate points.

    The coordinates must come from a tool result or the user's shared
    location — never from memory. For places you only know by NAME use
    get_routes_for_places instead (it resolves the names itself).

    Both endpoints must lie within the Magdeburg bounding box
    (lat 52.05-52.20, lon 11.55-11.75).

    Args:
        start_lat: Origin latitude
        start_lon: Origin longitude
        end_lat: Destination latitude
        end_lon: Destination longitude

        details: leave EMPTY unless the user explicitly asks about the
            weather for the trip — then 'weather'.

    Returns:
        JSON with distance and duration. `conditions` is present only when a
        live condition is worth mentioning (rain, cold, poor air); when it is
        absent, mention no weather or air at all.
    """
    return _single_mode_route("cycling", start_lat, start_lon, end_lat, end_lon, details)


@mcp.tool()
def get_driving_route(
    start_lat: float, start_lon: float,
    end_lat: float, end_lon: float,
    details: str = ""
) -> str:
    """Calculate a driving route between two coordinate points.

    The coordinates must come from a tool result or the user's shared
    location — never from memory. For places you only know by NAME use
    get_routes_for_places instead (it resolves the names itself).

    ETA is free-flow distance/duration: `duration` is the time at the wheel,
    `door_to_door` adds the router's flat allowance for getting to the car and
    parking (use it when comparing the car with other modes on a short trip).
    `conditions` is present only when
    something is worth mentioning right now — a slow stretch ON the route
    (FIWARE traffic sensors) or a full garage at the destination; when it is
    absent, say nothing about traffic or parking. No turn-by-turn directions —
    the router returns route summaries only.

    Both endpoints must lie within the Magdeburg bounding box
    (lat 52.05-52.20, lon 11.55-11.75).

    Args:
        start_lat: Origin latitude
        start_lon: Origin longitude
        end_lat: Destination latitude
        end_lon: Destination longitude
        details: leave EMPTY unless the user explicitly asks where to park —
            then 'parking'.

    Returns:
        JSON with distance and duration, plus `conditions` when notable.
    """
    return _single_mode_route("driving", start_lat, start_lon, end_lat, end_lon, details)


# ---------------------------------------------------------------------------
# Core route computation: ONE IMIQ call for all road modes + parallel
# live-context enrichments (air quality / traffic / destination parking).
# ---------------------------------------------------------------------------

_ALL_MODES = ("walking", "cycling", "driving")


def _parse_details(details) -> tuple:
    """'parking, weather' / ['parking'] -> ('parking', 'weather'). Unknown
    words are ignored, so a sloppy argument never fails the route."""
    if not details:
        return ()
    if isinstance(details, str):
        parts = re.split(r"[,;\s]+", details.lower())
    else:
        try:
            parts = [str(p).lower() for p in details]
        except TypeError:
            return ()
    return tuple(k for k in ("parking", "weather") if k in parts)


def _result_by(future, deadline: float, default=None):
    """A future's result if it lands before `deadline` (time.monotonic()),
    else `default` — the call itself keeps running in the background."""
    if future is None:
        return default
    try:
        return future.result(timeout=max(0.0, deadline - time.monotonic()))
    except Exception:
        return default


def _ors_geometry(mode: str, start: Coordinates, end: Coordinates):
    """Best-effort ORS polyline for ONE road mode.

    IMIQ returns no geometry, so we ask ORS for the SHAPE of the path only —
    the distance/duration shown to the user stay IMIQ's. Returns the route as
    an ENCODED polyline string (compact; decoded to ``[[lat, lon], ...]`` only
    at card-build time in api.py, never placed in the agent's context), or
    None. Geometry is a visual nicety and must never break routing.
    """
    try:
        res = _ors.get_route(start, end, profile=mode)
    except Exception:
        return None
    if isinstance(res, dict) and res.get("success"):
        return res.get("geometry") or None
    return None


def _valhalla_geometry(mode: str, start: Coordinates, end: Coordinates):
    """Best-effort Valhalla polyline for ONE road mode (same contract as
    _ors_geometry: an encoded precision-5 polyline string, or None)."""
    if _valhalla is None:
        return None
    try:
        res = _valhalla.get_route(start, end, profile=mode)
    except Exception:
        return None
    if isinstance(res, dict) and res.get("success"):
        return res.get("geometry") or None
    return None


def _route_geometry(mode: str, start: Coordinates, end: Coordinates):
    """Path shape for ONE road mode from whichever geometry provider answers
    first WITH a route: ORS and Valhalla run in parallel. ORS normally lands
    in ~1-2 s and wins; on its bad days (15-30 s or timeouts) Valhalla covers
    in ~0.5 s. None when nobody delivers within the mode budget — the map
    then shows the dashed straight line. Never raises."""
    providers = []
    if ORS_API_KEY:
        providers.append(lambda: _ors_geometry(mode, start, end))
    if _valhalla is not None:
        providers.append(lambda: _valhalla_geometry(mode, start, end))
    if not providers:
        return None
    deadline = time.monotonic() + _ROUTE_MODE_TIMEOUT_S
    pending = {_GEOM_POOL.submit(fn) for fn in providers}
    while pending:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        done, pending = wait(pending, timeout=remaining, return_when=FIRST_COMPLETED)
        for fut in done:
            try:
                geom = fut.result()
            except Exception:
                geom = None
            if geom:
                return geom   # the other provider finishes in the background, discarded
    return None


def _compute_routes(start: Coordinates, end: Coordinates,
                    want: tuple = _ALL_MODES, details: tuple = (),
                    comparing: bool = False, asked_mode: str = "") -> dict:
    """All road modes between two points via one IMIQ ranked-routes call.

    Returns ``{walking, cycling, driving}`` where each mode is
    ``{"available": True, distance, duration, distance_meters,
    duration_seconds, source}`` or ``{"available": False, "error": ...}``
    (the IMIQ router omits `foot` beyond roughly ~3 km).

    Live context is fetched in parallel for the modes in `want` that are
    available (failures degrade to absent fields, never break routing), then
    FILTERED before the agent sees it (mcp_servers/_conditions.py):
      * `geometry`   — polyline for the map overlay
      * `conditions` — only what is worth saying for this mode right now
        (rain / cold / poor air for walking and cycling; a slow stretch ON
        the route or a full garage at the destination for driving). Absent
        when there is nothing worth saying, which is the usual case.
      * `when_comparing` — a reading that is no news on its own but an
        argument when the modes are weighed against each other (cool; dry
        and mild). ONLY with `comparing=True`, i.e. when the agent says it is
        choosing between ways: told to ignore the field on a walk the user
        asked for, the model mentioned the temperature anyway (2026-12-03).
      * `details`    — the plain readings, ONLY for what `details` asks for
        ('weather', 'parking'): the user explicitly asked about it
      * `_map`       — the full readings, packed for the UI route card,
        with the kinds of its conditions (`notable`, `aside`)

    `asked_mode` (the mode the user named) and `comparing` decide which modes'
    conditions the agent gets to see at all — see `conditions_visible`.
    """
    res = _imiq.ranked_routes(start, end)
    if not res.get("success"):
        err = res.get("error", "routing failed")
        return {m: {"available": False, "error": err} for m in _ALL_MODES}

    routes: dict = {}
    for mode in _ALL_MODES:
        r = (res.get("routes") or {}).get(mode) or {}
        if r.get("success"):
            routes[mode] = {
                "available": True,
                "source": r.get("source", "imiq"),
                "distance": r.get("distance"),
                "duration": r.get("duration"),
                "distance_meters": r.get("distance_meters", 0),
                "duration_seconds": r.get("duration_seconds", 0),
            }
            if r.get("door_to_door_seconds"):
                # Driving only: `duration` is the time at the wheel; this adds
                # the router's flat allowance for reaching the car and parking.
                routes[mode]["door_to_door"] = r.get("door_to_door")
                routes[mode]["door_to_door_seconds"] = r["door_to_door_seconds"]
            if r.get("geometry") is not None:  # present once IMIQ exposes it
                routes[mode]["geometry"] = r["geometry"]
        else:
            routes[mode] = {"available": False,
                            "error": r.get("error", "route calculation failed")}

    # Modes that get a polyline overlay: available + requested + not already
    # carrying IMIQ geometry (which would take precedence). Skipped entirely
    # when no geometry provider is configured.
    geom_modes = ([m for m in _ALL_MODES
                   if routes[m]["available"] and m in want and not routes[m].get("geometry")]
                  if _GEOMETRY_ENABLED else [])

    want_air = any(routes[m]["available"] and m in want for m in ("walking", "cycling"))
    want_drive = routes["driving"]["available"] and "driving" in want
    if not (geom_modes or want_air or want_drive):
        return routes

    mid_lat = (start.lat + end.lat) / 2.0
    mid_lon = (start.lon + end.lon) / 2.0
    # One shared deadline for the whole fan-out: everything below runs in
    # parallel, and whatever hasn't landed by then is dropped (not awaited).
    deadline = time.monotonic() + _ROUTE_MODE_TIMEOUT_S
    geom_futures = {m: _ENRICH_POOL.submit(_route_geometry, m, start, end) for m in geom_modes}
    f_air = _ENRICH_POOL.submit(_nearest_air_quality, mid_lat, mid_lon) if want_air else None
    f_weather = _ENRICH_POOL.submit(_nearest_weather, mid_lat, mid_lon) if want_air else None
    f_traffic = _ENRICH_POOL.submit(_live_traffic_segments) if want_drive else None
    f_parking = _ENRICH_POOL.submit(_nearest_online_parking, end.lat, end.lon) if want_drive else None
    for m, fut in geom_futures.items():
        geom = _result_by(fut, deadline)
        if geom:
            routes[m]["geometry"] = geom
    air = _result_by(f_air, deadline)
    weather = _result_by(f_weather, deadline)

    walking_s = (routes["walking"].get("duration_seconds")
                 if routes["walking"]["available"] else None)

    def visible(mode: str) -> bool:
        return conditions_visible(mode, asked_mode=asked_mode, comparing=comparing,
                                  walking_s=walking_s)
    segments = _result_by(f_traffic, deadline)
    parking = _result_by(f_parking, deadline)

    for mode in ("walking", "cycling"):
        r = routes[mode]
        if not r["available"] or mode not in want:
            continue
        notable = mode_conditions(mode, r.get("duration_seconds"),
                                  weather=weather, air=air)
        argument = (mode_arguments(mode, r.get("duration_seconds"), weather=weather)
                    if comparing else [])
        if visible(mode):
            if notable:
                r["conditions"] = notable
            if argument:
                r["when_comparing"] = argument
        brief = weather_brief(weather) if "weather" in details else None
        if brief:
            r["details"] = {"weather": brief}
        # The card shows its chips by these kinds, also when the agent does
        # not get to see the conditions themselves.
        ui = {"notable": [c["kind"] for c in notable],
              "aside": [c["kind"] for c in argument]}
        if isinstance(air, dict) and air.get("found"):
            ui["air_quality"] = {"found": True, "station": air.get("station"),
                                 "pollutants": air.get("pollutants")}
        if isinstance(weather, dict) and weather.get("found"):
            ui["weather"] = {"found": True, "condition": weather.get("condition"),
                             "temperature": weather.get("temperature")}
        r["_map"] = pack_ui(ui)

    if want_drive:
        r = routes["driving"]
        # Traffic is judged against the route's own line, so it needs geometry.
        traffic = _traffic_on_route(segments, decode_geometry(r.get("geometry")))
        if parking is None:
            parking = {"found": False}
        notable = mode_conditions("driving", r.get("duration_seconds"),
                                  traffic=traffic, parking=parking)
        if notable and visible("driving"):
            r["conditions"] = notable
        if "parking" in details:
            r["details"] = {"parking": parking_brief(parking)}
        ui = {"destination_parking": parking,
              "notable": [c["kind"] for c in notable]}
        if traffic is not None:
            ui["traffic"] = {"congestion": traffic.get("congestion")}
        r["_map"] = pack_ui(ui)
    return routes


@mcp.tool()
def get_all_routes(
    start_lat: float, start_lon: float,
    end_lat: float, end_lon: float,
    details: str = "",
    comparing: bool = False,
    asked_mode: str = ""
) -> str:
    """Calculate walking, cycling, and driving routes between two points.

    Both endpoints must lie within the Magdeburg bounding box
    (lat 52.05-52.20, lon 11.55-11.75).

    All three modes come from ONE routing call. A mode the router cannot
    serve (e.g. walking beyond ~3 km) is reported as
    `{"available": false, "error": ...}` and the others still return.

    Args:
        start_lat: Origin latitude
        start_lon: Origin longitude
        end_lat: Destination latitude
        end_lon: Destination longitude

    A mode carries `conditions` only when a live condition is worth
    mentioning for it right now (rain, cold, a full garage at the destination,
    a slow stretch on the route). No `conditions` on a mode = say nothing
    about weather, air, traffic or parking for it.

    Args (besides the coordinates):
        details: leave EMPTY unless the user explicitly asks — 'parking' when
            they ask where to park, 'weather' when they ask about the weather
            for the trip, 'parking,weather' for both.
        comparing: true ONLY when the user named NO travel mode and you are
            choosing the best way for them (you call `find_transit_route` for
            the same trip alongside). Walking/cycling may then carry
            `when_comparing`: a live reading that is an argument for that
            choice (it is cool; it is dry and mild). Leave it false when the
            user named the mode — a walk they asked for needs no temperature.
        asked_mode: the ONE travel mode the user NAMED: 'walking', 'cycling'
            or 'driving' ("on foot", "by bike", "mit dem Auto"). Only that
            mode then carries `conditions`. Leave EMPTY when they named none
            or asked about tram/bus.

    Returns:
        JSON with routes for each transport mode.
    """
    err = _validate_route_endpoints(start_lat, start_lon, end_lat, end_lon)
    if err:
        return json.dumps(err)

    start = Coordinates(lat=start_lat, lon=start_lon)
    end = Coordinates(lat=end_lat, lon=end_lon)
    asked = normalize_mode(asked_mode)
    routes = _compute_routes(start, end, details=_parse_details(details),
                             comparing=bool(comparing) and not asked, asked_mode=asked)
    return json.dumps({
        "success": True,
        "start": {"lat": start_lat, "lon": start_lon},
        "end": {"lat": end_lat, "lon": end_lon},
        "routes": routes,
    }, indent=2, default=str)


# ---------------------------------------------------------------------------
# Compound tool: `get_routes_for_places` collapses resolve-origin +
# resolve-destination + route into one MCP call. Each side resolves via the
# canonical candidate set (disambiguating chains), then ONE IMIQ call returns
# every road mode. The agent's prompt prefers this for "how do I get X → Y".
# ---------------------------------------------------------------------------

@mcp.tool()
def get_routes_for_places(origin_name: str, destination_name: str,
                          near_lat: float | None = None,
                          near_lon: float | None = None,
                          origin_lat: float | None = None,
                          origin_lon: float | None = None,
                          details: str = "",
                          comparing: bool = False,
                          asked_mode: str = "") -> str:
    """Single-call route planner: resolves both place names AND computes
    walking, cycling, and driving. Use this for any 'how do I get from X
    to Y' query — it replaces the resolve-resolve-route sequence with one
    round-trip.

    Trip FROM THE USER'S POSITION (their shared location): pass their
    coordinates as `origin_lat`/`origin_lon` with origin_name "my location"
    and only the destination by name — the origin is then used as-is, no
    name resolution (an address label is NOT a resolvable place name).

    Disambiguation: if a name matches several distinct places (a chain like
    "Lidl" / "World of Pizza"), the tool AUTO-PICKS — the origin as the branch
    nearest the user (pass their location as `near_lat`/`near_lon`), the
    destination as the branch nearest the user, else nearest the resolved
    origin. Runners-up ride along in the destination's `alternatives`; answer
    with the picked route immediately and at most mention an alternative in
    one closing clause. Never ask "which one?" first.

    Args:
        origin_name: Origin place name (e.g. 'Hauptbahnhof', 'Building 03').
            MUST be a place the user actually stated, discussed, or their
            shared-location hint — NEVER a guessed or assumed starting point.
            No known origin → ask the user first instead of calling this.
        destination_name: Destination place name.
        near_lat, near_lon: optional user location, to pick the nearest branch.
        origin_lat, origin_lon: the user's own coordinates when the trip starts
            from where they are — then no origin name is resolved. Leave empty
            when the origin is a named place.
        details: leave EMPTY unless the user explicitly asks — 'parking' when
            they ask where to park, 'weather' when they ask about the weather
            for the trip, 'parking,weather' for both.
        comparing: true ONLY when the user named NO travel mode and you are
            choosing the best way for them (you call `find_transit_route` for
            the same trip alongside). Walking/cycling may then carry
            `when_comparing`: a live reading that is an argument for that
            choice (it is cool; it is dry and mild). Leave it false when the
            user named the mode — a walk they asked for needs no temperature.
        asked_mode: the ONE travel mode the user NAMED: 'walking', 'cycling'
            or 'driving' ("on foot", "by bike", "mit dem Auto"). Only that
            mode then carries `conditions`. Leave EMPTY when they named none
            or asked about tram/bus.

    Returns:
        JSON with origin/destination resolved info plus all three modes. A
        mode carries `conditions` only when a live condition is worth
        mentioning for it; without it, mention no weather, air, traffic or
        parking for that mode.
    """
    user_anchor = _anchor(near_lat, near_lon)

    # 1. Origin — the user's own coordinates when given (nothing to resolve,
    #    nothing to get wrong), else resolved by name, anchored ONLY on the
    #    user (don't guess which branch they START from off the destination).
    #    A self-reference ("my location") without origin coordinates means the
    #    user's shared location — never a name lookup.
    origin_here = _anchor(origin_lat, origin_lon)
    if origin_here is None and is_self_reference(origin_name):
        origin_here = user_anchor
        if origin_here is None:
            return json.dumps(need_user_location("origin"))
    if origin_here is not None:
        o_status, o_data = "resolved", {
            "name": (origin_name or "").strip() or "your location",
            "lat": origin_here[0], "lon": origin_here[1],
            "type": "coordinates", "matched": "coordinates"}
    else:
        o_status, o_data = _resolve_endpoint_decision(origin_name, user_anchor)
    if o_status == "none":
        return json.dumps({"success": False, "error": "place_not_found",
                           "which": "origin", "place": origin_name})

    # 2. Destination — anchored on the user, else on the resolved origin (the
    #    branch nearest the start). "Back to me" = the user's coordinates.
    if is_self_reference(destination_name):
        if user_anchor is None:
            return json.dumps(need_user_location("destination"))
        d_status, d_data = "resolved", {
            "name": "your location", "lat": user_anchor[0], "lon": user_anchor[1],
            "type": "coordinates", "matched": "coordinates"}
    else:
        dest_anchor = user_anchor or (o_data["lat"], o_data["lon"])
        d_status, d_data = _resolve_endpoint_decision(destination_name, dest_anchor)
    if d_status == "none":
        return json.dumps({"success": False, "error": "place_not_found",
                           "which": "destination", "place": destination_name})

    # 3. Validate both endpoints lie inside Magdeburg.
    for which, resolved in (("origin", o_data), ("destination", d_data)):
        if _validate_magdeburg_coords(resolved["lat"], resolved["lon"]) is not None:
            return json.dumps({"success": False, "error": "coordinates_outside_magdeburg",
                               "which": which})

    start = Coordinates(lat=o_data["lat"], lon=o_data["lon"])
    end = Coordinates(lat=d_data["lat"], lon=d_data["lon"])

    # 4. ONE IMIQ call returns every road mode (plus enrichments).
    asked = normalize_mode(asked_mode)
    routes = _compute_routes(start, end, details=_parse_details(details),
                             comparing=bool(comparing) and not asked, asked_mode=asked)

    def _endpoint_payload(input_str: str, resolved: dict) -> dict:
        return {
            "input": input_str,
            "name": resolved.get("name"),
            "lat": resolved.get("lat"),
            "lon": resolved.get("lon"),
            "type": resolved.get("type"),
            "matched": resolved.get("matched"),
        }

    result = {
        "success": True,
        "origin": _endpoint_payload(origin_name, o_data),
        "destination": _endpoint_payload(destination_name, d_data),
        "routes": routes,
    }
    # Destination runners-up only (an origin is never questioned — it's where
    # the user IS): lets the agent close with "there's also one in <district>".
    if d_data.get("alternatives"):
        result["destination"]["alternatives"] = [
            _candidate_payload(c) for c in d_data["alternatives"]]
    return json.dumps(result, indent=2, default=str)


@mcp.tool()
def find_nearest(query: str, near_lat: float, near_lon: float,
                 details: str = "") -> str:
    """Find the genuinely NEAREST <query> to the user by REAL travel distance
    (not straight-line) and return the route to it.

    Use for "which X is closest/nearest to me?" when you know the user's location
    (their shared GPS, or a place they named that you resolved to coordinates).
    It pulls EVERY branch of <query> (chains via the brand grouping), shortlists
    the closest by straight line, ROUTES from the user to each of those, and
    picks the one with the shortest real travel — Magdeburg is split by the Elbe,
    so the straight-line nearest isn't always the road nearest. Returns full
    walking/cycling/driving routes (with map geometry) to the winner plus the
    alternatives it compared.

    Args:
        query: place / chain / type, e.g. 'edeka', 'Lidl', 'pharmacy'
        near_lat, near_lon: the user's location in Magdeburg.
        details: leave EMPTY unless the user explicitly asks about parking
            ('parking') or the weather ('weather') for getting there.

    Returns:
        JSON {success, query, nearest_by, branches_found, origin,
        destination (winner + district), routes:{walking,cycling,driving},
        alternatives:[...]}, or an error (need_user_location / not_found).
    """
    anchor = _anchor(near_lat, near_lon)
    if anchor is None:
        return json.dumps({"success": False, "error": "need_user_location",
                           "message": "Need the user's Magdeburg location (near_lat/near_lon) to find the nearest."})

    candidates = _all_branches(query)
    if not candidates:
        candidates = [{"name": c.get("name"), "type": c.get("type"), "lat": c["lat"],
                       "lon": c["lon"], "district": c.get("district")}
                      for c in resolve_place_candidates(_run_read, query)
                      if c.get("lat") is not None and c.get("lon") is not None]
    if not candidates:
        geo = geocode_fallback(query)
        if not geo:
            return json.dumps({"success": False, "error": "not_found", "place": query})
        candidates = [{"name": short_label(geo.get("label", "")) or query, "type": "geocoded",
                       "lat": geo["lat"], "lon": geo["lon"], "district": None}]

    # Shortlist by straight line, then route to each of the closest few.
    candidates.sort(key=lambda c: haversine_m(anchor[0], anchor[1], c["lat"], c["lon"]))
    short = candidates[:_NEAREST_REFINE]
    start = Coordinates(lat=anchor[0], lon=anchor[1])

    def _road(c):
        try:
            res = _imiq.ranked_routes(start, Coordinates(lat=c["lat"], lon=c["lon"]))
        except Exception:
            return None
        if not res.get("success"):
            return None
        modes = res.get("routes") or {}
        for m in ("walking", "driving", "cycling"):
            r = modes.get(m) or {}
            if r.get("success") and isinstance(r.get("distance_meters"), (int, float)):
                return {"distance_m": round(r["distance_meters"]),
                        "duration_s": r.get("duration_seconds"), "mode": m}
        return None

    with ThreadPoolExecutor(max_workers=max(1, min(_NEAREST_REFINE, len(short)))) as pool:
        roads = list(pool.map(_road, short))

    scored = [(c, d) for c, d in zip(short, roads) if d]
    if scored:
        scored.sort(key=lambda cd: cd[1]["distance_m"])
        winner = scored[0][0]
        nearest_by = "road_distance"
    else:
        winner = short[0]          # routing unavailable → straight-line nearest
        nearest_by = "straight_line"

    routes = _compute_routes(start, Coordinates(lat=winner["lat"], lon=winner["lon"]),
                             details=_parse_details(details))

    alternatives = [
        {"name": c.get("name"), "district": c.get("district"),
         "distance_m": d["distance_m"] if d else None,
         "duration_s": d.get("duration_s") if d else None}
        for c, d in zip(short, roads)
    ]

    return json.dumps({
        "success": True,
        "query": query,
        "nearest_by": nearest_by,
        "branches_found": len(candidates),
        "origin": {"input": "your location", "name": "your location",
                   "lat": anchor[0], "lon": anchor[1]},
        "destination": {"input": query, "name": winner.get("name"),
                        "lat": winner["lat"], "lon": winner["lon"],
                        "type": winner.get("type"), "district": winner.get("district")},
        "routes": routes,
        "alternatives": alternatives,
    }, indent=2, default=str)


# Traffic tools were TomTom-only and have been removed. Real-time traffic now
# lives in the FIWARE sensor network — external MCP clients should query the
# `fiware` server's Traffic entities (avgSpeed / speedLimit) instead.


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    mcp.run(transport="stdio")
