import os
import re
import json
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, date
import psycopg2
from psycopg2.extras import RealDictCursor

DATABASE_URL = os.environ.get("DATABASE_URL", "")

# Mapping 8 nong san chu luc sang tu khoa tim kiem cua US eCFR (40 CFR Part 180)
COMMODITY_KEYWORDS_US = {
    "Mango": ["mango"],
    "Dragon fruit": ["dragon fruit", "pitaya"],
    "Passion fruit": ["passionfruit", "passion fruit"],
    "Pineapple": ["pineapple"],
    "Lime": ["lime", "citrus"],
    "Banana": ["banana"],
    "Edamame": ["soybean", "edamame", "vegetable, legume"],
    "Baby corn": ["corn, sweet", "sweet corn"],
}


def get_db():
    if not DATABASE_URL:
        raise RuntimeError("Missing DATABASE_URL environment variable.")
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


def promote_due_upcoming_records(conn):
    """Promote due records using the database's actual status values and key."""
    from psycopg2 import sql
    from eu_import_schema import introspect_schema, status_policy

    with conn.cursor() as cur:
        schema = introspect_schema(cur)
        if schema.errors:
            raise ValueError("MRL schema errors: " + "; ".join(schema.errors))
        policy = status_policy(cur, schema)
        cur.execute("""
            SELECT * FROM mrl_records
            WHERE status::text = %s AND valid_from <= %s
            ORDER BY valid_from ASC
        """, (policy["upcoming"], date.today()))
        due_rows = cur.fetchall()
        key_where = sql.SQL(" AND ").join(
            sql.SQL("{} = %s").format(sql.Identifier(c)) for c in schema.primary_key)
        for row in due_rows:
            cur.execute("""
                UPDATE mrl_records SET status = %s
                WHERE ingredient_id = %s AND commodity_id = %s
                  AND market_code = %s AND status::text = %s
            """, (policy["past"], row["ingredient_id"], row["commodity_id"],
                  row["market_code"], policy["active"]))
            cur.execute(sql.SQL("UPDATE mrl_records SET status = %s WHERE {}").format(key_where),
                        (policy["active"], *(row[c] for c in schema.primary_key)))
        conn.commit()
        print(f"[Lifecycle] Promoted {len(due_rows)} upcoming MRL records to active.")


def sync_us_federal_register_notices(conn):
    """Quet tu dong cac thong bao moi va sap ban hanh tu US Federal Register (EPA Pesticide Tolerances)."""
    api_url = (
        "https://www.federalregister.gov/api/v1/documents.json?"
        "conditions[agencies][]=environmental-protection-agency&"
        "conditions[term]=pesticide+tolerances&"
        "per_page=20&order=newest"
    )
    req = urllib.request.Request(api_url, headers={"User-Agent": "AgriMRL-Bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[US-FR] Fetch warning: {exc}")
        return

    results = payload.get("results", [])
    inserted = 0

    with conn.cursor() as cur:
        cur.execute("SELECT ingredient_id, standard_name_en FROM active_ingredients;")
        all_ings = cur.fetchall()

        for doc in results:
            doc_num = doc.get("document_number")
            title = doc.get("title", "")
            pub_date = doc.get("publication_date")
            eff_date = doc.get("effective_on") or pub_date
            html_url = doc.get("html_url")
            abstract = doc.get("abstract") or ""

            if not doc_num:
                continue

            # Chi luu neu van ban nhac den it nhat 1 hoat chat trong danh muc theo doi
            matched_ings = [
                ing["standard_name_en"]
                for ing in all_ings
                if ing["standard_name_en"].lower() in (title + " " + abstract).lower()
            ]
            if not matched_ings:
                continue

            summary_vi = f"EPA thong bao dung sai du luong cho: {', '.join(matched_ings[:5])}."
            cur.execute("""
                INSERT INTO regulatory_documents (
                    market_code, document_number, title, published_date, effective_date, source_url, ai_summary_vi
                )
                VALUES ('US', %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING;
            """, (f"FR {doc_num}", title[:450], pub_date, eff_date, html_url, summary_vi))
            if cur.rowcount > 0:
                inserted += 1

    conn.commit()
    print(f"[US-FR] Synced {inserted} new EPA regulatory notices.")


def sync_eu_eurlex_notices(conn):
    """Quet tu dong cong bao EU (EUR-Lex RSS) ve cac quy dinh sua doi Reg. (EC) No 396/2005."""
    rss_url = (
        "https://eur-lex.europa.eu/EN/display-feed.rss?"
        "myRssId=396%2F2005+maximum+residue+levels"
    )
    req = urllib.request.Request(rss_url, headers={"User-Agent": "AgriMRL-Bot/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
    except Exception as exc:
        print(f"[EU-EURLEX] Feed warning: {exc}")
        return

    inserted = 0
    with conn.cursor() as cur:
        cur.execute("SELECT ingredient_id, standard_name_en FROM active_ingredients;")
        all_ings = cur.fetchall()

        for item in root.findall(".//item"):
            title = (item.findtext("title") or "").strip()
            link = (item.findtext("link") or "").strip()
            desc = (item.findtext("description") or "").strip()

            reg_match = re.search(r"\(EU\)\s*(20\d{2}/\d+)", title)
            if not reg_match:
                continue

            reg_number = f"Reg. (EU) {reg_match.group(1)}"
            combined_text = f"{title} {desc}".lower()

            matched_ings = [
                ing["standard_name_en"]
                for ing in all_ings
                if ing["standard_name_en"].lower() in combined_text
            ]
            if not matched_ings:
                continue

            summary_vi = f"EU sua doi MRL theo {reg_number} cho: {', '.join(matched_ings[:6])}."
            cur.execute("""
                INSERT INTO regulatory_documents (
                    market_code, document_number, title, published_date, source_url, ai_summary_vi
                )
                VALUES ('EU', %s, %s, CURRENT_DATE, %s, %s)
                ON CONFLICT DO NOTHING;
            """, (reg_number, title[:450], link, summary_vi))
            if cur.rowcount > 0:
                inserted += 1

    conn.commit()
    print(f"[EU-EURLEX] Synced {inserted} new EU MRL regulations.")


def main():
    print(f"=== AgriMRL Auto-Sync Started at {datetime.utcnow().isoformat()}Z ===")
    conn = get_db()
    try:
        promote_due_upcoming_records(conn)
        sync_us_federal_register_notices(conn)
        sync_eu_eurlex_notices(conn)
    finally:
        conn.close()
    print("=== AgriMRL Auto-Sync Completed ===")


if __name__ == "__main__":
    main()