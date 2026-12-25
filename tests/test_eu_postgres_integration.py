import datetime as dt
import os
import unittest
import uuid
from decimal import Decimal
from unittest.mock import patch

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

import import_eu_xml as eu


def create_strict_schema(conn):
    schema = "eu_test_" + uuid.uuid4().hex
    with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cur.execute(sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(schema)))
            cur.execute("""
                CREATE TYPE mrl_status_enum AS ENUM ('active', 'upcoming', 'superseded');
                CREATE TYPE document_kind AS ENUM ('regulation', 'notice');
                CREATE TABLE commodities (
                    commodity_id uuid PRIMARY KEY DEFAULT gen_random_uuid(), codex_code text UNIQUE,
                    name_vi text NOT NULL, name_en text NOT NULL);
                CREATE TABLE active_ingredients (
                    ingredient_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    slug text NOT NULL UNIQUE, standard_name_en text NOT NULL,
                    cas_number text, is_banned_in_vn boolean NOT NULL);
                CREATE TABLE regulatory_documents (
                    document_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
                    market_code text NOT NULL, document_number text NOT NULL,
                    title text NOT NULL, published_date date NOT NULL,
                    effective_date date, source_url text,
                    document_type document_kind NOT NULL,
                    UNIQUE (market_code, document_number),
                    CHECK (document_type = 'regulation'));
                CREATE TABLE mrl_records (
                    mrl_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                    ingredient_id uuid NOT NULL REFERENCES active_ingredients,
                    commodity_id uuid NOT NULL REFERENCES commodities,
                    established_by_doc_id uuid NOT NULL REFERENCES regulatory_documents,
                    mrl_value numeric NOT NULL CHECK (mrl_value >= 0),
                    is_lod boolean NOT NULL, is_default_mrl boolean NOT NULL,
                    status mrl_status_enum NOT NULL, valid_from date NOT NULL,
                    market_residue_definition text NOT NULL, footnotes text,
                    market_code text NOT NULL,
                    UNIQUE (ingredient_id, commodity_id, established_by_doc_id, valid_from));
                INSERT INTO commodities (codex_code, name_vi, name_en) VALUES ('FI 0345', 'Xoai', 'Mango');
            """)


class RollbackOnlyConnection:
    """Keep the test schema inside a transaction, even across importer commits."""
    def __init__(self, conn):
        self.conn = conn

    def cursor(self):
        return self.conn.cursor()

    def commit(self):
        with self.conn.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS pg_temp.eu_winners, pg_temp.eu_unique, pg_temp.eu_stage")


@unittest.skipUnless(os.environ.get("EU_TEST_DATABASE_URL"), "Set EU_TEST_DATABASE_URL to a disposable PostgreSQL database")
class PostgreSQLImportTests(unittest.TestCase):
    def test_strict_schema_and_repeat_import(self):
        conn = psycopg2.connect(os.environ["EU_TEST_DATABASE_URL"], cursor_factory=RealDictCursor)
        try:
            create_strict_schema(conn)
            today = dt.date.today()
            def record(doc, start, value):
                return {"code": "0163030", "product_name": "Mangoes", "name": "Carbendazim",
                        "document": doc, "url": None, "published": None, "effective": start,
                        "valid_from": start, "cas": None, "mrl": (Decimal(value), True),
                        "residue": "Carbendazim", "notes": None}

            rows = [record("old", today - dt.timedelta(days=20), "0.1"),
                    record("current", today - dt.timedelta(days=10), "0.05"),
                    record("future", today + dt.timedelta(days=30), "0.01")]
            with patch.object(eu, "iter_sources", side_effect=lambda _: [("test.xml", iter(rows))]):
                first = eu.import_files(RollbackOnlyConnection(conn), [])
                second = eu.import_files(RollbackOnlyConnection(conn), [])
            self.assertEqual(first["inserted"], 3)
            self.assertEqual(second["inserted"], 0)
            self.assertEqual(first["publication_date_fallbacks"], 3)
            from eu_import_schema import introspect_schema
            with conn.cursor() as cur:
                schema = introspect_schema(cur)
                self.assertFalse(schema.accepts(cur, "regulatory_documents", "document_type", "notice"))
                self.assertTrue(schema.accepts(cur, "regulatory_documents", "document_type", "regulation"))
            with conn.cursor() as cur:
                cur.execute("SELECT status::text AS status, count(*) AS n FROM mrl_records GROUP BY 1")
                self.assertEqual({r["status"]: r["n"] for r in cur.fetchall()},
                                 {"active": 1, "upcoming": 1, "superseded": 1})
                cur.execute("UPDATE mrl_records SET valid_from = %s WHERE status::text = %s",
                            (today - dt.timedelta(days=1), "upcoming"))
            from auto_sync_mrl import promote_due_upcoming_records
            promote_due_upcoming_records(RollbackOnlyConnection(conn))
            with conn.cursor() as cur:
                cur.execute("SELECT count(*) AS n FROM mrl_records WHERE status::text = %s", ("active",))
                self.assertEqual(cur.fetchone()["n"], 1)
        finally:
            conn.rollback()
            conn.close()

    def test_verified_document_date_corrects_existing_row(self):
        conn = psycopg2.connect(os.environ["EU_TEST_DATABASE_URL"], cursor_factory=RealDictCursor)
        try:
            create_strict_schema(conn)
            with conn.cursor() as cur:
                cur.execute("""INSERT INTO regulatory_documents
                    (market_code, document_number, title, published_date, effective_date, document_type)
                    VALUES ('EU', 'Reg. (EU) 2026/1546', 'Existing', '2026-07-09',
                            '2026-07-09', 'regulation')""")
            result = eu.import_files(RollbackOnlyConnection(conn), [])
            self.assertEqual(result["inserted"], 3)
            with conn.cursor() as cur:
                cur.execute("""SELECT effective_date FROM regulatory_documents
                    WHERE document_number = 'Reg. (EU) 2026/1546'""")
                self.assertEqual(cur.fetchone()["effective_date"], dt.date(2027, 1, 29))
        finally:
            conn.rollback()
            conn.close()

    def test_preflight_collects_errors_and_leaves_transaction_usable(self):
        from eu_import_schema import introspect_schema, status_policy
        from eu_import_plan import ImportPlan
        from eu_required_columns import RequiredDefaults
        conn = psycopg2.connect(os.environ["EU_TEST_DATABASE_URL"], cursor_factory=RealDictCursor)
        try:
            create_strict_schema(conn)
            with conn.cursor() as cur:
                schema = introspect_schema(cur)
                plan = ImportPlan(schema, RequiredDefaults(schema, cur), status_policy(cur, schema))
                plan.queries["find_document"] = sql.SQL("SELECT absent_column FROM regulatory_documents")
                plan.queries["update_document"] = sql.SQL("UPDATE regulatory_documents SET absent_column = 1")
                with self.assertRaisesRegex(ValueError, "preflight failed \\(2 errors\\)"):
                    plan.probe(cur)
                cur.execute("SELECT 1 AS ok")
                self.assertEqual(cur.fetchone()["ok"], 1)
        finally:
            conn.rollback()
            conn.close()

    @unittest.skipUnless(os.environ.get("EU_TEST_REAL_EXPORTS"), "Set EU_TEST_REAL_EXPORTS to test all XML exports")
    def test_real_exports(self):
        conn = psycopg2.connect(os.environ["EU_TEST_DATABASE_URL"], cursor_factory=RealDictCursor)
        try:
            create_strict_schema(conn)
            paths = eu.input_paths(["data/**/*.xml", "data/**/*.zip"])
            result = eu.import_files(RollbackOnlyConnection(conn), paths)
            self.assertGreater(result["inserted"], 3)
            self.assertGreater(result["matched_by_name"] + result["matched_by_alias"], 0)
            self.assertGreater(result["publication_date_fallbacks"], 0)
        finally:
            conn.rollback()
            conn.close()


if __name__ == "__main__":
    unittest.main()
