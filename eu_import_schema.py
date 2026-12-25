"""PostgreSQL metadata and preflight for the EU importer."""
from collections import defaultdict
from psycopg2 import sql

TABLES = ("commodities", "active_ingredients", "regulatory_documents", "mrl_records")
REQUIRED_COLUMNS = {
    "commodities": {"commodity_id"},
    "active_ingredients": {"ingredient_id", "slug", "standard_name_en", "cas_number", "is_banned_in_vn"},
    "regulatory_documents": {"document_id", "market_code", "document_number", "title",
                             "published_date", "effective_date", "source_url"},
    "mrl_records": {"ingredient_id", "commodity_id", "established_by_doc_id", "mrl_value",
                    "is_lod", "is_default_mrl", "status", "valid_from",
                    "market_residue_definition", "footnotes", "market_code"},
}


class Schema:
    def __init__(self, columns, constraints, enums, unique_indexes):
        self.columns = columns
        self.constraints = constraints
        self.enums = enums
        self.unique_indexes = unique_indexes
        self.check_cache = {}
        self.primary_key = tuple(
            col for con in constraints["mrl_records"] if con["kind"] == "p"
            for col in con["columns"])
        self.errors = []
        for table, required in REQUIRED_COLUMNS.items():
            missing = required - columns[table].keys()
            if missing:
                self.errors.append(f"{table}: missing {', '.join(sorted(missing))}")
        if not self.primary_key:
            self.errors.append("mrl_records has no primary key")

    def dump(self):
        for table in TABLES:
            cols = self.columns[table]
            print(f"Schema {table}: " + ", ".join(
                f"{name}:{c['data_type']}/{c['udt_name']}"
                f"{' nullable' if c['is_nullable'] == 'YES' else ' not-null'}"
                f"{' default' if c['column_default'] is not None else ''}"
                for name, c in cols.items()), flush=True)
            for name, labels in self.enums[table].items():
                print(f"Enum {table}.{name}: {', '.join(labels)}", flush=True)
            for con in self.constraints[table]:
                print(f"Constraint {table}.{con['name']}: {con['definition']}", flush=True)
            for index in self.unique_indexes[table]:
                print(f"Unique index {table}: {', '.join(index)}", flush=True)

    def is_unique(self, table, columns):
        return tuple(columns) in self.unique_indexes[table] or any(
            c["kind"] in ("p", "u") and tuple(c["columns"]) == tuple(columns)
            for c in self.constraints[table])

    def enum_value(self, table, column, value):
        labels = self.enums[table].get(column)
        if value is not None and labels is not None and str(value) not in labels:
            raise ValueError(f"Invalid enum for {table}.{column}; allowed: {', '.join(labels)}")
        return value

    def accepts(self, cur, table, column, value):
        labels = self.enums[table].get(column)
        if labels is not None and value not in labels:
            return False
        key = (table, column, str(value))
        if key in self.check_cache:
            return self.check_cache[key]
        checks = [c for c in self.constraints[table]
                  if c["kind"] == "c" and c["columns"] == [column] and c["expression"]]
        if not checks:
            self.check_cache[key] = True
            return True
        type_sql = self.columns[table][column]["type_sql"]
        for check in checks:
            cur.execute("SAVEPOINT eu_scalar_check")
            try:
                # Expressions and type names come from PostgreSQL's catalog.
                query = sql.SQL("SELECT ({}) IS NOT FALSE FROM (SELECT %s::{} AS {}) v").format(
                    sql.SQL(check["expression"]), sql.SQL(type_sql), sql.Identifier(column))
                cur.execute(query, (value,))
                ok = next(iter(cur.fetchone().values()))
            except Exception:
                cur.execute("ROLLBACK TO SAVEPOINT eu_scalar_check")
                ok = False
            finally:
                cur.execute("RELEASE SAVEPOINT eu_scalar_check")
            if not ok:
                self.check_cache[key] = False
                return False
        self.check_cache[key] = True
        return True

    def choose(self, cur, table, column, candidates, required=True):
        for value in candidates:
            if self.accepts(cur, table, column, value):
                return value
        if required:
            raise ValueError(f"No compatible value for {table}.{column}; candidates: {', '.join(candidates)}")
        print(f"WARNING: no compatible value for {table}.{column}; operation will be skipped", flush=True)
        return None


def introspect_schema(cur):
    cur.execute("""
        SELECT table_schema, table_name, column_name, data_type, udt_name,
               is_nullable, column_default, is_identity, is_generated
        FROM information_schema.columns
        WHERE table_name = ANY(%s) AND table_schema = ANY(current_schemas(false))
        ORDER BY array_position(current_schemas(false), table_schema::name), ordinal_position
    """, (list(TABLES),))
    columns = {t: {} for t in TABLES}
    schemas = {}
    for row in cur.fetchall():
        table = row["table_name"]
        schemas.setdefault(table, row["table_schema"])
        if row["table_schema"] == schemas[table]:
            columns[table][row["column_name"]] = dict(row)
    cur.execute("""
        SELECT c.relname AS table_name, a.attname AS column_name,
               format_type(a.atttypid, a.atttypmod) AS type_sql,
               array_agg(e.enumlabel ORDER BY e.enumsortorder)
                   FILTER (WHERE e.enumlabel IS NOT NULL) AS labels
        FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_enum e ON e.enumtypid =
            CASE WHEN t.typtype = 'd' THEN t.typbasetype ELSE t.oid END
        WHERE c.oid IN (SELECT to_regclass(x) FROM unnest(%s::text[]) x)
          AND a.attnum > 0 AND NOT a.attisdropped
        GROUP BY c.relname, a.attname, a.atttypid, a.atttypmod
    """, (list(TABLES),))
    enums = {t: {} for t in TABLES}
    for row in cur.fetchall():
        table, col = row["table_name"], row["column_name"]
        if col in columns[table]:
            columns[table][col]["type_sql"] = row["type_sql"]
            if row["labels"]:
                enums[table][col] = tuple(row["labels"])
    cur.execute("""
        SELECT r.relname AS table_name, c.conname AS name, c.contype AS kind,
               pg_get_constraintdef(c.oid, true) AS definition,
               pg_get_expr(c.conbin, c.conrelid) AS expression,
               ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(num, pos)
                     JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.num
                     ORDER BY k.pos) AS columns
        FROM pg_constraint c JOIN pg_class r ON r.oid = c.conrelid
        WHERE c.conrelid IN (SELECT to_regclass(x) FROM unnest(%s::text[]) x)
          AND c.contype IN ('p', 'u', 'f', 'c')
        ORDER BY r.relname, c.conname
    """, (list(TABLES),))
    constraints = {t: [] for t in TABLES}
    for row in cur.fetchall():
        constraints[row["table_name"]].append(dict(row))
    cur.execute("""
        SELECT r.relname AS table_name,
               ARRAY(SELECT a.attname FROM unnest(i.indkey::smallint[]) WITH ORDINALITY k(num, pos)
                     JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.num
                     WHERE k.pos <= i.indnkeyatts ORDER BY k.pos) AS columns
        FROM pg_index i JOIN pg_class r ON r.oid = i.indrelid
        WHERE i.indrelid IN (SELECT to_regclass(x) FROM unnest(%s::text[]) x)
          AND i.indisunique AND i.indisvalid AND i.indpred IS NULL AND i.indexprs IS NULL
    """, (list(TABLES),))
    indexes = {t: [] for t in TABLES}
    for row in cur.fetchall():
        indexes[row["table_name"]].append(tuple(row["columns"]))
    schema = Schema(columns, constraints, enums, indexes)
    schema.dump()
    return schema


def status_policy(cur, schema):
    candidates = {
        "active": ("active",),
        "upcoming": ("upcoming", "scheduled", "pending"),
        "past": ("superseded", "historical", "archived", "replaced", "inactive"),
    }
    policy = {name: schema.choose(cur, "mrl_records", "status", values, required=False)
              for name, values in candidates.items()}
    missing = [name for name, value in policy.items() if value is None]
    if missing:
        raise ValueError("Cannot safely reconcile MRLs; missing status roles: " + ", ".join(missing))
    print("EU MRL status mapping: " + str(policy), flush=True)
    return policy
