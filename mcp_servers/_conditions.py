"""
Which live city conditions are worth SAYING on a route answer — decided in
code, not left to the model.

Every route result used to carry the raw readings (air pollutants, weather,
nearest garage, traffic near the corridor), and the agent dutifully narrated
all of them: "air along the way is fine — NO2 12, PM2.5 14" on a normal day,
the temperature on a two-minute walk, a garage 1.6 km from the destination.
Live data should appear in an answer only when it changes what the user would
do: it is raining, it is too cold to cycle, the garage at the destination is
full, a stretch of the actual route is crawling.

So the routing server now hands the agent, per mode:

  conditions   the notable facts ONLY — the key is absent when there is
               nothing worth saying, which is the usual case
  when_comparing   a reading that is no news on its own but a fair ARGUMENT
               when the agent weighs this mode against another one ("a
               23-minute walk, and it is only 7 °C" / "it is dry and 18 °C,
               just walk"). Handed over only when the agent asked for it
               (`comparing=true`: the user named no mode and it is choosing
               the way) — a walk the user asked for gets no temperature
  details      the plain readings, and only when the agent asked the tool for
               them (`details="parking"` / `"weather"`) because the USER asked
               ("where do I park?", "what's the weather like for the ride?")
  _map         the full readings for the UI route card, packed opaquely so
               they reach the widget (api.py unpacks them) without sitting in
               the agent's context as text it could read out

Thresholds live here, in one place. Pure functions, no I/O.
"""

from __future__ import annotations

import base64
import json
import math
import zlib
from typing import Optional

# --- thresholds --------------------------------------------------------------
COLD_C = 5.0             # at or below: worth a word for cycling / a longer walk
FREEZING_C = 0.0         # at or below: possible ice
HOT_C = 30.0             # at or above
WINDY = 25.0             # station wind speed; reads as windy in km/h and cannot
                         # false-fire if a station reports m/s
SHORT_LEG_S = 5 * 60     # a walk or ride shorter than this: only rain matters
LONG_WALK_S = 15 * 60    # from here on, cold matters for walking too
# The softer band: not worth a remark on its own, but an argument when ways are
# weighed against each other (see weather_arguments).
COOL_C = 8.0             # above COLD_C up to here: cool for a long walk or a ride
MILD_LOW_C = 15.0        # dry and between these two: pleasant to be outside.
MILD_HIGH_C = 25.0       # In between (9-14 °C) the weather argues for nothing.
MILD_WALK_S = 10 * 60    # a shorter walk is decided by its length, not the weather
# When the agent chooses the way itself, the car is in the running only on a
# trip too long to walk; below this its traffic and parking are nobody's news.
CAR_CONTENDER_WALK_S = 30 * 60
PARKING_NEAR_M = 800     # a garage farther than this is not "at the destination"
PARKING_TIGHT_FREE = 10  # fewer free spaces than this ...
PARKING_TIGHT_SHARE = 0.05   # ... or less than this share of capacity = "almost full"
PARKING_ALT_MIN_FREE = 10    # an alternative garage must have at least this many free
# Live speed below this share of the speed limit = traffic is crawling. City
# streets with signals average 50-70 % of their limit on a normal day, so the
# bar sits well below that (15 km/h on a 50 road).
SLOW_RATIO = 0.3
# Between SLOW_RATIO and this: noticeably slow, but moving. Shown as an amber
# chip on the route card and listed when the user asks how traffic is; never
# volunteered in a route answer. Above it a street is flowing normally.
MODERATE_RATIO = 0.45

# Air-quality bands (µg/m³): (good_max, moderate_max). Shared with the route
# card in api.py. Only "poor" is worth mentioning on a short city trip —
# "moderate" is an ordinary winter day.
AQ_BREAKPOINTS = {
    "pm25": (15, 35),
    "pm10": (30, 50),
    "no2": (40, 100),
    "o3": (100, 160),
}
_AQ_LABEL = {"pm25": "PM2.5", "pm10": "PM10", "no2": "NO₂", "o3": "ozone"}


def _num(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def aq_band(pollutants) -> Optional[str]:
    """'good' | 'moderate' | 'poor' — the worst band across the pollutants
    present, or None when there is nothing to judge."""
    if not isinstance(pollutants, dict):
        return None
    rank = {"good": 0, "moderate": 1, "poor": 2}
    worst = None
    for key, (good_max, mod_max) in AQ_BREAKPOINTS.items():
        v = _num(pollutants.get(key))
        if v is None:
            continue
        band = "good" if v <= good_max else ("moderate" if v <= mod_max else "poor")
        if worst is None or rank[band] > rank[worst]:
            worst = band
    return worst


def _worst_pollutant(pollutants: dict) -> Optional[str]:
    """'PM2.5 41 µg/m³' for the pollutant furthest over its 'moderate' limit."""
    best = None
    for key, (_, mod_max) in AQ_BREAKPOINTS.items():
        v = _num(pollutants.get(key))
        if v is None:
            continue
        over = v / mod_max
        if best is None or over > best[0]:
            best = (over, f"{_AQ_LABEL[key]} {v:g} µg/m³")
    return best[1] if best else None


def _temp_text(temp: float) -> str:
    # Round half up, like the route card in the widget (Math.round).
    return f"{math.floor(temp + 0.5)} °C"


def weather_conditions(mode: str, duration_s, weather) -> list[dict]:
    """Notable weather for a walking/cycling leg. Empty for driving (the car
    keeps you dry and warm) and for unremarkable weather."""
    if mode not in ("walking", "cycling"):
        return []
    if not isinstance(weather, dict) or not weather.get("found"):
        return []
    dur = _num(duration_s) or 0.0
    temp = _num(weather.get("temperature"))
    out: list[dict] = []

    if weather.get("raining"):
        out.append({"kind": "rain", "note": "It is raining right now."})
    elif weather.get("rained_last_hour"):
        out.append({"kind": "wet", "note": "It rained within the last hour — streets are wet."})

    # A few minutes outside, on foot or by bike: only rain matters.
    if dur < SHORT_LEG_S:
        return out

    if temp is not None:
        if temp <= FREEZING_C:
            out.append({"kind": "freezing",
                        "note": f"Freezing: {_temp_text(temp)} — paths may be icy."})
        elif temp <= COLD_C and (mode == "cycling" or dur >= LONG_WALK_S):
            out.append({"kind": "cold", "note": f"Cold: {_temp_text(temp)}."})
        elif temp >= HOT_C:
            out.append({"kind": "heat", "note": f"Hot: {_temp_text(temp)}."})

    wind = _num(weather.get("wind"))
    if mode == "cycling" and wind is not None and wind > WINDY:
        out.append({"kind": "wind", "note": "Strong wind right now."})
    return out


def weather_arguments(mode: str, duration_s, weather) -> list[dict]:
    """Weather that is no news on its own but a fair ARGUMENT when walking or
    cycling is weighed against another way: cool (for the tram), or dry and
    mild (for the walk or the ride).

    At most one entry. Empty when `weather_conditions` already has something
    to say for this leg (rain, cold, heat, wind are said anyway), when the leg
    is too short for the weather to decide anything, and on an in-between day,
    which argues for nothing."""
    if mode not in ("walking", "cycling"):
        return []
    if not isinstance(weather, dict) or not weather.get("found"):
        return []
    if weather_conditions(mode, duration_s, weather):
        return []
    dur = _num(duration_s) or 0.0
    temp = _num(weather.get("temperature"))
    if temp is None or dur < SHORT_LEG_S:
        return []
    if COLD_C < temp <= COOL_C and (mode == "cycling" or dur >= LONG_WALK_S):
        return [{"kind": "cool", "note": f"Cool: {_temp_text(temp)}."}]
    # "Dry" is a claim: it needs a station that measures rain, not one that is
    # silent about it (rain it does report was ruled out above, as a condition).
    if (MILD_LOW_C <= temp <= MILD_HIGH_C and weather.get("rain_known")
            and (mode == "cycling" or dur >= MILD_WALK_S)):
        return [{"kind": "mild", "note": f"Dry and mild: {_temp_text(temp)}."}]
    return []


def air_conditions(mode: str, duration_s, air) -> list[dict]:
    """Air quality is notable only when it is POOR, and only for a leg long
    enough to breathe it (walking/cycling, more than a few minutes)."""
    if mode not in ("walking", "cycling"):
        return []
    if not isinstance(air, dict) or not air.get("found"):
        return []
    if (_num(duration_s) or 0.0) < SHORT_LEG_S:
        return []
    pollutants = air.get("pollutants") or {}
    if aq_band(pollutants) != "poor":
        return []
    detail = _worst_pollutant(pollutants)
    return [{"kind": "air",
             "note": "Air quality is poor right now" + (f" ({detail})." if detail else ".")}]


def parking_state(garage) -> str:
    """'full' | 'tight' | 'ok' | 'unknown' for one garage record."""
    if not isinstance(garage, dict):
        return "unknown"
    free = _num(garage.get("free_spots"))
    if free is None:
        return "unknown"
    if free <= 0:
        return "full"
    total = _num(garage.get("total_spots"))
    if free < PARKING_TIGHT_FREE or (total and free / total < PARKING_TIGHT_SHARE):
        return "tight"
    return "ok"


def pick_parking(garages: list[dict]) -> dict:
    """From garages sorted nearest-first (each {name, free_spots, total_spots,
    distance_m, ...}) pick the one AT the destination and, when that one is
    full or almost full, the nearest alternative that still has room.

    Returns {"found": False} or {"found": True, "within_radius": bool,
    "state": ..., <nearest fields>, "alternative": {...}?}.
    """
    if not garages:
        return {"found": False}
    nearest = garages[0]
    within = (nearest.get("distance_m") or 0) <= PARKING_NEAR_M
    state = parking_state(nearest)
    out = {"found": True, "within_radius": within, "state": state, **nearest}
    if within and state in ("full", "tight"):
        for g in garages[1:]:
            if (_num(g.get("free_spots")) or 0) >= PARKING_ALT_MIN_FREE:
                out["alternative"] = {k: g.get(k) for k in
                                      ("name", "free_spots", "total_spots", "distance_m")}
                break
    return out


def parking_conditions(parking) -> list[dict]:
    """Parking is notable only when the garage AT the destination is full or
    almost full. A garage with plenty of room, or one a kilometre away, is not
    news — it is reported only when the user asks where to park (`details`)."""
    if not isinstance(parking, dict) or not parking.get("found") or not parking.get("within_radius"):
        return []
    state = parking.get("state")
    if state not in ("full", "tight"):
        return []
    name = parking.get("name") or "The nearest garage"
    if state == "full":
        note = f"{name} at the destination is full right now."
    else:
        note = f"{name} at the destination is almost full ({int(parking['free_spots'])} spaces left)."
    alt = parking.get("alternative")
    if isinstance(alt, dict) and alt.get("name"):
        note += (f" Nearest garage with room: {alt['name']} "
                 f"({int(alt['free_spots'])} free, about {int(alt['distance_m'])} m from the destination).")
    else:
        note += " No other garage with live availability has room nearby."
    return [{"kind": "parking", "note": note}]


def traffic_conditions(traffic) -> list[dict]:
    """Traffic is notable only for a slow stretch ON the route itself."""
    if not isinstance(traffic, dict):
        return []
    slow = [s for s in (traffic.get("slowdowns") or [])
            if (_num(s.get("speed_ratio")) if s.get("speed_ratio") is not None else 1.0) < SLOW_RATIO]
    if not slow:
        return []
    streets = [s["street"] for s in slow if s.get("street")][:2]
    if not streets:
        return []
    return [{"kind": "traffic",
             "note": "Slow traffic on the route right now: " + " and ".join(streets) + "."}]


def mode_conditions(mode: str, duration_s, *, weather=None, air=None,
                    traffic=None, parking=None) -> list[dict]:
    """The complete notable-conditions list for one travel mode."""
    if mode == "driving":
        return traffic_conditions(traffic) + parking_conditions(parking)
    return weather_conditions(mode, duration_s, weather) + air_conditions(mode, duration_s, air)


def mode_arguments(mode: str, duration_s, *, weather=None) -> list[dict]:
    """What may be used as an argument when this mode is weighed against
    another one, on top of its `mode_conditions`. Nothing for driving: its
    arguments (a full garage, a crawling stretch) are conditions already."""
    return weather_arguments(mode, duration_s, weather)


_MODE_WORDS = {
    "walking": ("walking", "walk", "foot", "on foot", "zu fuß", "zu fuss", "laufen"),
    "cycling": ("cycling", "cycle", "bike", "bicycle", "fahrrad", "rad"),
    "driving": ("driving", "drive", "car", "auto"),
}


def normalize_mode(value) -> str:
    """'walking' | 'cycling' | 'driving' for what the agent passed as the mode
    the user named, or '' (no mode named / not a road mode)."""
    word = str(value or "").strip().lower()
    for mode, words in _MODE_WORDS.items():
        if word in words:
            return mode
    return ""


def conditions_visible(mode: str, *, asked_mode: str = "", comparing: bool = False,
                       walking_s=None) -> bool:
    """Does the agent get to SEE this mode's live conditions?

    A condition the agent can read is a condition it will say: told not to
    mention the car on a bike question, it still reported the full garage and
    the slow street (2026-12-03). So a mode's conditions are handed over only
    when that mode can be part of the answer:

      * the user named a mode  -> that mode's conditions only
      * the agent is choosing  -> walking and cycling always; the car only on
        a trip too long to walk, where it is a real alternative
      * otherwise (all options asked for, older callers) -> every mode

    The route cards are not affected: they get the kinds through `_map`."""
    if asked_mode:
        return mode == asked_mode
    if comparing and mode == "driving":
        walk = _num(walking_s)
        return walk is None or walk >= CAR_CONTENDER_WALK_S
    return True


def weather_brief(weather) -> Optional[str]:
    """'3 °C, dry' — the reading for an explicit weather question."""
    if not isinstance(weather, dict) or not weather.get("found"):
        return None
    temp = _num(weather.get("temperature"))
    if temp is None:
        return None
    sky = "raining" if weather.get("raining") else "dry"
    return f"{_temp_text(temp)}, {sky}"


def parking_brief(parking) -> dict:
    """The garage facts for an explicit parking question."""
    if not isinstance(parking, dict) or not parking.get("found"):
        return {"available": False,
                "note": "No garage with live availability data."}
    out = {
        "garage": parking.get("name"),
        "free_spaces": parking.get("free_spots"),
        "total_spaces": parking.get("total_spots"),
        "distance_from_destination_m": parking.get("distance_m"),
    }
    if not parking.get("within_radius"):
        out["note"] = ("No live garage right at the destination — this is the nearest one "
                       "with live data.")
    alt = parking.get("alternative")
    if isinstance(alt, dict):
        out["nearest_garage_with_room"] = {
            "garage": alt.get("name"),
            "free_spaces": alt.get("free_spots"),
            "distance_from_destination_m": alt.get("distance_m"),
        }
    return out


# --- opaque UI payload -------------------------------------------------------

def pack_ui(payload: dict) -> str:
    """Pack route-card readings so they travel inside the tool result without
    being readable in the agent's context. Compressed before encoding: plain
    base64 is NOT opaque to the model — it read the garage and the congestion
    band straight out of it and reported them."""
    raw = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    return base64.urlsafe_b64encode(zlib.compress(raw, 9)).decode("ascii")


def unpack_ui(blob) -> dict:
    """Inverse of pack_ui; {} for anything missing or malformed."""
    if not isinstance(blob, str) or not blob:
        return {}
    try:
        data = json.loads(zlib.decompress(base64.urlsafe_b64decode(blob.encode("ascii"))).decode("utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}
