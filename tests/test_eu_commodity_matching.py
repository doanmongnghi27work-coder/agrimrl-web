import unittest
from unittest.mock import MagicMock, patch
import import_eu_xml as eu
from decimal import Decimal

from import_eu_xml import CommodityMatcher, name_keys, normalize_code, normalize_name


class CommodityMatchingTests(unittest.TestCase):
    def test_code_formats(self):
        for value in ("0163030", "163030", 163030, Decimal("163030.0"),
                      "EU-0163030", "EU/P-0163030", "P0163030",
                      " 0163030 - 000 ", "[EU-0163030]"):
            with self.subTest(value=value):
                self.assertEqual(normalize_code(value), "0163030")
        for value in (None, "", "FI0353", "Mangoes", True, "1234"):
            with self.subTest(value=value):
                self.assertIsNone(normalize_code(value))

    def test_name_formats(self):
        self.assertEqual(normalize_name("  MANGO-es! "), "mangoes")
        self.assertIn("mango", name_keys("Mangoes"))
        self.assertEqual(normalize_name("Xoài"), "xoai")

    def test_code_then_name_and_aliases(self):
        matcher = CommodityMatcher(
            ["commodity_id", "eu_annex_code", "codex_code", "name_en", "aliases"],
            [{"commodity_id": 1, "eu_annex_code": "EU-0163030", "codex_code": "FI0353",
              "name_en": "Mango", "aliases": ["Mangoes", "Mangifera"]},
             {"commodity_id": 2, "eu_annex_code": "0163080", "name_en": "Pineapple",
              "aliases": '["Pineapples", "Ananas"]'}])
        self.assertEqual(matcher.match("163030", "Pineapple"), (1, "code"))
        self.assertEqual(matcher.match("unknown", "Mangoes"), (1, "name"))
        self.assertEqual(matcher.match(None, "ANANAS"), (2, "name"))
        self.assertEqual(matcher.match("0163080-000", ""), (2, "code"))
        self.assertEqual(matcher.match("9999999", "Unknown"), (None, "unmatched"))

    def test_ambiguous_matches_are_not_guessed(self):
        matcher = CommodityMatcher(
            ["commodity_id", "eu_code", "name_en"],
            [{"commodity_id": 1, "eu_code": "0163030", "name_en": "Mango"},
             {"commodity_id": 2, "eu_code": "163030", "name_en": "Other"}])
        self.assertEqual(matcher.match("9999999", "Unknown"), (None, "unmatched"))
        self.assertEqual(matcher.match("0163030", "Mangoes"), (1, "name"))

    def test_no_matches_reports_diagnostics(self):
        matcher = CommodityMatcher(["commodity_id", "name_en"], [])
        sources = [("sample.xml", iter([{"code": "0163030", "product_name": "Mangoes"}]))]
        schema = MagicMock()
        schema.errors = []
        with (patch.object(eu, "introspect_schema", return_value=schema),
              patch.object(eu, "status_policy", return_value={"active": "active", "upcoming": "upcoming", "past": "superseded"}),
              patch.object(eu, "RequiredDefaults"),
              patch.object(eu, "ImportPlan"),
              patch.object(eu, "load_commodity_matcher", return_value=(matcher, [])),
              patch.object(eu, "read_product_catalog", return_value={}),
              patch.object(eu, "iter_sources", return_value=sources)):
            with self.assertRaises(ValueError) as error:
                eu.import_files(MagicMock(), ["sample.xml"])
        self.assertIn("0163030", str(error.exception))
        self.assertIn("Mangoes", str(error.exception))
        self.assertIn("match_counts", str(error.exception))
        self.assertIn("commodity_samples", str(error.exception))


if __name__ == "__main__":
    unittest.main()
