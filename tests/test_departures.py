"""Real departure times: reading the provider's answer, and deciding which
departures belong to a route (no network: a fake provider and a fake HTTP
transport stand in for the service)."""
import json
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from clients.departures_client import TransitousProvider, parse_transitous, station_id_of
from mcp_servers._departures import (
    Leg, StopRef, best_confirmed, departure_board, plan_departures, split_line, unusable_line,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 2, 11, 18, tzinfo=UTC)           # 12:18 in Magdeburg (winter time)

# Stops (official ids as the graph stores them)
UB = StopRef("Magdeburg Universitätsbibliothek", 52.14034, 11.64653, "de:15003:7001")
OPER = StopRef("Magdeburg Opernhaus", 52.13689, 11.63914, "de:15003:7370")
HBF = StopRef("Magdeburg Hauptbahnhof/Kölner Platz", 52.13195, 11.62715, "de:15003:6929")
LISTE = StopRef("Magdeburg Listemannstraße", 52.13846, 11.64318, "de:15003:7002")
NORTH = StopRef("Magdeburg Alte Neustadt", 52.15142, 11.65634, "de:15003:7478")


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def place(stop, arrival=None, quay="01"):
    out = {"name": stop.name.replace("Magdeburg ", "Magdeburg, "), "stopId": f"de-DELFI_{stop.dhid}::{quay}",
           "lat": stop.lat, "lon": stop.lon}
    if arrival is not None:
        out["arrival"] = iso(arrival)
        out["scheduledArrival"] = iso(arrival)
    return out


def event(mode, number, stop, minutes, calls, *, delay=0, cancelled=False, track=None, with_calls=True):
    """One item of a `stoptimes` response. `calls`: [(stop, minutes_after_now)], the last one is the terminal."""
    item = {
        "mode": mode, "routeShortName": number, "displayName": number,
        "headsign": calls[-1][0].name.replace("Magdeburg ", "Magdeburg, "),
        "realTime": True, "cancelled": cancelled, "tripCancelled": False,
        "place": {**place(stop), "scheduledDeparture": iso(at(minutes)), "departure": iso(at(minutes + delay)),
                  "pickupType": "NORMAL", **({"track": track} if track else {})},
        "tripTo": place(calls[-1][0], at(calls[-1][1])),
    }
    if with_calls:
        item["nextStops"] = [place(s, at(m)) for s, m in calls]
    return item


def south(minutes, **kw):      # Tram 2 from Universitätsbibliothek toward the centre
    return event("TRAM", "2", UB, minutes, [(LISTE, minutes + 2), (OPER, minutes + 4)], **kw)


def north(minutes, **kw):      # Tram 2 the other way
    return event("TRAM", "2", UB, minutes, [(NORTH, minutes + 6)], **kw)


class FakeProvider:
    name = "Fake timetable"
    attribution_url = "https://example.org/sources"

    def __init__(self, by_stop):
        self.by_stop = by_stop          # {stop name: [items]}
        self.calls = []

    def departures(self, lat, lon, *, kind=None, when=None, limit=30):
        self.calls.append((round(lat, 5), kind, when))
        for stop, items in self.by_stop.items():
            if abs(stop.lat - lat) < 1e-4 and abs(stop.lon - lon) < 1e-4:
                if items is None:
                    return None
                deps = parse_transitous({"stopTimes": items})
                if when is not None:
                    deps = [d for d in deps if d.expected >= when]
                return [d for d in deps if kind is None or d.kind == kind]
        return []


class ReadingTheProvider(unittest.TestCase):
    def test_station_id(self):
        self.assertEqual(station_id_of("de-DELFI_de:15003:7370::01"), "de:15003:7370")
        self.assertEqual(station_id_of("de-DELFI_de:15003:8010224"), "de:15003:8010224")
        self.assertEqual(station_id_of("de:15003:7370:1:2"), "de:15003:7370")
        self.assertIsNone(station_id_of("de-DELFI_000000012111"))
        self.assertIsNone(station_id_of(None))

    def test_a_departure_is_read_completely(self):
        dep = parse_transitous({"stopTimes": [south(4, delay=1, track="A")]})[0]
        self.assertEqual((dep.line, dep.station_id, dep.platform), ("Tram 2", "de:15003:7001", "A"))
        self.assertEqual(dep.delay_minutes, 1)
        self.assertEqual(dep.expected, at(5))
        self.assertEqual([c.station_id for c in dep.calls], ["de:15003:7002", "de:15003:7370"])
        self.assertEqual(dep.terminal.station_id, "de:15003:7370")

    def test_broken_items_are_skipped_not_fatal(self):
        items = [south(4), {"mode": "TRAM"}, "garbage", {"place": {}, "routeShortName": "9"}]
        self.assertEqual(len(parse_transitous({"stopTimes": items})), 1)
        self.assertEqual(parse_transitous({"unexpected": True}), [])
        self.assertEqual(parse_transitous(None), [])

    def test_missing_following_stops_are_none_not_empty(self):
        dep = parse_transitous({"stopTimes": [south(4, with_calls=False)]})[0]
        self.assertIsNone(dep.calls)

    def test_soonest_first_by_expected_time(self):
        deps = parse_transitous({"stopTimes": [south(6), south(4, delay=5), south(2)]})
        self.assertEqual([d.expected for d in deps], [at(2), at(6), at(9)])


class OneRide(unittest.TestCase):
    LEG = [Leg("Tram 2", UB, OPER)]

    def test_right_line_right_direction_real_times(self):
        provider = FakeProvider({UB: [north(1), south(4), event("TRAM", "5", UB, 5, [(OPER, 9)]), south(14), south(24)]})
        plan = plan_departures(provider, self.LEG, now=NOW)
        self.assertEqual([n["time"] for n in plan["next"]], ["12:22", "12:32", "12:42"])
        self.assertEqual([n["in_minutes"] for n in plan["next"]], [4, 14, 24])
        self.assertEqual(plan["every_minutes"], 10)
        self.assertEqual((plan["stop"], plan["line"], plan["source"]), (UB.name, "Tram 2", "Fake timetable"))
        self.assertEqual(plan["journey"]["arrive"], "12:26")
        self.assertEqual(plan["journey"]["minutes_from_now"], 8)

    def test_a_tram_you_cannot_reach_in_time_is_not_offered(self):
        provider = FakeProvider({UB: [south(2), south(12)]})
        plan = plan_departures(provider, self.LEG, now=NOW, walk_to_first_s=170)      # ~3 min walk
        self.assertEqual([n["time"] for n in plan["next"]], ["12:30"])

    def test_the_walk_at_the_end_counts_toward_the_arrival(self):
        provider = FakeProvider({UB: [south(4)]})
        plan = plan_departures(provider, self.LEG, now=NOW, walk_from_last_s=180)
        self.assertEqual(plan["journey"]["arrive"], "12:29")

    def test_delays_and_cancellations(self):
        provider = FakeProvider({UB: [south(3, cancelled=True), south(6, delay=2)]})
        plan = plan_departures(provider, self.LEG, now=NOW)
        self.assertEqual(plan["next"], [{"time": "12:26", "in_minutes": 8, "delay_minutes": 2}])

    def test_platform_is_not_part_of_a_route_answer(self):
        plan = plan_departures(FakeProvider({UB: [south(4, track="A")]}), self.LEG, now=NOW)
        self.assertEqual(plan["next"], [{"time": "12:22", "in_minutes": 4}])

    def test_the_stop_next_door_is_not_mistaken_for_this_one(self):
        from_neighbour = event("TRAM", "2", LISTE, 1, [(OPER, 3)])       # returned because it is within the radius
        provider = FakeProvider({UB: [from_neighbour, south(7)]})
        plan = plan_departures(provider, self.LEG, now=NOW)
        self.assertEqual([n["time"] for n in plan["next"]], ["12:25"])

    def test_nothing_reliable_means_nothing_said(self):
        self.assertIsNone(plan_departures(None, self.LEG, now=NOW))
        self.assertIsNone(plan_departures(FakeProvider({UB: None}), self.LEG, now=NOW))        # service silent
        self.assertIsNone(plan_departures(FakeProvider({}), [], now=NOW))

    def test_a_line_that_is_not_running_is_reported_as_such(self):
        # Late evening: only another line still leaves this stop in the next 90 minutes.
        provider = FakeProvider({UB: [event("BUS", "73", UB, 20, [(OPER, 26)])]})
        plan = plan_departures(provider, [Leg("Bus 52", UB, OPER)], now=NOW)
        self.assertEqual(plan["next"], [])
        self.assertEqual(plan["no_departure_within_minutes"], 90)
        self.assertNotIn("journey", plan)

    def test_a_first_tram_hours_away_counts_as_not_running_now(self):
        plan = plan_departures(FakeProvider({UB: [south(200)]}), self.LEG, now=NOW)
        self.assertEqual((plan["next"], plan["no_departure_within_minutes"]), ([], 90))

    def test_a_busy_stop_proves_only_the_minutes_its_list_covers(self):
        # A full list (40 departures) of other lines: the line is silent for as long as the list reaches.
        other = lambda minute: event("TRAM", "5", UB, minute, [(OPER, minute + 4)])
        twenty = FakeProvider({UB: [other(i * 0.5) for i in range(1, 41)]})          # reaches 20 minutes ahead
        plan = plan_departures(twenty, self.LEG, now=NOW)
        self.assertEqual((plan["next"], plan["no_departure_within_minutes"]), ([], 20))
        ten = FakeProvider({UB: [other(i * 0.25) for i in range(1, 41)]})            # reaches only 10 minutes
        self.assertIsNone(plan_departures(ten, self.LEG, now=NOW))

    def test_a_leg_the_live_timetable_contradicts_is_flagged_not_called_no_service(self):
        # Tram 2 leaves this stop, every trip lists its stops, none calls at Opernhaus.
        plan = plan_departures(FakeProvider({UB: [north(3), north(13)]}), self.LEG, now=NOW)
        self.assertEqual(plan["next"], [])
        self.assertEqual(plan["not_confirmed"], {"line": "Tram 2", "from": UB.name, "to": OPER.name})
        self.assertNotIn("no_departure_within_minutes", plan)

    def test_without_official_ids_or_stop_lists_nothing_is_claimed(self):
        no_id = StopRef(OPER.name, OPER.lat + 0.01, OPER.lon, None)                # matched by position only
        self.assertIsNone(plan_departures(FakeProvider({UB: [north(3)]}), [Leg("Tram 2", UB, no_id)], now=NOW))
        far = StopRef("Magdeburg Somewhere", 52.20, 11.70, "de:15003:9999")
        blind = FakeProvider({UB: [south(3, with_calls=False)]})                   # provider sent no stop lists
        self.assertIsNone(plan_departures(blind, [Leg("Tram 2", UB, far)], now=NOW))

    def test_an_unknown_stop_is_not_called_no_service(self):
        self.assertIsNone(plan_departures(FakeProvider({UB: []}), self.LEG, now=NOW))

    def test_without_following_stops_the_direction_is_still_right_but_no_arrival_is_claimed(self):
        provider = FakeProvider({UB: [north(2, with_calls=False), south(5, with_calls=False)]})
        plan = plan_departures(provider, self.LEG, now=NOW)
        self.assertEqual([n["time"] for n in plan["next"]], ["12:23"])
        self.assertNotIn("journey", plan)

    def test_a_stop_without_an_official_id_is_matched_by_position(self):
        alight = StopRef("Magdeburg Opernhaus", OPER.lat + 0.0004, OPER.lon, None)             # ~45 m off
        plan = plan_departures(FakeProvider({UB: [south(4)]}), [Leg("Tram 2", UB, alight)], now=NOW)
        self.assertEqual(plan["journey"]["arrive"], "12:26")


class WithAChange(unittest.TestCase):
    LEGS = [Leg("Tram 2", UB, OPER), Leg("Tram 1", OPER, HBF)]

    def onward(self, minutes):
        return event("TRAM", "1", OPER, minutes, [(HBF, minutes + 5)])

    def test_the_connection_is_the_first_one_after_arriving(self):
        # Tram 2 leaves 12:22, at Opernhaus 12:26. Tram 1 at 12:27 is too tight (2 min to change); 12:31 is the one.
        provider = FakeProvider({UB: [south(4)], OPER: [self.onward(9), self.onward(13), self.onward(23)]})
        plan = plan_departures(provider, self.LEGS, now=NOW, walk_from_last_s=60)
        legs = plan["journey"]["legs"]
        self.assertEqual([(leg["line"], leg["depart"], leg["arrive"]) for leg in legs],
                         [("Tram 2", "12:22", "12:26"), ("Tram 1", "12:31", "12:36")])
        self.assertEqual(plan["journey"]["arrive"], "12:37")
        self.assertEqual(plan["journey"]["minutes_from_now"], 19)

    def test_too_tight_a_connection_is_skipped(self):
        provider = FakeProvider({UB: [south(4)], OPER: [self.onward(9), self.onward(19)]})
        plan = plan_departures(provider, self.LEGS, now=NOW)
        self.assertEqual(plan["journey"]["legs"][1]["depart"], "12:37")

    def test_no_connection_found_keeps_the_first_departures_but_claims_no_arrival(self):
        provider = FakeProvider({UB: [south(4)], OPER: None})
        plan = plan_departures(provider, self.LEGS, now=NOW)
        self.assertEqual(plan["next"][0]["time"], "12:22")
        self.assertNotIn("journey", plan)

    def test_a_contradicted_second_leg_is_flagged_and_the_first_departures_stay(self):
        elsewhere = event("TRAM", "1", OPER, 13, [(NORTH, 20)])          # Tram 1 leaves Opernhaus, but not to Hauptbahnhof
        plan = plan_departures(FakeProvider({UB: [south(4)], OPER: [elsewhere]}), self.LEGS, now=NOW)
        self.assertEqual(plan["next"][0]["time"], "12:22")
        self.assertEqual(plan["not_confirmed"], {"line": "Tram 1", "from": OPER.name, "to": HBF.name})
        self.assertNotIn("journey", plan)

    def test_a_second_line_that_is_not_running_is_flagged_and_the_first_departures_stay(self):
        only_buses = event("TRAM", "9", OPER, 12, [(NORTH, 20)])        # Opernhaus is served, but not by Tram 1 now
        plan = plan_departures(FakeProvider({UB: [south(4)], OPER: [only_buses]}), self.LEGS, now=NOW)
        self.assertEqual(plan["next"][0]["time"], "12:22")
        self.assertEqual(plan["no_connection"], {"line": "Tram 1", "at": OPER.name, "within_minutes": 90})
        self.assertNotIn("journey", plan)
        self.assertEqual(unusable_line(plan), "Tram 1")

    def test_out_of_time_budget_stops_following_connections(self):
        provider = FakeProvider({UB: [south(4)], OPER: [self.onward(13)]})
        plan = plan_departures(provider, self.LEGS, now=NOW, deadline=0.0)       # already past
        self.assertNotIn("journey", plan)
        self.assertEqual(len(provider.calls), 1)                                  # the second stop was never asked


class AnotherRouteWhenALineIsNotUsable(unittest.TestCase):
    GOOD = {"line": "Tram 9", "next": [{"time": "12:22", "in_minutes": 4}]}
    QUIET_8 = {"line": "Tram 2", "next": [{"time": "12:22", "in_minutes": 4}],
               "no_connection": {"line": "Tram 8", "at": "Alter Markt", "within_minutes": 20}}
    NO_73 = {"line": "Bus 73", "next": [], "not_confirmed": {"line": "Bus 73", "from": "A", "to": "B"}}
    NIGHT = {"line": "Tram 2", "next": [], "no_departure_within_minutes": 90}

    def test_which_line_is_unusable(self):
        self.assertEqual([unusable_line(p) for p in (self.GOOD, self.QUIET_8, self.NO_73, self.NIGHT, None)],
                         [None, "Tram 8", "Bus 73", "Tram 2", None])

    def test_a_good_plan_is_left_alone(self):
        asked = []
        got = best_confirmed("first", self.GOOD, alternative=asked.append, plan_for=asked.append)
        self.assertEqual((got, asked), (("first", self.GOOD, ()), []))

    def test_the_next_best_route_wins_when_the_timetable_confirms_it(self):
        avoided = []
        got = best_confirmed("via Tram 8", self.QUIET_8,
                             alternative=lambda avoid: avoided.append(avoid) or "via Tram 9",
                             plan_for=lambda route: self.GOOD)
        self.assertEqual(got, ("via Tram 9", self.GOOD, ("Tram 8",)))
        self.assertEqual(avoided, [frozenset({"Tram 8"})])

    def test_a_second_unusable_line_is_avoided_too(self):
        avoided = []
        plans = {"second": self.NO_73, "third": self.GOOD}
        routes = iter(["second", "third"])
        got = best_confirmed("first", self.QUIET_8,
                             alternative=lambda avoid: avoided.append(avoid) or next(routes),
                             plan_for=plans.get)
        self.assertEqual(got, ("third", self.GOOD, ("Tram 8", "Bus 73")))
        self.assertEqual(avoided[-1], frozenset({"Tram 8", "Bus 73"}))

    def test_without_a_confirmed_alternative_the_first_route_and_its_warning_stay(self):
        keep = ("first", self.NIGHT, ())
        self.assertEqual(best_confirmed("first", self.NIGHT, alternative=lambda a: None, plan_for=lambda r: None), keep)
        self.assertEqual(best_confirmed("first", self.NIGHT, alternative=lambda a: "x", plan_for=lambda r: None), keep)
        self.assertEqual(best_confirmed("first", self.NIGHT, alternative=lambda a: "x", plan_for=lambda r: self.NIGHT), keep)
        tries = []
        always_bad = lambda r: {"line": f"Bus {len(tries)}", "next": [], "no_departure_within_minutes": 30}
        best_confirmed("first", self.NIGHT, alternative=lambda a: tries.append(a) or "x", plan_for=always_bad)
        self.assertEqual(len(tries), 2)                                     # gives up after two other routes

    def test_no_time_left_no_other_route(self):
        asked = []
        got = best_confirmed("first", self.NIGHT, alternative=asked.append, plan_for=asked.append,
                             may_continue=lambda: False)
        self.assertEqual((got, asked), (("first", self.NIGHT, ()), []))


class Board(unittest.TestCase):
    def test_one_row_per_line_and_destination_with_the_following_one(self):
        provider = FakeProvider({UB: [south(4), north(5), south(14), event("BUS", "73", UB, 6, [(OPER, 12)])]})
        rows = departure_board(provider, UB, now=NOW)
        self.assertEqual([(r["line"], r["toward"], r["time"]) for r in rows],
                         [("Tram 2", "Opernhaus", "12:22"), ("Tram 2", "Alte Neustadt", "12:23"), ("Bus 73", "Opernhaus", "12:24")])
        self.assertEqual(rows[0]["then"], "12:32")
        self.assertNotIn("then", rows[1])

    def test_one_line_only(self):
        provider = FakeProvider({UB: [south(4), event("BUS", "73", UB, 6, [(OPER, 12)])]})
        self.assertEqual([r["line"] for r in departure_board(provider, UB, now=NOW, line="Bus 73")], ["Bus 73"])

    def test_silent_service(self):
        self.assertIsNone(departure_board(FakeProvider({UB: None}), UB, now=NOW))
        self.assertIsNone(departure_board(None, UB, now=NOW))


class Lines(unittest.TestCase):
    def test_split(self):
        self.assertEqual(split_line("Tram 2"), ("Tram", "2"))
        self.assertEqual(split_line("bus 73"), ("Bus", "73"))
        self.assertEqual(split_line("N8"), ("", "N8"))


class TransitousOverFakeHttp(unittest.TestCase):
    UA = "unit-test/1.0 (tests@example.org)"

    def provider(self, handler, **kw):
        return TransitousProvider("https://api.example.org", self.UA, transport=httpx.MockTransport(handler), **kw)

    def test_it_identifies_itself_and_asks_by_position(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"stopTimes": [south(4)]})

        deps = self.provider(handler).departures(UB.lat, UB.lon, kind="Tram")
        self.assertEqual(len(deps), 1)
        req = seen[0]
        self.assertEqual(req.headers["user-agent"], self.UA)
        self.assertEqual(req.url.path, "/api/v6/stoptimes")
        params = dict(req.url.params)
        self.assertEqual(params["center"], "52.140340,11.646530")
        self.assertEqual((params["mode"], params["fetchStops"]), ("TRAM", "true"))
        self.assertNotIn("stopId", params)                       # feed ids change; positions do not

    def test_answers_are_cached_briefly(self):
        hits = []

        def handler(request):
            hits.append(1)
            return httpx.Response(200, json={"stopTimes": [south(4)]})

        p = self.provider(handler)
        p.departures(UB.lat, UB.lon, kind="Tram")
        p.departures(UB.lat, UB.lon, kind="Tram")
        self.assertEqual(len(hits), 1)
        p.departures(UB.lat, UB.lon, kind="Tram", when=at(30))   # another time window is another question
        self.assertEqual(len(hits), 2)

    def test_every_failure_is_none_never_an_exception(self):
        def boom(request):
            raise httpx.ReadTimeout("slow", request=request)

        self.assertIsNone(self.provider(boom).departures(UB.lat, UB.lon))
        self.assertIsNone(self.provider(lambda r: httpx.Response(503, text="down")).departures(UB.lat, UB.lon))
        self.assertIsNone(self.provider(lambda r: httpx.Response(200, text="<html>not json")).departures(UB.lat, UB.lon))
        self.assertEqual(self.provider(lambda r: httpx.Response(200, json={"changed": 1})).departures(UB.lat, UB.lon), [])

    def test_no_identity_no_provider(self):
        with self.assertRaises(ValueError):
            TransitousProvider("https://api.example.org", "  ")


if __name__ == "__main__":
    unittest.main()
