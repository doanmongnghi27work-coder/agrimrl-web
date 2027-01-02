"""Report and optionally merge duplicate active ingredient rows safely.

Run without arguments for a read-only report. Pass --apply to commit the merge.
"""
import argparse
import json
from collections import defaultdict

from psycopg2 import sql
from psycopg2.extras import Json, RealDictCursor

from db_helper import (canonical_ingredient_key, ensure_full_ingredient_names,
                       get_db_connection, ingredient_names_match)


def _primary_key(cur, table):
    cur.execute("""
        SELECT array_agg(a.attname ORDER BY k.pos) AS columns
        FROM pg_constraint c
        JOIN unnest(c.conkey) WITH ORDINALITY k(attnum, pos) ON TRUE
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
        WHERE c.contype = 'p' AND c.conrelid = to_regclass(%s)
        GROUP BY c.oid
    """, (table,))
    row = cur.fetchone()
    return list(row["columns"] or []) if row else []


def _foreign_key_tables(cur):
    cur.execute("""
        SELECT DISTINCT kcu.table_name, kcu.column_name
        FROM information_schema.key_column_usage kcu
        JOIN information_schema.constraint_column_usage ccu
          ON ccu.constraint_catalog = kcu.constraint_catalog
         AND ccu.constraint_schema = kcu.constraint_schema
         AND ccu.constraint_name = kcu.constraint_name
        WHERE kcu.constraint_schema = ANY(current_schemas(false))
          AND ccu.table_name = 'active_ingredients'
          AND ccu.column_name = 'ingredient_id'
    """)
    return [(row["table_name"], row["column_name"]) for row in cur.fetchall()]


def _ingredient_groups(rows):
    groups = []
    exact_groups = {}
    truncated_groups = []
    for row in rows:
        raw = str(row["standard_name_en"] or "").strip()
        key = canonical_ingredient_key(raw)
        if not key:
            continue
        is_truncated = len(raw) >= 98 and len(key) >= 90
        match = exact_groups.get(key)
        if match is None and truncated_groups:
            match = next(
                (group for cand_key, group in truncated_groups if key.startswith(cand_key)),
                None,
            )
        if match is None and is_truncated:
            match = next(
                (group for cand_key, group in exact_groups.items() if cand_key.startswith(key)),
                None,
            )
        if match is None:
            group = [row]
            groups.append(group)
            exact_groups[key] = group
            if is_truncated:
                truncated_groups.append((key, group))
        else:
            match.append(row)
    return [group for group in groups if len(group) > 1]


def _name_score(row, official_counts):
    name = (row.get("standard_name_en") or "").strip()
    has_definition = any(tag in name.upper().replace(" ", "") for tag in ("(R,F)", "(R)", "(F)"))
    is_truncated = len(name) >= 100
    return (official_counts.get(str(row["ingredient_id"]), 0) > 0,
            has_definition, not is_truncated, len(name))


def _merge_aliases(cur, keeper_id, duplicate_names):
    cur.execute("""
        SELECT data_type, udt_name FROM information_schema.columns
        WHERE table_name = 'active_ingredients' AND column_name = 'aliases'
          AND table_schema = ANY(current_schemas(false)) LIMIT 1
    """)
    spec = cur.fetchone()
    if not spec:
        return
    cur.execute("SELECT aliases FROM active_ingredients WHERE ingredient_id = %s", (keeper_id,))
    old_value = cur.fetchone()["aliases"]
    if old_value is None:
        current = []
    elif isinstance(old_value, list):
        current = old_value
    elif isinstance(old_value, dict):
        current = list(old_value.values())
    else:
        try:
            decoded = json.loads(old_value) if isinstance(old_value, str) and old_value.lstrip().startswith("[") else old_value
            current = decoded if isinstance(decoded, list) else str(old_value).split(";")
        except (TypeError, ValueError):
            current = str(old_value).split(";")
    merged = list(dict.fromkeys([str(value).strip() for value in current + duplicate_names if str(value).strip()]))
    if spec["data_type"] == "ARRAY":
        value = merged
    elif spec["data_type"] in ("json", "jsonb"):
        value = Json(merged)
    else:
        value = "; ".join(merged)
    cur.execute("UPDATE active_ingredients SET aliases = %s WHERE ingredient_id = %s", (value, keeper_id))


def _delete_by_primary_keys(cur, table, primary_key, rows):
    if not rows:
        return 0
    if len(primary_key) == 1:
        query = sql.SQL("DELETE FROM {} WHERE {}::text = ANY(%s)").format(
            sql.Identifier(table), sql.Identifier(primary_key[0]))
        cur.execute(query, ([str(row[primary_key[0]]) for row in rows],))
        return
    predicates = []
    params = []
    for row in rows:
        predicates.append(sql.SQL("({})").format(sql.SQL(" AND ").join(
            sql.SQL("{}::text = %s").format(sql.Identifier(column)) for column in primary_key)))
        params.extend(str(row[column]) for column in primary_key)
    query = sql.SQL("DELETE FROM {} WHERE {}").format(
        sql.Identifier(table), sql.SQL(" OR ").join(predicates))
    cur.execute(query, params)


def _merge_mrl_records(cur, duplicate_ids, keeper_id):
    if not duplicate_ids:
        return {"mrl_rows_moved": 0, "mrl_rows_collapsed": 0}
    cur.execute("SELECT * FROM mrl_records WHERE ingredient_id::text = ANY(%s)", (duplicate_ids,))
    source_rows = cur.fetchall()
    cur.execute("SELECT * FROM mrl_records WHERE ingredient_id::text = %s", (keeper_id,))
    keeper_rows = cur.fetchall()
    all_rows = keeper_rows + source_rows
    groups = defaultdict(list)
    for row in all_rows:
        groups[(str(row["commodity_id"]), row["market_code"], str(row.get("status") or ""))].append(row)
    pk = _primary_key(cur, "mrl_records")
    if not pk:
        raise RuntimeError("mrl_records has no primary key; refusing merge")
    all_losers = []
    all_winner_updates = []
    for key_rows in groups.values():
        winner = min(key_rows, key=lambda row: (
            float(row["mrl_value"]) if row.get("mrl_value") is not None else float("inf"),
            str(row.get("valid_from") or "")))
        for row in key_rows:
            if row is not winner:
                all_losers.append(row)
        if str(winner["ingredient_id"]) != keeper_id:
            all_winner_updates.append(winner)
    if all_losers:
        _delete_by_primary_keys(cur, "mrl_records", pk, all_losers)
    if all_winner_updates:
        if len(pk) == 1:
            query = sql.SQL("UPDATE mrl_records SET ingredient_id = %s WHERE {}::text = ANY(%s)").format(sql.Identifier(pk[0]))
            cur.execute(query, (keeper_id, [str(row[pk[0]]) for row in all_winner_updates]))
        else:
            for winner in all_winner_updates:
                predicate = sql.SQL(" AND ").join(sql.SQL("{}::text = %s").format(sql.Identifier(col)) for col in pk)
                cur.execute(sql.SQL("UPDATE mrl_records SET ingredient_id = %s WHERE {}").format(predicate),
                            (keeper_id, *[str(winner[col]) for col in pk]))
    return {"mrl_rows_moved": len(all_winner_updates), "mrl_rows_collapsed": len(all_losers)}              


def _merge_market_status(cur, duplicate_ids, keeper_id):
    cur.execute("""
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = ANY(current_schemas(false)) AND table_name = 'market_ingredient_status'
    """)
    if not cur.fetchone():
        return 0
    cur.execute("SELECT * FROM market_ingredient_status WHERE ingredient_id::text = ANY(%s)", (duplicate_ids,))
    rows = cur.fetchall()
    moved = 0
    for row in rows:
        cur.execute("""
            SELECT * FROM market_ingredient_status
            WHERE ingredient_id::text = %s AND market_code = %s LIMIT 1
        """, (keeper_id, row["market_code"]))
        existing = cur.fetchone()
        if existing:
            if row.get("regulation_status") == "banned" and existing.get("regulation_status") != "banned":
                cur.execute("""
                    UPDATE market_ingredient_status
                    SET regulation_status = 'banned', source_document_id = COALESCE(source_document_id, %s), updated_at = NOW()
                    WHERE ingredient_id::text = %s AND market_code = %s
                """, (row.get("source_document_id"), keeper_id, row["market_code"]))
            cur.execute("DELETE FROM market_ingredient_status WHERE ingredient_id::text = %s AND market_code = %s",
                        (str(row["ingredient_id"]), row["market_code"]))
        else:
            cur.execute("UPDATE market_ingredient_status SET ingredient_id = %s WHERE ingredient_id::text = %s AND market_code = %s",
                        (keeper_id, str(row["ingredient_id"]), row["market_code"]))
            moved += 1
    return moved


def audit_or_dedupe(apply=False):
    conn = get_db_connection()
    report = []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM active_ingredients ORDER BY standard_name_en, ingredient_id")
            rows = cur.fetchall()
            groups = _ingredient_groups(rows)
            official = defaultdict(int)
            cur.execute("""
                SELECT mr.ingredient_id::text AS ingredient_id, COUNT(*) AS n
                FROM mrl_records mr
                JOIN regulatory_documents rd ON rd.document_id = mr.established_by_doc_id
                WHERE mr.market_code = 'EU' AND rd.document_number LIKE 'Reg. %'
                GROUP BY mr.ingredient_id
            """)
            official.update({row["ingredient_id"]: row["n"] for row in cur.fetchall()})
            fks = _foreign_key_tables(cur)
            for group in groups:
                keeper = max(group, key=lambda row: _name_score(row, official))
                duplicates = [row for row in group if row is not keeper]
                report.append({
                    "canonical_ingredient_key": canonical_ingredient_key(keeper["standard_name_en"]),
                    "keeper": {"id": str(keeper["ingredient_id"]), "name": keeper["standard_name_en"]},
                    "duplicates": [{"id": str(row["ingredient_id"]), "name": row["standard_name_en"]} for row in duplicates],
                    "foreign_key_tables": [table for table, _ in fks],
                })
            print("DUPLICATE_GROUPS=" + str(len(report)))
            for item in report:
                print(json.dumps(item, ensure_ascii=False, default=str))
            if apply:
                cur.execute("SELECT pg_advisory_xact_lock(hashtext('agrimrl:dedupe-ingredients'))")
                ensure_full_ingredient_names(conn)
                total = len(report)
                for idx, item in enumerate(report, start=1):
                    keeper_id = item["keeper"]["id"]
                    duplicate_ids = [row["id"] for row in item["duplicates"]]
                    print(f"[{idx}/{total}] merging {item['canonical_ingredient_key']} (dups={len(duplicate_ids)})", flush=True)
                    _merge_aliases(cur, keeper_id, [row["name"] for row in item["duplicates"]])
                    counts = _merge_mrl_records(cur, duplicate_ids, keeper_id)
                    status_rows_moved = _merge_market_status(cur, duplicate_ids, keeper_id)
                    handled = {("mrl_records", "ingredient_id"), ("market_ingredient_status", "ingredient_id")}
                    for table, column in fks:
                        if (table, column) in handled:
                            continue
                        if table == "active_ingredients": continue
                        cur.execute(sql.SQL("UPDATE {} SET {} = %s WHERE {}::text = ANY(%s)").format(
                            sql.Identifier(table), sql.Identifier(column), sql.Identifier(column)),
                            (keeper_id, duplicate_ids))
                    cur.execute("DELETE FROM active_ingredients WHERE ingredient_id::text = ANY(%s)", (duplicate_ids,))
                    item["apply_result"] = {**counts, "market_status_rows_moved": status_rows_moved}
                    conn.commit()
                conn.commit()
                print("APPLY=COMMITTED")
            else:
                conn.rollback()
                print("APPLY=DRY_RUN_ROLLED_BACK")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="commit the dedupe transaction")
    args = parser.parse_args()
    audit_or_dedupe(apply=args.apply)


if __name__ == "__main__":
    main()
