import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from main import build_cell_payload


class ActiveUpcomingPayloadTests(unittest.TestCase):
    def test_numeric_and_text_mrl_are_both_available(self):
        row = {"status": "active", "valid_from": date.today(),
               "mrl_value": 0.01, "mrl_value_text": "0.01*", "is_lod": True,
               "is_default_mrl": False, "document_number": None,
               "document_title": None, "effective_date": None, "source_url": None,
               "ai_summary_vi": None, "market_residue_definition": None, "footnotes": None}
        cell = build_cell_payload([row], "ingredient-id", "JP")
        self.assertEqual(cell["current_mrl"], 0.01)
        self.assertEqual(cell["current_mrl_text"], "0.01*")
        self.assertTrue(cell["is_lod"])
        row["mrl_value"], row["mrl_value_text"] = 0, "Not Detected"
        cell = build_cell_payload([row], "ingredient-id", "JP")
        self.assertIsNone(cell["current_mrl"])
        self.assertEqual(cell["current_mrl_text"], "Not Detected")

    def test_active_stays_primary_and_future_is_separate(self):
        today = date.today()
        records = [
            {"status": "upcoming", "valid_from": today + timedelta(days=1),
             "mrl_value": 0.01, "is_lod": True, "is_default_mrl": False,
             "document_number": "Reg. (EU) 2026/1546", "market_residue_definition": "A",
             "footnotes": "exception note", "effective_date": today + timedelta(days=1),
             "document_title": "Future limit", "source_url": "https://eur-lex.europa.eu/future",
             "ai_summary_vi": None},
            {"status": "active", "valid_from": today - timedelta(days=1),
             "mrl_value": 10, "is_lod": False, "is_default_mrl": False,
             "document_number": "Reg. (EU) 2026/215", "market_residue_definition": "A",
             "footnotes": None, "effective_date": today - timedelta(days=1),
             "document_title": "Current limit", "source_url": "https://eur-lex.europa.eu/current",
             "ai_summary_vi": None},
        ]
        cell = build_cell_payload(records, "ingredient-id", "EU")
        self.assertEqual(cell["current_mrl"], 10)
        self.assertFalse(cell["is_lod"])
        self.assertEqual(cell["document"]["number"], "Reg. (EU) 2026/215")
        self.assertEqual(cell["upcoming_mrl"], 0.01)
        self.assertTrue(cell["upcoming_is_lod"])
        self.assertEqual(cell["upcoming_doc_number"], "Reg. (EU) 2026/1546")
        self.assertEqual(cell["upcoming_footnotes"], "exception note")

    def test_official_eu_value_wins_over_excel_import_date(self):
        today = date.today()
        records = [
            {"status": "active", "valid_from": today,
             "mrl_value": 0.1, "is_lod": False, "is_default_mrl": False,
             "document_number": "EXCEL-MRL-db38ed075850a2a9-EU",
             "market_residue_definition": "A", "footnotes": None,
             "effective_date": today, "document_title": "Workbook value",
             "source_url": None, "ai_summary_vi": None},
            {"status": "active", "valid_from": today - timedelta(days=100),
             "mrl_value": 0.04, "is_lod": False, "is_default_mrl": False,
             "document_number": "Reg. (EU) 2025/1234",
             "market_residue_definition": "A", "footnotes": None,
             "effective_date": today - timedelta(days=100), "document_title": "EU law",
             "source_url": "https://eur-lex.europa.eu/eli/reg/2025/1234/oj",
             "ai_summary_vi": None},
        ]
        cell = build_cell_payload(records, "ingredient-id", "EU")
        self.assertEqual(cell["current_mrl"], 0.04)
        self.assertEqual(cell["document"]["number"], "Reg. (EU) 2025/1234")


if __name__ == "__main__":
    unittest.main()
