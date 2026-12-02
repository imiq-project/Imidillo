"""How a place name is matched and which candidate is picked (no database)."""
import unittest

from mcp_servers._place_resolver import (
    _expand_abbreviation,
    _mark_branches,
    _named_after_query,
    decide_place,
    is_self_reference,
    name_similarity,
)

CAMPUS = (52.1389, 11.6474)


def cand(name, lat, lon, type_="POI", curated=False):
    return {"name": name, "type": type_, "lat": lat, "lon": lon, "_curated": curated,
            "nearest_stop": {"name": "Magdeburg X"}}


class Similarity(unittest.TestCase):
    def test_typos_pass_unrelated_words_do_not(self):
        self.assertGreaterEqual(name_similarity("hauptbanhof", "Magdeburg Hauptbahnhof/Kölner Platz"), 0.70)
        self.assertLess(name_similarity("hundeschule", "Hochschule Magdeburg-Stendal"), 0.70)

    def test_house_numbers_are_mandatory(self):
        self.assertEqual(name_similarity("Halberstädter Straße 88", "Halberstädter Straße"), 0.0)

    def test_aliases_count(self):
        self.assertEqual(name_similarity("library", "Building 30", ["library", "ub"]), 1.0)


class Abbreviations(unittest.TestCase):
    def test_uni_prefix_is_spelled_out(self):
        self.assertEqual(_expand_abbreviation("Unibibliothek"), "Universitätsbibliothek")
        self.assertEqual(_expand_abbreviation("Uni Bib"), "Universitätsbibliothek")
        self.assertIsNone(_expand_abbreviation("Universität"))
        self.assertIsNone(_expand_abbreviation("Mensa"))


class SelfReference(unittest.TestCase):
    def test_my_location_is_not_a_place_name(self):
        for text in ("my location", "here", "mein Standort", "hier", "current position"):
            self.assertTrue(is_self_reference(text), text)
        for text in ("Mensa", "the Mensa", "Hauptbahnhof", "my current"):
            self.assertFalse(is_self_reference(text), text)


class Branches(unittest.TestCase):
    def test_a_different_place_cannot_win_by_being_closer(self):
        dom = cand("Magdeburger Dom", 52.1247, 11.6346, "Building")
        restaurant = cand("Dom Shibuya", 52.1300, 11.6270)            # right next to the station
        cands = [dom, restaurant]
        _mark_branches("Dom", cands)
        picked = decide_place(cands, anchor=(52.1305, 11.6265))        # asked from Hauptbahnhof
        self.assertEqual(picked["place"]["name"], "Magdeburger Dom")
        self.assertEqual(picked.get("alternatives"), [])

    def test_chain_branches_are_picked_by_distance(self):
        near = cand("Lidl", 52.1420, 11.6500)
        far = cand("Lidl", 52.1100, 11.6000)
        cands = [far, near]
        _mark_branches("Lidl", cands)
        picked = decide_place(cands, anchor=CAMPUS)
        self.assertEqual((picked["place"]["lat"], picked["place"]["picked_by"]), (52.1420, "nearest"))
        self.assertEqual(len(picked["alternatives"]), 1)

    def test_qualified_twins_are_branches(self):
        cands = [cand("Mensa Uni", 52.1400, 11.6470, curated=True),
                 cand("Mensa Herrenkrug", 52.1410, 11.6750, curated=True)]
        _mark_branches("Mensa", cands)
        self.assertTrue(all(c["_branch"] for c in cands))

    def test_without_an_anchor_the_best_match_stays(self):
        cands = [cand("Lidl", 52.11, 11.60), cand("Lidl", 52.14, 11.65)]
        _mark_branches("Lidl", cands)
        self.assertEqual(decide_place(cands)["place"]["picked_by"], "best_match")

    def test_no_candidates(self):
        self.assertEqual(decide_place([]), {"status": "none"})


class NamedAfter(unittest.TestCase):
    def row(self, name, kind, type_="POI", aliases=()):
        return {"entity_name": name, "entity_type": type_, "entity_kind": kind, "entity_aliases": list(aliases)}

    def test_a_cafe_named_after_the_town_hall_is_not_the_town_hall(self):
        self.assertTrue(_named_after_query("Rathaus", self.row("Rathaus Cafe", "Cafe")))
        self.assertTrue(_named_after_query("Dom", self.row("Dom Shibuya", "Restaurant")))

    def test_asked_for_by_its_own_name_it_is_the_place(self):
        self.assertFalse(_named_after_query("Rathaus Cafe", self.row("Rathaus Cafe", "Cafe")))
        self.assertFalse(_named_after_query("Lidl", self.row("Lidl", "Supermarket")))

    def test_buildings_and_civic_places_are_never_demoted(self):
        self.assertFalse(_named_after_query("Rathaus", self.row("Altes Rathaus", None, type_="Building")))
        self.assertFalse(_named_after_query("Rathaus", self.row("Altes Rathaus", "Townhall")))


if __name__ == "__main__":
    unittest.main()
