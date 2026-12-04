"""A route planned by the timetable service: reading its answer, picking one
trip, and shaping it like a graph route (no network: hand-made answers and a
fake HTTP transport stand in for the service)."""
import unittest
from datetime import datetime, timedelta, timezone

import httpx

from clients.departures_client import TransitousProvider, parse_transitous_plan
from mcp_servers._trip_plan import (
    choose_trip, less_walking, merge_trips, needs_short_walk_lookup, route_from_trip, trip_cost, walk_seconds,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 2, 11, 18, tzinfo=UTC)           # 12:18 in Magdeburg (winter time)


def at(minutes):
    return NOW + timedelta(minutes=minutes)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def spot(name, dhid=None, lat=52.14, lon=11.64, quay="01"):
    """A place in a planner answer: a stop (with its platform id) or a plain point."""
    out = {"name": name, "lat": lat, "lon": lon}
    if dhid:
        out["stopId"] = f"de-DELFI_{dhid}::{quay}"
    return out


START, END = spot("START"), spot("END")
UB = spot("Magdeburg, Universitätsbibliothek", "de:15003:7001", 52.14034, 11.64653)
LISTE = spot("Magdeburg, Listemannstr.", "de:15003:7002")
OPER = spot("Magdeburg, Opernhaus", "de:15003:7370")
OPER_B = spot("Magdeburg, Opernhaus", "de:15003:7370", quay="02")
MARKT = spot("Magdeburg, Alter Markt", "de:15003:7333")
HASSEL = spot("Magdeburg, Hasselbachplatz", "de:15003:7400", 52.12012, 11.62797)
KOELNER = spot("Magdeburg, Hauptbahnhof/Kölner Platz", "de:15003:6929")
CARRE = spot("Magdeburg, City Carré", "de:15003:7334")
ZOO = spot("Magdeburg, Zoo", "de:15003:7490")
UNI = spot("Magdeburg, Universität", "de:15003:7003")
MILCHWEG = spot("Magdeburg, Milchweg", "de:15003:7495")
KASTANIEN = spot("Magdeburg, Kastanienstr.", "de:15003:7480")
IKEA = spot("Magdeburg, IKEA", "de:15003:7499")

SOUTH = "Magdeburg, Westerhüsen (Betriebshof)"


def walk(frm, to, start, end, metres=None):
    leg = {"mode": "WALK", "from": frm, "to": to, "startTime": iso(at(start)), "endTime": iso(at(end)),
           "scheduledStartTime": iso(at(start)), "realTime": False}
    if metres is not None:
        leg["distance"] = metres
    return leg


def ride(mode, number, frm, to, start, end, *, toward, between=(), delay=0, cancelled=False):
    return {"mode": mode, "routeShortName": number, "displayName": number, "headsign": toward,
            "from": frm, "to": to, "startTime": iso(at(start + delay)), "endTime": iso(at(end + delay)),
            "scheduledStartTime": iso(at(start)), "realTime": True, "cancelled": cancelled,
            "intermediateStops": list(between)}


def trip(*legs, transfers=None):
    rides = [leg for leg in legs if leg["mode"] != "WALK"]
    return {"startTime": legs[0]["startTime"], "endTime": legs[-1]["endTime"],
            "transfers": max(0, len(rides) - 1) if transfers is None else transfers, "legs": list(legs)}


def plan(*trips):
    return parse_transitous_plan({"itineraries": list(trips)})


def direct(leave, **kw):
    """Mensa -> Hasselbachplatz: 4 minutes to the stop, Tram 2 for 12, 1 minute at the end."""
    return trip(walk(START, UB, leave, leave + 4, 213),
                ride("TRAM", "2", UB, HASSEL, leave + 4, leave + 16, toward=SOUTH, between=(LISTE, OPER, MARKT), **kw),
                walk(HASSEL, END, leave + 16, leave + 17, 44))


def via_city_carre(leave, first="1"):
    """Hauptbahnhof -> Zoo with a change that is a walk to another stop."""
    return trip(walk(START, KOELNER, leave, leave + 2, 150),
                ride("TRAM", first, KOELNER, CARRE, leave + 2, leave + 4, toward="Magdeburg, Lerchenwuhne"),
                walk(CARRE, MARKT, leave + 4, leave + 10, 420),
                ride("TRAM", "10", MARKT, ZOO, leave + 10, leave + 24, toward="Magdeburg, Barleber See"),
                walk(ZOO, END, leave + 24, leave + 25, 24))


def shaped(chosen, trips, **kw):
    kw.setdefault("now", NOW)
    return route_from_trip(chosen, trips, source="Transitous", source_url="https://transitous.org/sources/", **kw)


class ReadingThePlanner(unittest.TestCase):
    def test_a_trip_is_walks_and_rides_with_their_real_times(self):
        (t,) = plan(direct(2))
        self.assertEqual((t.depart, t.arrive, t.changes), (at(2), at(19), 0))
        to_stop, tram, from_stop = t.legs
        self.assertTrue(to_stop.is_walk and from_stop.is_walk)
        self.assertEqual((to_stop.line, to_stop.distance_m, to_stop.origin.station_id), ("", 213.0, None))
        self.assertEqual((tram.line, tram.kind, tram.number), ("Tram 2", "Tram", "2"))
        self.assertEqual((tram.origin.station_id, tram.destination.station_id), ("de:15003:7001", "de:15003:7400"))
        self.assertEqual([c.station_id for c in tram.stops_between], ["de:15003:7002", "de:15003:7370", "de:15003:7333"])
        self.assertEqual((tram.depart, tram.arrive, tram.duration_s), (at(6), at(18), 720.0))
        self.assertEqual(t.rides, (tram,))

    def test_a_delay_moves_the_times_and_is_reported(self):
        (t,) = plan(direct(2, delay=3))
        tram = t.rides[0]
        self.assertEqual((tram.scheduled_depart, tram.depart, tram.delay_minutes), (at(6), at(9), 3))

    def test_lines_the_graph_does_not_know_keep_their_own_name(self):
        night = trip(ride("BUS", "N7", UB, HASSEL, 5, 20, toward="Magdeburg, Reform"))
        train = trip(ride("SUBURBAN", "S1", KOELNER, ZOO, 9, 16, toward="Wittenberge"))
        a, b = plan(night, train)
        self.assertEqual((a.rides[0].line, b.rides[0].line), ("Bus N7", "S1"))

    def test_half_a_trip_is_left_out_whole(self):
        cancelled = direct(2, cancelled=True)
        only_walking = trip(walk(START, END, 0, 25, 1800))
        broken = direct(4)
        broken["legs"][1]["startTime"] = "soon"
        nameless = direct(6)
        nameless["legs"][1].update(routeShortName="", displayName="")
        good_late, good_early = direct(30), direct(10)
        trips = plan(cancelled, only_walking, broken, nameless, good_late, good_early)
        self.assertEqual([t.depart for t in trips], [at(10), at(30)])        # earliest departure first

    def test_an_answer_of_another_shape_is_no_trip(self):
        for payload in (None, [], {}, {"itineraries": None}, {"itineraries": [{"legs": "x"}, 7]}):
            self.assertEqual(parse_transitous_plan(payload), [])


class PickingOneTrip(unittest.TestCase):
    def test_nothing_to_choose_from(self):
        self.assertIsNone(choose_trip([]))
        self.assertIsNone(choose_trip(None))

    def test_walking_counts_double(self):
        # "Walk twelve minutes to arrive four minutes earlier" is not what people do.
        far_stop = trip(walk(START, MARKT, 0, 12, 840),
                        ride("TRAM", "2", MARKT, HASSEL, 12, 24, toward=SOUTH), walk(HASSEL, END, 24, 25, 44))
        near_stop = trip(walk(START, UB, 8, 12, 213),
                         ride("TRAM", "2", UB, HASSEL, 12, 28, toward=SOUTH), walk(HASSEL, END, 28, 29, 44))
        trips = plan(far_stop, near_stop)
        chosen = choose_trip(trips)
        self.assertEqual(chosen.arrive, at(29))
        self.assertEqual(walk_seconds(chosen), 300)
        self.assertEqual([trip_cost(t, at(25)) for t in trips], [13.0, 9.0])

    def test_a_change_is_worth_five_minutes(self):
        def with_change(arrive):
            return trip(walk(START, UB, 2, 6, 213), ride("TRAM", "2", UB, OPER, 6, 10, toward=SOUTH),
                        ride("TRAM", "1", OPER_B, HASSEL, 13, arrive - 1, toward="Magdeburg, Sudenburg"),
                        walk(HASSEL, END, arrive - 1, arrive, 44))

        def straight(arrive):
            return trip(walk(START, UB, 2, 6, 213), ride("TRAM", "9", UB, HASSEL, 6, arrive - 1, toward=SOUTH),
                        walk(HASSEL, END, arrive - 1, arrive, 44))

        four_later = plan(with_change(26), straight(30))
        self.assertEqual(choose_trip(four_later).changes, 0)
        eight_later = plan(with_change(26), straight(34))
        self.assertEqual(choose_trip(eight_later).changes, 1)

    def test_among_equals_the_later_departure(self):
        # Same arrival, same walking: no reason to leave earlier and wait at the stop.
        early = trip(walk(START, UB, 0, 4, 213), ride("TRAM", "2", UB, HASSEL, 8, 20, toward=SOUTH))
        late = trip(walk(START, UB, 4, 8, 213), ride("TRAM", "2", UB, HASSEL, 8, 20, toward=SOUTH))
        self.assertEqual(choose_trip(plan(early, late)).depart, at(4))


class LessWalking(unittest.TestCase):
    def long_walk(self):
        return trip(walk(START, UNI, 0, 10, 700), ride("TRAM", "1", UNI, MILCHWEG, 10, 22, toward="Magdeburg, Kannenstieg"),
                    walk(MILCHWEG, END, 22, 34, 850))

    def with_bus(self, arrive=40):
        return trip(walk(START, UNI, 10, 20, 700), ride("TRAM", "1", UNI, KASTANIEN, 20, 26, toward="Magdeburg, Kannenstieg"),
                    walk(KASTANIEN, KASTANIEN, 26, 28, 60), ride("BUS", "69", KASTANIEN, IKEA, 30, arrive - 2, toward="Magdeburg, IKEA"),
                    walk(IKEA, END, arrive - 2, arrive, 120))

    def test_offered_when_the_chosen_trip_has_a_long_walk(self):
        trips = plan(self.long_walk(), self.with_bus())
        chosen = choose_trip(trips)
        self.assertEqual(walk_seconds(chosen), 22 * 60)
        other = less_walking(chosen, trips)
        self.assertEqual((walk_seconds(other), other.changes), (14 * 60, 1))
        self.assertEqual(shaped(chosen, trips)["departures"]["less_walking"], {
            "lines": ["Tram 1", "Bus 69"], "from": "Magdeburg Universität", "depart": "12:38", "arrive": "12:58",
            "walk_minutes": 14, "changes": 1})

    def test_not_when_it_arrives_much_later(self):
        trips = plan(self.long_walk(), self.with_bus(arrive=55))
        self.assertIsNone(less_walking(choose_trip(trips), trips))

    def test_not_for_a_short_walk(self):
        trips = plan(direct(2), direct(12))
        chosen = choose_trip(trips)
        self.assertIsNone(less_walking(chosen, trips))
        self.assertNotIn("less_walking", shaped(chosen, trips)["departures"])

    def test_a_long_walk_asks_the_planner_for_nearer_stops_too(self):
        (long_walk,), (short_walk,) = plan(self.long_walk()), plan(direct(2))
        self.assertTrue(needs_short_walk_lookup(long_walk))
        self.assertFalse(needs_short_walk_lookup(short_walk))
        self.assertFalse(needs_short_walk_lookup(None))

    def test_two_answers_become_one_list_without_doubles(self):
        first, second = plan(direct(12), direct(2)), plan(direct(2), via_city_carre(5))
        merged = merge_trips(first, second)
        self.assertEqual([t.depart for t in merged], [at(2), at(5), at(12)])
        self.assertEqual(merge_trips(first, None), first)


class TheRoute(unittest.TestCase):
    def test_one_ride(self):
        trips = plan(direct(2), direct(12), direct(22))
        route = shaped(choose_trip(trips), trips)
        self.assertEqual(route["segments"], [{
            "line": "Tram 2", "from": "Magdeburg Universitätsbibliothek", "to": "Magdeburg Hasselbachplatz",
            "direction": "Westerhüsen (Betriebshof)",
            "stops": ["Magdeburg Universitätsbibliothek", "Magdeburg Listemannstr.", "Magdeburg Opernhaus",
                      "Magdeburg Alter Markt", "Magdeburg Hasselbachplatz"],
            "num_stops": 4, "depart": "12:24", "arrive": "12:36", "ride_minutes": 12}])
        self.assertEqual((route["total_stops"], route["total_transfers"], route["transfer_points"]), (4, 0, []))
        self.assertEqual(route["all_stops"], route["segments"][0]["stops"])
        self.assertEqual(route["board"], {"name": "Magdeburg Universitätsbibliothek", "lat": 52.14034, "lon": 11.64653,
                                          "walk_m": 213, "walk_minutes": 4})
        self.assertEqual(route["alight"], {"name": "Magdeburg Hasselbachplatz", "lat": 52.12012, "lon": 11.62797,
                                           "walk_m": 44, "walk_minutes": 1})
        dep = route["departures"]
        self.assertEqual((dep["source"], dep["source_url"], dep["planned"]),
                         ("Transitous", "https://transitous.org/sources/", True))
        self.assertEqual((dep["stop"], dep["line"]), ("Magdeburg Universitätsbibliothek", "Tram 2"))
        self.assertEqual(dep["next"], [{"time": "12:24", "in_minutes": 6}, {"time": "12:34", "in_minutes": 16},
                                       {"time": "12:44", "in_minutes": 26}])
        self.assertEqual(dep["every_minutes"], 10)
        self.assertEqual(dep["journey"], {
            "leave": "12:20", "depart": "12:24", "arrive": "12:37", "minutes_from_now": 19, "walk_minutes": 5,
            "legs": [{"line": "Tram 2", "from": "Magdeburg Universitätsbibliothek", "depart": "12:24",
                      "to": "Magdeburg Hasselbachplatz", "arrive": "12:36"}]})

    def test_stops_are_named_as_the_graph_names_them(self):
        trips = plan(direct(2))
        graph = {"de:15003:7001": "Magdeburg Uni-Bibliothek", "de:15003:7370": "Magdeburg Oper"}
        route = shaped(trips[0], trips, name_of=graph.get)
        seg = route["segments"][0]
        self.assertEqual((seg["from"], seg["to"]), ("Magdeburg Uni-Bibliothek", "Magdeburg Hasselbachplatz"))
        self.assertEqual(seg["stops"][2], "Magdeburg Oper")
        self.assertEqual((route["board"]["name"], route["departures"]["stop"]),
                         ("Magdeburg Uni-Bibliothek", "Magdeburg Uni-Bibliothek"))

    def test_a_change_at_the_same_stop(self):
        t = trip(walk(START, UB, 2, 6, 213), ride("TRAM", "2", UB, OPER, 6, 10, toward=SOUTH, between=(LISTE,)),
                 walk(OPER, OPER_B, 10, 11, 30),                                   # across to the other platform
                 ride("TRAM", "1", OPER_B, KOELNER, 13, 18, toward="Magdeburg, Sudenburg"),
                 walk(KOELNER, END, 18, 22, 269))
        trips = plan(t)
        route = shaped(trips[0], trips)
        first, second = route["segments"]
        self.assertNotIn("then_walk", first)
        self.assertEqual((route["total_transfers"], route["transfer_points"]), (1, ["Magdeburg Opernhaus"]))
        self.assertEqual((first["arrive"], second["depart"], second["line"]), ("12:28", "12:31", "Tram 1"))
        self.assertEqual(route["all_stops"], ["Magdeburg Universitätsbibliothek", "Magdeburg Listemannstr.",
                                              "Magdeburg Opernhaus", "Magdeburg Hauptbahnhof/Kölner Platz"])
        self.assertEqual(route["total_stops"], 3)
        self.assertEqual(route["departures"]["journey"]["walk_minutes"], 9)
        self.assertEqual(route["alight"]["walk_minutes"], 4)

    def test_a_change_that_is_a_walk_to_another_stop(self):
        trips = plan(via_city_carre(1))
        route = shaped(trips[0], trips)
        first, second = route["segments"]
        self.assertEqual(first["then_walk"], {"to": "Magdeburg Alter Markt", "minutes": 6})
        self.assertNotIn("then_walk", second)
        self.assertEqual((first["to"], second["from"]), ("Magdeburg City Carré", "Magdeburg Alter Markt"))
        self.assertEqual(route["transfer_points"], ["Magdeburg City Carré"])
        self.assertEqual(route["all_stops"], ["Magdeburg Hauptbahnhof/Kölner Platz", "Magdeburg City Carré",
                                              "Magdeburg Alter Markt", "Magdeburg Zoo"])

    def test_the_following_connections_are_of_the_same_kind(self):
        # With a change, "the next one" is the next time the WHOLE connection
        # works - not the first line's next tram, and not another line.
        trips = plan(via_city_carre(1), via_city_carre(6, first="6"), via_city_carre(11))
        dep = shaped(trips[0], trips)["departures"]
        self.assertEqual([n["time"] for n in dep["next"]], ["12:21", "12:31"])
        self.assertNotIn("every_minutes", dep)                    # two times are not a rhythm

    def test_a_delay_is_shown_on_the_departure(self):
        trips = plan(direct(2, delay=3))
        dep = shaped(trips[0], trips)["departures"]
        self.assertEqual(dep["next"], [{"time": "12:27", "in_minutes": 9, "delay_minutes": 3}])

    def test_no_leave_time_when_the_trip_starts_at_the_stop(self):
        t = trip(ride("TRAM", "2", UB, HASSEL, 6, 18, toward=SOUTH))
        trips = plan(t)
        route = shaped(trips[0], trips)
        self.assertNotIn("leave", route["departures"]["journey"])
        self.assertEqual((route["board"]["walk_m"], route["board"]["walk_minutes"]), (0, 0))

    def test_a_long_wait_is_flagged_a_short_one_is_not(self):
        soon, later = plan(direct(2)), plan(direct(20))
        self.assertNotIn("wait_minutes", shaped(soon[0], soon)["departures"]["journey"])
        self.assertEqual(shaped(later[0], later)["departures"]["journey"]["wait_minutes"], 20)

    def test_a_first_connection_tomorrow_says_so(self):
        night = datetime(2026, 12, 2, 22, 40, tzinfo=UTC)         # 23:40 in Magdeburg
        trips = plan(direct(955))                                 # set off 04:13 the next morning, tram at 04:17
        dep = shaped(trips[0], trips, now=night)["departures"]
        self.assertEqual(dep["next"][0], {"time": "04:17", "in_minutes": 277, "day": "tomorrow"})
        self.assertEqual((dep["journey"]["arrive"], dep["journey"]["arrive_day"]), ("04:30", "tomorrow"))
        self.assertEqual(dep["journey"]["wait_minutes"], 273)
        today = shaped(trips[0], trips, now=at(950))              # asked that same morning
        self.assertNotIn("day", today["departures"]["next"][0])
        self.assertNotIn("arrive_day", today["departures"]["journey"])


class PlannerOverFakeHttp(unittest.TestCase):
    UA = "unit-test/1.0 (tests@example.org)"

    def provider(self, handler, **kw):
        return TransitousProvider("https://api.example.org", self.UA, transport=httpx.MockTransport(handler), **kw)

    def test_it_asks_for_a_trip_between_two_points(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"itineraries": [direct(2)]})

        trips = self.provider(handler).trips(52.1396, 11.6452, 52.12012, 11.62797)
        self.assertEqual([t.rides[0].line for t in trips], ["Tram 2"])
        req = seen[0]
        self.assertEqual((req.url.path, req.headers["user-agent"]), ("/api/v6/plan", self.UA))
        params = dict(req.url.params)
        self.assertEqual((params["fromPlace"], params["toPlace"]), ("52.139600,11.645200", "52.120120,11.627970"))
        self.assertEqual((params["transitModes"], params["detailedLegs"]), ("TRAM,BUS", "false"))
        for absent in ("time", "maxPreTransitTime", "maxPostTransitTime"):
            self.assertNotIn(absent, params)

    def test_a_time_and_a_walking_limit_are_passed_on(self):
        seen = []

        def handler(request):
            seen.append(dict(request.url.params))
            return httpx.Response(200, json={"itineraries": []})

        p = self.provider(handler, plan_modes=" tram , bus,suburban ")
        self.assertEqual(p.trips(52.1, 11.6, 52.2, 11.7, when=at(30).replace(second=41), max_walk_s=420), [])
        self.assertEqual(seen[0]["time"], "2026-12-02T11:48:00Z")
        self.assertEqual((seen[0]["maxPreTransitTime"], seen[0]["maxPostTransitTime"]), ("420", "420"))
        self.assertEqual(seen[0]["transitModes"], "TRAM,BUS,SUBURBAN")

    def test_answers_are_cached_briefly(self):
        hits = []

        def handler(request):
            hits.append(1)
            return httpx.Response(200, json={"itineraries": [direct(2)]})

        p = self.provider(handler)
        p.trips(52.1, 11.6, 52.2, 11.7)
        p.trips(52.1, 11.6, 52.2, 11.7)
        self.assertEqual(len(hits), 1)
        p.trips(52.1, 11.6, 52.2, 11.7, max_walk_s=420)           # another question
        p.trips(52.2, 11.7, 52.1, 11.6)                           # the way back as well
        self.assertEqual(len(hits), 3)

    def test_every_failure_is_none_never_an_exception(self):
        def boom(request):
            raise httpx.ReadTimeout("slow", request=request)

        ask = (52.1, 11.6, 52.2, 11.7)
        self.assertIsNone(self.provider(boom).trips(*ask))
        self.assertIsNone(self.provider(lambda r: httpx.Response(429, text="slow down")).trips(*ask))
        self.assertIsNone(self.provider(lambda r: httpx.Response(200, text="<html>not json")).trips(*ask))
        self.assertEqual(self.provider(lambda r: httpx.Response(200, json={"changed": 1})).trips(*ask), [])

    def test_the_planner_has_its_own_longer_timeout(self):
        seen = []

        def handler(request):
            seen.append(request.extensions.get("timeout"))
            return httpx.Response(200, json={"itineraries": []})

        p = self.provider(handler, timeout_s=1.5, plan_timeout_s=3.0)
        p.trips(52.1, 11.6, 52.2, 11.7)
        p.departures(52.1, 11.6)
        self.assertEqual((seen[0]["read"], seen[1]["read"]), (3.0, 1.5))


if __name__ == "__main__":
    unittest.main()
