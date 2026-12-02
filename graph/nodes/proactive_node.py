"""
Proactive context bridge node (single-agent, location-triggered).

When the user shares a location, check the live weather near them and tell the
agent about it ONLY when it is the kind of thing a person would bring up
unasked: it is raining, it is freezing, it is very hot. On an ordinary day the
node adds nothing.

It used to inject the temperature, the nearest garage's free spaces and a
traffic band into every turn of a located user, and the agent repeated them —
"it's cold but dry, around 3 °C" on the way to a supermarket 400 m away.
Parking and traffic are now reported by the route tools, for the route and
mode they apply to (mcp_servers/_conditions.py holds the shared thresholds).

Coords-native: the nearest station comes straight from the FIWARE client, so
it works from raw GPS without a name lookup. Best-effort with a hard timeout:
a slow or missing sensor must never block or fail the agent turn.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from mcp_servers._conditions import FREEZING_C, HOT_C

_BRANCH_TIMEOUT_SECONDS = 3.0
# The city has a couple of weather stations; conditions are near-uniform at
# this scale, so reach far enough to always find one.
_WEATHER_RADIUS_M = 6000

# The stations name their rain attributes differently (see routing_server).
_RAIN_RATE_KEYS = ("precipitation", "rainIntensity", "rain")


def _to_float(value):
    """FIWARE attributes sometimes arrive as strings — coerce to float or None."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _coords(user_location):
    if not isinstance(user_location, dict):
        return None, None
    lat = user_location.get("lat", user_location.get("latitude"))
    lon = user_location.get("lon", user_location.get("longitude"))
    return _to_float(lat), _to_float(lon)


def notable_weather(entity: dict) -> list[str]:
    """The weather facts worth volunteering, from one Weather entity."""
    bits: list[str] = []
    if any((_to_float(entity.get(k)) or 0) > 0 for k in _RAIN_RATE_KEYS):
        bits.append("it is raining right now")
    temp = _to_float(entity.get("temperature"))
    if temp is not None:
        if temp <= FREEZING_C:
            bits.append(f"it is freezing ({temp:.0f} °C), paths may be icy")
        elif temp >= HOT_C:
            bits.append(f"it is very hot ({temp:.0f} °C)")
    return bits


def create_proactive_node(fiware_client):
    """Create the proactive context-bridge node bound to the FIWARE client."""

    async def proactive_node(state: dict) -> dict:
        if fiware_client is None:
            return {}
        lat, lon = _coords(state.get("user_location"))
        if lat is None or lon is None:
            return {}

        try:
            weather = await asyncio.wait_for(
                fiware_client.aquery_sensor_by_coordinates(
                    latitude=lat, longitude=lon, sensor_type="Weather",
                    radius=_WEATHER_RADIUS_M,
                ),
                timeout=_BRANCH_TIMEOUT_SECONDS,
            )
        except Exception:
            # Out-of-bounds coords, timeout, or transport error — proactive
            # failures are silent by design.
            return {}

        if not (isinstance(weather, dict) and weather.get("success")):
            return {}
        bits = notable_weather(weather.get("entity") or {})
        if not bits:
            return {}

        ctx = (
            f"NOTABLE WEATHER where the user is (live, fetched {_iso_now()}): "
            + "; ".join(bits)
            + ". Bring it up only where it matters for what they asked "
              "(going somewhere, being outside) — never on an unrelated question."
        )
        print(f"[PROACTIVE] {ctx}")
        return {"proactive_context": ctx}

    return proactive_node
