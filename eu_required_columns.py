"""Schema-aware defaults for EU import inserts."""
import datetime as dt
import uuid
from collections import Counter

from psycopg2 import sql
from psycopg2.extras import Json

TABLES = ("regulatory_documents", "active_ingredients", "mrl_records")


def load_required_columns(cur):
    cur.execute("""
        SELECT table_schema, table_name, column_name, data_type, udt_name, column_default
        FROM information_schema.columns
        WHERE table_name = ANY(%s) AND table_schema = ANY(current_schemas(false))
          AND is_nullable = 'NO'
          AND is_identity = 'NO' AND is_generated = 'NEVER'
        ORDER BY array_position(current_schemas(false), table_schema::name), ordinal_position
    """, (list(TABLES),))
    rows = cur.fetchall()
    schemas = {}
    result = {table: {} for table in TABLES}
    for row in rows:
        table = row["table_name"]
        schemas.setdefault(table, row["table_schema"])
        if schemas[table] == row["table_schema"]:
            result[table][row["column_name"]] = dict(row)
    for table, columns in result.items():
        no_default = [name for name, spec in columns.items() if spec["column_default"] is None]
        print(f"{table} required without defaults: {', '.join(no_default) or '(none)'}", flush=True)
    return result


class RequiredDefaults:
    def __init__(self, required, today=None, primary_key=()):
        self.required = required
        self.today = today or dt.date.today()
        self.mrl_primary_key = tuple(primary_key)
        self.counts = Counter()
        self.publication_fallbacks = 0

    def validate_insert_columns(self, provided):
        # Check unknown mandatory columns before reading the XML files.
        for table, columns in self.required.items():
            for column, spec in columns.items():
                if column not in provided[table] and spec["column_default"] is None:
                    self.fallback(table, column, spec, {})

    def fill(self, table, values):
        values = dict(values)
        for column, spec in self.required[table].items():
            if values.get(column) is not None:
                continue
            if column not in values and spec.get("column_default") is not None:
                continue
            value, reason = self.fallback(table, column, spec, values)
            values[column] = value
            key = f"{table}.{column} ({reason})"
            if not self.counts[key]:
                print("Applying required-column fallback: " + key, flush=True)
            self.counts[key] += 1
            if table == "regulatory_documents" and column == "published_date":
                self.publication_fallbacks += 1
        return values

    def fallback(self, table, column, spec, values):
        if table == "regulatory_documents" and column == "published_date":
            effective = values.get("effective_date")
            return (effective, "effective_date") if effective else (self.today, "today")
        if column in ("created_at", "updated_at") and "timestamp" in spec["data_type"]:
            return dt.datetime.now(dt.timezone.utc), "current timestamp"
        primary_ids = {"regulatory_documents": ("document_id",),
                       "active_ingredients": ("ingredient_id",),
                       "mrl_records": self.mrl_primary_key}
        if primary_ids[table] == (column,) and spec["udt_name"] == "uuid":
            return str(uuid.uuid4()), "new UUID"
        if column == "document_type":
            return "regulation", "EU regulation"
        if column == "unit":
            return "mg/kg", "MRL unit"
        if column == "aliases":
            if spec["data_type"] in ("json", "jsonb"):
                return Json([]), "empty aliases"
            if spec["data_type"] == "ARRAY":
                return [], "empty aliases"
        # Empty text represents missing descriptive metadata. Never invent
        # foreign keys, numeric MRLs, dates of application or boolean facts.
        if column in ("cas_number", "chemical_group", "pesticide_type", "aliases",
                      "source_url", "ai_summary_vi", "footnotes",
                      "market_residue_definition") and spec["data_type"] in (
                          "text", "character varying", "character"):
            return "", "unknown text"
        raise ValueError(f"No safe fallback for required {table}.{column} "
                         f"({spec['data_type']}); provide a value in the importer")

    def report(self):
        print(f"Documents using publication-date fallback: {self.publication_fallbacks}", flush=True)
        for key, count in sorted(self.counts.items()):
            print(f"Required fallback {key}: {count}", flush=True)


def insert_row(cur, table, values, defaults, conflict_slug=False, returning=None):
    values = defaults.fill(table, values)
    columns = list(values)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns))
    if conflict_slug:
        statement += sql.SQL(" ON CONFLICT (slug) DO NOTHING")
    if returning:
        statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    cur.execute(statement, [values[c] for c in columns])
    return cur.fetchone()[returning] if returning else None
