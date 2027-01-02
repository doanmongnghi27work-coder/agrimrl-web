import os
import re
import unicodedata
import hashlib
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values


def ensure_mrl_bulletins_table(conn):
    """Create the monthly bulletin table when the bulletin API is first used."""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mrl_bulletins (
                id SERIAL PRIMARY KEY,
                period VARCHAR(7) NOT NULL,
                market VARCHAR(20) NOT NULL,
                title TEXT NOT NULL,
                doc_number TEXT,
                status VARCHAR(20) NOT NULL DEFAULT 'active',
                effective_date DATE,
                affected_commodities TEXT,
                summary TEXT,
                content_text TEXT,
                comparison_rows JSONB NOT NULL DEFAULT '[]'::jsonb,
                image_data_url TEXT,
                source_url TEXT,
                is_published BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW(),
                CONSTRAINT mrl_bulletins_period_format CHECK (period ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
                CONSTRAINT mrl_bulletins_market_valid CHECK (market IN ('VN', 'EU', 'US', 'KR', 'JP', 'CN', 'CODEX', 'AUS', 'ALL')),
                CONSTRAINT mrl_bulletins_status_valid CHECK (status IN ('upcoming', 'active'))
            );
            CREATE INDEX IF NOT EXISTS idx_mrl_bulletins_public_period_market
                ON mrl_bulletins (period DESC, market)
                WHERE is_published = TRUE;
        """)
        cur.execute("ALTER TABLE mrl_bulletins ADD COLUMN IF NOT EXISTS content_text TEXT;")
        cur.execute("ALTER TABLE mrl_bulletins ADD COLUMN IF NOT EXISTS comparison_rows JSONB NOT NULL DEFAULT '[]'::jsonb;")
        cur.execute("ALTER TABLE mrl_bulletins ADD COLUMN IF NOT EXISTS image_data_url TEXT;")
        cur.execute("ALTER TABLE mrl_bulletins DROP CONSTRAINT IF EXISTS mrl_bulletins_market_valid;")
        cur.execute("ALTER TABLE mrl_bulletins ADD CONSTRAINT mrl_bulletins_market_valid CHECK (market IN ('VN','EU','US','KR','JP','CN','CODEX','AUS','ALL'));")
    conn.commit()


def list_mrl_bulletins(conn, period=None, market=None, published_only=False):
    clauses = []
    params = []
    if period:
        clauses.append("period = %s")
        params.append(period)
    if market and market != "ALL":
        clauses.append("market IN (%s, 'ALL')")
        params.append(market)
    if published_only:
        clauses.append("is_published = TRUE")
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT id, period, market, title, doc_number, status, effective_date::text AS effective_date, "
            "affected_commodities, summary, content_text, comparison_rows, image_data_url, source_url, is_published, created_at::text AS created_at, "
            "updated_at::text AS updated_at FROM mrl_bulletins" + where + " ORDER BY period DESC, "
            "effective_date DESC NULLS LAST, market, id DESC;",
            tuple(params),
        )
        items = cur.fetchall()
        period_filter = " WHERE is_published = TRUE" if published_only else ""
        cur.execute("SELECT DISTINCT period FROM mrl_bulletins" + period_filter + " ORDER BY period DESC;")
        available_periods = [row["period"] for row in cur.fetchall()]
    return {"items": items, "available_periods": available_periods}


def create_mrl_bulletin(conn, values):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO mrl_bulletins (
                period, market, title, doc_number, status, effective_date,
                affected_commodities, summary, content_text, comparison_rows, image_data_url, source_url, is_published
            ) VALUES (
                %(period)s, %(market)s, %(title)s, %(doc_number)s, %(status)s, %(effective_date)s,
                %(affected_commodities)s, %(summary)s, %(content_text)s, %(comparison_rows)s, %(image_data_url)s, %(source_url)s, %(is_published)s
            )
            RETURNING id, period, market, title, doc_number, status, effective_date::text AS effective_date,
                      affected_commodities, summary, content_text, comparison_rows, image_data_url, source_url, is_published,
                      created_at::text AS created_at, updated_at::text AS updated_at;
        """, values)
        return cur.fetchone()


def update_mrl_bulletin(conn, bulletin_id, values):
    with conn.cursor() as cur:
        cur.execute("""
            UPDATE mrl_bulletins SET
                period = %(period)s, market = %(market)s, title = %(title)s,
                doc_number = %(doc_number)s, status = %(status)s, effective_date = %(effective_date)s,
                affected_commodities = %(affected_commodities)s, summary = %(summary)s,
                content_text = %(content_text)s, comparison_rows = %(comparison_rows)s, image_data_url = %(image_data_url)s,
                source_url = %(source_url)s, is_published = %(is_published)s, updated_at = NOW()
            WHERE id = %(id)s
            RETURNING id, period, market, title, doc_number, status, effective_date::text AS effective_date,
                      affected_commodities, summary, content_text, comparison_rows, image_data_url, source_url, is_published,
                      created_at::text AS created_at, updated_at::text AS updated_at;
        """, {**values, "id": bulletin_id})
        return cur.fetchone()


def delete_mrl_bulletin(conn, bulletin_id):
    with conn.cursor() as cur:
        cur.execute("DELETE FROM mrl_bulletins WHERE id = %s RETURNING id;", (bulletin_id,))
        return cur.fetchone()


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


def canonical_ingredient_key(name: str) -> str:
    """Internal match key; never use this value as a display name."""
    text = re.sub(r"\s+", " ", str(name or "")).strip().casefold()
    text = re.sub(r"\s*\(sum\s+of\s+[^)]*\)", "", text, flags=re.I)
    suffixes = (
        r"\s*\(\s*r\s*,\s*f\s*\)\s*$",
        r"\s*\(\s*r\s*\)\s*,\s*\(\s*f\s*\)\s*$",
        r"\s*\(\s*r\s*\)\s*$",
        r"\s*\(\s*f\s*\)\s*$",
    )
    changed = True
    while changed:
        changed = False
        for pattern in suffixes:
            cleaned, count = re.subn(pattern, "", text, count=1, flags=re.I)
            if count:
                text = cleaned.strip()
                changed = True
                break
    return re.sub(r"\s+", " ", text).strip()


def ingredient_names_match(left: str, right: str) -> bool:
    """Match exact canonical names, plus likely 100-character DB truncations."""
    a, b = canonical_ingredient_key(left), canonical_ingredient_key(right)
    if not a or not b:
        return False
    if a == b:
        return True
    left_raw, right_raw = str(left or "").strip(), str(right or "").strip()
    if len(left_raw) >= 98 and len(a) >= 90 and b.startswith(a):
        return True
    if len(right_raw) >= 98 and len(b) >= 90 and a.startswith(b):
        return True
    return False


def ensure_full_ingredient_names(conn) -> bool:
    """Expand the display-name field to TEXT so official qualifiers are retained."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT data_type FROM information_schema.columns
            WHERE table_schema = ANY(current_schemas(false))
              AND table_name = 'active_ingredients' AND column_name = 'standard_name_en'
            ORDER BY array_position(current_schemas(false), table_schema::name) LIMIT 1
        """)
        row = cur.fetchone()
        if row and row["data_type"] == "character varying":
            cur.execute("ALTER TABLE active_ingredients ALTER COLUMN standard_name_en TYPE TEXT")
            return True
    return False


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
    cleaned_by_key = {}
    for raw in standard_names or []:
        name = re.sub(r"\s+", " ", (raw or "").strip())
        if not name:
            continue
        key = canonical_ingredient_key(name)
        slug = make_slug(key)
        if not key or not slug:
            continue
        cleaned_by_key.setdefault(key, (slug, name, False))
    if not cleaned_by_key:
        return 0

    ensure_full_ingredient_names(conn)
    with conn.cursor() as cur:
        cur.execute("SELECT standard_name_en FROM active_ingredients")
        existing_names = [row["standard_name_en"] for row in cur.fetchall()]
    existing_keys = {canonical_ingredient_key(name) for name in existing_names}
    cleaned = [value for key, value in cleaned_by_key.items()
               if key not in existing_keys and not any(ingredient_names_match(value[1], name) for name in existing_names)]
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
    """Find by an internal canonical key while preserving the stored display name."""
    clean_name = re.sub(r"\s+", " ", (standard_name_en or "").strip())
    key = canonical_ingredient_key(clean_name)
    slug = make_slug(key)
    if not key or not slug:
        return None
    cache = ing_cache if ing_cache is not None else {}
    if not cache.get("__canonical_loaded__"):
        ensure_full_ingredient_names(conn)
        with conn.cursor() as cur:
            cur.execute("SELECT ingredient_id::text AS ingredient_id, standard_name_en FROM active_ingredients")
            existing_rows = cur.fetchall()
        cache["__canonical_rows__"] = existing_rows
        for row in existing_rows:
            cache.setdefault(canonical_ingredient_key(row["standard_name_en"]), row["ingredient_id"])
        cache["__canonical_loaded__"] = True
    match = next((row for row in cache.get("__canonical_rows__", [])
                  if ingredient_names_match(clean_name, row["standard_name_en"])), None)
    if match:
        qualified = re.search(r"\(\s*(?:R\s*,\s*F|R|F)\s*\)", clean_name, re.I)
        already_qualified = re.search(r"\(\s*(?:R\s*,\s*F|R|F)\s*\)", match["standard_name_en"] or "", re.I)
        if qualified and not already_qualified:
            with conn.cursor() as cur:
                cur.execute("UPDATE active_ingredients SET standard_name_en = %s WHERE ingredient_id::text = %s",
                            (clean_name, str(match["ingredient_id"])))
            match["standard_name_en"] = clean_name
        cache[key] = match["ingredient_id"]
        return match["ingredient_id"]
    if key in cache:
        return cache[key]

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
                ON CONFLICT (slug) DO NOTHING
                RETURNING ingredient_id::text AS ingredient_id;
            """, (slug, clean_name, cas_number))
            inserted = cur.fetchone()
            if inserted:
                ing_id = inserted["ingredient_id"]
            else:
                cur.execute("SELECT ingredient_id::text AS ingredient_id FROM active_ingredients WHERE slug = %s LIMIT 1", (slug,))
                ing_id = cur.fetchone()["ingredient_id"]
    cache[key] = ing_id
    cache.setdefault("__canonical_rows__", []).append({"ingredient_id": ing_id, "standard_name_en": clean_name})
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
