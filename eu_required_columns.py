"""Required-column defaults and schema-aware inserts."""
import datetime as dt
import uuid
from collections import Counter

from psycopg2 import sql
from psycopg2.extras import Json

TABLES = ("regulatory_documents", "active_ingredients", "mrl_records")


def load_required_columns(schema):
    result = {t: {n: c for n, c in schema.columns[t].items()
                  if c["is_nullable"] == "NO" and c["is_identity"] == "NO"
                  and c["is_generated"] == "NEVER"} for t in TABLES}
    for table, columns in result.items():
        print(f"{table} required without defaults: " + ", ".join(
            n for n, c in columns.items() if c["column_default"] is None), flush=True)
    return result


class RequiredDefaults:
    def __init__(self, schema, cur, today=None):
        self.schema = schema
        self.cur = cur
        self.required = load_required_columns(schema)
        self.today = today or dt.date.today()
        self.counts = Counter()
        self.publication_fallbacks = 0

    def validate_insert_columns(self, provided):
        for table, columns in self.required.items():
            for column, spec in columns.items():
                if column not in provided[table] and spec["column_default"] is None:
                    self.fallback(table, column, spec, {})

    def fill(self, table, values, log=True):
        values = dict(values)
        for column, spec in self.required[table].items():
            if values.get(column) is not None:
                continue
            if column not in values and spec["column_default"] is not None:
                continue
            value, reason = self.fallback(table, column, spec, values)
            values[column] = value
            if log:
                key = f"{table}.{column} ({reason})"
                if not self.counts[key]:
                    print("Applying required-column fallback: " + key, flush=True)
                self.counts[key] += 1
                if table == "regulatory_documents" and column == "published_date":
                    self.publication_fallbacks += 1
        for column, value in values.items():
            self.schema.enum_value(table, column, value)
        return values

    def fallback(self, table, column, spec, values):
        if table == "regulatory_documents" and column == "published_date":
            effective = values.get("effective_date")
            return (effective, "effective_date") if effective else (self.today, "today")
        if column in ("created_at", "updated_at") and "timestamp" in spec["data_type"]:
            return dt.datetime.now(dt.timezone.utc), "current timestamp"
        keys = {"regulatory_documents": ("document_id",), "active_ingredients": ("ingredient_id",),
                "mrl_records": self.schema.primary_key}
        if keys[table] == (column,) and spec["udt_name"] == "uuid":
            return str(uuid.uuid4()), "new UUID"
        choices = {"document_type": ("regulation", "regulatory", "legislation"),
                   "unit": ("mg/kg",)}
        if column in choices:
            return self.schema.choose(self.cur, table, column, choices[column]), "compatible metadata"
        if column == "aliases":
            if spec["data_type"] in ("json", "jsonb"):
                return Json([]), "empty aliases"
            if spec["data_type"] == "ARRAY":
                return [], "empty aliases"
        if column in ("cas_number", "chemical_group", "pesticide_type", "aliases",
                      "source_url", "ai_summary_vi", "footnotes",
                      "market_residue_definition") and spec["data_type"] in (
                          "text", "character varying", "character"):
            return self.schema.enum_value(table, column, ""), "unknown text"
        raise ValueError(f"No safe fallback for required {table}.{column} ({spec['data_type']})")

    def report(self):
        print(f"Documents using publication-date fallback: {self.publication_fallbacks}", flush=True)
        for key, count in sorted(self.counts.items()):
            print(f"Required fallback {key}: {count}", flush=True)


def insert_statement(table, values, conflict_slug=False, returning=None):
    columns = list(values)
    statement = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder() for _ in columns))
    if conflict_slug:
        statement += sql.SQL(" ON CONFLICT (slug) DO NOTHING")
    if returning:
        statement += sql.SQL(" RETURNING {}").format(sql.Identifier(returning))
    return statement, [values[c] for c in columns]


def insert_row(cur, table, values, defaults, conflict_slug=False, returning=None):
    values = defaults.fill(table, values)
    if conflict_slug and not defaults.schema.is_unique(table, ("slug",)):
        conflict_slug = False
    statement, params = insert_statement(table, values, conflict_slug, returning)
    cur.execute(statement, params)
    return cur.fetchone()[returning] if returning else None
