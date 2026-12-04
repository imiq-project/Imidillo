"""Which live conditions are worth saying on a route answer (and which are not)."""
import base64
import unittest

from mcp_servers._conditions import (
    aq_band,
    conditions_visible,
    mode_arguments,
    mode_conditions,
    normalize_mode,
    pack_ui,
    parking_conditions,
    pick_parking,
    traffic_conditions,
    unpack_ui,
    weather_arguments,
    weather_conditions,
)
from mcp_servers._traffic_helpers import street_label, summarize_traffic_entity


def kinds(conditions):
    return [c["kind"] for c in conditions]


def wx(temp, raining=False, rained=False, wind=None, rain_known=True):
    return {"found": True, "temperature": temp, "raining": raining, "rained_last_hour": rained,
            "wind": wind, "rain_known": rain_known}


class Weather(unittest.TestCase):
    def test_an_ordinary_day_says_nothing(self):
        for mode in ("walking", "cycling"):
            self.assertEqual(weather_conditions(mode, 20 * 60, wx(14)), [])

    def test_rain_matters_even_on_a_short_leg(self):
        self.assertEqual(kinds(weather_conditions("walking", 2 * 60, wx(14, raining=True))), ["rain"])

    def test_cold_matters_for_cycling_and_long_walks_only(self):
        self.assertEqual(kinds(weather_conditions("cycling", 10 * 60, wx(3))), ["cold"])
        self.assertEqual(weather_conditions("walking", 10 * 60, wx(3)), [])
        self.assertEqual(kinds(weather_conditions("walking", 20 * 60, wx(3))), ["cold"])

    def test_cold_is_not_mentioned_on_a_two_minute_trip(self):
        self.assertEqual(weather_conditions("cycling", 2 * 60, wx(3)), [])

    def test_freezing_and_heat(self):
        self.assertEqual(kinds(weather_conditions("walking", 10 * 60, wx(-2))), ["freezing"])
        self.assertEqual(kinds(weather_conditions("cycling", 10 * 60, wx(32))), ["heat"])

    def test_the_car_keeps_you_dry(self):
        self.assertEqual(weather_conditions("driving", 30 * 60, wx(-5, raining=True)), [])

    def test_no_station_no_claim(self):
        self.assertEqual(weather_conditions("cycling", 10 * 60, {"found": False}), [])
        self.assertEqual(weather_conditions("cycling", 10 * 60, None), [])


class Arguments(unittest.TestCase):
    """Readings that are no news on their own, but an argument when the ways
    are weighed against each other (`when_comparing`)."""

    def test_an_in_between_day_argues_for_nothing(self):
        for temp in (9, 12, 14.9, 25.1, 28):
            for mode in ("walking", "cycling"):
                self.assertEqual(weather_arguments(mode, 20 * 60, wx(temp)), [], (temp, mode))

    def test_cool_counts_against_a_long_walk_and_a_ride(self):
        self.assertEqual(kinds(weather_arguments("walking", 23 * 60, wx(6.7))), ["cool"])
        self.assertEqual(kinds(weather_arguments("cycling", 6 * 60, wx(6.7))), ["cool"])
        self.assertIn("7 °C", weather_arguments("walking", 23 * 60, wx(6.7))[0]["note"])

    def test_cool_says_nothing_about_a_short_walk(self):
        self.assertEqual(weather_arguments("walking", 10 * 60, wx(7)), [])
        self.assertEqual(weather_arguments("cycling", 2 * 60, wx(7)), [])

    def test_where_cool_begins_and_ends(self):
        long_walk = 20 * 60
        self.assertEqual(kinds(weather_conditions("walking", long_walk, wx(5.0))), ["cold"])
        self.assertEqual(kinds(weather_arguments("walking", long_walk, wx(5.1))), ["cool"])
        self.assertEqual(kinds(weather_arguments("walking", long_walk, wx(8.0))), ["cool"])
        self.assertEqual(weather_arguments("walking", long_walk, wx(8.1)), [])

    def test_what_is_a_condition_already_is_not_an_argument_too(self):
        for weather in (wx(3), wx(-2), wx(18, raining=True), wx(18, rained=True), wx(32)):
            self.assertTrue(weather_conditions("cycling", 20 * 60, weather))
            self.assertEqual(weather_arguments("cycling", 20 * 60, weather), [])
        # strong wind is said for the bike; the walk is still a pleasant one
        self.assertEqual(weather_arguments("cycling", 20 * 60, wx(18, wind=40)), [])
        self.assertEqual(kinds(weather_arguments("walking", 20 * 60, wx(18, wind=40))), ["mild"])

    def test_dry_and_mild_speaks_for_the_walk_and_the_ride(self):
        self.assertEqual(kinds(weather_arguments("walking", 12 * 60, wx(18))), ["mild"])
        self.assertEqual(kinds(weather_arguments("cycling", 6 * 60, wx(18))), ["mild"])
        self.assertIn("18 °C", weather_arguments("walking", 12 * 60, wx(18))[0]["note"])
        # a six-minute walk is decided by its length, not by the weather
        self.assertEqual(weather_arguments("walking", 6 * 60, wx(18)), [])

    def test_nobody_calls_it_dry_without_a_rain_reading(self):
        self.assertEqual(weather_arguments("walking", 12 * 60, wx(18, rain_known=False)), [])
        self.assertEqual(weather_arguments("walking", 12 * 60, {"found": True, "temperature": 18}), [])
        # cool needs no rain reading
        self.assertEqual(kinds(weather_arguments("walking", 20 * 60, wx(7, rain_known=False))), ["cool"])

    def test_no_argument_for_the_car_and_none_without_a_station(self):
        self.assertEqual(mode_arguments("driving", 20 * 60, weather=wx(7)), [])
        self.assertEqual(mode_arguments("walking", 20 * 60, weather={"found": False}), [])
        self.assertEqual(mode_arguments("walking", 20 * 60, weather=None), [])
        self.assertEqual(kinds(mode_arguments("walking", 20 * 60, weather=wx(7))), ["cool"])

    def test_an_argument_is_never_a_condition(self):
        # the answer and the card treat `conditions` as news: cool/mild stay out
        self.assertEqual(mode_conditions("walking", 23 * 60, weather=wx(6.7)), [])
        self.assertEqual(mode_conditions("cycling", 12 * 60, weather=wx(18)), [])


class WhatTheAgentSees(unittest.TestCase):
    """A condition the agent can read is a condition it will say, so it only
    gets those of a mode that can be part of the answer."""

    def test_a_named_mode_shows_only_its_own_conditions(self):
        self.assertTrue(conditions_visible("cycling", asked_mode="cycling"))
        self.assertFalse(conditions_visible("driving", asked_mode="cycling"))
        self.assertFalse(conditions_visible("walking", asked_mode="driving"))

    def test_choosing_on_a_walkable_trip_leaves_the_car_out(self):
        short = dict(comparing=True, walking_s=23 * 60)
        self.assertTrue(conditions_visible("walking", **short))
        self.assertTrue(conditions_visible("cycling", **short))
        self.assertFalse(conditions_visible("driving", **short))

    def test_choosing_on_a_long_trip_brings_the_car_in(self):
        self.assertTrue(conditions_visible("driving", comparing=True, walking_s=45 * 60))
        # the router offers no walk at all: too far
        self.assertTrue(conditions_visible("driving", comparing=True, walking_s=None))

    def test_without_either_everything_is_shown(self):
        for mode in ("walking", "cycling", "driving"):
            self.assertTrue(conditions_visible(mode, walking_s=10 * 60))

    def test_the_named_mode_in_any_wording(self):
        self.assertEqual(normalize_mode("Bike"), "cycling")
        self.assertEqual(normalize_mode(" zu Fuß "), "walking")
        self.assertEqual(normalize_mode("car"), "driving")
        self.assertEqual(normalize_mode("tram"), "")
        self.assertEqual(normalize_mode(None), "")


class Air(unittest.TestCase):
    def test_bands(self):
        self.assertEqual(aq_band({"pm25": 9, "no2": 12}), "good")
        self.assertEqual(aq_band({"pm25": 20}), "moderate")
        self.assertEqual(aq_band({"pm25": 9, "no2": 140}), "poor")
        self.assertIsNone(aq_band({}))

    def test_only_poor_air_is_mentioned(self):
        ok = {"found": True, "pollutants": {"pm25": 20}}
        bad = {"found": True, "pollutants": {"pm25": 60}}
        self.assertEqual(mode_conditions("walking", 20 * 60, weather=wx(14), air=ok), [])
        self.assertEqual(kinds(mode_conditions("walking", 20 * 60, weather=wx(14), air=bad)), ["air"])


class Parking(unittest.TestCase):
    FULL = {"name": "Hotel Ratswaage", "free_spots": 0, "total_spots": 75, "distance_m": 120}
    ROOMY = {"name": "Allee Center", "free_spots": 310, "total_spots": 900, "distance_m": 400}

    def test_room_at_the_destination_is_not_news(self):
        picked = pick_parking([self.ROOMY])
        self.assertEqual(picked["state"], "ok")
        self.assertEqual(parking_conditions(picked), [])

    def test_full_garage_comes_with_the_next_one_that_has_room(self):
        picked = pick_parking([self.FULL, self.ROOMY])
        self.assertEqual(picked["state"], "full")
        self.assertEqual(picked["alternative"]["name"], "Allee Center")
        note = parking_conditions(picked)[0]["note"]
        self.assertIn("Hotel Ratswaage", note)
        self.assertIn("full", note)
        self.assertIn("Allee Center", note)

    def test_a_full_garage_far_from_the_destination_is_not_mentioned(self):
        far = dict(self.FULL, distance_m=1600)
        self.assertEqual(parking_conditions(pick_parking([far, self.ROOMY])), [])

    def test_almost_full(self):
        tight = {"name": "City Carré", "free_spots": 4, "total_spots": 300, "distance_m": 200}
        picked = pick_parking([tight])
        self.assertEqual(picked["state"], "tight")
        self.assertIn("almost full", parking_conditions(picked)[0]["note"])

    def test_no_garages(self):
        self.assertEqual(pick_parking([]), {"found": False})
        self.assertEqual(parking_conditions({"found": False}), [])


class Traffic(unittest.TestCase):
    def test_only_a_crawling_stretch_on_the_route_is_mentioned(self):
        traffic = {"slowdowns": [{"street": "Wittenberger Straße", "speed_ratio": 0.07},
                                 {"street": "Gareisstraße", "speed_ratio": 0.36}]}
        note = traffic_conditions(traffic)[0]["note"]
        self.assertIn("Wittenberger Straße", note)
        self.assertNotIn("Gareisstraße", note)

    def test_normal_city_flow_is_not_a_slowdown(self):
        self.assertEqual(traffic_conditions({"slowdowns": [{"street": "X", "speed_ratio": 0.45}]}), [])
        self.assertEqual(traffic_conditions(None), [])

    def test_bands_of_a_segment(self):
        def band(avg, limit=50):
            return summarize_traffic_entity({"id": "Traffic:X", "avgSpeed": avg, "speedLimit": limit})["congestion"]
        self.assertEqual(band(10), "heavy")       # 20 % of the limit
        self.assertEqual(band(20), "moderate")    # 40 %
        self.assertEqual(band(30), "clear")       # 60 %: ordinary flow with signals
        self.assertEqual(summarize_traffic_entity({"id": "Traffic:X", "speedLimit": 50})["basis"],
                         "no_slowdowns_reported")

    def test_street_names_are_readable(self):
        self.assertEqual(street_label("Traffic:WittenbergerStrasse"), "Wittenberger Straße")
        self.assertEqual(street_label("Traffic:Erzbergerstrasse"), "Erzbergerstraße")


class CardPayload(unittest.TestCase):
    PAYLOAD = {"destination_parking": {"found": True, "name": "Tiefgarage Domviertel", "free_spots": 50},
               "traffic": {"congestion": "heavy"}}

    def test_round_trip(self):
        self.assertEqual(unpack_ui(pack_ui(self.PAYLOAD)), self.PAYLOAD)

    def test_not_readable_in_the_tool_result(self):
        blob = pack_ui(self.PAYLOAD)
        self.assertNotIn("Domviertel", blob)
        # plain base64 was readable to the model; the payload must not be
        self.assertNotIn(b"Domviertel", base64.urlsafe_b64decode(blob.encode("ascii")))

    def test_garbage_unpacks_to_nothing(self):
        self.assertEqual(unpack_ui("not a payload"), {})
        self.assertEqual(unpack_ui(None), {})


if __name__ == "__main__":
    unittest.main()
