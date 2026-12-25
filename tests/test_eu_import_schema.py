import unittest
from unittest.mock import MagicMock

from eu_import_schema import (
    REQUIRED_COLUMNS, load_import_schema, reconciliation_queries, validate_columns,
)
from eu_required_columns import RequiredDefaults


def schema_rows(primary_key):
    return [
        {"table_schema": "public", "table_name": table, "column_name": column}
        for table, columns in REQUIRED_COLUMNS.items()
        for column in sorted(columns | (set(primary_key) if table == "mrl_records" else set()))
    ]


class ImportSchemaTests(unittest.TestCase):
    def test_alternate_primary_keys(self):
        for key in ("mrl_id", "id"):
            with self.subTest(key=key):
                cur = MagicMock()
                cur.fetchall.side_effect = [schema_rows((key,)), [{"column_name": key}]]
                self.assertEqual(load_import_schema(cur), (key,))
                queries = repr(reconciliation_queries((key,)))
                self.assertIn("Identifier('" + key + "')", queries)
                self.assertNotIn("Identifier('record_id')", queries)

    def test_composite_key(self):
        queries = repr(reconciliation_queries(("id", "partition_key")))
        self.assertIn("Identifier('id')", queries)
        self.assertIn("Identifier('partition_key')", queries)

    def test_missing_column_fails_preflight(self):
        rows = [r for r in schema_rows(("id",))
                if not (r["table_name"] == "mrl_records" and r["column_name"] == "valid_from")]
        with self.assertRaisesRegex(ValueError, "mrl_records: valid_from"):
            validate_columns(rows)

    def test_missing_primary_key_fails_preflight(self):
        cur = MagicMock()
        cur.fetchall.side_effect = [schema_rows(()), []]
        with self.assertRaisesRegex(ValueError, "no primary key"):
            load_import_schema(cur)

    def test_uuid_fallback_uses_discovered_key(self):
        defaults = RequiredDefaults({"mrl_records": {
            "mrl_id": {"udt_name": "uuid", "data_type": "uuid", "column_default": None}
        }}, primary_key=("mrl_id",))
        self.assertTrue(defaults.fill("mrl_records", {})["mrl_id"])


if __name__ == "__main__":
    unittest.main()
