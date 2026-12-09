import os
from contextlib import asynccontextmanager
from typing import List, Optional
import asyncpg
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:129600@localhost:5432/pesticide_mrl_db"
)

pool: Optional[asyncpg.Pool] = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    yield
    if pool:
        await pool.close()


app = FastAPI(title="AgriMRL Compliance API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
async def serve_frontend():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return FileResponse(os.path.join(base_dir, "test_mrl_frontend.html"))


@app.get("/api/v1/ingredients/search")
async def search_ingredients(
    q: str = Query("", description="Tu khoa tim kiem"),
    limit: int = Query(300, ge=1, le=500),
):
    term = q.strip()
    async with pool.acquire() as conn:
        if not term:
            rows = await conn.fetch(
                """
                SELECT
                    ingredient_id::text AS ingredient_id,
                    slug,
                    cas_number,
                    standard_name_en,
                    standard_name_vi,
                    chemical_group,
                    pesticide_type,
                    is_banned_in_vn,
                    NULL::text AS matched_alias
                FROM active_ingredients
                ORDER BY standard_name_en ASC
                LIMIT $1;
                """,
                limit,
            )
        else:
            like_pattern = f"%{term}%"
            rows = await conn.fetch(
                """
                WITH matched AS (
                    SELECT
                        ai.ingredient_id::text AS ingredient_id,
                        ai.slug,
                        ai.cas_number,
                        ai.standard_name_en,
                        ai.standard_name_vi,
                        ai.chemical_group,
                        ai.pesticide_type,
                        ai.is_banned_in_vn,
                        NULL::text AS matched_alias,
                        CASE
                            WHEN LOWER(ai.standard_name_en) = LOWER($1) THEN 100
                            WHEN ai.standard_name_en ILIKE $1 || '%' THEN 90
                            ELSE 70
                        END AS score
                    FROM active_ingredients ai
                    WHERE ai.standard_name_en ILIKE $2
                       OR COALESCE(ai.cas_number, '') ILIKE $2
                       OR COALESCE(ai.standard_name_vi, '') ILIKE $2

                    UNION ALL

                    SELECT
                        ai.ingredient_id::text AS ingredient_id,
                        ai.slug,
                        ai.cas_number,
                        ai.standard_name_en,
                        ai.standard_name_vi,
                        ai.chemical_group,
                        ai.pesticide_type,
                        ai.is_banned_in_vn,
                        ia.alias_name AS matched_alias,
                        80 AS score
                    FROM active_ingredients ai
                    JOIN ingredient_aliases ia ON ia.ingredient_id = ai.ingredient_id
                    WHERE ia.alias_name ILIKE $2
                )
                SELECT * FROM (
                    SELECT DISTINCT ON (ingredient_id)
                        ingredient_id, slug, cas_number, standard_name_en, standard_name_vi,
                        chemical_group, pesticide_type, is_banned_in_vn, matched_alias, score
                    FROM matched
                    ORDER BY ingredient_id, score DESC
                ) sub
                ORDER BY standard_name_en ASC
                LIMIT $3;
                """,
                term,
                like_pattern,
                limit,
            )

    return [dict(r) for r in rows]


@app.get("/api/v1/ingredients/{ingredient_ref}/mrl-matrix")
async def get_mrl_matrix(
    ingredient_ref: str,
    markets: List[str] = Query(default=["VN", "EU", "US", "JP", "CN"]),
    only_changes: bool = Query(default=False),
):
    async with pool.acquire() as conn:
        ing = await conn.fetchrow(
            """
            SELECT
                ingredient_id,
                slug,
                cas_number,
                standard_name_en,
                standard_name_vi,
                chemical_group,
                pesticide_type,
                is_banned_in_vn
            FROM active_ingredients
            WHERE ingredient_id::text = $1 OR slug = $1
            LIMIT 1;
            """,
            ingredient_ref,
        )
        if not ing:
            raise HTTPException(status_code=404, detail="Khong tim thay hoat chat")

        commodities = await conn.fetch(
            """
            SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
            FROM commodities
            ORDER BY name_vi ASC;
            """
        )

        records = await conn.fetch(
            """
            SELECT
                m.mrl_id::text AS mrl_id,
                m.commodity_id::text AS commodity_id,
                m.market_code,
                m.mrl_value,
                m.unit,
                m.is_lod,
                m.is_default_mrl,
                m.status,
                m.valid_from,
                m.market_residue_definition,
                m.footnotes,
                d.document_number
            FROM mrl_records m
            LEFT JOIN regulatory_documents d ON d.document_id = m.established_by_doc_id
            WHERE m.ingredient_id = $1
              AND m.market_code = ANY($2::text[])
              AND m.status IN ('active', 'upcoming', 'superseded')
            ORDER BY m.valid_from DESC NULLS LAST;
            """,
            ing["ingredient_id"],
            markets,
        )

    # Nhom ban ghi theo commodity_id va market_code
    grouped = {}
    for r in records:
        cid = r["commodity_id"]
        mkt = r["market_code"]
        grouped.setdefault(cid, {}).setdefault(mkt, []).append(dict(r))

    matrix_rows = []
    for c in commodities:
        cid = c["commodity_id"]
        mkt_cells = {}
        has_change = False

        for mkt in markets:
            recs = grouped.get(cid, {}).get(mkt, [])
            active_recs = [x for x in recs if x["status"] in ("active", "upcoming")]
            old_recs = [x for x in recs if x["status"] == "superseded"]
            prev_val = float(old_recs[0]["mrl_value"]) if old_recs and old_recs[0]["mrl_value"] is not None else None

            formatted_cells = []
            for ar in active_recs:
                curr_val = float(ar["mrl_value"]) if ar["mrl_value"] is not None else None
                change_pct = None
                if curr_val is not None and prev_val is not None and prev_val > 0:
                    change_pct = round(((curr_val - prev_val) / prev_val) * 100, 1)
                    if change_pct != 0:
                        has_change = True
                if ar["status"] == "upcoming":
                    has_change = True

                formatted_cells.append({
                    "mrl_id": ar["mrl_id"],
                    "current_mrl": curr_val,
                    "previous_mrl": prev_val,
                    "change_percent": change_pct,
                    "unit": ar["unit"] or "mg/kg",
                    "is_lod": ar["is_lod"],
                    "is_default_mrl": ar["is_default_mrl"],
                    "status": ar["status"],
                    "valid_from": str(ar["valid_from"]) if ar["valid_from"] else None,
                    "document_number": ar["document_number"],
                    "residue_definition": ar["market_residue_definition"],
                    "footnotes": ar["footnotes"],
                })
            mkt_cells[mkt] = formatted_cells

        if only_changes and not has_change:
            continue

        matrix_rows.append({
            "commodity_id": cid,
            "codex_code": c["codex_code"],
            "name_vi": c["name_vi"],
            "name_en": c["name_en"],
            "markets": mkt_cells,
        })

    return {
        "ingredient_id": str(ing["ingredient_id"]),
        "slug": ing["slug"],
        "cas_number": ing["cas_number"],
        "standard_name_en": ing["standard_name_en"],
        "standard_name_vi": ing["standard_name_vi"],
        "chemical_group": ing["chemical_group"],
        "pesticide_type": ing["pesticide_type"],
        "is_banned_in_vn": ing["is_banned_in_vn"],
        "rows": matrix_rows,
    }


@app.get("/api/v1/ingredients/{ingredient_ref}/timeline")
async def get_ingredient_timeline(ingredient_ref: str):
    async with pool.acquire() as conn:
        ing = await conn.fetchrow(
            "SELECT ingredient_id FROM active_ingredients WHERE ingredient_id::text = $1 OR slug = $1 LIMIT 1;",
            ingredient_ref,
        )
        if not ing:
            return []

        docs = await conn.fetch(
            """
            SELECT
                d.document_id::text AS document_id,
                d.market_code,
                d.document_number,
                d.title,
                d.published_date,
                d.effective_date,
                d.ai_summary_vi,
                COUNT(DISTINCT m.commodity_id) AS affected_commodities_count
            FROM regulatory_documents d
            JOIN mrl_records m ON m.established_by_doc_id = d.document_id
            WHERE m.ingredient_id = $1
            GROUP BY d.document_id
            ORDER BY COALESCE(d.effective_date, d.published_date) DESC NULLS LAST;
            """,
            ing["ingredient_id"],
        )

    result = []
    for d in docs:
        item = dict(d)
        item["published_date"] = str(item["published_date"]) if item["published_date"] else None
        item["effective_date"] = str(item["effective_date"]) if item["effective_date"] else None
        result.append(item)
    return result


@app.get("/api/v1/documents/{document_id}")
async def get_document_detail(document_id: str):
    async with pool.acquire() as conn:
        doc = await conn.fetchrow(
            """
            SELECT
                document_id::text AS document_id,
                market_code,
                document_number,
                title,
                published_date,
                effective_date,
                source_url,
                ai_summary_vi
            FROM regulatory_documents
            WHERE document_id::text = $1
            LIMIT 1;
            """,
            document_id,
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Khong tim thay van ban")

        impacts = await conn.fetch(
            """
            SELECT
                ai.standard_name_en AS ingredient_name,
                c.name_vi AS commodity_name_vi,
                m.mrl_value AS new_mrl,
                m.is_lod,
                NULL::numeric AS old_mrl
            FROM mrl_records m
            JOIN active_ingredients ai ON ai.ingredient_id = m.ingredient_id
            JOIN commodities c ON c.commodity_id = m.commodity_id
            WHERE m.established_by_doc_id::text = $1
            ORDER BY ai.standard_name_en, c.name_vi;
            """,
            document_id,
        )

    data = dict(doc)
    data["published_date"] = str(data["published_date"]) if data["published_date"] else None
    data["effective_date"] = str(data["effective_date"]) if data["effective_date"] else None
    data["impacts"] = [
        {
            "ingredient_name": r["ingredient_name"],
            "commodity_name_vi": r["commodity_name_vi"],
            "old_mrl": float(r["old_mrl"]) if r["old_mrl"] is not None else None,
            "new_mrl": float(r["new_mrl"]) if r["new_mrl"] is not None else None,
            "is_lod": r["is_lod"],
        }
        for r in impacts
    ]
    return data
