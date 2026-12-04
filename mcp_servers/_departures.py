"""
Real departure times for a transit route — the part that decides WHICH of a
stop's departures belong to the route the graph found.

`find_transit_route` knows the ride: "Tram 2 from Universitätsbibliothek to
Opernhaus, then Tram 1 to Hauptbahnhof". A departures provider
(clients/departures_client.py) knows everything leaving a stop. This module
puts the two together:

  * a departure counts when it is the right line, leaves from the boarding
    stop, can still be caught (after the walk to the stop), and actually
    calls at the stop where the user gets off — read from the trip's own list
    of following stops, so the direction is never guessed from a headsign;
  * for a route with a change, the connection is the first departure of the
    next line after the arrival plus a transfer allowance, and so on: the
    result is a real arrival time, not an estimate.

Pure logic: no network, no database, no clock (callers pass `now`), which is
what makes it testable (tests/test_departures.py). Everything it cannot
establish it leaves out — the answer then falls back to the estimate.
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

try:
    from zoneinfo import ZoneInfo
    _LOCAL_TZ = ZoneInfo("Europe/Berlin")
except Exception:  # no IANA tz data: fall back to the machine's local time
    _LOCAL_TZ = None

SAME_STOP_M = 150.0                    # a trip "calls at" a stop without an official id within this distance
CATCH_MARGIN_S = 30                    # on top of the walk to the stop
TRANSFER_S = 120                       # minimum time to change vehicles
MAX_NEXT = 3                           # departures offered for the first ride
LOOKAHEAD = timedelta(minutes=90)      # later than this is not "the next tram"
QUIET = timedelta(minutes=15)          # a line silent at its stop for this long is "not leaving for now"
LONG_WALK_S = 240                      # from here on, ask the provider from the time the user can be at the stop
_FETCH = 40                            # departures requested per stop


@dataclass(frozen=True)
class StopRef:
    """A graph stop as this module needs it."""
    name: str
    lat: Optional[float]
    lon: Optional[float]
    dhid: Optional[str] = None         # official stop id; None for the few stops without one


@dataclass(frozen=True)
class Leg:
    line: str                          # "Tram 2"
    board: StopRef
    alight: StopRef


@dataclass(frozen=True)
class Ride:
    departure: object                  # clients.departures_client.Departure
    arrival: Optional[datetime]        # at the leg's alighting stop; None when unknown


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def split_line(line: str) -> tuple:
    """'Tram 2' -> ('Tram', '2'); 'Bus 73' -> ('Bus', '73')."""
    m = re.match(r"\s*([A-Za-zÄÖÜäöü]+)\s+(\S+)\s*$", line or "")
    if not m:
        return ("", (line or "").strip())
    return (m.group(1).capitalize(), m.group(2))


def local_time(dt: datetime) -> datetime:
    return dt.astimezone(_LOCAL_TZ) if _LOCAL_TZ else dt.astimezone()


def clock(dt: datetime) -> str:
    """Local wall-clock time, 'HH:MM'."""
    return local_time(dt).strftime("%H:%M")


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    if None in (lat1, lon1, lat2, lon2):
        return float("inf")
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    return 2 * r * math.asin(math.sqrt(math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))


def leaves_from(dep, stop: StopRef) -> bool:
    """The provider is asked by coordinates and may include the stop next door.
    With official ids on both sides the match is exact."""
    if stop.dhid and dep.station_id:
        return dep.station_id == stop.dhid
    return True


def _is_stop(call, stop: StopRef) -> bool:
    if call is None:
        return False
    if stop.dhid and call.station_id:
        return call.station_id == stop.dhid
    return _dist_m(call.lat, call.lon, stop.lat, stop.lon) <= SAME_STOP_M


def arrival_at(dep, board: StopRef, alight: StopRef) -> tuple:
    """(calls_there, expected_arrival). The trip's own following stops decide.
    Only when the provider sent none is the terminal used as a hint: the trip
    is taken to go our way when it ends at the alighting stop, or clearly
    nearer to it than to the boarding stop — and then no arrival time is
    claimed."""
    if dep.calls is not None:
        for call in dep.calls:
            if _is_stop(call, alight):
                return True, call.arrival
        return False, None
    terminal = dep.terminal
    if terminal is None or terminal.lat is None or terminal.lon is None:
        return False, None
    if _is_stop(terminal, alight):
        return True, None
    to_alight = _dist_m(terminal.lat, terminal.lon, alight.lat, alight.lon)
    to_board = _dist_m(terminal.lat, terminal.lon, board.lat, board.lon)
    return (to_alight + 100.0 < to_board), None


def rides_for_leg(provider, leg: Leg, not_before: datetime, *, when: Optional[datetime] = None,
                  limit: int = MAX_NEXT) -> Optional[list]:
    """The next rides of `leg.line` from `leg.board` that call at `leg.alight`
    and leave at or after `not_before`. None when the provider cannot be asked
    or the stop has no position; [] when it answered and nothing fits."""
    if leg.board.lat is None or leg.board.lon is None:
        return None
    kind, number = split_line(leg.line)
    deps = provider.departures(leg.board.lat, leg.board.lon,
                               kind=kind if kind in ("Tram", "Bus") else None,
                               when=when, limit=_FETCH)
    if deps is None:
        return None
    rides = []
    for dep in deps:
        if dep.cancelled or dep.number != number or (kind and dep.kind != kind):
            continue
        if not leaves_from(dep, leg.board):
            continue
        if dep.expected < not_before or dep.expected - not_before > LOOKAHEAD:
            continue
        there, arrival = arrival_at(dep, leg.board, leg.alight)
        if not there:
            continue
        if arrival is not None and arrival < dep.expected:
            arrival = None                         # nonsense from the feed: don't build on it
        rides.append(Ride(dep, arrival))
        if len(rides) >= limit:
            break
    return rides


def _headway(rides: list) -> Optional[int]:
    """Minutes between departures when they are evenly spaced (needs three)."""
    if len(rides) < 3:
        return None
    gaps = [(b.departure.scheduled - a.departure.scheduled).total_seconds() / 60.0
            for a, b in zip(rides, rides[1:])]
    if max(gaps) - min(gaps) <= 1.0 and gaps[0] >= 2:
        return int(round(sum(gaps) / len(gaps)))
    return None


def _minutes_until(moment: datetime, now: datetime) -> int:
    return max(0, int((moment - now).total_seconds() // 60))


def _ride_json(ride: Ride, now: datetime) -> dict:
    dep = ride.departure
    out = {"time": clock(dep.expected), "in_minutes": _minutes_until(dep.expected, now)}
    if dep.realtime and dep.delay_minutes:
        out["delay_minutes"] = dep.delay_minutes
    return out


def _why_no_ride(provider, leg: Leg, not_before: datetime, when: Optional[datetime]) -> tuple:
    """No ride of the line was found from the boarding stop to the alighting
    stop. Why? Returns (reason, quiet_minutes):

      ("not_running", N)  - no vehicle of that line leaves the stop in the
                            next N minutes: a peak-hours line at noon, any
                            line late in the evening. N is as far as the
                            provider's answer reaches (a busy stop fills the
                            list within 20 minutes), at least QUIET, at most
                            LOOKAHEAD;
      ("not_this_way", 0) - the line does leave the stop, the provider lists
                            the stops of every such trip, both stops carry
                            official ids, and no trip calls at the alighting
                            stop: the live timetable contradicts this leg;
      (None, 0)           - cannot be told (provider silent, stop unknown to
                            it, matching by position only, answer too short).

    Asked again from the provider's short-lived cache: no second request."""
    kind, number = split_line(leg.line)
    deps = provider.departures(leg.board.lat, leg.board.lon,
                               kind=kind if kind in ("Tram", "Bus") else None, when=when, limit=_FETCH)
    if not deps:
        return (None, 0)
    here = [d for d in deps if leaves_from(d, leg.board)]
    if not here:
        return (None, 0)
    of_line = [d for d in here if d.number == number and (not kind or d.kind == kind) and not d.cancelled
               and timedelta(0) <= d.expected - not_before <= LOOKAHEAD]
    if not of_line:
        # How far ahead does the answer reach? A list shorter than asked for is
        # everything there is; a full one ends with its last departure.
        reach = LOOKAHEAD if len(deps) < _FETCH else min(LOOKAHEAD, max(d.expected for d in deps) - not_before)
        if reach < QUIET:
            return (None, 0)
        return ("not_running", int(reach.total_seconds() // 300) * 5)
    exact = bool(leg.board.dhid and leg.alight.dhid) and all(d.calls is not None and d.station_id for d in of_line)
    return ("not_this_way", 0) if exact else (None, 0)


def unusable_line(plan) -> Optional[str]:
    """The line of a route that its live plan shows as no good right now — not
    leaving its stop for a while, or not going where the route needs it — or
    None."""
    if not isinstance(plan, dict):
        return None
    if plan.get("no_departure_within_minutes"):
        return plan.get("line")
    for key in ("not_confirmed", "no_connection"):
        if isinstance(plan.get(key), dict) and plan[key].get("line"):
            return plan[key]["line"]
    return None


def best_confirmed(route, plan, *, alternative, plan_for, max_tries: int = 2,
                   may_continue=lambda: True) -> tuple:
    """The cheapest route in the graph is not always one that works right now:
    its line may not run at this hour, or the live timetable may not know the
    leg at all. While `plan` names such a line (`unusable_line`), ask
    `alternative(avoid)` for the next-best route without the lines in `avoid`
    and `plan_for(route)` for its live plan. The first alternative with real
    departures and no unusable line wins.

    Returns (route, plan, skipped_lines) — the original route and plan with ()
    when nothing better could be confirmed; its warning then stays in place."""
    skipped: list = []
    bad = unusable_line(plan)
    while bad and bad not in skipped and len(skipped) < max_tries and may_continue():
        skipped.append(bad)
        candidate = alternative(frozenset(skipped))
        if candidate is None:
            break
        candidate_plan = plan_for(candidate)
        if not isinstance(candidate_plan, dict):
            break                                  # nothing known about it: no better than what we have
        bad = unusable_line(candidate_plan)
        if not bad and candidate_plan.get("next"):
            return candidate, candidate_plan, tuple(skipped)
    return route, plan, ()


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------
def plan_departures(provider, legs: list, *, now: datetime, walk_to_first_s: float = 0.0,
                    walk_from_last_s: float = 0.0, deadline: Optional[float] = None) -> Optional[dict]:
    """Real departures for a route of one or more `legs`.

    Returns None when nothing reliable can be said (provider off or silent, no
    catchable departure of that line toward that stop). Otherwise:

        {"source", "source_url", "stop", "line",
         "next": [{"time": "12:22", "in_minutes": 4, "delay_minutes"?, "platform"?}, ...],
         "every_minutes"?: 10,
         "journey"?: {"depart": "12:22", "arrive": "12:43", "minutes_from_now": 25,
                      "legs": [{"line", "from", "depart", "to", "arrive"}, ...]}}

    or, when the provider shows that the line does not leave that stop in the
    next N minutes (15 <= N <= 90: not at this hour, or late at night):

        {"source", "source_url", "stop", "line", "next": [],
         "no_departure_within_minutes": N}

    or, when the line does leave the stop but, by the provider's own stop
    lists, never calls at the stop where the route gets off (the graph's line
    data and the live timetable disagree):

        {"source", "source_url", "stop", "line", "next": [],
         "not_confirmed": {"line", "from", "to"}}

    The same `not_confirmed` entry is added next to real `next` departures
    when a LATER leg (after a change) is the one the timetable contradicts,
    and `"no_connection": {"line", "at", "within_minutes"}` when the line of a
    later leg does not leave the change stop for that long after arriving.

    `journey` follows the FIRST departure through every change to the last
    stop (plus the walk at the end); it is present only when every connection
    could be established. `deadline` (time.monotonic()) stops the chaining of
    connections when the answer must not wait any longer.
    """
    if provider is None or not legs:
        return None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    walk_to_first_s = max(0.0, float(walk_to_first_s or 0.0))
    earliest = now + timedelta(seconds=walk_to_first_s + (CATCH_MARGIN_S if walk_to_first_s else 0))
    first = legs[0]
    when = earliest if walk_to_first_s >= LONG_WALK_S else None
    rides = rides_for_leg(provider, first, earliest, when=when)
    if rides is None:
        return None
    if not rides:
        # Nothing of that line toward that stop: say why only when it is certain.
        why, quiet = _why_no_ride(provider, first, earliest, when)
        base = {"source": getattr(provider, "name", "timetable"),
                "source_url": getattr(provider, "attribution_url", None),
                "stop": first.board.name, "line": first.line, "next": []}
        if why == "not_running":
            return {**base, "no_departure_within_minutes": quiet}
        if why == "not_this_way":
            return {**base, "not_confirmed": {"line": first.line, "from": first.board.name,
                                              "to": first.alight.name}}
        return None

    out = {
        "source": getattr(provider, "name", "timetable"),
        "source_url": getattr(provider, "attribution_url", None),
        "stop": first.board.name,
        "line": first.line,
        "next": [_ride_json(r, now) for r in rides],
    }
    every = _headway(rides)
    if every:
        out["every_minutes"] = every

    journey = [{"line": first.line, "from": first.board.name,
                "depart": clock(rides[0].departure.expected), "to": first.alight.name,
                "arrive": clock(rides[0].arrival) if rides[0].arrival else None}]
    arrival = rides[0].arrival
    complete = arrival is not None
    for leg in legs[1:]:
        if not complete or (deadline is not None and time.monotonic() > deadline):
            complete = False
            break
        change_at = arrival + timedelta(seconds=TRANSFER_S)
        nxt = rides_for_leg(provider, leg, change_at, when=arrival, limit=1)
        if not nxt or nxt[0].arrival is None:
            if nxt == []:
                why, quiet = _why_no_ride(provider, leg, change_at, arrival)
                if why == "not_this_way":
                    out["not_confirmed"] = {"line": leg.line, "from": leg.board.name, "to": leg.alight.name}
                elif why == "not_running":
                    out["no_connection"] = {"line": leg.line, "at": leg.board.name, "within_minutes": quiet}
            complete = False
            break
        journey.append({"line": leg.line, "from": leg.board.name,
                        "depart": clock(nxt[0].departure.expected), "to": leg.alight.name,
                        "arrive": clock(nxt[0].arrival)})
        arrival = nxt[0].arrival
    if complete:
        at_destination = arrival + timedelta(seconds=max(0.0, float(walk_from_last_s or 0.0)))
        out["journey"] = {
            "depart": journey[0]["depart"],
            "arrive": clock(at_destination),
            "minutes_from_now": max(1, int(math.ceil((at_destination - now).total_seconds() / 60.0))),
            "legs": journey,
        }
    return out


def departure_board(provider, stop: StopRef, *, now: datetime, line: str = "",
                    limit: int = 6) -> Optional[list]:
    """What leaves `stop` next, one row per line and destination (soonest
    first), each with the following departure of the same line and
    destination: [{"line", "toward", "time", "in_minutes", "delay_minutes"?,
    "platform"?, "then"?}]. None when the provider cannot be asked."""
    if provider is None or stop.lat is None or stop.lon is None:
        return None
    kind, number = split_line(line) if line else ("", "")
    deps = provider.departures(stop.lat, stop.lon, kind=kind if kind in ("Tram", "Bus") else None, limit=_FETCH)
    if deps is None:
        return None
    rows, seen = [], {}
    for dep in deps:
        if dep.cancelled or not leaves_from(dep, stop) or dep.expected < now - timedelta(seconds=30):
            continue
        if dep.expected - now > LOOKAHEAD:
            continue
        if line and (dep.number != number or (kind and dep.kind != kind)):
            continue
        toward = re.sub(r"^Magdeburg,\s*", "", (dep.terminal.name if dep.terminal and dep.terminal.name
                                                else dep.headsign) or "")
        key = (dep.line, toward)
        if key in seen:
            if "then" not in seen[key]:
                seen[key]["then"] = clock(dep.expected)
            continue
        row = {"line": dep.line, "toward": toward, "time": clock(dep.expected),
               "in_minutes": _minutes_until(dep.expected, now)}
        if dep.realtime and dep.delay_minutes:
            row["delay_minutes"] = dep.delay_minutes
        if dep.platform:
            row["platform"] = dep.platform
        seen[key] = row
        rows.append(row)
    return rows[:max(1, int(limit))]
