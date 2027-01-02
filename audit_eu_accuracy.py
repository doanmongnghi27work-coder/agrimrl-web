"""Read-only EU MRL source audit. Optional Neon and Render comparisons use env vars."""
import csv
import datetime as dt
import glob
import os
import re
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from decimal import Decimal

import import_eu_xml as eu
from db_helper import make_slug

REPORT = os.environ.get("EU_AUDIT_REPORT", "eu_audit_report.csv")
LIVE_URL = os.environ.get("EU_AUDIT_API_URL", "https://agrimrls.onrender.com/api/v1")
PRODUCTS = {
    "Mangoes": "0163030", "Dragon fruit": "0162040", "Passionfruits": "0162030",
    "Bananas": "0163020", "Pineapples": "0163080", "Limes": "0110040",
}
PRODUCT_NAMES = {"0163030": "Mango", "0162040": "Dragon fruit", "0162030": "Passion fruit",
                 "0163020": "Banana", "0163080": "Pineapple", "0110040": "Lime"}
EXPECTED_ETHEPHON = {"0163080": (Decimal("1.5"), False)}
for code in ("0163030", "0163020", "0110040", "0162030", "0162040"):
    EXPECTED_ETHEPHON[code] = (Decimal("0.01"), True)


def load_sources(paths):
    records = []
    metadata = []
    for path in paths:
        root = ET.parse(path).getroot()
        created = root.findtext("./Header/Creation_Date") or "unknown"
        active = set()
        products = set()
        count = 0
        documents = set()
        for sub in root.findall("Substances"):
            active.add(eu.ingredient_name(sub.findtext("Name") or "").casefold())
            documents.add(sub.findtext("directive") or "")
            for product in sub.findall("Product"):
                code = eu.normalize_code(product.findtext("Product_code"))
                if code:
                    products.add(code)
                count += 1
        for _, stream in eu.xml_streams(path):
            records.extend(eu.iter_records(stream))
        def doc_key(text):
            match = re.search(r"(?:(20\d{2})\s*/\s*(\d+)|(\d+)\s*/\s*(20\d{2}))", text)
            return (int(match.group(1) or match.group(4)), int(match.group(2) or match.group(3))) if match else (0, 0)
        latest_doc = max(documents, key=doc_key) if documents else ""
        metadata.append({"file": os.path.basename(path), "bytes": os.path.getsize(path),
                         "export_date": created, "substances": len(active),
                         "product_codes": len(products), "records": count,
                         "latest_document_text": latest_doc})
    return records, metadata


def mrl_for(records, code, ingredient, document=None):
    found = [r for r in records if eu.normalize_code(r["code"]) == code
             and eu.normalize_name(eu.ingredient_name(r["name"])) == eu.normalize_name(ingredient)
             and r["mrl"] is not None and (document is None or r["document"] == document)]
    if not found:
        return None
    return max(found, key=lambda x: x["valid_from"] or dt.date.min)


def get_json(url):
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                return __import__("json").load(response)
        except Exception as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1 + attempt * 2)
    raise last_error


def parse_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, Decimal)):
        return value != 0
    return str(value).strip().casefold() in {"true", "t", "1", "yes", "y"}


def pair_matches(neon, render, xml_value, xml_lod, document_number, valid_from):
    if not neon or not render:
        return False
    try:
        render_value = Decimal(str(render.get("current_mrl")))
    except Exception:
        return False
    render_document = render.get("document") or {}
    return (
        Decimal(str(neon[0])) == xml_value
        and parse_bool(neon[1]) == xml_lod
        and render_value == xml_value
        and parse_bool(render.get("is_lod")) == xml_lod
        and render_document.get("number") == document_number
        and str(render.get("valid_from"))[:10] == str(valid_from)
    )


def choose_twenty(records):
    chosen = {}
    for row in records:
        if not row["mrl"] or row["valid_from"] > dt.date.today() or row["mrl"][0] == Decimal("0.01"):
            continue
        code = eu.normalize_code(row["code"])
        if code not in PRODUCT_NAMES:
            continue
        key = (code, eu.normalize_name(eu.ingredient_name(row["name"])))
        if key not in chosen or row["valid_from"] > chosen[key]["valid_from"]:
            chosen[key] = row
    return sorted(chosen.values(), key=lambda r: (r["code"], eu.normalize_name(r["name"])))[:20]


def neon_value(cur, commodity_name, ingredient_name, document_number, valid_from):
    clean_name = eu.ingredient_name(ingredient_name)
    name_candidates = [clean_name]
    if " (sum of " in clean_name.casefold():
        name_candidates.append(clean_name[:clean_name.casefold().index(" (sum of ")].strip())
    slug_candidates = sorted({make_slug(name) for name in name_candidates if make_slug(name)})
    cur.execute("""SELECT mr.mrl_value, mr.is_lod, rd.document_number, mr.valid_from
        FROM commodities c JOIN mrl_records mr ON mr.commodity_id = c.commodity_id
        JOIN active_ingredients ai ON ai.ingredient_id = mr.ingredient_id
        LEFT JOIN regulatory_documents rd ON rd.document_id = mr.established_by_doc_id
        WHERE lower(regexp_replace(trim(c.name_en), 's$', '')) =
              lower(regexp_replace(trim(%s), 's$', ''))
          AND (ai.slug = ANY(%s) OR lower(ai.standard_name_en) = ANY(%s)
               OR COALESCE(ai.aliases::text, '') ILIKE %s)
          AND rd.document_number = %s
          AND mr.valid_from = %s AND mr.market_code = 'EU'
          AND mr.status::text = 'active' AND mr.valid_from <= CURRENT_DATE
        ORDER BY mr.valid_from DESC LIMIT 1""",
               (commodity_name, slug_candidates, [name.casefold() for name in name_candidates],
                "%" + name_candidates[-1] + "%", document_number, valid_from))
    return cur.fetchone()


def main():
    paths = sorted(glob.glob("data/eu_mrl*.xml"))
    if len(paths) != 8:
        raise RuntimeError("Expected exactly eight data/eu_mrl*.xml files")
    records, metadata = load_sources(paths)
    failures = []
    out = []
    # MRL checks use the actual XML rows and retain the original residue label.
    for code, (value, lod) in EXPECTED_ETHEPHON.items():
        row = mrl_for(records, code, "Ethephon", "Reg. (EU) 2026/215")
        actual = row["mrl"] if row else None
        ok = actual == (value, lod)
        out.append({"check": "2026/215 Ethephon", "commodity_code": code,
                    "ingredient": "Ethephon", "xml_value": str(actual[0]) if actual else "",
                    "is_lod": str(actual[1]) if actual else "", "document_number": "Reg. (EU) 2026/215",
                    "valid_from": str(row["valid_from"]) if row else "", "neon_value": "N/A",
                    "render_value": "N/A", "result": "PASS" if ok else "FAIL"})
        if not ok:
            failures.append(f"Ethephon {code}: expected {value}{'*' if lod else ''}, got {actual}")
    future = [r for r in eu.iter_sources([]) for r in r[1]]
    future = [r for r in future if r["document"] == "Reg. (EU) 2026/1546"]
    for ingredient in ("Benomyl", "Carbendazim", "Thiophanate-methyl"):
        for code in PRODUCTS.values():
            rows = [r for r in future if r["name"] == ingredient and r["code"] == code]
            okay = len(rows) == 1 and rows[0]["valid_from"] == dt.date(2027, 1, 29) and rows[0]["mrl"] == (Decimal("0.01"), True)
            if not okay:
                failures.append(f"2026/1546 {ingredient} {code}: missing or not upcoming 0.01*")
            if ingredient == "Carbendazim" and code != "0163030" and rows and rows[0]["notes"]:
                failures.append(f"Transition exception leaked to {code}")
            out.append({"check": "2026/1546 upcoming", "commodity_code": code,
                        "ingredient": ingredient, "xml_value": "0.01", "is_lod": "true",
                        "document_number": "Reg. (EU) 2026/1546", "valid_from": "2027-01-29",
                        "neon_value": "N/A", "render_value": "N/A",
                        "result": "PASS" if okay else "FAIL"})
    pairs = choose_twenty(records)
    render_data = {}
    if os.environ.get("EU_AUDIT_OFFLINE") != "1":
        try:
            health_url = LIVE_URL.removesuffix("/api/v1") + "/health"
            get_json(health_url)
            commodities = get_json(LIVE_URL + "/commodities").get("items", [])
            for code, product_name in PRODUCT_NAMES.items():
                commodity = next((c for c in commodities if eu.normalize_name(c.get("name_en")) == eu.normalize_name(product_name)), None)
                if not commodity:
                    continue
                query = urllib.parse.urlencode({"markets": "EU", "only_regulated": "false"})
                matrix = get_json(LIVE_URL + "/commodities/" + commodity["commodity_id"] + "/matrix?" + query)
                render_rows = matrix.get("rows", matrix.get("matrix", []))
                render_data[code] = {r.get("slug"): r.get("markets", {}).get("EU")
                                     for r in render_rows if r.get("slug")}
        except Exception as exc:
            failures.append("Render commodity/matrix comparison failed: " + str(exc))
    db_conn = None
    if os.environ.get("DATABASE_URL"):
        import psycopg2
        db_conn = psycopg2.connect(os.environ["DATABASE_URL"])
    for row in pairs:
        code = eu.normalize_code(row["code"])
        ingredient = eu.ingredient_name(row["name"])
        xml_value, xml_lod = row["mrl"]
        neon = None
        if db_conn:
            with db_conn.cursor() as cur:
                neon = neon_value(cur, PRODUCT_NAMES[code], ingredient, row["document"], row["valid_from"])
        render = render_data.get(code, {}).get(make_slug(ingredient))
        neon_text = f"{neon[0]}{'*' if neon[1] else ''} / {neon[2]} / {neon[3]}" if neon else "MISSING"
        render_text = (f"{render.get('current_mrl')}{'*' if render.get('is_lod') else ''} / "
                       f"{render.get('document', {}).get('number')} / {render.get('valid_from')}") if render else "MISSING"
        okay = pair_matches(neon, render, xml_value, xml_lod, row["document"], row["valid_from"])
        if db_conn and not okay:
            failures.append(f"20-pair mismatch {PRODUCT_NAMES[code]} / {ingredient}: XML={xml_value}, Neon={neon_text}, Render={render_text}")
        out.append({"check": "20 XML/Neon/Render pairs", "commodity_code": code, "ingredient": ingredient,
                    "xml_value": str(xml_value), "is_lod": str(xml_lod), "document_number": row["document"],
                    "valid_from": str(row["valid_from"]), "neon_value": neon_text,
                    "render_value": render_text, "result": "PASS" if okay else "FAIL" if db_conn else "N/A"})
    if db_conn:
        db_conn.close()
    # Validate sub-0.01 and LOD precision directly in the eight XMLs.
    small = [r for r in records if r["mrl"] and r["mrl"][0] < Decimal("0.01")]
    for name in ("oxamyl", "fipronil", "carbofuran", "emamectin"):
        candidates = [r for r in small if eu.normalize_name(eu.ingredient_name(r["name"])) == eu.normalize_name(name)]
        for row in candidates[:1]:
            out.append({"check": "LOD below 0.01", "commodity_code": row["code"], "ingredient": name,
                        "xml_value": str(row["mrl"][0]), "is_lod": str(row["mrl"][1]),
                        "document_number": row["document"], "valid_from": str(row["valid_from"]),
                        "neon_value": "N/A", "render_value": "N/A", "result": "SOURCE"})
    if os.environ.get("DATABASE_URL"):
        import psycopg2
        with psycopg2.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM commodities")
            out.append({"check": "Neon connectivity", "commodity_code": "", "ingredient": "",
                        "xml_value": "", "is_lod": "", "document_number": "", "valid_from": "",
                        "neon_value": cur.fetchone()[0], "render_value": "", "result": "PASS"})
    if os.environ.get("EU_AUDIT_OFFLINE") == "1":
        out.append({"check": "Render stats", "commodity_code": "", "ingredient": "",
                    "xml_value": "", "is_lod": "", "document_number": "", "valid_from": "",
                    "neon_value": "N/A", "render_value": "N/A (offline)", "result": "N/A"})
    else:
        try:
            stats = get_json(LIVE_URL + "/stats")
            if not stats.get("commodities_count") or not stats.get("ingredients_count") or not stats.get("active_records_count"):
                failures.append("Render stats returned zero commodities, ingredients, or active MRL records")
            out.append({"check": "Render stats", "commodity_code": "", "ingredient": "",
                        "xml_value": "", "is_lod": "", "document_number": "", "valid_from": "",
                        "neon_value": "N/A", "render_value": str(stats), "result": "FAIL" if failures else "PASS"})
        except Exception as exc:
            failures.append("Render API unavailable: " + str(exc))
            out.append({"check": "Render stats", "commodity_code": "", "ingredient": "",
                        "xml_value": "", "is_lod": "", "document_number": "", "valid_from": "",
                        "neon_value": "N/A", "render_value": str(exc), "result": "FAIL"})
    fields = ("check", "commodity_code", "ingredient", "xml_value", "is_lod", "document_number",
              "valid_from", "neon_value", "render_value", "result")
    with open(REPORT, "w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(out)
    print("XML_FILE | BYTES | EXPORTED | ACTIVE_SUBSTANCES | ANNEX_I_CODES | ROWS | LATEST_REGULATION")
    for row in metadata:
        print("{file} | {bytes} | {export_date} | {substances} | {product_codes} | {records} | {latest_document_text}".format(**row))
    print(f"XML_ROWS={sum(x['records'] for x in metadata)} XML_UNIQUE_RAW_LABELS={len({r['name'].strip().casefold() for r in records})} XML_UNIQUE_NORMALIZED_LABELS={len({eu.normalize_name(r['name']) for r in records})}")
    if failures:
        print("EU_AUDIT=FAIL")
        for failure in failures:
            print("- " + failure)
        raise SystemExit(1)
    print("EU_AUDIT=PASS")


if __name__ == "__main__":
    main()
