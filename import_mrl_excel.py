"""Schema-aware importer for market MRL workbooks."""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import time
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

import openpyxl
from psycopg2 import sql
from psycopg2.extras import Json, execute_values

from db_helper import (canonical_ingredient_key, ensure_full_ingredient_names, get_db_connection,
                       ingredient_names_match, make_slug)
from eu_import_schema import introspect_schema, status_policy
from eu_required_columns import RequiredDefaults
from import_eu_xml import (
    CommodityMatcher, alias_values, ingredient_name as eu_ingredient_name, input_paths, iter_sources,
    normalize_code, normalize_name,
)

MARKET_ALIASES = {
    "VN": "VN", "VIETNAM": "VN", "EU": "EU", "EUROPEAN UNION": "EU",
    "US": "US", "USA": "US", "UNITED STATES": "US", "KR": "KR",
    "KOREA": "KR", "SOUTH KOREA": "KR", "JP": "JP", "JAPAN": "JP",
    "CN": "CN", "CHINA": "CN", "CODEX": "CODEX", "AUS": "AUS",
    "AUSTRALIA": "AUS",
}
EMPTY_VALUES = {"", "-", "--", "N/A", "NA", "CH\u01afA X\u0110", "CHUA XD", "KPH"}
QUALITATIVE_VALUES = {
    "NOT DETECTED": "Not Detected",
    "NO MORE THAN PHYSIOLOGICAL LEVEL CONTAINED NATURALLY": "No more than physiological level contained naturally",
}
INGREDIENT_HEADER = "T\u00caN CH\u1ec8 TI\u00caU"
CAS_RE = re.compile(r"\b\d{2,7}-\d{2}-\d\b")


def parse_mrl(value):
    """Return a numeric MRL tuple, a qualitative tuple, or None for empty cells."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            return None
        return (number, False, False, None) if number.is_finite() else None

    text = re.sub(r"\s+", " ", str(value)).strip()
    if text.upper() in EMPTY_VALUES:
        return None
    qualitative = QUALITATIVE_VALUES.get(text.upper())
    if qualitative:
        return Decimal("0"), False, False, qualitative
    if text.casefold() == "m\u1eb7c \u0111\u1ecbnh" or text.casefold() == "mac dinh":
        return Decimal("0.01"), True, True, None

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
    return number, lod, False, None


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
        "seedless lime": ("chanh khong hat", "seedless lime", "seedless limes", "lime", "limes"),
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
    started = time.perf_counter()
    latest = {}
    xml_paths = sorted(Path(__file__).resolve().parent.joinpath("data").glob("*.xml"))
    if not xml_paths:
        return {}
    for source_name, records in iter_sources(input_paths([str(path) for path in xml_paths])):
        file_started = time.perf_counter()
        parsed_rows = 0
        for item in records:
            parsed_rows += 1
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
            key_tails = ingredient_match_slugs(item["name"])
            value = item["mrl"][0]
            for commodity_id in targets:
                for key_tail in key_tails:
                    key = (commodity_id, key_tail)
                    previous = latest.get(key)
                    if previous is None or valid_from > previous["valid_from"]:
                        latest[key] = {"valid_from": valid_from, "values": {value}, "source": source_name}
                    elif valid_from == previous["valid_from"]:
                        previous["values"].add(value)
        print("STEP xml_file=" + Path(source_name).name + " rows=" + str(parsed_rows) +
              " elapsed_seconds=" + format(time.perf_counter() - file_started, ".2f"), flush=True)
    print("STEP xml_parse_done files=" + str(len(xml_paths)) + " keys=" + str(len(latest)) +
          " elapsed_seconds=" + format(time.perf_counter() - started, ".2f"), flush=True)
    return latest


def ingredient_match_slugs(name):
    canonical = eu_ingredient_name(name)
    candidates = [name, canonical_ingredient_key(name), canonical]
    folded = canonical.casefold()
    if " (sum of " in folded:
        candidates.append(canonical[:folded.index(" (sum of ")].strip())
    return list(dict.fromkeys(make_slug(value) for value in candidates if make_slug(value)))


def aliases_from_cell_values(name, cas_number):
    aliases = split_aliases(name)
    if cas_number:
        aliases = [item for item in aliases if item != cas_number]
    return aliases


def id_text(value):
    return str(value) if value is not None else None


def bulk_insert(cur, table, rows, columns, returning=(), conflict_sql=None):
    if not rows:
        return []
    statement = sql.SQL("INSERT INTO {} ({}) VALUES %s").format(
        sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns)))
    if conflict_sql:
        statement += sql.SQL(" " + conflict_sql)
    if returning:
        statement += sql.SQL(" RETURNING {} ").format(sql.SQL(", ").join(map(sql.Identifier, returning)))
    values = [tuple(row[column] for column in columns) for row in rows]
    if returning:
        return execute_values(cur, statement, values, page_size=500, fetch=True)
    execute_values(cur, statement, values, page_size=500)
    return []


def bulk_update(cur, table, schema, updates):
    """Batch updates by identical columns; every page contains at most 500 rows."""
    grouped = defaultdict(list)
    for pk_values, changes in updates:
        if changes:
            grouped[tuple(sorted(changes))].append((pk_values, changes))
    pk_columns = list(schema.primary_key) if table == "mrl_records" else [
        "ingredient_id" if table == "active_ingredients" else "document_id"
    ]
    for change_columns, items in grouped.items():
        all_columns = pk_columns + list(change_columns)
        assignments = sql.SQL(", ").join(
            sql.SQL("{} = {}").format(
                sql.Identifier(column),
                sql.SQL("v.{}::uuid").format(sql.Identifier(column))
                if schema.columns[table][column]["udt_name"] == "uuid"
                else sql.SQL("v.{}").format(sql.Identifier(column)))
            for column in change_columns)
        join_sql = sql.SQL(" AND ").join(
            sql.SQL("t.{} = {}").format(
                sql.Identifier(column),
                sql.SQL("v.{}::uuid").format(sql.Identifier(column))
                if schema.columns[table][column]["udt_name"] == "uuid"
                else sql.SQL("v.{}").format(sql.Identifier(column)))
            for column in pk_columns)
        statement = sql.SQL("UPDATE {} AS t SET {} FROM (VALUES %s) AS v ({}) WHERE {}").format(
            sql.Identifier(table), assignments,
            sql.SQL(", ").join(map(sql.Identifier, all_columns)), join_sql)
        values = [tuple(pk_values[column] for column in pk_columns) +
                  tuple(changes[column] for column in change_columns)
                  for pk_values, changes in items]
        execute_values(cur, statement, values, page_size=500)


def workbook_rows(path):
    workbook = openpyxl.load_workbook(path, data_only=True, read_only=False)
    for sheet in workbook.worksheets:
        sheet_name = sheet.title.strip()
        header_row, headers = find_header(sheet)
        name_column = next((i for i, value in enumerate(headers) if isinstance(value, str)
                            and value.strip().upper() == INGREDIENT_HEADER), None)
        if name_column is None:
            raise ValueError("Missing ingredient-name header in " + sheet_name)
        market_columns = sheet_market_columns(headers)
        if not market_columns:
            raise ValueError("No recognized market headers in " + sheet_name)
        print("SHEET " + sheet_name + " HEADER_ROW " + str(header_row) + " MAP " +
              json.dumps({str(headers[i]): market for i, market in market_columns.items()}, ensure_ascii=True), flush=True)
        for row_number in range(header_row + 1, sheet.max_row + 1):
            row = [sheet.cell(row_number, col).value for col in range(1, sheet.max_column + 1)]
            name = row[name_column] if name_column < len(row) else None
            if not isinstance(name, str) or not name.strip():
                continue
            yield sheet_name, header_row, row_number, re.sub(r"\s+", " ", name).strip(), row, market_columns


def workbook_row_slugs(excel_rows):
    """Use internal canonical keys for sheet-local matching, never for display."""
    result = {}
    for sheet_name, _, row_number, ingredient, _, _ in excel_rows:
        crop = sheet_name.strip()
        base_slug = canonical_ingredient_key(ingredient)
        result[(crop, row_number)] = base_slug
    return result


MANGO_US_EXPECTED = {
    "Carfentrazone-ethyl": "0.1", "Cyantraniliprole": "0.7", "Cyprodinil": "1.2",
    "Cyromazine": "0.5", "Chlorantraniliprole": "4.0", "Chlorothalonil": "1.0",
    "DDT/DDE/TDE": "0.2", "Dichlorvos And Naled": "0.5", "Difenoconazole": "0.07",
    "Endothall": "5.0", "Etofenprox": "5.0", "Etoxazole": "0.2",
    "Fenpropathrin": "1.0", "Fenpyroximate": "0.6", "Ferbam": "4.0",
    "Fludioxonil": "8.0", "Fluopyram": "1.0", "Flupyradifurone": "0.6",
    "Fluridone": "0.1", "Fluxapyroxad": "0.7", "Glufosinate": "0.2", "Glyphosate": "0.2",
}


def expected_name_key(value):
    text = re.sub(r"\s+", " ", (value or "").casefold().replace("v\u00e0", "and"))
    text = re.sub(r"\s*[,/]\s*", " and ", text)
    return normalize_name(text)


def workbook_counts(path):
    counts = Counter()
    sheet_names = []
    mango_us = {}
    total_rows = 0
    unique_cells = {}
    for sheet_name, _, _, name, row, market_columns in workbook_rows(path):
        total_rows += 1
        clean_sheet_name = sheet_name.strip()
        if clean_sheet_name not in sheet_names:
            sheet_names.append(clean_sheet_name)
        for index, market in market_columns.items():
            if index >= len(row):
                continue
            parsed = parse_mrl(row[index])
            if parsed is None:
                continue
            key = (clean_sheet_name, market, canonical_ingredient_key(name))
            previous = unique_cells.get(key)
            if previous is None or (parsed[3] is None and previous[1][3] is not None) or (
                    parsed[3] is None and previous[1][3] is None and parsed[0] < previous[1][0]):
                unique_cells[key] = (name, parsed)
            if clean_sheet_name == "MANGO" and market == "US":
                mango_us[expected_name_key(name)] = (name, parsed[0], parsed[1], parsed[2])
    for sheet_name, market, _ in unique_cells:
        counts[(sheet_name, market)] += 1
    return counts, sheet_names, mango_us, total_rows


def check_mango_us_samples(samples):
    missing = []
    for expected_name, expected_value in MANGO_US_EXPECTED.items():
        key = expected_name_key(expected_name)
        candidates = [row for name_key, row in samples.items()
                      if name_key == key or name_key.startswith(key)]
        if not candidates or all(value != Decimal(expected_value) or is_default for _, value, _, is_default in candidates):
            missing.append(expected_name)
    return missing


def expected_verification_records(path):
    records_by_key = {}
    for sheet, _, _, name, row, columns in workbook_rows(path):
        for index, market in columns.items():
            parsed = parse_mrl(row[index] if index < len(row) else None)
            if parsed is not None:
                key = (sheet.strip(), market, canonical_ingredient_key(name))
                previous = records_by_key.get(key)
                if previous is None or (parsed[3] is None and previous[1][3] is not None) or (
                        parsed[3] is None and previous[1][3] is None and parsed[0] < previous[1][0]):
                    records_by_key[key] = (name, parsed)
    records = defaultdict(list)
    for (sheet, market, _), (name, parsed) in records_by_key.items():
        records[(sheet, market)].append((name, *parsed))
    return records


def compare_verification_records(expected, actual):
    """Compare ingredient sets and each value/flag while reporting surplus DB rows."""
    def grouped(rows):
        result = defaultdict(Counter)
        names = {}
        for item in rows:
            name, value, is_lod, is_default = item[:4]
            value_text = item[4] if len(item) > 4 else None
            key = canonical_ingredient_key(name)
            names.setdefault(key, name)
            result[key][(Decimal(str(value)), bool(is_lod), bool(is_default), value_text)] += 1
        return result, names

    expected_by_name, expected_labels = grouped(expected)
    actual_by_name, actual_labels = grouped(actual)
    expected_names, actual_names = set(expected_by_name), set(actual_by_name)
    missing = [expected_labels[key] for key in sorted(expected_names - actual_names)]
    extra = [actual_labels[key] for key in sorted(actual_names - expected_names)]
    mismatches = []
    for key in sorted(expected_names & actual_names):
        if expected_by_name[key] != actual_by_name[key]:
            mismatches.append(expected_labels[key])
    return missing, extra, mismatches


def imported_excel_status(policy, duplicate=False):
    # Duplicate source names have already been reduced to the strictest value.
    return policy["active"]


def render_json(url, timeout=60, attempts=3):
    last_error = None
    for attempt in range(attempts):
        try:
            with urlopen(url, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1 + attempt * 2)
    raise last_error


def load_db_cache(cur, markets, commodity_ids, pending):
    cur.execute("SELECT * FROM active_ingredients")
    active_rows = cur.fetchall()
    active_by_slug = {canonical_ingredient_key(row.get("standard_name_en")): row for row in active_rows}
    cur.execute("SELECT * FROM regulatory_documents")
    document_rows = cur.fetchall()
    documents = {(row["market_code"], row["document_number"]): row for row in document_rows}
    ingredient_ids = sorted({id_text(match_cached_ingredient(active_by_slug, record["name"])["ingredient_id"])
                             for record in pending.values()
                             if match_cached_ingredient(active_by_slug, record["name"]) is not None})
    selected_commodity_ids = sorted({id_text(value) for value in commodity_ids if value})
    if ingredient_ids and selected_commodity_ids:
        cur.execute("""
            SELECT * FROM mrl_records
            WHERE ingredient_id = ANY(%s::uuid[])
              AND commodity_id = ANY(%s::uuid[])
              AND market_code = ANY(%s)
        """, (ingredient_ids, selected_commodity_ids, sorted(markets)))
        mrl_rows = cur.fetchall()
    else:
        mrl_rows = []
    mrl_by_combo = defaultdict(list)
    mrl_by_source = defaultdict(list)
    for row in mrl_rows:
        key = (id_text(row["ingredient_id"]), id_text(row["commodity_id"]), row["market_code"])
        mrl_by_combo[key].append(row)
        source_key = (id_text(row["commodity_id"]), row["market_code"],
                      id_text(row.get("established_by_doc_id")), row.get("footnotes"))
        if row.get("footnotes"):
            mrl_by_source[source_key].append(row)
    return active_by_slug, documents, mrl_by_combo, mrl_by_source


def match_cached_ingredient(cache, name):
    exact = cache.get(canonical_ingredient_key(name))
    if exact:
        return exact
    return next((row for row in cache.values()
                 if ingredient_names_match(name, row.get("standard_name_en"))), None)


def import_workbook(path, dry_run=False):
    path = Path(path)
    if not path.is_file() or path.suffix.lower() != ".xlsx":
        raise ValueError("Workbook path must point to an existing .xlsx file")
    run_started = time.perf_counter()
    today = dt.date.today()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    document_prefix = "EXCEL-MRL-" + digest
    counts = defaultdict(Counter)
    conflict_samples = []
    match_report = {}
    sample_rows = []
    pending = {}
    sheet_names = []
    total_rows = 0
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('agrimrl:mrl-excel-import'))")
            ensure_full_ingredient_names(conn)
            cur.execute("ALTER TABLE mrl_records ADD COLUMN IF NOT EXISTS mrl_value_text TEXT")
            schema = introspect_schema(cur)
            if schema.errors:
                raise ValueError("Schema errors: " + "; ".join(schema.errors))
            policy = status_policy(cur, schema)
            defaults = RequiredDefaults(schema, cur, today)

            step_started = time.perf_counter()
            matcher, commodity_rows = get_commodity_matcher(cur, schema)
            commodity_names = {id_text(row["commodity_id"]): (row.get("name_en") or row.get("name_vi"))
                               for row in commodity_rows}
            crop_ids = {}
            for crop_name in ("MANGO", "DRAGON FRUIT", "BANANAS", "PINEAPPLE", "SEEDLESS LIME"):
                commodity_id, method = resolve_commodity(matcher, crop_name)
                crop_ids[crop_name] = id_text(commodity_id)
                match_report[crop_name] = {"method": method, "commodity": commodity_names.get(id_text(commodity_id))}
            print("STEP load_commodity_cache rows=" + str(len(commodity_rows)) +
                  " elapsed_seconds=" + format(time.perf_counter() - step_started, ".2f"), flush=True)
            print("CROP MATCHES " + json.dumps(match_report, ensure_ascii=True), flush=True)

            eu_xml_values = latest_eu_xml_values(matcher)

            step_started = time.perf_counter()
            market_support = {market: schema.accepts(cur, "mrl_records", "market_code", market)
                              for market in MARKET_ALIASES.values()}
            excel_rows = list(workbook_rows(path))
            total_rows = len(excel_rows)
            seen_mrl_keys = set()
            row_slugs = workbook_row_slugs(excel_rows)
            for sheet_name, _, row_number, ingredient, row, market_columns in excel_rows:
                crop = sheet_name.strip()
                if crop not in sheet_names:
                    sheet_names.append(crop)
                commodity_id = crop_ids.get(crop)
                if not commodity_id:
                    raise ValueError("No commodity match for Excel sheet " + crop)
                for index, market in market_columns.items():
                    if index >= len(row):
                        continue
                    parsed = parse_mrl(row[index])
                    if parsed is None:
                        continue
                    counts[(crop, market)]["excel_count"] += 1
                    if not market_support.get(market, False):
                        counts[(crop, market)]["skipped_unsupported_market"] += 1
                        continue
                    if market == "EU":
                        xml_value = next((eu_xml_values.get((commodity_id, candidate))
                                          for candidate in ingredient_match_slugs(ingredient)
                                          if eu_xml_values.get((commodity_id, candidate)) is not None), None)
                        if xml_value is not None:
                            counts[(crop, market)]["eu_xml_preserved"] += 1
                            if parsed[0] not in xml_value["values"]:
                                counts[(crop, market)]["eu_xml_conflict"] += 1
                                if len(conflict_samples) < 15:
                                    conflict_samples.append({
                                        "crop": crop, "row": row_number, "ingredient": ingredient,
                                        "excel": str(parsed[0]), "xml": sorted(str(x) for x in xml_value["values"]),
                                    })
                            continue
                    slug = row_slugs[(crop, row_number)]
                    if not slug:
                        counts[(crop, market)]["skipped_empty_name"] += 1
                        continue
                    key = (slug, commodity_id, market)
                    duplicate_key = (canonical_ingredient_key(ingredient), commodity_id, market)
                    is_duplicate = duplicate_key in seen_mrl_keys
                    seen_mrl_keys.add(duplicate_key)
                    record = {"slug": slug, "name": ingredient, "commodity_id": commodity_id,
                              "market": market, "parsed": parsed, "crop": crop, "row": row_number,
                              "duplicate": is_duplicate}
                    old_record = pending.get(key)
                    if old_record is None or (parsed[3] is None and old_record["parsed"][3] is not None) or (
                            parsed[3] is None and old_record["parsed"][3] is None and parsed[0] < old_record["parsed"][0]):
                        pending[key] = record
            print("STEP excel_read sheets=" + str(len(sheet_names)) + " rows=" + str(total_rows) +
                  " valid_mrl_cells=" + str(sum(x["excel_count"] for x in counts.values())) +
                  " elapsed_seconds=" + format(time.perf_counter() - step_started, ".2f"), flush=True)
            print("AUS handling=" + ("stored in Neon and available in frontend"
                                     if market_support.get("AUS") else
                                     "skipped because Neon schema does not accept AUS"), flush=True)

            step_started = time.perf_counter()
            markets = {record["market"] for record in pending.values()}
            active_by_slug, documents, mrl_by_combo, mrl_by_source = load_db_cache(
                cur, markets, crop_ids.values(), pending)
            print("STEP load_db_cache active_ingredients=" + str(len(active_by_slug)) +
                  " regulatory_documents=" + str(len(documents)) +
                  " mrl_records=" + str(sum(len(rows) for rows in mrl_by_combo.values())) +
                  " elapsed_seconds=" + format(time.perf_counter() - step_started, ".2f"), flush=True)

            step_started = time.perf_counter()
            ingredient_inputs = {}
            for record in pending.values():
                ingredient_inputs.setdefault(record["slug"], record["name"])
            ingredient_new = []
            ingredient_updates = []
            for slug, name in ingredient_inputs.items():
                cas_match = CAS_RE.search(name)
                cas_number = cas_match.group(0) if cas_match else None
                additions = aliases_from_cell_values(name, cas_number)
                existing = match_cached_ingredient(active_by_slug, name)
                if existing:
                    changes = {}
                    if cas_number and "cas_number" in schema.columns["active_ingredients"] and not existing.get("cas_number"):
                        changes["cas_number"] = cas_number
                    alias_spec = schema.columns["active_ingredients"].get("aliases")
                    if alias_spec:
                        old_aliases = list(alias_values(existing.get("aliases")))
                        merged_aliases = list(dict.fromkeys(old_aliases + additions))
                        if merged_aliases != old_aliases:
                            changes["aliases"] = merge_alias_value(existing.get("aliases"), additions, alias_spec)
                    if changes:
                        ingredient_updates.append(({"ingredient_id": existing["ingredient_id"]}, changes))
                        existing.update(changes)
                else:
                    values = {"slug": make_slug(canonical_ingredient_key(name)), "standard_name_en": name}
                    if "cas_number" in schema.columns["active_ingredients"]:
                        values["cas_number"] = cas_number
                    if "is_banned_in_vn" in schema.columns["active_ingredients"]:
                        values["is_banned_in_vn"] = False
                    alias_spec = schema.columns["active_ingredients"].get("aliases")
                    if alias_spec:
                        values["aliases"] = merge_alias_value(None, additions, alias_spec)
                    ingredient_new.append(defaults.fill("active_ingredients", values))
            bulk_update(cur, "active_ingredients", schema, ingredient_updates)
            ingredient_returning = ("ingredient_id", "slug")
            ingredient_conflict = "ON CONFLICT (slug) DO NOTHING" if schema.is_unique("active_ingredients", ("slug",)) else None
            inserted_ingredients = bulk_insert(cur, "active_ingredients", ingredient_new,
                                               list(ingredient_new[0]) if ingredient_new else [],
                                               ingredient_returning, ingredient_conflict)
            # Refresh the canonical lookup while retaining every source spelling in standard_name_en.
            cur.execute("SELECT * FROM active_ingredients")
            active_by_slug = {canonical_ingredient_key(row.get("standard_name_en")): row for row in cur.fetchall()}
            print("STEP active_ingredients_upsert new=" + str(len(inserted_ingredients)) +
                  " updated=" + str(len(ingredient_updates)) + " elapsed_seconds=" +
                  format(time.perf_counter() - step_started, ".2f"), flush=True)

            step_started = time.perf_counter()
            docs_needed = sorted({record["market"] for record in pending.values()})
            doc_new = []
            doc_id_by_market = {}
            for market in docs_needed:
                number = document_prefix + "-" + market
                existing = documents.get((market, number))
                if existing:
                    doc_id_by_market[market] = existing["document_id"]
                    continue
                values = {"market_code": market, "document_number": number,
                          "title": "MRL export workbook " + path.name + " [" + market + "]",
                          "published_date": today, "effective_date": today}
                if "source_url" in schema.columns["regulatory_documents"]:
                    values["source_url"] = None
                doc_new.append(defaults.fill("regulatory_documents", values))
            doc_conflict = ("ON CONFLICT (market_code, document_number) DO NOTHING"
                            if schema.is_unique("regulatory_documents", ("market_code", "document_number")) else None)
            inserted_docs = bulk_insert(cur, "regulatory_documents", doc_new,
                                        list(doc_new[0]) if doc_new else [],
                                        ("document_id", "market_code", "document_number"), doc_conflict)
            for row in inserted_docs:
                documents[(row["market_code"], row["document_number"])] = row
                doc_id_by_market[row["market_code"]] = row["document_id"]
            for market in docs_needed:
                number = document_prefix + "-" + market
                found = documents.get((market, number))
                if found:
                    doc_id_by_market[market] = found["document_id"]
            if len(doc_id_by_market) != len(docs_needed):
                raise ValueError("Failed to resolve all batched regulatory document ids")
            vn_reference_docs = (
                ("28/2026/TT-BNNMT", "Thong tu 28/2026/TT-BNNMT"),
                ("75/2025/TT-BNNMT", "Thong tu 75/2025/TT-BNNMT"),
                ("50/2016/TT-BYT", "Thong tu 50/2016/TT-BYT"),
            )
            for number, title in vn_reference_docs:
                if ("VN", number) in documents:
                    continue
                values = defaults.fill("regulatory_documents", {
                    key: value for key, value in {
                        "market_code": "VN", "document_number": number, "title": title,
                        "published_date": today,
                    }.items() if key in schema.columns["regulatory_documents"]
                })
                inserted = bulk_insert(cur, "regulatory_documents", [values], list(values),
                                       ("document_id", "market_code", "document_number"),
                                       "ON CONFLICT (market_code, document_number) DO NOTHING"
                                       if schema.is_unique("regulatory_documents", ("market_code", "document_number")) else None)
                if inserted:
                    documents[("VN", number)] = inserted[0]
                else:
                    cur.execute("SELECT document_id FROM regulatory_documents WHERE market_code = %s AND document_number = %s LIMIT 1", ("VN", number))
                    found = cur.fetchone()
                    if found:
                        documents[("VN", number)] = found
            print("STEP regulatory_documents_upsert new=" + str(len(inserted_docs)) +
                  " reused=" + str(len(docs_needed) - len(inserted_docs)) + " elapsed_seconds=" +
                  format(time.perf_counter() - step_started, ".2f"), flush=True)

            step_started = time.perf_counter()
            mrl_updates = []
            mrl_inserts = []
            mrl_duplicate_ids = []
            commodity_id_values = {id_text(row["commodity_id"]): row["commodity_id"] for row in commodity_rows}
            broad_unique = schema.is_unique("mrl_records", ("ingredient_id", "commodity_id", "market_code"))
            for record in pending.values():
                matched_ingredient = match_cached_ingredient(active_by_slug, record["name"])
                if not matched_ingredient:
                    raise ValueError("Could not resolve active ingredient after upsert: " + record["name"])
                ingredient_id = matched_ingredient["ingredient_id"]
                commodity_id = commodity_id_values[record["commodity_id"]]
                market = record["market"]
                doc_id = doc_id_by_market[market]
                value, is_lod, is_default, value_text = record["parsed"]
                source_tag = "Workbook source: " + path.name + "; sheet: " + record["crop"] + "; row: " + str(record["row"])
                values = {
                    "ingredient_id": ingredient_id, "commodity_id": commodity_id,
                    "established_by_doc_id": doc_id, "market_code": market,
                    "mrl_value": value, "is_lod": is_lod, "is_default_mrl": is_default,
                    "mrl_value_text": value_text,
                    "status": imported_excel_status(policy, record["duplicate"]), "valid_from": today,
                    "market_residue_definition": None,
                    "footnotes": source_tag,
                }
                values = defaults.fill("mrl_records", {
                    key: value for key, value in values.items() if key in schema.columns["mrl_records"]
                })
                combo = (id_text(ingredient_id), record["commodity_id"], market)
                existing_rows = mrl_by_combo.get(combo, [])
                exact = next((row for row in existing_rows
                              if id_text(row.get("established_by_doc_id")) == id_text(doc_id)
                              and row.get("footnotes") == source_tag), None)
                if exact is None and record["duplicate"]:
                    source_key = (id_text(commodity_id), market, id_text(doc_id), source_tag)
                    source_matches = mrl_by_source.get(source_key, [])
                    exact = next((row for row in source_matches
                                  if id_text(row.get("ingredient_id")) == id_text(ingredient_id)),
                                 source_matches[0] if source_matches else None)
                    if exact is not None:
                        mrl_duplicate_ids.extend(row[schema.primary_key[0]] for row in source_matches
                                                 if row is not exact)
                active = [row for row in existing_rows if str(row.get("status", "")).lower() == policy["active"]]
                chosen = exact or (max(active, key=lambda r: str(r.get("valid_from") or "")) if active else None)
                if chosen is None and broad_unique and existing_rows:
                    chosen = max(existing_rows, key=lambda r: str(r.get("valid_from") or ""))
                if chosen:
                    changes = {key: val for key, val in values.items() if key not in schema.primary_key}
                    pk_values = {key: chosen[key] for key in schema.primary_key}
                    mrl_updates.append((pk_values, changes))
                    if not record["duplicate"]:
                        for other in active:
                            if other is chosen:
                                continue
                            mrl_updates.append(({key: other[key] for key in schema.primary_key},
                                                {"status": policy["past"]}))
                    counts[(record["crop"], market)]["updated"] += 1
                else:
                    insert_values = dict(values)
                    for pk_col in schema.primary_key:
                        spec = schema.columns["mrl_records"][pk_col]
                        if pk_col not in ("ingredient_id", "commodity_id", "established_by_doc_id") and spec["column_default"] is not None:
                            insert_values.pop(pk_col, None)
                    mrl_inserts.append(insert_values)
                    counts[(record["crop"], market)]["added"] += 1
                if len(sample_rows) < 10:
                    sample_rows.append({"ingredient": record["name"], "commodity": commodity_names.get(record["commodity_id"]),
                                        "market": market, "mrl_value": str(value), "is_lod": is_lod,
                                        "status": policy["active"]})
            bulk_update(cur, "mrl_records", schema, mrl_updates)
            if mrl_duplicate_ids:
                delete_sql = sql.SQL("DELETE FROM {} WHERE {} = ANY(%s)").format(
                    sql.Identifier("mrl_records"), sql.Identifier(schema.primary_key[0]))
                cur.execute(delete_sql, (mrl_duplicate_ids,))
            mrl_cols = list(mrl_inserts[0]) if mrl_inserts else []
            pk_return = tuple(schema.primary_key)
            inserted_mrl = bulk_insert(cur, "mrl_records", mrl_inserts, mrl_cols, pk_return, "ON CONFLICT DO NOTHING")
            if len(inserted_mrl) < len(mrl_inserts):
                print("WARNING MRL batch conflicts=" + str(len(mrl_inserts) - len(inserted_mrl)), flush=True)
            print("STEP mrl_records_upsert added=" + str(len(inserted_mrl)) +
                  " updated=" + str(len(mrl_updates)) + " elapsed_seconds=" +
                  format(time.perf_counter() - step_started, ".2f"), flush=True)

            conflicts = sum(value["eu_xml_conflict"] for value in counts.values())
            print("EU XML summary conflicts=" + str(conflicts) + " preserved=" +
                  str(sum(value["eu_xml_preserved"] for value in counts.values())) +
                  " samples=" + json.dumps(conflict_samples, ensure_ascii=True), flush=True)
            print("TOTAL EXCEL ROWS READ " + str(total_rows), flush=True)
            print("CROP MATCHES " + json.dumps(match_report, ensure_ascii=True), flush=True)
            print("MARKET COUNTS " + json.dumps({f"{crop}/{market}": dict(value)
                  for (crop, market), value in sorted(counts.items())}, ensure_ascii=True), flush=True)
            print("SAMPLE IMPORT ROWS " + json.dumps(sample_rows, ensure_ascii=True), flush=True)
        if dry_run:
            conn.rollback()
            print("STEP rollback elapsed_seconds=" + format(time.perf_counter() - run_started, ".2f"), flush=True)
        else:
            conn.commit()
            print("STEP commit elapsed_seconds=" + format(time.perf_counter() - run_started, ".2f"), flush=True)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return counts, digest


def print_verification_table(path, digest):
    path = Path(path)
    excel_counts, _, excel_mango, _ = workbook_counts(path)
    excel_records = expected_verification_records(path)
    missing_excel = check_mango_us_samples(excel_mango)
    if missing_excel:
        print("MANGO/US Excel sample failures: " + ", ".join(missing_excel), flush=True)
        raise ValueError("MANGO/US expected Excel sample values are missing")
    prefix = "EXCEL-MRL-" + digest
    markets = ("US", "EU", "JP", "CN", "KR", "AUS")
    crops = ("MANGO", "DRAGON FRUIT", "BANANAS", "PINEAPPLE", "SEEDLESS LIME")
    neon_counts = Counter()
    neon_records = defaultdict(list)
    crop_ids = {}
    market_support = {}
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            schema = introspect_schema(cur)
            market_support = {market: schema.accepts(cur, "mrl_records", "market_code", market)
                              for market in markets}
            matcher, commodity_rows = get_commodity_matcher(cur, schema)
            for crop in crops:
                crop_ids[crop] = id_text(resolve_commodity(matcher, crop)[0])
            doc_numbers = [prefix + "-" + market for market in markets]
            cur.execute("""
                SELECT mr.commodity_id::text AS commodity_id, mr.market_code,
                       count(*) AS n
                FROM mrl_records mr
                JOIN regulatory_documents rd ON rd.document_id = mr.established_by_doc_id
                WHERE mr.commodity_id::text = ANY(%s) AND mr.market_code = ANY(%s)
                  AND (rd.document_number = ANY(%s) OR mr.market_code = 'EU')
                GROUP BY mr.commodity_id, mr.market_code
            """, ([value for value in crop_ids.values() if value], list(markets), doc_numbers))
            for row in cur.fetchall():
                neon_counts[(row["commodity_id"], row["market_code"])] = row["n"]
            cur.execute("""
                SELECT mr.commodity_id::text AS commodity_id, mr.market_code,
                       ai.standard_name_en, mr.mrl_value, mr.is_lod, mr.is_default_mrl, mr.mrl_value_text,
                       rd.document_number
                FROM mrl_records mr
                JOIN active_ingredients ai ON ai.ingredient_id = mr.ingredient_id
                JOIN regulatory_documents rd ON rd.document_id = mr.established_by_doc_id
                WHERE mr.commodity_id::text = ANY(%s)
                  AND mr.market_code = ANY(%s)
                  AND rd.document_number = ANY(%s)
            """, ([value for value in crop_ids.values() if value], list(markets), doc_numbers))
            for row in cur.fetchall():
                crop = next((name for name, cid in crop_ids.items() if cid == row["commodity_id"]), None)
                if crop:
                    neon_records[(crop, row["market_code"])].append(
                        (row["standard_name_en"], row["mrl_value"], row["is_lod"], row["is_default_mrl"], row.get("mrl_value_text")))
            cur.execute("""
                SELECT ai.standard_name_en, mr.mrl_value, mr.is_default_mrl
                FROM mrl_records mr
                JOIN active_ingredients ai ON ai.ingredient_id = mr.ingredient_id
                JOIN regulatory_documents rd ON rd.document_id = mr.established_by_doc_id
                WHERE rd.document_number = %s AND mr.market_code = 'US'
                  AND mr.commodity_id::text = %s
            """, (prefix + "-US", crop_ids["MANGO"]))
            neon_sample_rows = cur.fetchall()
            neon_samples = {expected_name_key(row["standard_name_en"]):
                            (row["standard_name_en"], Decimal(str(row["mrl_value"])),
                             bool(row["is_default_mrl"])) for row in neon_sample_rows}
    finally:
        conn.close()

    render_counts = {}
    render_records = defaultdict(list)
    base_url = os.environ.get("RENDER_API_URL", "https://agrimrls.onrender.com/api/v1").rstrip("/")
    try:
        render_json(base_url.removesuffix("/api/v1") + "/health")
    except Exception as exc:
        print("Render warm-up failed: " + type(exc).__name__, flush=True)
    for crop in crops:
        commodity_id = crop_ids[crop]
        if not commodity_id:
            continue
        params = urlencode({"markets": ",".join(markets), "only_regulated": "false"})
        try:
            payload = render_json(base_url + "/commodities/" + commodity_id + "/matrix?" + params)
            for market in markets:
                selected = []
                for row in payload.get("rows", []):
                    cell = row.get("markets", {}).get(market)
                    if cell is None:
                        continue
                    doc_number = (cell.get("document") or {}).get("number")
                    if market != "EU" and doc_number != prefix + "-" + market:
                        continue
                    if cell.get("current_mrl") is not None or cell.get("current_mrl_text"):
                        selected.append((row.get("standard_name_en") or row.get("name_en") or row.get("slug"),
                                         cell.get("current_mrl"), cell.get("is_lod", False),
                                         cell.get("is_default_mrl", False), cell.get("current_mrl_text")))
                render_counts[(crop, market)] = len(selected)
                render_records[(crop, market)].extend(selected)
        except Exception as exc:
            for market in markets:
                render_counts[(crop, market)] = "ERR:" + type(exc).__name__

    print("SHEET | MARKET | EXCEL_COUNT | NEON_COUNT | RENDER_COUNT", flush=True)
    failures = []
    for crop in crops:
        for market in markets:
            excel_count = excel_counts[(crop, market)]
            neon_count = neon_counts[(crop_ids[crop], market)] if crop_ids[crop] else 0
            if market == "AUS" and not market_support.get("AUS"):
                print(f"{crop} | AUS | {excel_count} | SKIPPED (schema) | N/A", flush=True)
                continue
            render_count = render_counts.get((crop, market), 0)
            print(f"{crop} | {market} | {excel_count} | {neon_count} | {render_count}", flush=True)
            if market != "EU":
                expected = excel_records[(crop, market)]
                missing_n, extra_n, mismatch_n = compare_verification_records(
                    expected, neon_records[(crop, market)])
                missing_r, extra_r, mismatch_r = compare_verification_records(
                    expected, render_records[(crop, market)]) if market != "AUS" else ([], [], [])
                print(f"VERIFY {crop}/{market} missing_on_neon={len(missing_n)} "
                      f"missing_on_render={len(missing_r)} value_mismatch={len(set(mismatch_n + mismatch_r))}", flush=True)
                for label, rows in (("NEON", extra_n), ("RENDER", extra_r)):
                    for name in rows[:10]:
                        print(f"EXTRA_IN_DB {crop}/{market} {label} {name} source={prefix}-{market}", flush=True)
                if missing_n or missing_r or mismatch_n or mismatch_r:
                    failures.append(f"{crop}/{market}: missing_on_neon={len(missing_n)} "
                                    f"missing_on_render={len(missing_r)} "
                                    f"value_mismatch={len(set(mismatch_n + mismatch_r))}")
    print("MANGO/US expected=61 actual_excel=" + str(excel_counts[("MANGO", "US")]) +
          " neon=" + str(neon_counts[(crop_ids["MANGO"], "US")]), flush=True)
    if excel_counts[("MANGO", "US")] != 61:
        failures.append("MANGO/US Excel count is not 61")
    for name, expected in MANGO_US_EXPECTED.items():
        key = expected_name_key(name)
        matches = [row for row_key, row in neon_samples.items() if row_key == key or row_key.startswith(key)]
        if not matches or all(value != Decimal(expected) or is_default for _, value, is_default in matches):
            print("MANGO/US Neon sample missing or wrong: " + name + " expected=" + expected, flush=True)
            failures.append("MANGO/US Neon sample missing or wrong: " + name)
    if failures:
        raise ValueError("Verification count failures: " + "; ".join(failures))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default=None, help="Workbook path inside data/")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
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
    if args.verify_only:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        print_verification_table(path, digest)
        return
    _, digest = import_workbook(path, args.dry_run)
    if not args.dry_run:
        print_verification_table(path, digest)


if __name__ == "__main__":
    main()
