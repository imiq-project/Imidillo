"""
A trip planned by the timetable service -> the route answer.

The graph can say which lines connect two stops; it cannot say which of them
is fastest right now, which run at this hour (peak-only lines, the night
network), or that a four-minute walk to the next stop saves two changes. A
timetable service that plans the whole trip (clients/departures_client.py,
`trips()`) can. This module

  * picks ONE trip from the handful the planner returns (`choose_trip`), and
  * turns it into the route structure the graph route already has
    (`route_from_trip`): segments, changes, stops, plus the real departure and
    arrival times under `departures` — so the answer rules, the card and the
    widget do not care where a route came from.

Pure logic: no network, no database, no clock (callers pass `now`), tested in
tests/test_trip_plan.py. `find_transit_route` falls back to the graph route
whenever the planner is off, silent or knows no trip.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from mcp_servers._departures import clock, local_time

# How one trip is picked from the planner's handful. The planner itself only
# weighs arrival time and the number of changes, so its earliest arrival is
# sometimes "walk twelve minutes to save four". People do not travel like
# that: a minute on foot weighs about twice a minute riding, and a change is
# worth a few minutes (the usual "generalised cost" of transport planning).
WALK_WEIGHT = 2.0                      # one minute of walking counts like two minutes of riding
CHANGE_MINUTES = 5.0                   # what one change costs, in minutes
MAX_NEXT = 3                           # connections offered: the chosen one and the following ones
LONG_WALK_MINUTES = 10                 # from here on a trip with clearly less walking is offered as well
LESS_WALK_MINUTES = 5                  # ... "clearly less" walking
LESS_WALK_LATER = timedelta(minutes=15)    # ... and how much later it may arrive
LONG_WAIT_MINUTES = 15                 # idle time before setting off that is worth a word in the answer
# The planner never returns a trip that another one beats on times and changes,
# however much less walking it has. So when the chosen trip has a long walk,
# the planner is asked once more for trips whose stops are this close:
SHORT_WALK_S = 420


def walk_seconds(trip) -> float:
    return sum(leg.duration_s for leg in trip.legs if leg.is_walk)


def trip_cost(trip, earliest: datetime) -> float:
    """Minutes of 'effort' relative to the earliest arrival: how much later it
    arrives + the extra weight of its walking + its changes."""
    return ((trip.arrive - earliest).total_seconds() / 60.0
            + (WALK_WEIGHT - 1.0) * walk_seconds(trip) / 60.0
            + CHANGE_MINUTES * trip.changes)


def needs_short_walk_lookup(trip) -> bool:
    """Is the chosen trip's walking long enough to ask for nearer stops too?"""
    return trip is not None and walk_seconds(trip) >= LONG_WALK_MINUTES * 60


def merge_trips(first, more) -> list:
    """Both answers as one list, the same trip only once."""
    seen, out = set(), []
    for t in list(first or []) + list(more or []):
        key = (t.depart, t.arrive, tuple((leg.line, leg.depart) for leg in t.rides))
        if key not in seen:
            seen.add(key)
            out.append(t)
    return sorted(out, key=lambda t: (t.depart, t.arrive))


def choose_trip(trips) -> Optional[object]:
    """The trip to recommend: lowest cost (arrival, walking counted double,
    five minutes per change). Among equals: earlier arrival, fewer changes,
    later departure."""
    usable = [t for t in (trips or []) if t.rides]
    if not usable:
        return None
    earliest = min(t.arrive for t in usable)
    return min(usable, key=lambda t: (round(trip_cost(t, earliest), 1), t.arrive, t.changes, -t.depart.timestamp()))


def less_walking(trip, trips) -> Optional[object]:
    """When the chosen trip means ten or more minutes on foot: another trip
    with at least five minutes less walking that arrives at most a quarter of
    an hour later — for rain, cold, luggage. None otherwise."""
    walk = walk_seconds(trip)
    if walk < LONG_WALK_MINUTES * 60:
        return None
    others = [t for t in (trips or []) if t.rides and t is not trip
              and walk - walk_seconds(t) >= LESS_WALK_MINUTES * 60
              and t.arrive - trip.arrive <= LESS_WALK_LATER]
    if not others:
        return None
    earliest = min(t.arrive for t in others)
    return min(others, key=lambda t: (round(trip_cost(t, earliest), 1), t.arrive))


def _same_stop(a, b) -> bool:
    if a.station_id and b.station_id:
        return a.station_id == b.station_id
    return (a.name or "") == (b.name or "")


def _plain(name: str) -> str:
    """'Magdeburg, Opernhaus' -> 'Magdeburg Opernhaus' (the graph's spelling)."""
    return re.sub(r"^Magdeburg,\s*", "Magdeburg ", name or "").strip()


def _toward(headsign: str) -> Optional[str]:
    return re.sub(r"^Magdeburg,\s*", "", headsign or "").strip() or None


def _whole_minutes(seconds: float) -> int:
    return max(1, int(math.floor(seconds / 60.0 + 0.5))) if seconds >= 30 else 0


def _day(moment: datetime, now: datetime) -> Optional[str]:
    """None for today; 'tomorrow' or a date when a time is on another day."""
    days = (local_time(moment).date() - local_time(now).date()).days
    if days <= 0:
        return None
    return "tomorrow" if days == 1 else local_time(moment).strftime("%Y-%m-%d")


def _headway(rides: list) -> Optional[int]:
    if len(rides) < 3:
        return None
    gaps = [(b.scheduled_depart - a.scheduled_depart).total_seconds() / 60.0 for a, b in zip(rides, rides[1:])]
    if max(gaps) - min(gaps) <= 1.0 and gaps[0] >= 2:
        return int(round(sum(gaps) / len(gaps)))
    return None


def route_from_trip(trip, trips, *, now: datetime, source: str = "timetable", source_url: Optional[str] = None,
                    name_of: Optional[Callable[[str], Optional[str]]] = None) -> dict:
    """The route structure for `trip` (one of `trips`, the planner's answer).

    `name_of(official stop id)` returns the graph's name for a stop, so the
    answer names stops as the rest of the assistant does; stops the graph does
    not know (night-line stops, temporary ones) keep the planner's name.

        {"segments": [{"line", "from", "to", "direction", "stops", "num_stops",
                       "depart", "arrive", "ride_minutes",
                       "then_walk"?: {"to": <next boarding stop>, "minutes"}}, ...],
         "total_stops", "total_transfers", "transfer_points", "all_stops",
         "board":  {"name", "lat", "lon", "walk_m", "walk_minutes"},
         "alight": {"name", "lat", "lon", "walk_m", "walk_minutes"},
         "departures": {"source", "source_url", "stop", "line", "planned": True,
                        "next": [{"time", "in_minutes", "delay_minutes"?, "day"?}, ...],
                        "every_minutes"?,
                        "journey": {"leave"?, "wait_minutes"?, "depart", "arrive",
                                    "arrive_day"?, "minutes_from_now", "walk_minutes",
                                    "legs": [...]},
                        "less_walking"?: {"lines", "from", "depart", "arrive",
                                          "walk_minutes", "changes"}}}

    `then_walk` marks a change that needs a walk to ANOTHER stop. `next` holds
    the chosen departure and the following connections of the same kind;
    `journey.leave` is when to set off when the stop is a walk away;
    `journey.wait_minutes` appears only when there is a quarter of an hour or
    more to wait before setting off (a long wait changes what to recommend);
    `less_walking` appears only when the chosen trip has a long walk and
    another one spares a good part of it.
    """
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    def name(call) -> str:
        known = name_of(call.station_id) if (name_of and call.station_id) else None
        return known or _plain(call.name)

    legs = list(trip.legs)
    ride_idx = [i for i, leg in enumerate(legs) if not leg.is_walk]
    rides = [legs[i] for i in ride_idx]
    first, last = rides[0], rides[-1]

    def walk_between(start: int, end: int) -> tuple:
        walks = [leg for leg in legs[start:end] if leg.is_walk]
        return (sum(leg.duration_s for leg in walks),
                sum(leg.distance_m or 0.0 for leg in walks))

    segments, all_stops = [], []
    for n, i in enumerate(ride_idx):
        leg = legs[i]
        names = [name(leg.origin)] + [name(c) for c in leg.stops_between] + [name(leg.destination)]
        seg = {
            "line": leg.line,
            "from": names[0],
            "to": names[-1],
            "direction": _toward(leg.headsign),
            "stops": names,
            "num_stops": len(names) - 1,          # stops ridden, the boarding stop not counted
            "depart": clock(leg.depart),
            "arrive": clock(leg.arrive),
            "ride_minutes": max(1, _whole_minutes(leg.duration_s)),
        }
        if n + 1 < len(ride_idx):
            nxt = legs[ride_idx[n + 1]]
            if not _same_stop(leg.destination, nxt.origin):
                secs, _ = walk_between(i + 1, ride_idx[n + 1])
                seg["then_walk"] = {"to": name(nxt.origin), "minutes": max(1, _whole_minutes(secs))}
        segments.append(seg)
        all_stops.extend(names if not all_stops or all_stops[-1] != names[0] else names[1:])

    to_first_s, to_first_m = walk_between(0, ride_idx[0])
    from_last_s, from_last_m = walk_between(ride_idx[-1] + 1, len(legs))

    # The chosen connection, then the following ones of the same kind: the same
    # lines in the same order from the same first stop. (For a direct ride
    # that is simply the line's next departures; with changes it is the next
    # time the whole connection works, which may be much later.)
    shape = [r.line for r in rides]
    following = sorted(
        {t.rides[0].depart: t.rides[0] for t in (trips or [])
         if [r.line for r in t.rides] == shape and _same_stop(t.rides[0].origin, first.origin)
         and t.rides[0].depart > first.depart}.values(),
        key=lambda r: r.depart)
    offered = [first] + following[:MAX_NEXT - 1]

    def departure_json(ride) -> dict:
        out = {"time": clock(ride.depart),
               "in_minutes": max(0, int((ride.depart - now).total_seconds() // 60))}
        if ride.realtime and ride.delay_minutes:
            out["delay_minutes"] = ride.delay_minutes
        day = _day(ride.depart, now)
        if day:
            out["day"] = day
        return out

    journey = {
        "depart": clock(first.depart),
        "arrive": clock(trip.arrive),
        "minutes_from_now": max(1, int(math.ceil((trip.arrive - now).total_seconds() / 60.0))),
        "walk_minutes": _whole_minutes(walk_seconds(trip)),
        "legs": [{"line": s["line"], "from": s["from"], "depart": s["depart"], "to": s["to"], "arrive": s["arrive"]}
                 for s in segments],
    }
    idle = int((trip.depart - now).total_seconds() // 60)
    if idle >= LONG_WAIT_MINUTES:
        journey = {"wait_minutes": idle, **journey}
    if to_first_s >= 60:
        journey = {"leave": clock(trip.depart), **journey}
    if _day(trip.arrive, now):
        journey["arrive_day"] = _day(trip.arrive, now)

    departures = {
        "source": source,
        "source_url": source_url,
        "planned": True,
        "stop": segments[0]["from"],
        "line": first.line,
        "next": [departure_json(r) for r in offered],
    }
    every = _headway(offered)
    if every:
        departures["every_minutes"] = every
    departures["journey"] = journey
    other = less_walking(trip, trips)
    if other is not None:
        departures["less_walking"] = {
            "lines": [r.line for r in other.rides],
            "from": name(other.rides[0].origin),
            "depart": clock(other.rides[0].depart),
            "arrive": clock(other.arrive),
            "walk_minutes": _whole_minutes(walk_seconds(other)),
            "changes": other.changes,
        }

    return {
        "segments": segments,
        "total_stops": sum(s["num_stops"] for s in segments),
        "total_transfers": len(segments) - 1,
        "transfer_points": [s["to"] for s in segments[:-1]],
        "all_stops": all_stops,
        "board": {"name": segments[0]["from"], "lat": first.origin.lat, "lon": first.origin.lon,
                  "walk_m": int(round(to_first_m)), "walk_minutes": _whole_minutes(to_first_s)},
        "alight": {"name": segments[-1]["to"], "lat": last.destination.lat, "lon": last.destination.lon,
                   "walk_m": int(round(from_last_m)), "walk_minutes": _whole_minutes(from_last_s)},
        "departures": departures,
    }
