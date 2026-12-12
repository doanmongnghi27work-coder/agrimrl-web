import os
from typing import Optional
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

# Giu nguyen chuoi ket noi Neon PostgreSQL cua ban tai day:
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://neondb_owner:npg_ngheM5LT6WVS@ep-icy-grass-binj8ros-pooler.c-5.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
)

app = FastAPI(title="AgriMRL API", version="2.2.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)


@app.get("/")
async def serve_frontend():
    return FileResponse(
        "test_mrl_frontend.html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/api/v1/commodities")
async def list_commodities():
    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
                FROM commodities
                ORDER BY name_vi ASC;
            """)
            return {"items": cur.fetchall()}
    finally:
        conn.close()


@app.get("/api/v1/documents")
async def list_regulatory_documents(
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX"),
    ingredient_slug: Optional[str] = Query(default=None),
    commodity_id: Optional[str] = Query(default=None),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX"]

    conn = get_db()
    try:
        with conn.cursor() as cur:
            # 1. Lay cac van ban sap ban hanh / sap co hieu luc (effective_date > CURRENT_DATE)
            cur.execute("""
                SELECT
                    document_id::text AS document_id,
                    market_code,
                    document_number,
                    title,
                    published_date::text AS published_date,
                    effective_date::text AS effective_date,
                    source_url,
                    ai_summary_vi
                FROM regulatory_documents
                WHERE market_code = ANY(%s)
                  AND effective_date > CURRENT_DATE
                ORDER BY effective_date ASC, market_code ASC;
            """, (market_list,))
            upcoming_docs = cur.fetchall()

            # 2. Lay cac van ban hien hanh lien quan toi hoat chat / nong san dang xem
            if ingredient_slug:
                cur.execute("""
                    SELECT DISTINCT
                        rd.document_id::text AS document_id,
                        rd.market_code,
                        rd.document_number,
                        rd.title,
                        rd.published_date::text AS published_date,
                        rd.effective_date::text AS effective_date,
                        rd.source_url,
                        rd.ai_summary_vi
                    FROM regulatory_documents rd
                    JOIN mrl_records mr ON mr.established_by_doc_id = rd.document_id
                    JOIN active_ingredients ai ON mr.ingredient_id = ai.ingredient_id
                    WHERE ai.slug = %s
                      AND mr.market_code = ANY(%s)
                      AND (rd.effective_date IS NULL OR rd.effective_date <= CURRENT_DATE)
                    ORDER BY rd.market_code ASC, rd.effective_date DESC NULLS LAST;
                """, (ingredient_slug, market_list))
                active_docs = cur.fetchall()
            elif commodity_id:
                cur.execute("""
                    SELECT DISTINCT
                        rd.document_id::text AS document_id,
                        rd.market_code,
                        rd.document_number,
                        rd.title,
                        rd.published_date::text AS published_date,
                        rd.effective_date::text AS effective_date,
                        rd.source_url,
                        rd.ai_summary_vi
                    FROM regulatory_documents rd
                    JOIN mrl_records mr ON mr.established_by_doc_id = rd.document_id
                    WHERE mr.commodity_id::text = %s
                      AND mr.market_code = ANY(%s)
                      AND (rd.effective_date IS NULL OR rd.effective_date <= CURRENT_DATE)
                    ORDER BY rd.market_code ASC, rd.effective_date DESC NULLS LAST
                    LIMIT 30;
                """, (commodity_id, market_list))
                active_docs = cur.fetchall()
            else:
                cur.execute("""
                    SELECT
                        document_id::text AS document_id,
                        market_code,
                        document_number,
                        title,
                        published_date::text AS published_date,
                        effective_date::text AS effective_date,
                        source_url,
                        ai_summary_vi
                    FROM regulatory_documents
                    WHERE market_code = ANY(%s)
                      AND (effective_date IS NULL OR effective_date <= CURRENT_DATE)
                    ORDER BY effective_date DESC NULLS LAST
                    LIMIT 25;
                """, (market_list,))
                active_docs = cur.fetchall()

            return {
                "upcoming": upcoming_docs,
                "active": active_docs,
            }
    finally:
        conn.close()


@app.get("/api/v1/ingredients/search")
async def search_ingredients(
    q: Optional[str] = Query(default="", description="Tu khoa tim kiem"),
    limit: int = Query(default=1500, ge=1, le=3000),
):
    conn = get_db()
    try:
        with conn.cursor() as cur:
            keyword = f"%{(q or '').strip()}%"
            cur.execute("""
                SELECT
                    ai.ingredient_id::text AS ingredient_id,
                    ai.slug,
                    ai.cas_number,
                    ai.standard_name_en,
                    ai.is_banned_in_vn,
                    COALESCE(
                        ARRAY_AGG(DISTINCT mr.market_code) FILTER (WHERE mr.market_code IS NOT NULL),
                        '{}'
                    ) AS markets
                FROM active_ingredients ai
                LEFT JOIN mrl_records mr
                    ON ai.ingredient_id = mr.ingredient_id
                    AND mr.status = 'active'
                WHERE (%s = '%%' OR ai.standard_name_en ILIKE %s OR ai.cas_number ILIKE %s)
                GROUP BY ai.ingredient_id, ai.slug, ai.cas_number, ai.standard_name_en, ai.is_banned_in_vn
                ORDER BY ai.standard_name_en ASC
                LIMIT %s;
            """, (keyword, keyword, keyword, limit))
            rows = cur.fetchall()
            return {"total": len(rows), "items": rows}
    finally:
        conn.close()


@app.get("/api/v1/ingredients/{slug}/matrix")
async def get_ingredient_matrix(
    slug: str,
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX"),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX"]

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT ingredient_id::text AS ingredient_id, slug, cas_number, standard_name_en, is_banned_in_vn
                FROM active_ingredients
                WHERE slug = %s;
            """, (slug,))
            ing = cur.fetchone()
            if not ing:
                raise HTTPException(status_code=404, detail="Khong tim thay hoat chat")

            cur.execute("""
                SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
                FROM commodities
                ORDER BY name_vi ASC;
            """)
            commodities = cur.fetchall()

            cur.execute("""
                SELECT
                    mr.commodity_id::text AS commodity_id,
                    mr.market_code,
                    mr.mrl_value,
                    mr.is_lod,
                    mr.is_default_mrl,
                    mr.market_residue_definition,
                    mr.footnotes,
                    mr.valid_from,
                    rd.document_number,
                    rd.title AS document_title,
                    rd.effective_date,
                    rd.source_url,
                    rd.ai_summary_vi
                FROM mrl_records mr
                LEFT JOIN regulatory_documents rd
                    ON mr.established_by_doc_id = rd.document_id
                WHERE mr.ingredient_id::text = %s
                  AND mr.status = 'active'
                  AND mr.market_code = ANY(%s);
            """, (ing["ingredient_id"], market_list))
            records = cur.fetchall()

            rec_map = {}
            for r in records:
                key = (r["commodity_id"], r["market_code"])
                rec_map[key] = {
                    "record_id": f"{r['commodity_id']}_{r['market_code']}",
                    "current_mrl": float(r["mrl_value"]) if r["mrl_value"] is not None else None,
                    "unit": "mg/kg",
                    "is_lod": bool(r["is_lod"]),
                    "is_default_mrl": bool(r["is_default_mrl"]),
                    "residue_definition": r["market_residue_definition"],
                    "footnotes": r["footnotes"],
                    "valid_from": str(r["valid_from"]) if r["valid_from"] else None,
                    "document": {
                        "number": r["document_number"],
                        "title": r["document_title"],
                        "effective_date": str(r["effective_date"]) if r["effective_date"] else None,
                        "source_url": r["source_url"],
                        "summary_vi": r["ai_summary_vi"],
                    }
                }

            matrix_rows = []
            for c in commodities:
                cells = {}
                for m_code in market_list:
                    cells[m_code] = rec_map.get((c["commodity_id"], m_code))
                matrix_rows.append({
                    "commodity_id": c["commodity_id"],
                    "codex_code": c["codex_code"],
                    "name_vi": c["name_vi"],
                    "name_en": c["name_en"],
                    "markets": cells,
                })

            return {
                "ingredient": ing,
                "selected_markets": market_list,
                "matrix": matrix_rows,
            }
    finally:
        conn.close()


@app.get("/api/v1/commodities/{commodity_id}/matrix")
async def get_commodity_matrix(
    commodity_id: str,
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX"),
    q: Optional[str] = Query(default="", description="Loc nhanh ten hoat chat"),
    only_banned_vn: bool = Query(default=False, description="Chi hien hoat chat cam tai VN"),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX"]

    conn = get_db()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
                FROM commodities
                WHERE commodity_id::text = %s;
            """, (commodity_id,))
            comm = cur.fetchone()
            if not comm:
                raise HTTPException(status_code=404, detail="Khong tim thay nong san")

            keyword = f"%{(q or '').strip()}%"
            cur.execute("""
                SELECT
                    ai.ingredient_id::text AS ingredient_id,
                    ai.slug,
                    ai.cas_number,
                    ai.standard_name_en,
                    ai.is_banned_in_vn,
                    mr.market_code,
                    mr.mrl_value,
                    mr.is_lod,
                    mr.is_default_mrl,
                    mr.market_residue_definition,
                    mr.footnotes,
                    mr.valid_from,
                    rd.document_number,
                    rd.title AS document_title,
                    rd.effective_date,
                    rd.source_url,
                    rd.ai_summary_vi
                FROM mrl_records mr
                JOIN active_ingredients ai
                    ON mr.ingredient_id = ai.ingredient_id
                LEFT JOIN regulatory_documents rd
                    ON mr.established_by_doc_id = rd.document_id
                WHERE mr.commodity_id::text = %s
                  AND mr.status = 'active'
                  AND mr.market_code = ANY(%s)
                  AND (%s = '%%' OR ai.standard_name_en ILIKE %s OR ai.cas_number ILIKE %s)
                  AND (%s = FALSE OR ai.is_banned_in_vn = TRUE)
                ORDER BY ai.standard_name_en ASC;
            """, (commodity_id, market_list, keyword, keyword, keyword, only_banned_vn))
            records = cur.fetchall()

            ing_map = {}
            for r in records:
                ing_id = r["ingredient_id"]
                if ing_id not in ing_map:
                    ing_map[ing_id] = {
                        "ingredient_id": ing_id,
                        "slug": r["slug"],
                        "cas_number": r["cas_number"],
                        "standard_name_en": r["standard_name_en"],
                        "is_banned_in_vn": bool(r["is_banned_in_vn"]),
                        "markets": {m: None for m in market_list},
                    }
                ing_map[ing_id]["markets"][r["market_code"]] = {
                    "record_id": f"{ing_id}_{r['market_code']}",
                    "current_mrl": float(r["mrl_value"]) if r["mrl_value"] is not None else None,
                    "unit": "mg/kg",
                    "is_lod": bool(r["is_lod"]),
                    "is_default_mrl": bool(r["is_default_mrl"]),
                    "residue_definition": r["market_residue_definition"],
                    "footnotes": r["footnotes"],
                    "valid_from": str(r["valid_from"]) if r["valid_from"] else None,
                    "document": {
                        "number": r["document_number"],
                        "title": r["document_title"],
                        "effective_date": str(r["effective_date"]) if r["effective_date"] else None,
                        "source_url": r["source_url"],
                        "summary_vi": r["ai_summary_vi"],
                    }
                }

            rows = list(ing_map.values())
            return {
                "commodity": comm,
                "selected_markets": market_list,
                "total_ingredients": len(rows),
                "rows": rows,
            }
    finally:
        conn.close()