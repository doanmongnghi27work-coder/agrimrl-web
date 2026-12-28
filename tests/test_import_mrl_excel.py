import unittest
from decimal import Decimal
from pathlib import Path

import openpyxl

from import_eu_xml import CommodityMatcher
from import_mrl_excel import find_header, parse_mrl, resolve_commodity, sheet_market_columns


WORKBOOK = Path(__file__).resolve().parents[1] / "data" / "MRL xuất khẩu trái cây tươi.xlsx"


class ParseMrlTests(unittest.TestCase):
    def test_numeric_and_qualifier_values(self):
        self.assertEqual(parse_mrl("0,05"), (Decimal("0.05"), False, False))
        self.assertEqual(parse_mrl("< 0,01"), (Decimal("0.01"), True, False))
        self.assertEqual(parse_mrl("0.01*"), (Decimal("0.01"), True, False))
        self.assertEqual(parse_mrl("0.02 LOQ"), (Decimal("0.02"), True, False))
        self.assertEqual(parse_mrl("Mặc định"), (Decimal("0.01"), True, True))

    def test_blank_and_unquantified_text_are_skipped(self):
        for value in (None, "", "-", "N/A", "Chưa XĐ", "KPH", "LOD", "LOQ", "Not Detected"):
            self.assertIsNone(parse_mrl(value), value)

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
        self.assertEqual(parse_mrl(sheet.cell(6, 5).value), (Decimal("0.01"), False, False))
        self.assertIsNone(parse_mrl(sheet.cell(6, 4).value))


class CommodityMatchingTests(unittest.TestCase):
    def test_crop_matching_uses_existing_multilingual_normalization(self):
        matcher = CommodityMatcher(
            ["commodity_id", "name_en", "name_vi"],
            [
                {"commodity_id": "mango-id", "name_en": "Mangoes", "name_vi": "Xoài"},
                {"commodity_id": "lime-id", "name_en": "Lime", "name_vi": "Chanh không hạt"},
                {"commodity_id": "dragon-id", "name_en": "Dragon Fruit", "name_vi": "Thanh long"},
            ],
        )
        self.assertEqual(resolve_commodity(matcher, "MANGO"), ("mango-id", "name"))
        self.assertEqual(resolve_commodity(matcher, "DRAGON FRUIT "), ("dragon-id", "name"))
        self.assertEqual(resolve_commodity(matcher, "SEEDLESS LIME"), ("lime-id", "alias"))
        self.assertIsNone(resolve_commodity(matcher, "PINEAPPLE")[0])


if __name__ == "__main__":
    unittest.main()
