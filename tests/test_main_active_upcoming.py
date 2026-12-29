import os
import unittest
from datetime import date, timedelta

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

from main import build_cell_payload


class ActiveUpcomingPayloadTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
