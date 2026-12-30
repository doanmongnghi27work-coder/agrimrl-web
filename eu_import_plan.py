"""Shared SQL plan for import and rollback-only preflight."""
from decimal import Decimal
import datetime as dt

from psycopg2 import sql
from eu_required_columns import insert_statement

BASE = ("ingredient_id", "commodity_id", "established_by_doc_id", "mrl_value",
        "is_lod", "is_default_mrl", "status", "valid_from",
        "market_residue_definition", "footnotes")


class ImportPlan:
    def __init__(self, schema, defaults, policy):
        self.schema, self.defaults, self.policy = schema, defaults, policy
        required = defaults.required["mrl_records"]
        self.stage_columns = list(BASE) + [
            c for c, spec in required.items()
            if c not in BASE and c != "market_code" and spec["column_default"] is None]
        columns = sql.SQL(", ").join(map(sql.Identifier, self.stage_columns))
        commodity_cols = ["commodity_id"] + [
            c for c in ("codex_code", "name_en", "name_vi") if c in schema.columns["commodities"]]
        self.queries = {
            "commodities": sql.SQL("SELECT {} FROM commodities ORDER BY commodity_id").format(
                sql.SQL(", ").join(map(sql.Identifier, commodity_cols))),
            "ingredients": sql.SQL("SELECT slug, ingredient_id FROM active_ingredients"),
            "find_ingredient": sql.SQL("SELECT ingredient_id FROM active_ingredients WHERE slug = %s"),
            "find_document": sql.SQL("""SELECT document_id FROM regulatory_documents
                WHERE market_code = %s AND document_number = %s LIMIT 1"""),
            "update_document": sql.SQL("""UPDATE regulatory_documents
                SET effective_date = CASE WHEN %s THEN %s ELSE COALESCE(effective_date, %s) END,
                    published_date = COALESCE(published_date, %s),
                    source_url = COALESCE(source_url, %s), title = COALESCE(%s, title)
                WHERE document_id = %s"""),
            "stage": sql.SQL("CREATE TEMP TABLE eu_stage ON COMMIT DROP AS SELECT {} FROM mrl_records WITH NO DATA").format(columns),
            "stage_insert": sql.SQL("INSERT INTO eu_stage VALUES ({})").format(
                sql.SQL(", ").join(sql.Placeholder() for _ in self.stage_columns)),
            "unique": sql.SQL("""CREATE TEMP TABLE eu_unique ON COMMIT DROP AS
                SELECT DISTINCT ON (ingredient_id, commodity_id, established_by_doc_id, valid_from) *
                FROM eu_stage ORDER BY ingredient_id, commodity_id, established_by_doc_id,
                valid_from, mrl_value DESC, is_lod DESC"""),
            "index": sql.SQL("CREATE INDEX ON eu_unique (ingredient_id, commodity_id, established_by_doc_id, valid_from)"),
            "analyze": sql.SQL("ANALYZE eu_unique"),
            "update": sql.SQL("""UPDATE mrl_records m SET mrl_value = s.mrl_value, is_lod = s.is_lod,
                market_residue_definition = COALESCE(s.market_residue_definition, m.market_residue_definition),
                footnotes = COALESCE(s.footnotes, m.footnotes)
                FROM eu_unique s WHERE m.market_code = %s AND m.ingredient_id = s.ingredient_id
                AND m.commodity_id = s.commodity_id AND m.established_by_doc_id = s.established_by_doc_id
                AND m.valid_from = s.valid_from
                AND (m.mrl_value, m.is_lod, m.market_residue_definition, m.footnotes)
                    IS DISTINCT FROM (s.mrl_value, s.is_lod,
                    COALESCE(s.market_residue_definition, m.market_residue_definition),
                    COALESCE(s.footnotes, m.footnotes))"""),
            "insert": sql.SQL("""INSERT INTO mrl_records ({}, market_code)
                SELECT s.*, %s FROM eu_unique s WHERE NOT EXISTS (
                SELECT 1 FROM mrl_records m WHERE m.market_code = %s
                AND m.ingredient_id = s.ingredient_id AND m.commodity_id = s.commodity_id
                AND m.established_by_doc_id = s.established_by_doc_id AND m.valid_from = s.valid_from)
                ON CONFLICT DO NOTHING""").format(columns),
            "missing": sql.SQL("""SELECT count(*) AS missing FROM eu_unique s WHERE NOT EXISTS (
                SELECT 1 FROM mrl_records m WHERE m.market_code = %s
                AND m.ingredient_id = s.ingredient_id AND m.commodity_id = s.commodity_id
                AND m.established_by_doc_id = s.established_by_doc_id AND m.valid_from = s.valid_from)"""),
        }
        pk = schema.primary_key
        selected = sql.SQL(", ").join(sql.SQL("m.{}").format(sql.Identifier(c)) for c in pk)
        descending = sql.SQL(", ").join(sql.SQL("m.{} DESC").format(sql.Identifier(c)) for c in pk)
        same_key = sql.SQL(" AND ").join(
            sql.SQL("w.{} = m.{}").format(sql.Identifier(c), sql.Identifier(c)) for c in pk)
        self.queries["winners"] = sql.SQL("""CREATE TEMP TABLE eu_winners ON COMMIT DROP AS
            SELECT DISTINCT ON (m.ingredient_id, m.commodity_id) {selected}
            FROM mrl_records m
            JOIN regulatory_documents rd ON rd.document_id = m.established_by_doc_id
            WHERE m.market_code = %s AND m.valid_from <= CURRENT_DATE
            AND (m.status::text = %s OR EXISTS (
                SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                AND s.commodity_id = m.commodity_id AND s.established_by_doc_id = m.established_by_doc_id
                AND s.valid_from = m.valid_from))
            AND m.status::text = ANY(%s)
            AND EXISTS (SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                        AND s.commodity_id = m.commodity_id)
            ORDER BY m.ingredient_id, m.commodity_id,
                     CASE WHEN rd.document_number LIKE 'Reg. (EU) %'
                                OR rd.document_number LIKE 'Reg. (EC) %' THEN 0 ELSE 1 END,
                     m.valid_from DESC, {descending}
        """).format(selected=selected, descending=descending)
        self.queries["demote"] = sql.SQL("""UPDATE mrl_records m SET status = %s
            WHERE m.market_code = %s AND m.status::text = %s
            AND EXISTS (SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                        AND s.commodity_id = m.commodity_id)
            AND NOT EXISTS (SELECT 1 FROM eu_winners w WHERE {same_key})""").format(same_key=same_key)
        self.queries["promote"] = sql.SQL("""UPDATE mrl_records m SET status = %s
            WHERE EXISTS (SELECT 1 FROM eu_winners w WHERE {same_key})
            AND m.status::text <> %s""").format(same_key=same_key)

    def params(self, name):
        p = self.policy
        return {
            "update": ("EU",), "insert": ("EU", "EU"), "missing": ("EU",),
            "winners": ("EU", p["active"], [p["active"], p["upcoming"], p["past"]]),
            "demote": (p["past"], "EU", p["active"]),
            "promote": (p["active"], p["active"]),
        }.get(name, ())

    def execute(self, cur, name, params=None):
        cur.execute(self.queries[name], self.params(name) if params is None else params)

    def probe(self, cur):
        """Plan real statements against empty temporary staging tables."""
        today = dt.date.today()
        ingredient = {"slug": "eu-preflight", "standard_name_en": "EU preflight",
                      "cas_number": None, "is_banned_in_vn": False}
        document = {"market_code": "EU", "document_number": "EU preflight",
                    "title": "EU preflight", "published_date": today,
                    "effective_date": today, "source_url": None}
        ingredient = self.defaults.fill("active_ingredients", ingredient, log=False)
        document = self.defaults.fill("regulatory_documents", document, log=False)
        slug_sql, slug_params = insert_statement("active_ingredients", ingredient,
                                                self.schema.is_unique("active_ingredients", ("slug",)))
        doc_sql, doc_params = insert_statement("regulatory_documents", document, returning="document_id")

        def sample_id(table, column):
            typ = self.schema.columns[table][column]["udt_name"]
            return "00000000-0000-0000-0000-000000000001" if typ == "uuid" else (
                1 if typ in ("int2", "int4", "int8", "numeric") else "probe")

        row = dict(zip(BASE, (
            sample_id("mrl_records", "ingredient_id"), sample_id("mrl_records", "commodity_id"),
            sample_id("mrl_records", "established_by_doc_id"), Decimal("0.01"), True, False,
            self.policy["past"], today, "EU preflight", "")))
        row["market_code"] = "EU"
        row = self.defaults.fill("mrl_records", row, log=False)
        stage_params = tuple(row[c] for c in self.stage_columns)
        actions = [
            ("commodities", self.queries["commodities"], (), False),
            ("ingredients", self.queries["ingredients"], (), False),
            ("find_ingredient", self.queries["find_ingredient"], ("eu-preflight",), False),
            ("find_document", self.queries["find_document"], ("EU", "EU preflight"), False),
            ("update_document", self.queries["update_document"], (False, today, today, today, None, None, None), False),
            ("insert_ingredient", slug_sql, slug_params, False),
            ("insert_document", doc_sql, doc_params, False),
            ("stage", self.queries["stage"], (), True),
            ("stage_insert", self.queries["stage_insert"], stage_params, False),
            ("unique", self.queries["unique"], (), True),
            ("index", self.queries["index"], (), True),
            ("analyze", self.queries["analyze"], (), True),
            ("update", self.queries["update"], self.params("update"), False),
            ("insert", self.queries["insert"], self.params("insert"), False),
            ("missing", self.queries["missing"], self.params("missing"), False),
            ("winners", self.queries["winners"], self.params("winners"), True),
            ("demote", self.queries["demote"], self.params("demote"), False),
            ("promote", self.queries["promote"], self.params("promote"), False),
        ]
        errors = []
        cur.execute("SAVEPOINT eu_preflight")
        try:
            for label, statement, params, temporary in actions:
                cur.execute("SAVEPOINT eu_probe")
                try:
                    if label in ("index", "analyze"):
                        cur.execute(statement, params)
                    else:
                        cur.execute(sql.SQL("EXPLAIN ") + statement, params)
                        if temporary:
                            cur.execute(statement, params)
                except Exception as exc:
                    cur.execute("ROLLBACK TO SAVEPOINT eu_probe")
                    message = getattr(getattr(exc, "diag", None), "message_primary", None) or type(exc).__name__
                    errors.append(f"{label}: {message}")
                finally:
                    cur.execute("RELEASE SAVEPOINT eu_probe")
        finally:
            cur.execute("ROLLBACK TO SAVEPOINT eu_preflight")
            cur.execute("RELEASE SAVEPOINT eu_preflight")
        if errors:
            print("EU preflight errors:\n" + "\n".join(errors), flush=True)
            raise ValueError(f"EU SQL preflight failed ({len(errors)} errors)")
        print("EU SQL preflight passed", flush=True)
