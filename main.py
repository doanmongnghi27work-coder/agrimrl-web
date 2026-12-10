import os
from typing import List, Optional
import psycopg2
from psycopg2.extras import RealDictCursor
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

# Lay chuoi ket noi tu bien moi truong DATABASE_URL tren Render (hoac dan truc tiep DSN Neon)
DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "postgresql://neondb_owner:npg_ngheM5LT6WVS@ep-icy-grass-binj8ros-pooler.c-5.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require"
)

app = FastAPI(title="AgriMRL API", version="2.0.0")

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
    return FileResponse("test_mrl_frontend.html")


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
                    ai.ingredient_id,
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
                SELECT ingredient_id, slug, cas_number, standard_name_en, is_banned_in_vn
                FROM active_ingredients
                WHERE slug = %s;
            """, (slug,))
            ing = cur.fetchone()
            if not ing:
                raise HTTPException(status_code=404, detail="Khong tim thay hoat chat")

            cur.execute("""
                SELECT commodity_id, codex_code, name_vi, name_en
                FROM commodities
                ORDER BY commodity_id ASC;
            """)
            commodities = cur.fetchall()

            cur.execute("""
                SELECT
                    mr.record_id,
                    mr.commodity_id,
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
                WHERE mr.ingredient_id = %s
                  AND mr.status = 'active'
                  AND mr.market_code = ANY(%s);
            """, (ing["ingredient_id"], market_list))
            records = cur.fetchall()

            rec_map = {}
            for r in records:
                key = (r["commodity_id"], r["market_code"])
                rec_map[key] = {
                    "record_id": str(r["record_id"]),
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