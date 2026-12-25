"""Preflight checks and schema-aware SQL for the EU importer."""
from psycopg2 import sql

REQUIRED_COLUMNS = {
    "commodities": {"commodity_id"},
    "active_ingredients": {"ingredient_id", "slug", "standard_name_en",
                           "cas_number", "is_banned_in_vn"},
    "regulatory_documents": {"document_id", "market_code", "document_number", "title",
                             "published_date", "effective_date", "source_url"},
    "mrl_records": {"ingredient_id", "commodity_id", "established_by_doc_id", "mrl_value",
                    "is_lod", "is_default_mrl", "status", "valid_from",
                    "market_residue_definition", "footnotes", "market_code"},
}


def validate_columns(rows):
    tables = {}
    for row in rows:
        table = row["table_name"]
        schema, columns = tables.setdefault(table, (row["table_schema"], set()))
        if row["table_schema"] == schema:
            columns.add(row["column_name"])
    missing = []
    for table, expected in REQUIRED_COLUMNS.items():
        if table not in tables:
            missing.append(table + " (table not found)")
        else:
            absent = expected - tables[table][1]
            if absent:
                missing.append(table + ": " + ", ".join(sorted(absent)))
    if missing:
        raise ValueError("EU import schema mismatch: " + "; ".join(missing))
    return tables


def load_import_schema(cur):
    cur.execute("""
        SELECT table_schema, table_name, column_name
        FROM information_schema.columns
        WHERE table_name = ANY(%s) AND table_schema = ANY(current_schemas(false))
        ORDER BY array_position(current_schemas(false), table_schema::name), ordinal_position
    """, (list(REQUIRED_COLUMNS),))
    tables = validate_columns(cur.fetchall())
    cur.execute("""
        SELECT a.attname AS column_name
        FROM pg_constraint c
        CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
        WHERE c.conrelid = to_regclass('mrl_records') AND c.contype = 'p'
        ORDER BY k.position
    """)
    primary_key = tuple(row["column_name"] for row in cur.fetchall())
    if not primary_key:
        raise ValueError("mrl_records has no primary key; cannot reconcile EU records")
    if not set(primary_key) <= tables["mrl_records"][1]:
        raise ValueError("mrl_records primary key does not match discovered columns")
    print("EU schema preflight passed; mrl_records primary key: " + ", ".join(primary_key), flush=True)
    return primary_key


def reconciliation_queries(primary_key):
    if not primary_key:
        raise ValueError("mrl_records primary key is required")
    selected = sql.SQL(", ").join(sql.SQL("m.{}").format(sql.Identifier(c)) for c in primary_key)
    descending = sql.SQL(", ").join(
        sql.SQL("m.{} DESC").format(sql.Identifier(c)) for c in primary_key)
    same_key = sql.SQL(" AND ").join(
        sql.SQL("w.{} = m.{}").format(sql.Identifier(c), sql.Identifier(c)) for c in primary_key)
    return (
        sql.SQL("""
            CREATE TEMP TABLE eu_winners ON COMMIT DROP AS
            SELECT DISTINCT ON (m.ingredient_id, m.commodity_id) {selected}
            FROM mrl_records m
            WHERE m.market_code = 'EU' AND m.valid_from <= CURRENT_DATE
              AND (m.status = 'active' OR EXISTS (
                  SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                    AND s.commodity_id = m.commodity_id
                    AND s.established_by_doc_id = m.established_by_doc_id
                    AND s.valid_from = m.valid_from
              ))
              AND m.status IN ('active', 'superseded', 'historical', 'upcoming')
              AND EXISTS (SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                           AND s.commodity_id = m.commodity_id)
            ORDER BY m.ingredient_id, m.commodity_id, m.valid_from DESC, {descending}
        """).format(selected=selected, descending=descending),
        sql.SQL("""
            UPDATE mrl_records m SET status = 'superseded'
            WHERE m.market_code = 'EU' AND m.status = 'active'
              AND EXISTS (SELECT 1 FROM eu_unique s WHERE s.ingredient_id = m.ingredient_id
                           AND s.commodity_id = m.commodity_id)
              AND NOT EXISTS (SELECT 1 FROM eu_winners w WHERE {same_key})
        """).format(same_key=same_key),
        sql.SQL("""
            UPDATE mrl_records m SET status = 'active'
            WHERE EXISTS (SELECT 1 FROM eu_winners w WHERE {same_key})
              AND m.status <> 'active'
        """).format(same_key=same_key),
    )
