import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from eu_import_schema import REQUIRED_COLUMNS, Schema, status_policy
from eu_import_plan import ImportPlan
from eu_required_columns import RequiredDefaults


def strict_schema(key="mrl_id"):
    columns = {}
    for table, names in REQUIRED_COLUMNS.items():
        columns[table] = {name: {"data_type": "text", "udt_name": "text",
            "is_nullable": "YES", "is_identity": "NO", "is_generated": "NEVER",
            "column_default": None, "type_sql": "text"} for name in names}
    columns["mrl_records"][key] = {"data_type": "bigint", "udt_name": "int8",
        "is_nullable": "NO", "is_identity": "YES", "is_generated": "NEVER",
        "column_default": None, "type_sql": "bigint"}
    constraints = {t: [] for t in columns}
    constraints["mrl_records"].append({"name": "mrl_pk", "kind": "p", "columns": [key],
                                      "definition": "PRIMARY KEY", "expression": None})
    enums = {t: {} for t in columns}
    enums["mrl_records"]["status"] = ("active", "upcoming", "superseded")
    indexes = {t: [] for t in columns}
    return Schema(columns, constraints, enums, indexes)


class ImportSchemaTests(unittest.TestCase):
    def test_strict_status_and_keys(self):
        for key in ("mrl_id", "id"):
            with self.subTest(key=key):
                schema = strict_schema(key)
                self.assertEqual(schema.errors, [])
                policy = status_policy(MagicMock(), schema)
                self.assertEqual(policy["past"], "superseded")
                defaults = RequiredDefaults(schema, MagicMock())
                plan = ImportPlan(schema, defaults, policy)
                queries = repr(plan.queries)
                self.assertIn("Identifier('" + key + "')", queries)
                self.assertNotIn("Identifier('record_id')", queries)
                self.assertNotIn("'historical'", queries)
                self.assertIn("JOIN regulatory_documents rd", queries)
                self.assertIn("rd.document_number LIKE 'Reg. (EU) %%'", queries)
                self.assertIn("source_url = COALESCE(%s, source_url)", queries)
                self.assertIn("effective_date = COALESCE(%s, effective_date)", queries)

    def test_invalid_enum_is_rejected(self):
        schema = strict_schema()
        with self.assertRaisesRegex(ValueError, "Invalid enum"):
            schema.enum_value("mrl_records", "status", "historical")

    def test_missing_column_and_key_reported(self):
        schema = strict_schema()
        del schema.columns["mrl_records"]["valid_from"]
        from eu_import_schema import Schema
        broken = Schema(schema.columns, {t: [] for t in schema.columns}, schema.enums,
                        schema.unique_indexes)
        self.assertTrue(any("valid_from" in e for e in broken.errors))
        self.assertTrue(any("primary key" in e for e in broken.errors))

    def test_probe_collects_errors_and_rolls_back(self):
        schema = strict_schema()
        cur = MagicMock()
        policy = status_policy(cur, schema)
        defaults = RequiredDefaults(schema, cur)
        plan = ImportPlan(schema, defaults, policy)
        def execute(statement, params=()):
            text = repr(statement)
            if "EXPLAIN " in text and "UPDATE regulatory_documents" in text:
                raise RuntimeError("synthetic error")
        cur.execute.side_effect = execute
        with self.assertRaisesRegex(ValueError, "preflight failed"):
            plan.probe(cur)
        calls = repr(cur.execute.call_args_list)
        self.assertIn("ROLLBACK TO SAVEPOINT eu_preflight", calls)
        self.assertIn("RELEASE SAVEPOINT eu_preflight", calls)

    def test_unique_slug_detection(self):
        schema = strict_schema()
        self.assertFalse(schema.is_unique("active_ingredients", ("slug",)))
        schema.unique_indexes["active_ingredients"].append(("slug",))
        self.assertTrue(schema.is_unique("active_ingredients", ("slug",)))


if __name__ == "__main__":
    unittest.main()
