"""
Next departures at a stop — ONE small interface, the provider behind it.

The graph knows the network (stops, lines, order) but has no timetable, so a
tram answer could only carry an estimated duration. This module asks a
departures service for the real ones: scheduled time, expected time (live
delay), platform, and the stops the trip serves next.

    provider = build_provider()                 # None when switched off
    deps = provider.departures(lat, lon, kind="Tram")
    # -> [Departure, ...] sorted by expected time, or None = "not available"

    trips = provider.trips(from_lat, from_lon, to_lat, to_lon)
    # -> [Trip, ...] (walks and rides, real times), [] = no connection, None = "not available"

Callers (mcp_servers/_departures.py, mcp_servers/_trip_plan.py) only ever see
`Departure` and `Trip` objects, so the service can be swapped — for the
project's own timetable API once it exists — by writing one more class with
the same methods and returning it from `build_provider()`. Nothing else
changes. A provider that cannot plan trips simply has no `trips` method; the
route then comes from the graph and only its departure times from here.

Today's provider is Transitous (https://transitous.org), a community-run,
openly documented API (MOTIS) that carries the Magdeburg tram and bus timetable
with live delays. Its usage policy binds us:

  * every request identifies the application: User-Agent with name, version
    and a way of contact. The feature therefore stays OFF until
    DEPARTURES_USER_AGENT is set (config.py) — there is no default identity;
  * open-source, non-commercial projects only, light on their resources:
    one small request per stop, answers cached for a short while, a short
    timeout, never a retry storm;
  * visible attribution wherever the times are shown
    (`provider.attribution_url`; the transit card links it).

A provider NEVER raises and never blocks an answer for long: any failure —
timeout, HTTP error, a changed response — yields None, and the caller falls
back to the estimate it had before.
"""

from __future__ import annotations

import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Protocol, Tuple

import httpx


# ---------------------------------------------------------------------------
# What a provider returns
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Call:
    """A later stop of the same trip (or its final stop)."""
    station_id: Optional[str]      # official Germany-wide stop id (DHID), e.g. "de:15003:7370"
    name: str
    lat: Optional[float]
    lon: Optional[float]
    arrival: Optional[datetime]    # expected arrival there, timezone-aware UTC


@dataclass(frozen=True)
class Departure:
    kind: str                      # "Tram" | "Bus" | the provider's own word for anything else
    number: str                    # "2", "73"
    headsign: str                  # where the vehicle says it is going
    scheduled: datetime            # timetable departure, timezone-aware UTC
    expected: datetime             # timetable + live delay, timezone-aware UTC
    realtime: bool                 # True when `expected` comes from live data
    cancelled: bool
    station_id: Optional[str]      # DHID of the stop it leaves from
    platform: Optional[str]
    terminal: Optional[Call]       # final stop of the trip
    calls: Optional[Tuple[Call, ...]]   # stops after this one; None = the provider did not say

    @property
    def line(self) -> str:
        return f"{self.kind} {self.number}"

    @property
    def delay_minutes(self) -> int:
        return int(round((self.expected - self.scheduled).total_seconds() / 60.0))


@dataclass(frozen=True)
class TripLeg:
    """One piece of a planned trip: a walk or a ride."""
    kind: str                      # "Walk" | "Tram" | "Bus" | the provider's own word for anything else
    number: str                    # "2", "N7"; "" for a walk
    headsign: str
    origin: Call                   # `station_id` is None where the trip starts (not a stop)
    destination: Call
    depart: datetime               # expected, timezone-aware UTC
    arrive: datetime               # expected, timezone-aware UTC
    scheduled_depart: datetime
    realtime: bool                 # True when the times come from live data
    cancelled: bool
    stops_between: Tuple[Call, ...]     # stops passed on a ride, in order (without origin/destination)
    distance_m: Optional[float]    # walks only

    @property
    def is_walk(self) -> bool:
        return self.kind == "Walk"

    @property
    def line(self) -> str:
        if self.is_walk:
            return ""
        return f"{self.kind} {self.number}" if self.kind in ("Tram", "Bus") else self.number

    @property
    def delay_minutes(self) -> int:
        return int(round((self.depart - self.scheduled_depart).total_seconds() / 60.0))

    @property
    def duration_s(self) -> float:
        return (self.arrive - self.depart).total_seconds()


@dataclass(frozen=True)
class Trip:
    """A way from A to B: walk to a stop, ride, maybe change, walk the rest."""
    depart: datetime               # when to leave the starting point
    arrive: datetime               # at the destination
    changes: int
    legs: Tuple[TripLeg, ...]

    @property
    def rides(self) -> Tuple[TripLeg, ...]:
        return tuple(leg for leg in self.legs if not leg.is_walk)


class DeparturesProvider(Protocol):
    name: str               # shown as the source of the times
    attribution_url: str    # must be linked wherever the times are displayed

    def departures(self, lat: float, lon: float, *, kind: Optional[str] = None,
                   when: Optional[datetime] = None, limit: int = 30) -> Optional[list]:
        """Departures from the stop at (lat, lon) from `when` (default: now),
        soonest first. `kind` ("Tram"/"Bus") narrows the request. None when the
        service cannot be asked right now."""

    # Optional. A provider that can plan a trip also has:
    #
    #   def trips(self, from_lat, from_lon, to_lat, to_lon, *,
    #             when: Optional[datetime] = None,
    #             max_walk_s: Optional[int] = None) -> Optional[list]:
    #       """Trips from one point to another leaving from `when` (default:
    #       now), earliest departure first. `max_walk_s` limits the walk to
    #       the first stop and from the last one. [] when it knows no
    #       connection, None when the service cannot be asked right now."""


# ---------------------------------------------------------------------------
# Helpers shared by providers (pure, tested in tests/test_departures.py)
# ---------------------------------------------------------------------------
def station_id_of(provider_stop_id) -> Optional[str]:
    """'de-DELFI_de:15003:7370::01' -> 'de:15003:7370'.

    Timetable feeds identify a single platform; the first three parts of the
    German id are the stop itself, which is what the graph stores (`dhid`).
    None for ids of another shape."""
    if not isinstance(provider_stop_id, str):
        return None
    core = provider_stop_id.split("_", 1)[1] if "_" in provider_stop_id else provider_stop_id
    parts = core.split(":")
    if len(parts) >= 3 and parts[0] == "de" and parts[1] and parts[2]:
        return ":".join(parts[:3])
    return None


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


_MOTIS_KIND = {"TRAM": "Tram", "BUS": "Bus"}
_KIND_MOTIS = {v: k for k, v in _MOTIS_KIND.items()}


def _call_from(place) -> Optional[Call]:
    if not isinstance(place, dict):
        return None
    lat, lon = place.get("lat"), place.get("lon")
    return Call(
        station_id=station_id_of(place.get("stopId")),
        name=str(place.get("name") or ""),
        lat=lat if isinstance(lat, (int, float)) else None,
        lon=lon if isinstance(lon, (int, float)) else None,
        arrival=_parse_time(place.get("arrival") or place.get("scheduledArrival")),
    )


def parse_transitous(payload) -> list:
    """`/stoptimes` response -> [Departure], soonest first. Tolerant: an item
    that lacks what a departure needs is skipped, never an error."""
    out = []
    items = payload.get("stopTimes") if isinstance(payload, dict) else None
    for item in items or []:
        if not isinstance(item, dict):
            continue
        place = item.get("place") if isinstance(item.get("place"), dict) else {}
        scheduled = _parse_time(place.get("scheduledDeparture"))
        expected = _parse_time(place.get("departure")) or scheduled
        number = str(item.get("routeShortName") or item.get("displayName") or "").strip()
        if scheduled is None or expected is None or not number:
            continue
        mode = str(item.get("mode") or "")
        next_stops = item.get("nextStops")
        calls = None
        if isinstance(next_stops, list):
            calls = tuple(c for c in (_call_from(p) for p in next_stops) if c is not None)
        no_boarding = str(place.get("pickupType") or item.get("pickupDropoffType") or "NORMAL") == "NOT_ALLOWED"
        out.append(Departure(
            kind=_MOTIS_KIND.get(mode, mode.title() or "Transit"),
            number=number,
            headsign=str(item.get("headsign") or ""),
            scheduled=scheduled,
            expected=expected,
            realtime=bool(item.get("realTime")),
            cancelled=bool(item.get("cancelled") or item.get("tripCancelled") or place.get("cancelled")
                           or no_boarding),
            station_id=station_id_of(place.get("stopId")),
            platform=(str(place.get("track") or place.get("description") or "").strip() or None),
            terminal=_call_from(item.get("tripTo")),
            calls=calls,
        ))
    out.sort(key=lambda d: d.expected)
    return out


def _leg_from(item) -> Optional[TripLeg]:
    if not isinstance(item, dict):
        return None
    mode = str(item.get("mode") or "")
    depart, arrive = _parse_time(item.get("startTime")), _parse_time(item.get("endTime"))
    origin, destination = _call_from(item.get("from")), _call_from(item.get("to"))
    if depart is None or arrive is None or origin is None or destination is None or arrive < depart:
        return None
    walk = mode == "WALK"
    number = "" if walk else str(item.get("routeShortName") or item.get("displayName") or "").strip()
    if not walk and not number:
        return None
    between = item.get("intermediateStops")
    distance = item.get("distance")
    return TripLeg(
        kind="Walk" if walk else _MOTIS_KIND.get(mode, mode.replace("_", " ").title() or "Transit"),
        number=number,
        headsign=str(item.get("headsign") or ""),
        origin=origin,
        destination=destination,
        depart=depart,
        arrive=arrive,
        scheduled_depart=_parse_time(item.get("scheduledStartTime")) or depart,
        realtime=bool(item.get("realTime")),
        cancelled=bool(item.get("cancelled")),
        stops_between=tuple(c for c in (_call_from(p) for p in between) if c is not None)
        if isinstance(between, list) else (),
        distance_m=float(distance) if isinstance(distance, (int, float)) else None,
    )


def parse_transitous_plan(payload) -> list:
    """`/plan` response -> [Trip], earliest departure first. A trip with a
    piece that cannot be read, a cancelled ride or no ride at all is left out
    whole: half a trip is worse than none."""
    out = []
    items = payload.get("itineraries") if isinstance(payload, dict) else None
    for item in items or []:
        if not isinstance(item, dict) or not isinstance(item.get("legs"), list):
            continue
        legs = [_leg_from(leg) for leg in item["legs"]]
        if not legs or any(leg is None for leg in legs):
            continue
        rides = [leg for leg in legs if not leg.is_walk]
        if not rides or any(leg.cancelled for leg in rides):
            continue
        depart = _parse_time(item.get("startTime")) or legs[0].depart
        arrive = _parse_time(item.get("endTime")) or legs[-1].arrive
        changes = item.get("transfers")
        out.append(Trip(depart=depart, arrive=arrive,
                        changes=changes if isinstance(changes, int) and changes >= 0 else len(rides) - 1,
                        legs=tuple(legs)))
    out.sort(key=lambda t: (t.depart, t.arrive))
    return out


class _TTLCache:
    def __init__(self, ttl_s: float, max_items: int = 256):
        self.ttl, self.max = ttl_s, max_items
        self._data: dict = {}
        self._lock = threading.Lock()

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            hit = self._data.get(key)
            if hit and hit[0] > now:
                return hit[1]
            self._data.pop(key, None)
            return None

    def put(self, key, value):
        now = time.monotonic()
        with self._lock:
            if len(self._data) >= self.max:
                for k in [k for k, v in self._data.items() if v[0] <= now] or list(self._data)[: self.max // 4]:
                    self._data.pop(k, None)
            self._data[key] = (now + self.ttl, value)


# ---------------------------------------------------------------------------
# Transitous (MOTIS 2 API)
# ---------------------------------------------------------------------------
class TransitousProvider:
    """Departures from https://api.transitous.org (MOTIS `stoptimes`).

    The stop is addressed by COORDINATES, not by a provider-specific id: the
    service then returns that stop and the platforms it considers the same
    stop. Ids in timetable feeds change with feed updates; a verified position
    does not. Callers filter the result by the stop's official id (`dhid`)."""

    name = "Transitous"
    attribution_url = "https://transitous.org/sources/"

    _API_PATH = "/api/v6/stoptimes"
    _PLAN_PATH = "/api/v6/plan"

    def __init__(self, base_url: str, user_agent: str, timeout_s: float = 1.5,
                 cache_ttl_s: float = 45.0, radius_m: int = 150, transport=None,
                 plan_timeout_s: float = 3.0, plan_modes: str = "TRAM,BUS"):
        if not (user_agent or "").strip():
            raise ValueError("TransitousProvider needs a User-Agent (name, version, contact)")
        self.base_url = base_url.rstrip("/")
        self.radius_m = int(radius_m)
        self.plan_timeout_s = float(plan_timeout_s)
        self.plan_modes = ",".join(m.strip().upper() for m in (plan_modes or "").split(",") if m.strip())
        self._cache = _TTLCache(cache_ttl_s)
        self._client = httpx.Client(
            timeout=httpx.Timeout(connect=min(1.0, timeout_s), read=timeout_s, write=timeout_s, pool=timeout_s),
            headers={"User-Agent": user_agent.strip(), "Accept": "application/json"},
            limits=httpx.Limits(max_keepalive_connections=4, max_connections=8),
            transport=transport,          # tests inject a fake one; None = the real network
        )
        self._last_warning = 0.0

    def _warn(self, text: str) -> None:
        now = time.monotonic()
        if now - self._last_warning > 60:        # stdout is the MCP channel: stderr, and not a flood
            self._last_warning = now
            print(f"[DEPARTURES] {text}", file=sys.stderr, flush=True)

    def departures(self, lat: float, lon: float, *, kind: Optional[str] = None,
                   when: Optional[datetime] = None, limit: int = 30) -> Optional[list]:
        params = {
            "center": f"{float(lat):.6f},{float(lon):.6f}",
            "radius": str(self.radius_m),
            "n": str(max(1, min(int(limit), 60))),
            # the stops each trip serves next: which way it goes and when it gets there
            "fetchStops": "true",
        }
        if kind in _KIND_MOTIS:
            params["mode"] = _KIND_MOTIS[kind]
        minute = None
        if when is not None:
            when = when.astimezone(timezone.utc).replace(second=0, microsecond=0)
            params["time"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
            minute = params["time"]
        key = (params["center"], params.get("mode"), minute, params["n"])
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(self.base_url + self._API_PATH, params=params)
            if resp.status_code != 200:
                self._warn(f"{self.name} answered HTTP {resp.status_code}; using estimates")
                return None
            result = parse_transitous(resp.json())
        except httpx.TimeoutException:
            self._warn(f"{self.name} timed out; using estimates")
            return None
        except Exception as e:  # noqa: BLE001 - a departures lookup must never break a route answer
            self._warn(f"{self.name} lookup failed ({type(e).__name__}); using estimates")
            return None
        self._cache.put(key, result)
        return result

    def trips(self, from_lat: float, from_lon: float, to_lat: float, to_lon: float, *,
              when: Optional[datetime] = None, max_walk_s: Optional[int] = None) -> Optional[list]:
        """Trips from one point to another (MOTIS `plan`): the walk to the
        stop, the rides with their real times, the changes, the walk at the
        end. `max_walk_s` limits the walk to the first stop and from the last
        one (the planner's own limit is 15 minutes each). [] = the service
        knows no connection, None = it could not be asked. One request, cached
        like the departures."""
        params = {
            "fromPlace": f"{float(from_lat):.6f},{float(from_lon):.6f}",
            "toPlace": f"{float(to_lat):.6f},{float(to_lon):.6f}",
            "detailedLegs": "false",            # no path geometry: the answer stays small
        }
        if self.plan_modes:
            params["transitModes"] = self.plan_modes
        if max_walk_s:
            params["maxPreTransitTime"] = params["maxPostTransitTime"] = str(int(max_walk_s))
        minute = None
        if when is not None:
            when = when.astimezone(timezone.utc).replace(second=0, microsecond=0)
            params["time"] = when.strftime("%Y-%m-%dT%H:%M:%SZ")
            minute = params["time"]
        key = ("plan", params["fromPlace"], params["toPlace"], self.plan_modes, minute, max_walk_s or 0)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(self.base_url + self._PLAN_PATH, params=params, timeout=self.plan_timeout_s)
            if resp.status_code != 200:
                self._warn(f"{self.name} trip planner answered HTTP {resp.status_code}; using the graph route")
                return None
            result = parse_transitous_plan(resp.json())
        except httpx.TimeoutException:
            self._warn(f"{self.name} trip planner timed out; using the graph route")
            return None
        except Exception as e:  # noqa: BLE001 - a planner lookup must never break a route answer
            self._warn(f"{self.name} trip planner failed ({type(e).__name__}); using the graph route")
            return None
        self._cache.put(key, result)
        return result


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------
def build_provider() -> Optional[DeparturesProvider]:
    """The configured provider, or None when live departures are switched off
    (no provider chosen, or no User-Agent to identify ourselves with)."""
    from config import (
        DEPARTURES_CACHE_TTL, DEPARTURES_PLAN_MODES, DEPARTURES_PLAN_TIMEOUT,
        DEPARTURES_PROVIDER, DEPARTURES_TIMEOUT, DEPARTURES_URL, DEPARTURES_USER_AGENT,
    )
    provider = (DEPARTURES_PROVIDER or "").strip().lower()
    if not provider:
        return None
    if provider == "transitous":
        if not DEPARTURES_USER_AGENT:
            print("[DEPARTURES] off: set DEPARTURES_USER_AGENT (application name, version and a "
                  "contact) to switch live departure times on", file=sys.stderr, flush=True)
            return None
        return TransitousProvider(DEPARTURES_URL, DEPARTURES_USER_AGENT,
                                  timeout_s=DEPARTURES_TIMEOUT, cache_ttl_s=DEPARTURES_CACHE_TTL,
                                  plan_timeout_s=DEPARTURES_PLAN_TIMEOUT, plan_modes=DEPARTURES_PLAN_MODES)
    print(f"[DEPARTURES] off: unknown DEPARTURES_PROVIDER {provider!r}", file=sys.stderr, flush=True)
    return None
