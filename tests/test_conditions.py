"""Which live conditions are worth saying on a route answer (and which are not)."""
import base64
import unittest

from mcp_servers._conditions import (
    aq_band,
    mode_conditions,
    pack_ui,
    parking_conditions,
    pick_parking,
    traffic_conditions,
    unpack_ui,
    weather_conditions,
)
from mcp_servers._traffic_helpers import street_label, summarize_traffic_entity


def kinds(conditions):
    return [c["kind"] for c in conditions]


def wx(temp, raining=False, rained=False, wind=None):
    return {"found": True, "temperature": temp, "raining": raining, "rained_last_hour": rained, "wind": wind}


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
