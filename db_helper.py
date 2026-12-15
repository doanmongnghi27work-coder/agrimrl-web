import os
import re
import unicodedata
import hashlib
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values


def get_db_connection():
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if not db_url:
        raise RuntimeError("Missing DATABASE_URL environment variable.")
    return psycopg2.connect(db_url, cursor_factory=RealDictCursor)


def make_slug(name_en: str) -> str:
    text = unicodedata.normalize("NFKD", name_en or "").encode("ascii", "ignore").decode("ascii")
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    if len(text) <= 90:
        return text
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{text[:81]}-{digest}"


def get_commodity_map(conn) -> dict:
    """Tra ve dict anh xa name_en.lower() -> commodity_id."""
    with conn.cursor() as cur:
        cur.execute("SELECT commodity_id::text AS commodity_id, name_en, name_vi, codex_code FROM commodities;")
        rows = cur.fetchall()
    return {r["name_en"].strip().lower(): r for r in rows}


def get_or_create_document(
    conn,
    market_code: str,
    document_number: str,
    title: str,
    effective_date: str = None,
    source_url: str = None,
    ai_summary_vi: str = None,
) -> str:
    """Tim hoac tao moi van ban phap ly, tra ve document_id."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT document_id::text AS document_id
            FROM regulatory_documents
            WHERE market_code = %s AND document_number = %s
            LIMIT 1;
        """, (market_code, document_number))
        row = cur.fetchone()
        if row:
            return row["document_id"]

        cur.execute("""
            INSERT INTO regulatory_documents (
                market_code, document_number, title, published_date, effective_date, source_url, ai_summary_vi
            )
            VALUES (%s, %s, %s, CURRENT_DATE, %s, %s, %s)
            RETURNING document_id::text AS document_id;
        """, (market_code, document_number, title[:450], effective_date, source_url, ai_summary_vi))
        return cur.fetchone()["document_id"]



def bulk_ensure_ingredients(conn, standard_names):
    """Ensure a market master list exists with one database round-trip."""
    cleaned = []
    seen = set()
    for raw in standard_names or []:
        name = re.sub(r"\s+", " ", (raw or "").strip())
        if not name:
            continue
        slug = make_slug(name)
        if not slug or slug in seen:
            continue
        seen.add(slug)
        cleaned.append((slug, name[:100], False))
    if not cleaned:
        return 0

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO active_ingredients (slug, standard_name_en, is_banned_in_vn)
            VALUES %s
            ON CONFLICT (slug) DO NOTHING
            """,
            cleaned,
            page_size=500,
        )
    conn.commit()
    return len(cleaned)

def get_or_create_ingredient(
    conn,
    standard_name_en: str,
    cas_number: str = None,
    ing_cache: dict = None,
) -> str:
    """Tim hoac tao hoat chat theo slug, tra ve ingredient_id."""
    clean_name = re.sub(r"\s+", " ", (standard_name_en or "").strip())
    slug = make_slug(clean_name)
    if not slug:
        return None
    db_name = clean_name[:100]

    if ing_cache is not None and slug in ing_cache:
        return ing_cache[slug]

    with conn.cursor() as cur:
        cur.execute("""
            SELECT ingredient_id::text AS ingredient_id
            FROM active_ingredients
            WHERE slug = %s
            LIMIT 1;
        """, (slug,))
        row = cur.fetchone()
        if row:
            ing_id = row["ingredient_id"]
        else:
            cur.execute("""
                INSERT INTO active_ingredients (slug, standard_name_en, cas_number, is_banned_in_vn)
                VALUES (%s, %s, %s, FALSE)
                ON CONFLICT (slug) DO UPDATE SET standard_name_en = EXCLUDED.standard_name_en
                RETURNING ingredient_id::text AS ingredient_id;
            """, (slug, db_name, cas_number))
            ing_id = cur.fetchone()["ingredient_id"]

    if ing_cache is not None:
        ing_cache[slug] = ing_id
    return ing_id


def upsert_mrl_record(
    conn,
    ingredient_id: str,
    commodity_id: str,
    market_code: str,
    mrl_value: float,
    is_lod: bool = False,
    is_default_mrl: bool = False,
    status: str = "active",
    valid_from: str = None,
    document_id: str = None,
    residue_definition: str = None,
    footnotes: str = None,
):
    """
    Cap nhat MRL co luu lich su:
    - Neu status='active' va gia tri moi khac gia tri active cu -> chuyen ban ghi cu thanh 'historical'
      de giao dien hien gach ngang 'Cu: ...'.
    - Neu gia tri khong doi -> cap nhat metadata (van ban, dinh nghia du luong, ghi chu).
    """
    with conn.cursor() as cur:
        if status == "active":
            cur.execute("""
                SELECT mrl_value, is_lod
                FROM mrl_records
                WHERE ingredient_id::text = %s
                  AND commodity_id::text = %s
                  AND market_code = %s
                  AND status = 'active'
                LIMIT 1;
            """, (ingredient_id, commodity_id, market_code))
            existing = cur.fetchone()

            if existing:
                old_val = float(existing["mrl_value"]) if existing["mrl_value"] is not None else None
                if old_val == mrl_value and bool(existing["is_lod"]) == bool(is_lod):
                    cur.execute("""
                        UPDATE mrl_records
                        SET is_default_mrl = %s,
                            established_by_doc_id = COALESCE(%s, established_by_doc_id),
                            market_residue_definition = COALESCE(%s, market_residue_definition),
                            footnotes = COALESCE(%s, footnotes)
                        WHERE ingredient_id::text = %s
                          AND commodity_id::text = %s
                          AND market_code = %s
                          AND status = 'active';
                    """, (
                        is_default_mrl, document_id, residue_definition, footnotes,
                        ingredient_id, commodity_id, market_code
                    ))
                    return "unchanged"
                else:
                    cur.execute("""
                        UPDATE mrl_records
                        SET status = 'superseded'
                        WHERE ingredient_id::text = %s
                          AND commodity_id::text = %s
                          AND market_code = %s
                          AND status = 'active';
                    """, (ingredient_id, commodity_id, market_code))

            cur.execute("""
                INSERT INTO mrl_records (
                    ingredient_id, commodity_id, market_code, mrl_value, is_lod, is_default_mrl,
                    status, valid_from, established_by_doc_id, market_residue_definition, footnotes
                )
                VALUES (%s, %s, %s, %s, %s, %s, 'active', COALESCE(%s::date, CURRENT_DATE), %s, %s, %s);
            """, (
                ingredient_id, commodity_id, market_code, mrl_value, is_lod, is_default_mrl,
                valid_from, document_id, residue_definition, footnotes
            ))
            return "updated"

        elif status == "upcoming":
            cur.execute("""
                SELECT 1
                FROM mrl_records
                WHERE ingredient_id::text = %s
                  AND commodity_id::text = %s
                  AND market_code = %s
                  AND status = 'upcoming'
                LIMIT 1;
            """, (ingredient_id, commodity_id, market_code))
            existing_up = cur.fetchone()
            if existing_up:
                cur.execute("""
                    UPDATE mrl_records
                    SET mrl_value = %s,
                        is_lod = %s,
                        is_default_mrl = %s,
                        valid_from = %s::date,
                        established_by_doc_id = COALESCE(%s, established_by_doc_id),
                        market_residue_definition = COALESCE(%s, market_residue_definition),
                        footnotes = COALESCE(%s, footnotes)
                    WHERE ingredient_id::text = %s
                      AND commodity_id::text = %s
                      AND market_code = %s
                      AND status = 'upcoming';
                """, (
                    mrl_value, is_lod, is_default_mrl, valid_from,
                    document_id, residue_definition, footnotes,
                    ingredient_id, commodity_id, market_code
                ))
            else:
                cur.execute("""
                    INSERT INTO mrl_records (
                        ingredient_id, commodity_id, market_code, mrl_value, is_lod, is_default_mrl,
                        status, valid_from, established_by_doc_id, market_residue_definition, footnotes
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'upcoming', %s::date, %s, %s, %s);
                """, (
                    ingredient_id, commodity_id, market_code, mrl_value, is_lod, is_default_mrl,
                    valid_from, document_id, residue_definition, footnotes
                ))
            return "upcoming_saved"
