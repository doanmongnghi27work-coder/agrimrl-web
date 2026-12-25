"""Import EU Pesticides XML exports. No database credentials are stored here."""
import argparse
import datetime as dt
import glob
import json
import unicodedata
from collections import defaultdict
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal

from db_helper import get_db_connection, make_slug
from psycopg2 import sql
from psycopg2.extras import execute_values
from eu_required_columns import RequiredDefaults, load_required_columns, insert_row
from eu_import_schema import introspect_schema, status_policy
from eu_import_plan import ImportPlan, BASE


def ingredient_name(residue_name):
    # The combined historical definition is expressed as carbendazim.
    # Keep the full definition on the MRL record.
    if residue_name.lower().startswith("carbendazim and benomyl (sum of benomyl and carbendazim expressed as carbendazim)"):
        return "Carbendazim"
    return re.sub(r"(?:\s*\([FR]\))+\s*$", "", residue_name, flags=re.I).strip()


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Unrecognized date: " + value)


def document_publication(element):
    # Entry into force and the export Creation_Date are not publication dates.
    fields = {}
    for key, value in element.attrib.items():
        fields[re.sub(r"[^a-z]", "", key.lower())] = value
    for child in element:
        if child.text:
            fields[re.sub(r"[^a-z]", "", child.tag.lower())] = child.text
    for key in ("publicationdate", "publisheddate", "dateofpublication",
                "adoptiondate", "dateofadoption", "issuancedate"):
        if fields.get(key, "").strip():
            return parse_date(fields[key])
    return None


def parse_mrl(value):
    if not value:
        return None
    value = value.strip().replace(",", ".")
    lod = bool(re.search(r"\*|\b(?:LOD|LOQ)\b|<", value, re.I))
    match = re.fullmatch(r"\s*[<*=]?\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:\(\*\)|\*|LOD|LOQ)?\s*", value, re.I)
    if not match:
        return None
    return Decimal(match.group(1)), lod


def document_info(raw):
    raw = (raw or "").strip()
    match = re.search(r"(?:\((EU|EC)\)\s*)?(?:No\s*)?(\d{1,4})/(\d{1,4})\b", raw, re.I)
    if not match:
        return raw or None, None
    kind, first, second = match.groups()
    kind = (kind or "EU").upper()
    if kind == "EU" and len(first) == 4 and 2000 <= int(first) <= 2100:
        year, number = first, second
    else:
        number, year = first, second
    if len(year) != 4:
        return raw or None, None
    label = f"Reg. (EU) {year}/{number}" if kind == "EU" else f"Reg. (EC) No {number}/{year}"
    return label, f"https://data.europa.eu/eli/reg/{year}/{number}/oj"


def xml_streams(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            names = sorted(n for n in archive.namelist() if n.lower().endswith(".xml"))
            if not names:
                raise ValueError("No XML in " + path)
            for name in names:
                with archive.open(name) as stream:
                    yield name, stream
    else:
        with open(path, "rb") as stream:
            yield path, stream


def iter_records(stream):
    # Products are processed when their enclosing Substances element ends.
    # Remove completed substances from the root to bound memory use.
    root = None
    for event, element in ET.iterparse(stream, events=("start", "end")):
        if root is None:
            root = element
            if root.tag != "Pesticides":
                raise ValueError("Expected Pesticides root, got " + root.tag)
        if event != "end" or element.tag != "Substances":
            continue
        name = (element.findtext("Name") or "").strip()
        doc, url = document_info(element.findtext("directive"))
        effective = parse_date(element.findtext("entry_force"))
        published = document_publication(element)
        sub_notes = [x.text.strip() for x in element.findall("Substances_ft/Footnotes_sub") if x.text and x.text.strip()]
        for product in element.findall("Product"):
            code = (product.findtext("Product_code") or "").strip()
            product_name = (product.findtext("Product_name") or "").strip()
            raw = product.findtext("MRL")
            start = parse_date(product.findtext("ApplicationDate")) or effective
            if start and effective:
                start = max(start, effective)
            notes = sub_notes + [x.text.strip() for x in product.findall("MRL_ft/Footnotes_MRL") if x.text and x.text.strip()]
            # A dated NewMRL is a separate change. Undated NewMRL values
            # are frequently placeholders and must not replace the current MRL.
            changes = [(raw, start)]
            for change in product.findall("MRL_ft"):
                new_date = parse_date(change.findtext("ApplicationDate"))
                new_value = change.findtext("NewMRL")
                if new_date and new_value and new_value.strip():
                    changes.append((new_value, new_date))
            for value, valid_from in changes:
                parsed = parse_mrl(value)
                yield {
                    "name": name, "code": code, "product_name": product_name, "mrl": parsed,
                    "document": doc, "url": url, "effective": effective,
                    "published": published, "cas": None, "valid_from": valid_from,
                    "residue": name, "notes": "\n".join(notes) or None,
                }
        element.clear()
        root.remove(element)


def input_paths(patterns):
    paths = sorted({p for pattern in patterns for p in glob.glob(pattern, recursive=True)
                    if os.path.isfile(p) and p.lower().endswith((".xml", ".zip"))})
    if not paths:
        raise ValueError("No XML or ZIP files found")
    return paths


def iter_sources(paths):
    for path in paths:
        for name, stream in xml_streams(path):
            yield name, iter_records(stream)
    # Supplement verified against Annex, code 0100000 (fruit group),
    # of OJ L 2026/1546. The XML exports do not contain this regulation.
    for name in ("Benomyl", "Carbendazim", "Thiophanate-methyl"):
        yield "EUR-Lex 2026/1546 mango supplement", iter([{
            "name": name, "code": "0163030", "product_name": "Mangoes", "mrl": (Decimal("0.01"), True),
            "document": "Reg. (EU) 2026/1546",
            "url": "https://data.europa.eu/eli/reg/2026/1546/oj",
            "title": "Commission Regulation (EU) 2026/1546 on MRLs for benomyl, carbendazim and thiophanate-methyl",
            "effective": dt.date(2027, 1, 29), "published": dt.date(2026, 7, 9),
            "cas": None, "valid_from": dt.date(2027, 1, 29), "residue": name,
            "notes": "Annex V, 0100000: lower limit of analytical determination. Article 2 transitional provisions apply.",
        }])


CODE_COLUMNS = ("eu_annex_code", "eu_code", "eu_annex_i_code", "product_code",
                "annex_i_code", "annex_code", "eu_product_code", "codex_code")
NAME_COLUMNS = ("name_en", "aliases", "name_vi")


def normalize_code(value):
    if value is None or isinstance(value, bool):
        return None
    text = re.sub(r"\s+", "", str(value)).strip("[](){}#'\"")
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".")[0]
    match = re.fullmatch(r"(?:(?:EU|P)[\s:/._-]*)*(\d+)(?:-[A-Za-z0-9]+)?", text, re.I)
    if not match:
        return None
    digits = match.group(1).lstrip("0")
    # Annex I product codes have six or seven significant digits.
    if len(digits) not in (6, 7):
        return None
    return digits.zfill(7)


def normalize_name(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold())
    return "".join(ch for ch in text if ch.isalnum() and not unicodedata.combining(ch))


def name_keys(value):
    key = normalize_name(value)
    keys = {key} if key else set()
    # Match common English plural forms without substring matching.
    if len(key) > 4 and key.endswith("ies"):
        keys.add(key[:-3] + "y")
    if len(key) > 4 and key.endswith("es"):
        keys.add(key[:-2])
    if len(key) > 3 and key.endswith("s") and not key.endswith("ss"):
        keys.add(key[:-1])
    return keys


def alias_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from alias_values(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from alias_values(item)
    elif isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (list, dict)):
            yield from alias_values(parsed)
        else:
            # PostgreSQL arrays normally arrive as lists through psycopg2.
            yield from (part.strip() for part in re.split(r"[;|]", value) if part.strip())


class CommodityMatcher:
    def __init__(self, columns, rows):
        self.columns = columns
        self.code_columns = [c for c in CODE_COLUMNS if c in columns]
        self.name_columns = [c for c in NAME_COLUMNS if c in columns]
        self.codes = defaultdict(set)
        self.names = defaultdict(set)
        for row in rows:
            cid = row["commodity_id"]
            for col in self.code_columns:
                code = normalize_code(row.get(col))
                if code:
                    self.codes[code].add(cid)
            for col in self.name_columns:
                for name in alias_values(row.get(col)):
                    parts = name.split(",") if col == "aliases" else [name]
                    for part in parts:
                        for key in name_keys(part):
                            self.names[key].add(cid)

    def match(self, code, name):
        key = normalize_code(code)
        ids = self.codes.get(key, set()) if key else set()
        if len(ids) == 1:
            return next(iter(ids)), "code"
        name_ids = set()
        for key in name_keys(name):
            name_ids.update(self.names.get(key, ()))
        if len(name_ids) == 1:
            return next(iter(name_ids)), "name"
        return None, "unmatched"


def load_commodity_matcher(cur, schema, plan):
    columns = list(schema.columns["commodities"])
    plan.execute(cur, "commodities")
    rows = cur.fetchall()
    samples = [{c: row.get(c) for c in columns if c in CODE_COLUMNS or c == "name_en"}
               for row in rows[:10]]
    print("commodities sample: " + json.dumps(samples, ensure_ascii=False, default=str), flush=True)
    return CommodityMatcher(columns, rows), samples


def import_files(conn, paths):
    today = dt.date.today()
    stats = dict(read=0, matched=0, unmatched=0, skipped=0, inserted=0, updated=0)
    with conn.cursor() as cur:
        # Serialize importer runs through the transaction, including the preflight.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('agrimrl:eu-xml-import'))")
        schema = introspect_schema(cur)
        if schema.errors:
            raise ValueError("EU schema errors: " + "; ".join(schema.errors))
        policy = status_policy(cur, schema)
        defaults = RequiredDefaults(schema, cur, today)
        defaults.validate_insert_columns({
            "mrl_records": set(BASE) | {"market_code"},
            "active_ingredients": {"slug", "standard_name_en", "cas_number", "is_banned_in_vn"},
            "regulatory_documents": {"market_code", "document_number", "title", "published_date",
                                     "effective_date", "source_url"},
        })
        plan = ImportPlan(schema, defaults, policy)
        plan.probe(cur)
        matcher, commodity_samples = load_commodity_matcher(cur, schema, plan)
        xml_samples = []
        match_counts = dict(code=0, name=0, unmatched=0)
        unmatched_codes = set()
        matched_ids = set()
        plan.execute(cur, "stage")
        # Load existing slugs once to avoid a database round trip per known ingredient.
        plan.execute(cur, "ingredients")
        ingredients = {row["slug"]: row["ingredient_id"] for row in cur.fetchall()}
        documents = {}
        batch = []

        def flush():
            if batch:
                execute_values(cur, "INSERT INTO eu_stage VALUES %s", batch, page_size=1000)
                batch.clear()

        for name, records in iter_sources(paths):
            if name != "EUR-Lex 2026/1546 mango supplement":
                print("Reading " + name, flush=True)
            for item in records:
                stats["read"] += 1
                pair = (item["code"], item.get("product_name", ""))
                if len(xml_samples) < 10 and pair not in xml_samples:
                    xml_samples.append(pair)
                commodity, method = matcher.match(*pair)
                match_counts[method] += 1
                if commodity is None:
                    stats["unmatched"] += 1
                    unmatched_codes.add(item["code"])
                    continue
                stats["matched"] += 1
                matched_ids.add(commodity)
                if not item["mrl"] or not item["name"] or not item["document"] or not item["valid_from"]:
                    stats["skipped"] += 1
                    continue
                standard_name = ingredient_name(item["name"])
                slug = make_slug(standard_name)
                if not slug:
                    stats["skipped"] += 1
                    continue
                if slug not in ingredients:
                    plan.execute(cur, "find_ingredient", (slug,))
                    found = cur.fetchone()
                    if not found:
                        insert_row(cur, "active_ingredients", {
                            "slug": slug, "standard_name_en": standard_name[:100],
                            "cas_number": item["cas"], "is_banned_in_vn": False,
                        }, defaults, conflict_slug=True)
                        plan.execute(cur, "find_ingredient", (slug,))
                        found = cur.fetchone()
                    ingredients[slug] = found["ingredient_id"]
                doc = item["document"]
                if doc not in documents:
                    plan.execute(cur, "find_document", ("EU", doc))
                    found = cur.fetchone()
                    if found:
                        documents[doc] = found["document_id"]
                        plan.execute(cur, "update_document", (
                            item["effective"], item["published"], item["url"], item.get("title"), documents[doc]))
                    else:
                        documents[doc] = insert_row(cur, "regulatory_documents", {
                            "market_code": "EU", "document_number": doc,
                            "title": item.get("title") or doc, "published_date": item["published"],
                            "effective_date": item["effective"], "source_url": item["url"],
                        }, defaults, returning="document_id")
                value, lod = item["mrl"]
                start = item["valid_from"]
                status = policy["upcoming"] if start > today else policy["past"]
                row = dict(zip(BASE, (
                    ingredients[slug], commodity, documents[doc], value, lod, False,
                    status, start, item["residue"], item["notes"],
                )))
                row["market_code"] = "EU"
                row = defaults.fill("mrl_records", row)
                batch.append(tuple(row[c] for c in plan.stage_columns))
                if len(batch) >= 1000:
                    flush()
        flush()
        diagnostics = {
            "columns": matcher.columns, "commodity_samples": commodity_samples,
            "xml_samples": xml_samples, "match_counts": match_counts,
            "unmatched_codes": sorted(unmatched_codes),
        }
        print("EU commodity matching: " + json.dumps(diagnostics, ensure_ascii=False, default=str), flush=True)
        if not stats["matched"]:
            raise ValueError("No EU Annex I commodities matched: " +
                             json.dumps(diagnostics, ensure_ascii=False, default=str))
        stats["matched_by_code"] = match_counts["code"]
        stats["matched_by_name"] = match_counts["name"]
        stats["matched_commodities"] = len(matched_ids)
        stats["unmatched_commodities"] = len(unmatched_codes)
        plan.execute(cur, "unique")
        plan.execute(cur, "index")
        plan.execute(cur, "analyze")
        plan.execute(cur, "update")
        stats["updated"] = cur.rowcount
        plan.execute(cur, "insert")
        stats["inserted"] = cur.rowcount
        plan.execute(cur, "missing")
        missing = cur.fetchone()["missing"]
        if missing:
            raise ValueError(f"{missing} MRL rows could not be inserted due to a unique conflict; rolling back")
        for name in ("winners", "demote", "promote"):
            plan.execute(cur, name)
    defaults.report()
    stats["publication_date_fallbacks"] = defaults.publication_fallbacks
    conn.commit()
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="*", default=["data/**/*.xml", "data/**/*.zip"])
    args = parser.parse_args()
    paths = input_paths(args.paths)
    conn = get_db_connection()
    try:
        stats = import_files(conn, paths)
        print("EU import summary: " + " ".join(f"{k}={v}" for k, v in stats.items()))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
