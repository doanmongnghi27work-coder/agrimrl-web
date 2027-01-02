import unittest
from unittest.mock import patch
from decimal import Decimal
from pathlib import Path

import openpyxl

from import_eu_xml import CommodityMatcher
import import_mrl_excel
from import_mrl_excel import (
    check_mango_us_samples, expected_name_key, find_header, parse_mrl,
    resolve_commodity, sheet_market_columns, workbook_counts,
)


WORKBOOK = Path(__file__).resolve().parents[1] / "data" / "MRL xuất khẩu trái cây tươi.xlsx"


class ParseMrlTests(unittest.TestCase):
    def test_verification_reports_missing_extra_and_value_mismatch(self):
        expected = [
            ("Acetamiprid", Decimal("0.9"), False, False),
            ("Bifenthrin", Decimal("0.05"), False, False),
        ]
        actual = [
            ("Acetamiprid", Decimal("0.8"), False, False),
            ("Azinphos-ethyl", Decimal("0.02"), False, False),
        ]
        missing, extra, mismatches = import_mrl_excel.compare_verification_records(expected, actual)
        self.assertEqual(missing, ["Bifenthrin"])
        self.assertEqual(extra, ["Azinphos-ethyl"])
        self.assertEqual(mismatches, ["Acetamiprid"])

    def test_dragon_fruit_jp_keeps_both_duplicate_buprofezin_rows_active(self):
        counts, _, _, _ = workbook_counts(WORKBOOK)
        self.assertEqual(counts[("DRAGON FRUIT", "JP")], 254)
        self.assertEqual(import_mrl_excel.imported_excel_status({"active": "active", "past": "superseded"}, True),
                         "active")

    def test_eu_source_guard_matches_sum_of_label_and_short_ingredient_slug(self):
        full = "Azinphos-ethyl (sum of residues expressed as azinphos-ethyl)"
        self.assertEqual(import_mrl_excel.ingredient_match_slugs(full),
                         ["azinphos-ethyl-sum-of-residues-expressed-as-azinphos-ethyl",
                          "azinphos-ethyl"])

    def test_numeric_and_qualifier_values(self):
        self.assertEqual(parse_mrl("0,05"), (Decimal("0.05"), False, False, None))
        self.assertEqual(parse_mrl("< 0,01"), (Decimal("0.01"), True, False, None))
        self.assertEqual(parse_mrl("0.01*"), (Decimal("0.01"), True, False, None))
        self.assertEqual(parse_mrl("0.02 LOQ"), (Decimal("0.02"), True, False, None))
        self.assertEqual(parse_mrl("Mặc định"), (Decimal("0.01"), True, True, None))

    def test_blank_and_unquantified_text_are_skipped(self):
        for value in (None, "", "-", "N/A", "Chưa XĐ", "KPH", "LOD", "LOQ"):
            self.assertIsNone(parse_mrl(value), value)
        self.assertEqual(parse_mrl("Not Detected"), (Decimal("0"), False, False, "Not Detected"))

    def test_real_workbook_header_and_value_sample(self):
        workbook = openpyxl.load_workbook(WORKBOOK, data_only=True, read_only=False)
        self.assertEqual([sheet.title.strip() for sheet in workbook.worksheets], [
            "MANGO", "DRAGON FRUIT", "BANANAS", "PINEAPPLE", "SEEDLESS LIME",
        ])
        for candidate in workbook.worksheets:
            row_number, candidate_headers = find_header(candidate)
            self.assertEqual(row_number, 5, candidate.title)
            self.assertEqual(set(sheet_market_columns(candidate_headers).values()),
                             {"US", "EU", "JP", "CN", "KR", "AUS"})
        sheet = workbook["MANGO"]
        header_row, headers = find_header(sheet)
        self.assertEqual(header_row, 5)
        markets = sheet_market_columns(headers)
        self.assertEqual({headers[i]: market for i, market in markets.items()}, {
            "MRL USA": "US", "MRL EU": "EU", "MRL JP": "JP",
            "MRL CHINA": "CN", "MRL KOREA": "KR", "MRL AUS": "AUS",
        })
        self.assertEqual(sheet.cell(6, 3).value, "1,1-dichloro-2,2-bis(4-ethylphenyl)ethane")
        self.assertEqual(parse_mrl(sheet.cell(6, 5).value), (Decimal("0.01"), False, False, None))
        self.assertIsNone(parse_mrl(sheet.cell(6, 4).value))

    def test_real_workbook_has_all_61_mango_us_values_and_requested_samples(self):
        counts, sheet_names, mango_us, _ = workbook_counts(WORKBOOK)
        self.assertEqual(counts[("MANGO", "US")], 61)
        self.assertEqual(len(mango_us), 61)
        self.assertEqual(check_mango_us_samples(mango_us), [])
        self.assertIn(expected_name_key("DDT/DDE/TDE"), mango_us)
        self.assertIn(expected_name_key("Dichlorvos And Naled"), mango_us)
        self.assertTrue(any("sum of" in name.casefold() for name, *_ in mango_us.values()))
        # Excel stores some values as numeric floats and others as decimal text.
        self.assertEqual(parse_mrl("0.07"), (Decimal("0.07"), False, False, None))
        self.assertEqual(parse_mrl(1.2), (Decimal("1.2"), False, False, None))
        self.assertEqual(set(sheet_names), {
            "MANGO", "DRAGON FRUIT", "BANANAS", "PINEAPPLE", "SEEDLESS LIME",
        })

    def test_duplicate_ingredient_rows_with_distinct_values_are_present(self):
        workbook = openpyxl.load_workbook(WORKBOOK, data_only=True)
        sheet = workbook["DRAGON FRUIT "]
        rows = [row for row in range(6, sheet.max_row + 1)
                if sheet.cell(row, 3).value == "Buprofezin"]
        self.assertEqual(len(rows), 2)
        self.assertEqual([parse_mrl(sheet.cell(row, 6).value)[0] for row in rows],
                         [Decimal("5"), Decimal("0.1")])

    def test_duplicate_names_share_internal_matching_key(self):
        rows = list(import_mrl_excel.workbook_rows(WORKBOOK))
        slugs = import_mrl_excel.workbook_row_slugs(rows)
        duplicate = [row for row in rows if row[0].strip() == "DRAGON FRUIT"
                     and row[3] == "Buprofezin"]
        self.assertEqual(len(duplicate), 2)
        first = (duplicate[0][0].strip(), duplicate[0][2])
        second = (duplicate[1][0].strip(), duplicate[1][2])
        self.assertEqual(slugs[first], slugs[second])
        self.assertEqual(slugs[first], "buprofezin")


class XmlCacheTests(unittest.TestCase):
    def test_xml_index_is_built_once_and_lookup_is_by_normalized_key(self):
        matcher = CommodityMatcher(
            ["commodity_id", "name_en", "name_vi"],
            [{"commodity_id": "mango-id", "name_en": "Mango", "name_vi": "Xoai"}],
        )
        item = {
            "name": "Dichlorvos And Naled (sum of)", "mrl": (Decimal("0.5"),),
            "code": None, "valid_from": __import__("datetime").date(2025, 1, 1),
            "product_name": "Mangoes",
        }
        with patch.object(import_mrl_excel, "input_paths", return_value=["fake.xml"]), \
             patch.object(import_mrl_excel, "iter_sources", return_value=[("fake.xml", [item])]) as parse:
            index = import_mrl_excel.latest_eu_xml_values(matcher)
        self.assertEqual(parse.call_count, 1)
        key = ("mango-id", import_mrl_excel.make_slug(item["name"]))
        self.assertEqual(index[key]["values"], {Decimal("0.5")})
        self.assertIs(index.get(key), index[key])


class CommodityMatchingTests(unittest.TestCase):
    def test_crop_matching_uses_existing_multilingual_normalization(self):
        matcher = CommodityMatcher(
            ["commodity_id", "name_en", "name_vi"],
            [
                {"commodity_id": "mango-id", "name_en": "Mangoes", "name_vi": "Xoài"},
                {"commodity_id": "lime-id", "name_en": "Lime", "name_vi": "Chanh không hạt"},
                {"commodity_id": "herb-lime-id", "name_en": "Lime/linden", "name_vi": None},
                {"commodity_id": "dragon-id", "name_en": "Dragon Fruit", "name_vi": "Thanh long"},
            ],
        )
        self.assertEqual(resolve_commodity(matcher, "MANGO"), ("mango-id", "name"))
        self.assertEqual(resolve_commodity(matcher, "DRAGON FRUIT "), ("dragon-id", "name"))
        self.assertEqual(resolve_commodity(matcher, "SEEDLESS LIME"), ("lime-id", "alias"))
        self.assertIsNone(resolve_commodity(matcher, "PINEAPPLE")[0])


if __name__ == "__main__":
    unittest.main()
