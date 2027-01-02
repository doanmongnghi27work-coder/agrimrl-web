import asyncio
import os
import tempfile
import unittest
from contextlib import contextmanager
from unittest.mock import patch

import openpyxl

os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost/test")

import main
import sync_core8_snapshot as snap


class FakeCursor:
    def __init__(self, responses):
        self.responses = list(responses)
        self.executed = []
        self._last = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=()):
        self.executed.append((query, params))
        if self.responses:
            self._last = self.responses.pop(0)
        else:
            self._last = []

    def fetchone(self):
        if isinstance(self._last, list):
            return self._last[0] if self._last else None
        return self._last

    def fetchall(self):
        return list(self._last) if isinstance(self._last, list) else []


class FakeConnection:
    def __init__(self, responses):
        self.cur = FakeCursor(responses)
        self.committed = False

    def cursor(self):
        return self.cur

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


class MatrixAndSnapshotTests(unittest.TestCase):
    def test_deduplicate_source_preserves_distinct_dates_and_values(self):
        row = {"ingredient_name": "Copper (F)", "mrl_value": 0.01, "valid_from": "2026-01-01"}
        rows = [row, dict(row), {**row, "valid_from": "2027-01-01"}, {**row, "mrl_value": 0.02}]
        self.assertEqual(len(snap.deduplicate_source_rows(rows)), 3)

    def test_read_only_snapshot_comparison_counts_changes(self):
        def record(name, value):
            return {"standard_name_en": name, "mrl_value": value, "is_lod": False,
                    "is_default_mrl": False, "status": "active", "mrl_value_text": None}
        conn = FakeConnection([[record("A", 1), record("B", 2), record("C", 3)]])
        source = [{"ingredient_name": name, "mrl_value": value} for name, value in
                  (("A", 1), ("B", 4), ("D", 5))]
        self.assertEqual(snap.compare_snapshot(conn, "comm-1", "EU", source),
                         {"db_rows": 3, "add": 1, "update": 1, "delete": 1})
        self.assertTrue(conn.cur.executed[0][0].strip().startswith("SELECT"))
        self.assertFalse(conn.committed)

    def test_matrix_ids_cte_excludes_market_ingredient_status_and_keeps_default_mrl(self):
        comm = {"commodity_id": "comm-1", "codex_code": "FI 0345", "name_vi": "Xoài", "name_en": "Mango"}
        ing_rows = [
            {
                "ingredient_id": "ing-1",
                "slug": "abamectin-r",
                "cas_number": None,
                "standard_name_en": "Abamectin (R)",
                "is_banned_in_vn": False,
                "pesticide_type": "",
            },
            {
                "ingredient_id": "ing-2",
                "slug": "azoxystrobin",
                "cas_number": None,
                "standard_name_en": "Azoxystrobin",
                "is_banned_in_vn": False,
                "pesticide_type": "",
            },
        ]
        records = [
            {
                "ingredient_id": "ing-1",
                "market_code": "EU",
                "status": "active",
                "mrl_value": 0.01,
                "mrl_value_text": "0.01*",
                "is_lod": True,
                "is_default_mrl": True,
                "market_residue_definition": "Abamectin (R)",
                "footnotes": "",
                "valid_from": "2026-01-01",
                "document_number": "Reg. (EC) No 396/2005",
                "document_title": "EU MRL",
                "effective_date": "2026-01-01",
                "source_url": "https://example.com",
                "ai_summary_vi": "",
            },
        ]
        statuses = [
            {
                "ingredient_id": "ing-2",
                "market_code": "EU",
                "regulation_status": "allowed",
                "document_number": "DOC-1",
                "document_title": "Status",
                "effective_date": "2026-01-01",
                "source_url": None,
                "ai_summary_vi": None,
            }
        ]
        conn = FakeConnection([
            [],         # ensure_market_status_table CREATE TABLE
            comm,       # commodity lookup
            ing_rows,   # ids CTE + ingredients query
            records,    # mrl_records query
            statuses,   # market_ingredient_status query
        ])

        @contextmanager
        def fake_session():
            yield conn

        with patch.object(main, "db_session", fake_session):
            res = asyncio.run(
                main.get_commodity_matrix(
                    commodity_id="comm-1",
                    markets="EU",
                    q="",
                    only_banned_vn=False,
                    only_regulated=True,
                )
            )

        ids_query = conn.cur.executed[2][0]
        self.assertNotIn("UNION", ids_query)
        self.assertNotIn("market_ingredient_status", ids_query)
        self.assertNotIn("is_default_mrl = FALSE", ids_query)
        self.assertIn("JFCRF Uniform Limit 0.01 mg/kg", ids_query)
        self.assertIn("MFDS Food Code Annex 4 - Default 0.01 mg/kg", ids_query)
        self.assertIn("mrl_value IS NOT NULL", ids_query)
        self.assertEqual(res["total_ingredients"], 1)
        self.assertEqual(res["rows"][0]["standard_name_en"], "Abamectin (R)")
        self.assertEqual(res["rows"][0]["markets"]["EU"]["current_mrl_text"], "0.01*")

    def test_preserves_qualifiers_and_symbolic_mrl_values(self):
        self.assertEqual(snap.clean_raw_name("  Thiophanate-methyl  (R,F) "), "Thiophanate-methyl (R,F)")
        self.assertNotEqual(
            snap.make_exact_slug("Thiophanate-methyl (R)"),
            snap.make_exact_slug("Thiophanate-methyl"),
        )
        p_lod = snap.parse_mrl_raw("0.01*", market_code="EU")
        self.assertEqual(p_lod["mrl_value"], 0.01)
        self.assertEqual(p_lod["mrl_value_text"], "0.01*")
        self.assertTrue(p_lod["is_lod"])
        self.assertTrue(p_lod["is_default_mrl"])

        p_nd = snap.parse_mrl_raw("Not Detected", market_code="JP")
        self.assertIsNone(p_nd["mrl_value"])
        self.assertEqual(p_nd["mrl_value_text"], "Not Detected")

        p_phys = snap.parse_mrl_raw("No more than physiological level contained naturally", market_code="JP")
        self.assertIsNone(p_phys["mrl_value"])
        self.assertEqual(p_phys["mrl_value_text"], "No more than physiological level contained naturally")

        self.assertIsNone(snap.parse_mrl_raw("", market_code="EU"))
        self.assertIsNone(snap.parse_mrl_raw(None, market_code="EU"))

    def test_parse_eu_excel_keeps_001_star_and_skips_blank(self):
        with tempfile.NamedTemporaryFile(suffix=".xlsx", prefix="Export_Pesticide_residue_CurrentMRl_mango_", delete=False) as tf:
            path = tf.name
        try:
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "MRL Values"
            ws.append(["Pesticides Web Version - EU MRLs (File created on 31/12/2026)"])
            ws.append([])
            ws.append(["Pesticide residues and maximum residue levels (mg/kg)"])
            ws.append(["Selected Product: 0163030 - Mangoes"])
            ws.append(["Pesticide Id", "Pesticide residue", "Maximum residue level (mg/kg)"])
            ws.append(["1", "Abamectin (R)", "0.01*"])
            ws.append(["1", "Abamectin (R)", "0.01*"])
            ws.append(["1", "Abamectin (F)", "0.01*"])
            ws.append(["2", "Azoxystrobin", "4"])
            ws.append(["2537", "Triflumezopyrim", None])
            ws.append(["4", "BlankString", "   "])
            wb.save(path)

            parsed = snap.parse_eu_excel(path)
            self.assertIn("Mango", parsed)
            rows = parsed["Mango"]
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[0]["ingredient_name"], "Abamectin (R)")
            self.assertEqual(rows[0]["mrl_value_text"], "0.01*")
            self.assertTrue(rows[0]["is_default_mrl"])
            self.assertEqual(rows[1]["ingredient_name"], "Abamectin (F)")
            self.assertEqual(rows[2]["ingredient_name"], "Azoxystrobin")
            self.assertEqual(rows[2]["mrl_value"], 4.0)
        finally:
            if os.path.exists(path):
                os.unlink(path)


if __name__ == "__main__":
    unittest.main()
