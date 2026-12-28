"""Schema-aware importer for market MRL workbooks."""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl
from psycopg2 import sql
from psycopg2.extras import Json

from db_helper import get_db_connection, make_slug
from eu_import_schema import introspect_schema, status_policy
from eu_required_columns import RequiredDefaults, insert_row
from import_eu_xml import (
    CommodityMatcher, alias_values, ingredient_name as eu_ingredient_name, input_paths, iter_sources,
    normalize_code,
)

MARKET_ALIASES = {
    "VN": "VN", "VIETNAM": "VN", "EU": "EU", "EUROPEAN UNION": "EU",
    "US": "US", "USA": "US", "UNITED STATES": "US", "KR": "KR",
    "KOREA": "KR", "SOUTH KOREA": "KR", "JP": "JP", "JAPAN": "JP",
    "CN": "CN", "CHINA": "CN", "CODEX": "CODEX", "AUS": "AUS",
    "AUSTRALIA": "AUS",
}
EMPTY_VALUES = {"", "-", "--", "N/A", "NA", "CH\u01afA X\u0110", "CHUA XD", "KPH"}
INGREDIENT_HEADER = "T\u00caN CH\u1ec8 TI\u00caU"
CAS_RE = re.compile(r"\b\d{2,7}-\d{2}-\d\b")


def parse_mrl(value):
    """Return (Decimal value, is_lod, is_default) or None when not numeric."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        return (number, False, False) if number.is_finite() else None

    text = re.sub(r"\s+", " ", str(value)).strip()
    if text.upper() in EMPTY_VALUES:
        return None
    if text.casefold() == "m\u1eb7c \u0111\u1ecbnh" or text.casefold() == "mac dinh":
        return Decimal("0.01"), True, True

    # LOD/LOQ are flags when paired with a quantity. A bare label has no
    # numeric value and is skipped instead of inventing one.
    lod = "<" in text or "*" in text or bool(re.search(r"\b(?:LOD|LOQ)\b", text, re.I))
    cleaned = text.replace(",", ".")
    match = re.fullmatch(
        r"\s*(?:<\s*)?([0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*(?:\*|LOD|LOQ)?\s*",
        cleaned, re.I,
    )
    if not match:
        return None
    try:
        number = Decimal(match.group(1))
    except InvalidOperation:
        return None
    if not number.is_finite() or number < 0:
        return None
    return number, lod, False


def sheet_market_columns(headers):
    result = {}
    for index, header in enumerate(headers):
        if not isinstance(header, str):
            continue
        match = re.fullmatch(r"\s*MRL\s+(.+?)\s*", header, re.I)
        if not match:
            continue
        label = re.sub(r"\s+", " ", match.group(1)).strip().upper()
        market = MARKET_ALIASES.get(label)
        if market:
            result[index] = market
    return result


def split_aliases(name):
    values = []
    for part in re.findall(r"\(([^()]*)\)", name or ""):
        cleaned = re.sub(r"\s+", " ", part).strip()
        if cleaned and not re.match(r"^(?:sum of|expressed as)\b", cleaned, re.I):
            values.extend(x.strip() for x in re.split(r"\s*/\s*|\s+or\s+", cleaned, flags=re.I) if x.strip())
    return list(dict.fromkeys(values))


def merge_alias_value(old_value, additions, spec):
    current = list(alias_values(old_value))
    merged = list(dict.fromkeys(current + [x for x in additions if x]))
    if spec["data_type"] == "ARRAY":
        return merged
    if spec["data_type"] in ("json", "jsonb"):
        return Json(merged)
    return "; ".join(merged)


def resolve_commodity(matcher, crop_name):
    commodity_id, method = matcher.match(None, crop_name)
    if commodity_id:
        return commodity_id, method
    variants = {
        "seedless lime": ("lime", "limes", "seedless limes"),
        "dragon fruit": ("dragon fruit", "dragon fruits", "pitaya", "pitahaya"),
        "banana": ("banana", "bananas"),
        "pineapple": ("pineapple", "pineapples"),
        "mango": ("mango", "mangos", "mangoes"),
    }
    normalized = " ".join((crop_name or "").casefold().split())
    for variant in variants.get(normalized, ()):
        commodity_id, method = matcher.match(None, variant)
        if commodity_id:
            return commodity_id, "alias"
    return None, "unmatched"


def find_header(sheet):
    # Inspect the initial rows instead of assuming a fixed header row.
    for row_number in range(1, min(sheet.max_row, 30) + 1):
        values = [sheet.cell(row_number, col).value for col in range(1, sheet.max_column + 1)]
        text_values = {str(value).strip().upper() for value in values if value is not None}
        if INGREDIENT_HEADER in text_values and any(
                isinstance(value, str) and value.strip().upper().startswith("MRL ") for value in values):
            return row_number, values
    raise ValueError("No header row with " + INGREDIENT_HEADER + " and MRL market columns in " + sheet.title)


def get_commodity_matcher(cur, schema):
    columns = list(schema.columns["commodities"])
    selected = ["commodity_id"] + [
        name for name in ("codex_code", "name_en", "name_vi", "aliases") if name in columns
    ]
    query = sql.SQL("SELECT {} FROM commodities ORDER BY commodity_id").format(
        sql.SQL(", ").join(map(sql.Identifier, selected)))
    cur.execute(query)
    rows = cur.fetchall()
    return CommodityMatcher(selected, rows), rows


def latest_eu_xml_values(matcher):
    """Index current EU XML values by matched commodity and ingredient slug."""
    latest = {}
    xml_paths = sorted(Path(__file__).resolve().parent.joinpath("data").glob("*.xml"))
    if not xml_paths:
        return {}
    for source_name, records in iter_sources(input_paths([str(path) for path in xml_paths])):
        for item in records:
            if not item.get("name") or not item.get("mrl"):
                continue
            code = normalize_code(item.get("code"))
            valid_from = item.get("valid_from") or dt.date.min
            if valid_from > dt.date.today():
                continue
            commodity_id, _ = matcher.match(code, item.get("product_name", ""))
            targets = matcher.member_targets(code, commodity_id)
            if not targets:
                continue
            key_tail = make_slug(eu_ingredient_name(item["name"]))
            value = item["mrl"][0]
            for commodity_id in targets:
                key = (commodity_id, key_tail)
                previous = latest.get(key)
                if previous is None or valid_from > previous["valid_from"]:
                    latest[key] = {"valid_from": valid_from, "values": {value}, "source": source_name}
                elif valid_from == previous["valid_from"]:
                    previous["values"].add(value)
    return latest


def aliases_from_cell_values(name, cas_number):
    aliases = split_aliases(name)
    if cas_number:
        aliases = [item for item in aliases if item != cas_number]
    return aliases


def upsert_ingredient(cur, schema, defaults, ingredient_cache, name):
    clean_name = re.sub(r"\s+", " ", (name or "").strip())
    slug = make_slug(clean_name)
    if not slug:
        return None, "skipped"
    if slug in ingredient_cache:
        return ingredient_cache[slug], "existing"

    cur.execute("SELECT * FROM active_ingredients WHERE slug = %s LIMIT 1", (slug,))
    existing = cur.fetchone()
    cas_match = CAS_RE.search(clean_name)
    cas_number = cas_match.group(0) if cas_match else None
    if existing:
        ingredient_id = existing["ingredient_id"]
        updates = {}
        if cas_number and "cas_number" in schema.columns["active_ingredients"] and not existing.get("cas_number"):
            updates["cas_number"] = cas_number
        alias_spec = schema.columns["active_ingredients"].get("aliases")
        if alias_spec:
            old_aliases = list(alias_values(existing.get("aliases")))
            additions = aliases_from_cell_values(clean_name, cas_number)
            merged_aliases = list(dict.fromkeys(old_aliases + additions))
            merged = merge_alias_value(existing.get("aliases"), additions, alias_spec)
            if merged_aliases != old_aliases:
                updates["aliases"] = merged
        if updates:
            assignments = sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(column)) for column in updates)
            cur.execute(sql.SQL("UPDATE active_ingredients SET {} WHERE ingredient_id = %s").format(assignments),
                        list(updates.values()) + [ingredient_id])
        ingredient_cache[slug] = ingredient_id
        return ingredient_id, "updated" if updates else "existing"

    values = {"slug": slug, "standard_name_en": clean_name[:100]}
    if "cas_number" in schema.columns["active_ingredients"]:
        values["cas_number"] = cas_number
    if "is_banned_in_vn" in schema.columns["active_ingredients"]:
        values["is_banned_in_vn"] = False
    alias_spec = schema.columns["active_ingredients"].get("aliases")
    if alias_spec:
        values["aliases"] = merge_alias_value(None, aliases_from_cell_values(clean_name, cas_number), alias_spec)
    ingredient_id = insert_row(cur, "active_ingredients", values, defaults,
                               conflict_slug=schema.is_unique("active_ingredients", ("slug",)),
                               returning="ingredient_id")
    if ingredient_id is None:
        cur.execute("SELECT ingredient_id FROM active_ingredients WHERE slug = %s", (slug,))
        row = cur.fetchone()
        ingredient_id = row["ingredient_id"] if row else None
    ingredient_cache[slug] = ingredient_id
    return ingredient_id, "new"


def ensure_document(cur, schema, defaults, market, document_number, title, today):
    cur.execute("SELECT document_id FROM regulatory_documents WHERE market_code = %s AND document_number = %s LIMIT 1",
                (market, document_number))
    existing = cur.fetchone()
    if existing:
        return existing["document_id"]
    values = {
        "market_code": market,
        "document_number": document_number,
        "title": title[:450],
        "published_date": today,
        "effective_date": today,
    }
    if "source_url" in schema.columns["regulatory_documents"]:
        values["source_url"] = None
    return insert_row(cur, "regulatory_documents", values, defaults, returning="document_id")


def upsert_mrl(cur, schema, defaults, ingredient_id, commodity_id, document_id,
               market, parsed, status, today, footnotes):
    value, is_lod, is_default = parsed
    keys = {
        "ingredient_id": ingredient_id,
        "commodity_id": commodity_id,
        "established_by_doc_id": document_id,
        "market_code": market,
    }
    if "valid_from" in schema.columns["mrl_records"]:
        keys["valid_from"] = today
    where = sql.SQL(" AND ").join(sql.SQL("{} = %s").format(sql.Identifier(k)) for k in keys)
    cur.execute(sql.SQL("SELECT {} FROM mrl_records WHERE {} LIMIT 1").format(
        sql.SQL(", ").join(map(sql.Identifier, schema.primary_key)), where), list(keys.values()))
    existing = cur.fetchone()
    values = {
        "ingredient_id": ingredient_id,
        "commodity_id": commodity_id,
        "established_by_doc_id": document_id,
        "market_code": market,
        "mrl_value": value,
        "is_lod": is_lod,
        "is_default_mrl": is_default,
        "status": status,
        "valid_from": today,
        "market_residue_definition": None,
        "footnotes": footnotes or "",
    }
    values = {key: val for key, val in values.items() if key in schema.columns["mrl_records"]}
    values = defaults.fill("mrl_records", values)
    if existing:
        update_columns = [key for key in values if key not in schema.primary_key and key not in keys]
        if update_columns:
            assignments = sql.SQL(", ").join(
                sql.SQL("{} = %s").format(sql.Identifier(key)) for key in update_columns)
            where_pk = sql.SQL(" AND ").join(
                sql.SQL("{} = %s").format(sql.Identifier(key)) for key in schema.primary_key)
            params = [values[key] for key in update_columns] + [existing[key] for key in schema.primary_key]
            cur.execute(sql.SQL("UPDATE mrl_records SET {} WHERE {}").format(assignments, where_pk), params)
        return "updated" if cur.rowcount else "unchanged"
    insert_values = dict(values)
    for key in schema.primary_key:
        if key in insert_values and key not in keys:
            # Primary-key UUID defaults are left to PostgreSQL where available.
            if schema.columns["mrl_records"][key]["column_default"] is not None:
                insert_values.pop(key)
    insert_values = defaults.fill("mrl_records", insert_values)
    statement = sql.SQL("INSERT INTO mrl_records ({}) VALUES ({}) ON CONFLICT DO NOTHING").format(
        sql.SQL(", ").join(map(sql.Identifier, insert_values)),
        sql.SQL(", ").join(sql.Placeholder() for _ in insert_values))
    cur.execute(statement, list(insert_values.values()))
    return "inserted" if cur.rowcount else "skipped"


def workbook_rows(path):
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=False)
    for sheet in workbook.worksheets:
        header_row, headers = find_header(sheet)
        name_column = next((i for i, value in enumerate(headers) if isinstance(value, str)
                            and value.strip().upper() == INGREDIENT_HEADER), None)
        if name_column is None:
            raise ValueError("Missing ingredient-name header in " + sheet.title)
        market_columns = sheet_market_columns(headers)
        if not market_columns:
            raise ValueError("No recognized market headers in " + sheet.title)
        print("SHEET " + sheet.title + " HEADER_ROW " + str(header_row) + " MAP " +
              json.dumps({str(headers[i]): market for i, market in market_columns.items()}, ensure_ascii=True), flush=True)
        for row_number in range(header_row + 1, sheet.max_row + 1):
            row = [sheet.cell(row_number, col).value for col in range(1, sheet.max_column + 1)]
            name = row[name_column] if name_column < len(row) else None
            if not isinstance(name, str) or not name.strip():
                continue
            yield sheet.title, header_row, row_number, re.sub(r"\s+", " ", name).strip(), row, market_columns


def import_workbook(path, dry_run=False):
    path = Path(path)
    if not path.is_file() or path.suffix.lower() != ".xlsx":
        raise ValueError("Workbook path must point to an existing .xlsx file")
    today = dt.date.today()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    document_prefix = "EXCEL-MRL-" + digest
    counts = defaultdict(Counter)
    match_report = defaultdict(Counter)
    ingredient_totals = Counter()
    samples = []
    total_rows = 0

    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('agrimrl:mrl-excel-import'))")
            schema = introspect_schema(cur)
            if schema.errors:
                raise ValueError("Schema errors: " + "; ".join(schema.errors))
            policy = status_policy(cur, schema)
            defaults = RequiredDefaults(schema, cur, today)
            matcher, commodity_rows = get_commodity_matcher(cur, schema)
            commodity_names = {r["commodity_id"]: (r.get("name_en") or r.get("name_vi")) for r in commodity_rows}
            eu_xml_values = latest_eu_xml_values(matcher)
            print("EU XML current value keys " + str(len(eu_xml_values)), flush=True)
            crop_ids = {}
            for sheet_name in openpyxl.load_workbook(path, read_only=True, data_only=True).sheetnames:
                crop = sheet_name.strip()
                commodity_id, method = resolve_commodity(matcher, crop)
                crop_ids[sheet_name] = commodity_id
                match_report[crop][method] += 1
                if commodity_id:
                    print("CROP MATCH " + crop + " -> " + str(commodity_names.get(commodity_id)) + " (" + method + ")", flush=True)
                else:
                    print("CROP UNMATCHED " + crop, flush=True)

            ingredients = {}
            docs = {}
            for sheet_name, header_row, row_number, ingredient_name, row, market_columns in workbook_rows(path):
                total_rows += 1
                commodity_id = crop_ids.get(sheet_name)
                populated = [(market, row[index] if index < len(row) else None)
                             for index, market in market_columns.items()]
                for market, raw_value in populated:
                    if raw_value is None or (isinstance(raw_value, str) and raw_value.strip().upper() in EMPTY_VALUES):
                        continue
                    parsed = parse_mrl(raw_value)
                    market_counts = counts[market]
                    market_counts["read"] += 1
                    if parsed is None:
                        market_counts["skipped"] += 1
                        continue
                    if not commodity_id:
                        market_counts["skipped"] += 1
                        continue
                    if not schema.accepts(cur, "mrl_records", "market_code", market):
                        market_counts["skipped"] += 1
                        print("SKIP unsupported market " + market + " at " + sheet_name + "!" + str(row_number), flush=True)
                        continue
                    if market == "EU":
                        eu_key = (commodity_id, make_slug(eu_ingredient_name(ingredient_name)))
                        xml_value = eu_xml_values.get(eu_key)
                        if xml_value is not None:
                            market_counts["eu_xml_preserved"] += 1
                            if parsed[0] not in xml_value["values"]:
                                market_counts["eu_xml_conflict"] += 1
                                if market_counts["eu_xml_conflict"] <= 20:
                                    print("EU XML VALUE CONFLICT; preserving XML value: " + json.dumps({
                                        "sheet": sheet_name, "row": row_number, "ingredient": ingredient_name,
                                        "excel": str(parsed[0]), "xml_values": sorted(str(x) for x in xml_value["values"]),
                                        "xml_valid_from": str(xml_value["valid_from"]), "xml_source": xml_value["source"],
                                    }, ensure_ascii=True), flush=True)
                            continue
                    ingredient_id, ingredient_change = upsert_ingredient(
                        cur, schema, defaults, ingredients, ingredient_name)
                    if not ingredient_id:
                        market_counts["skipped"] += 1
                        continue
                    market_counts["ingredients_" + ingredient_change] += 1
                    if ingredient_change in ("new", "updated"):
                        ingredient_totals[ingredient_change] += 1
                    document_number = document_prefix + "-" + market
                    if market not in docs:
                        docs[market] = ensure_document(cur, schema, defaults, market,
                                                       document_number,
                                                       "MRL export workbook " + path.name + " [" + market + "]", today)
                    status = policy["active"]
                    record_status = upsert_mrl(cur, schema, defaults, ingredient_id, commodity_id,
                                               docs[market], market, parsed, status, today,
                                               "Source: " + path.name + "; sheet: " + sheet_name +
                                               "; row: " + str(row_number) if parsed[2] else "")
                    market_counts[record_status] += 1
                    if len(samples) < 10:
                        samples.append({"ingredient": ingredient_name, "commodity": commodity_names.get(commodity_id),
                                        "market": market, "mrl_value": str(parsed[0]),
                                        "is_lod": parsed[1], "status": status})
            print("TOTAL ROWS READ " + str(total_rows), flush=True)
            print("INGREDIENT TOTALS " + json.dumps(dict(ingredient_totals), ensure_ascii=True), flush=True)
            print("MARKET COUNTS " + json.dumps({key: dict(value) for key, value in sorted(counts.items())}, ensure_ascii=True), flush=True)
            print("CROP MATCHES " + json.dumps({key: dict(value) for key, value in sorted(match_report.items())}, ensure_ascii=True), flush=True)
            print("SAMPLE IMPORT ROWS " + json.dumps(samples, ensure_ascii=True), flush=True)
        if dry_run:
            conn.rollback()
            print("DRY RUN: transaction rolled back", flush=True)
        else:
            conn.commit()
            print("COMMIT complete", flush=True)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return total_rows, counts


def print_neon_counts():
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            for table in ("commodities", "active_ingredients", "regulatory_documents", "mrl_records"):
                cur.execute(sql.SQL("SELECT count(*) AS n FROM {}").format(sql.Identifier(table)))
                print("NEON " + table + " rows " + str(cur.fetchone()["n"]), flush=True)
            cur.execute("SELECT market_code, count(*) AS n FROM mrl_records GROUP BY market_code ORDER BY market_code")
            for row in cur.fetchall():
                print("NEON mrl_records market " + str(row["market_code"]) + " rows " + str(row["n"]), flush=True)
    finally:
        conn.close()


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=None, help="Workbook path inside data/")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    data_dir = Path(__file__).resolve().parent / "data"
    if args.file:
        relative = Path(args.file)
        if relative.is_absolute() or ".." in relative.parts:
            parser.error("--file must be a path inside data/")
        if relative.parts and relative.parts[0].lower() == "data":
            path = data_dir.parent / relative
        else:
            path = data_dir / relative
        try:
            path.resolve().relative_to(data_dir.resolve())
        except ValueError:
            parser.error("--file must resolve inside data/")
    else:
        files = sorted(data_dir.glob("*.xlsx"))
        if len(files) != 1:
            parser.error("Expected exactly one .xlsx in data/ or pass --file")
        path = files[0]
    import_workbook(path, args.dry_run)


if __name__ == "__main__":
    main()
