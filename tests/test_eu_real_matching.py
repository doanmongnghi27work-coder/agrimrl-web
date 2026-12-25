import glob
import unittest
from import_eu_xml import (CommodityMatcher, group_codes, read_product_catalog, normalize_code, name_keys,
                           EU_ANNEX_NAMES, annex_aliases)


class RealCommodityMatchingTests(unittest.TestCase):
    def test_names_and_codes(self):
        for xml, db in [("Mangoes", "Mango"), ("Tomatoes", "Tomato"),
                        ("Potatoes", "Potato"), ("Berries", "Berry"),
                        ("Passionfruits", "Passion fruit"), ("Limes", "Lime"),
                        ("Bananas", "Banana"), ("Pineapples", "Pineapple"),
                        ("Sweet corns", "Sweet corn")]:
            with self.subTest(xml=xml):
                self.assertTrue(name_keys(xml) & name_keys(db))
        for code in ("0163030", "163030", "EU-0163030", "0163030-000"):
            self.assertEqual(normalize_code(code), "0163030")

    def test_real_schema_and_members(self):
        rows = [
            dict(commodity_id="m", codex_code="FI 0345", name_en="Mango", name_vi="Xoai"),
            dict(commodity_id="d", codex_code=None, name_en="Pitahaya", name_vi="Thanh long"),
            dict(commodity_id="e", codex_code=None, name_en="Edamame", name_vi="Dau nanh rau"),
            dict(commodity_id="s", codex_code=None, name_en="Sweet corn", name_vi="Bap ngot"),
            dict(commodity_id="b", codex_code=None, name_en="Baby corn", name_vi="Bap non"),
        ]
        matcher = CommodityMatcher(["commodity_id", "codex_code", "name_vi", "name_en"], rows)
        catalog = {"0100000": {"Fruits"}, "0163030": {"Mangoes"},
                   "0162040": {"Prickly pears/cactus fruits"}, "0260010": {"Beans (with pods)"},
                   "0234000": {"(d) sweet corn"}}
        matches = matcher.match_catalog(catalog)
        self.assertEqual(matches["0100000"], (None, "group"))
        self.assertEqual(matches["0163030"], ("m", "name"))
        self.assertEqual(matcher.member_targets("0162040", matches["0162040"][0]), ["d"])
        self.assertEqual(matcher.member_targets("0260010", None), ["e"])
        self.assertEqual(set(matcher.member_targets("0234000", matches["0234000"][0])), {"s", "b"})

    def test_qualified_products_and_slash_names(self):
        matcher = CommodityMatcher(["commodity_id", "name_en", "name_vi"], [
            dict(commodity_id=1, name_en="Aubergines/eggplants", name_vi="Cà tím"),
            dict(commodity_id=2, name_en="Beans", name_vi="Đậu"),
            dict(commodity_id=3, name_en="Horseradish (spice)", name_vi=""),
        ])
        self.assertEqual(matcher.match("0231030", "Aubergines/eggplants")[0], 1)
        self.assertEqual(matcher.match("0260020", "Beans (without pods)")[0], None)
        self.assertEqual(matcher.match("0213040", "Horseradishes")[0], None)
        self.assertEqual(matcher.match("1011010", "Muscle")[0], None)

    def test_same_name_in_different_groups_is_ambiguous(self):
        matcher = CommodityMatcher(["commodity_id", "name_en"], [
            dict(commodity_id=1, name_en="Lentils")])
        matches = matcher.match_catalog({"0260050": {"Lentils"}, "0300020": {"Lentils"}})
        self.assertEqual(matches["0260050"], (None, "unmatched"))
        self.assertEqual(matches["0300020"], (None, "unmatched"))

    def test_catalog_aliases_and_accents(self):
        matcher = CommodityMatcher(["commodity_id", "name_en", "name_vi"], [
            dict(commodity_id=1, name_en="Dragon fruit", name_vi="Thanh long"),
            dict(commodity_id=2, name_en="Coconut", name_vi="Dừa"),
            dict(commodity_id=3, name_en="Pineapple", name_vi="Dứa"),
        ])
        self.assertEqual(matcher.match("0162040", "Prickly pears/cactus fruits"), (1, "alias"))
        self.assertEqual(matcher.lookup_name("dứa"), {3})
        self.assertEqual(matcher.lookup_name("dừa"), {2})
        self.assertEqual(matcher.match(None, "Pitahaya (dragon fruit)"), (1, "name"))
        self.assertFalse(annex_aliases("0163030", "Bananas"))

    def test_all_exports_catalog(self):
        paths = sorted(glob.glob("data/eu_mrl*.xml"))
        if not paths:
            self.skipTest("EU exports not present")
        self.assertEqual(len(paths), 8)
        catalog = read_product_catalog(paths)
        self.assertEqual(catalog["0163030"], {"Mangoes"})
        self.assertEqual(catalog["0162040"], {"Prickly pears/cactus fruits"})
        self.assertIn("0100000", group_codes(catalog))
        self.assertNotIn("0163030", group_codes(catalog))
        self.assertGreater(len(catalog), 300)
        self.assertEqual(set(catalog), set(EU_ANNEX_NAMES))
        for code, names in catalog.items():
            entry = EU_ANNEX_NAMES[code]
            self.assertEqual(set(entry["xml_names"]), names)
            if not entry["group"]:
                self.assertTrue(entry["en"], code)
                self.assertTrue(entry["vi"], code)


if __name__ == "__main__":
    unittest.main()
