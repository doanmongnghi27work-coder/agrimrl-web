import os
from fastapi.responses import FileResponse
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID

import asyncpg
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://postgres:129600@localhost:5432/pesticide_mrl_db"
)


class IngredientSearchItem(BaseModel):
    ingredient_id: str
    cas_number: Optional[str]
    standard_name_en: str
    standard_name_vi: Optional[str]
    chemical_group: Optional[str]
    pesticide_type: Optional[str]
    is_banned_in_vn: bool
    matched_alias: Optional[str] = None


class MarketMRLCell(BaseModel):
    mrl_id: UUID
    market_code: str
    current_mrl: Optional[Decimal]
    unit: str
    is_lod: bool
    is_default_mrl: bool
    status: str
    valid_from: date
    previous_mrl: Optional[Decimal] = None
    change_percent: Optional[float] = None
    residue_definition: Optional[str] = None
    footnotes: Optional[str] = None
    document_id: Optional[UUID] = None
    document_number: Optional[str] = None


class CommodityMatrixRow(BaseModel):
    commodity_id: UUID
    codex_code: Optional[str]
    name_vi: str
    name_en: str
    markets: Dict[str, List[MarketMRLCell]]


class IngredientMRLMatrixResponse(BaseModel):
    ingredient_id: str
    cas_number: Optional[str]
    standard_name_en: str
    standard_name_vi: Optional[str]
    chemical_group: Optional[str]
    is_banned_in_vn: bool
    rows: List[CommodityMatrixRow]


class TimelineDocumentItem(BaseModel):
    document_id: UUID
    market_code: str
    document_number: str
    title: str
    document_type: Optional[str]
    published_date: date
    effective_date: Optional[date]
    ai_summary_vi: Optional[str]
    source_url: Optional[str]
    archived_pdf_url: Optional[str]
    affected_commodities_count: int


class DocumentImpactRow(BaseModel):
    ingredient_name: str
    cas_number: Optional[str]
    commodity_name_vi: str
    codex_code: Optional[str]
    old_mrl: Optional[Decimal]
    new_mrl: Optional[Decimal]
    is_lod: bool
    valid_from: date


class DocumentDetailResponse(BaseModel):
    document_id: UUID
    market_code: str
    document_number: str
    title: str
    published_date: date
    effective_date: Optional[date]
    ai_summary_vi: Optional[str]
    source_url: Optional[str]
    archived_pdf_url: Optional[str]
    impacts: List[DocumentImpactRow]


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.pool = await asyncpg.create_pool(dsn=DATABASE_URL, min_size=2, max_size=10)
    yield
    await app.state.pool.close()


app = FastAPI(title="AgriMRL PostgreSQL API", lifespan=lifespan)
@app.get("/")
async def serve_frontend():
    return FileResponse("test_mrl_frontend.html")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def resolve_ingredient(conn: asyncpg.Connection, id_or_slug: str):
    return await conn.fetchrow("""
        SELECT ingredient_id, slug, cas_number, standard_name_en, standard_name_vi,
               chemical_group, is_banned_in_vn
        FROM active_ingredients
        WHERE ingredient_id::text = $1 OR slug = $1 OR LOWER(standard_name_en) = LOWER($1)
        LIMIT 1
    """, id_or_slug)


@app.get("/api/v1/ingredients/search", response_model=List[IngredientSearchItem])
async def search_ingredients(
    request: Request,
    q: str = Query(..., min_length=1),
    limit: int = Query(100, ge=1, le=500)
):
    query_str = q.strip()
    sql = """
        WITH matched AS (
            SELECT
                COALESCE(ai.slug, ai.ingredient_id::text) AS ingredient_id,
                ai.cas_number,
                ai.standard_name_en,
                ai.standard_name_vi,
                ai.chemical_group,
                ai.pesticide_type,
                ai.is_banned_in_vn,
                NULL::TEXT AS matched_alias,
                similarity(ai.standard_name_en, $1) AS score
            FROM active_ingredients ai
            WHERE ai.cas_number ILIKE $2
               OR ai.standard_name_en ILIKE $2
               OR ai.standard_name_en % $1

            UNION ALL

            SELECT
                COALESCE(ai.slug, ai.ingredient_id::text) AS ingredient_id,
                ai.cas_number,
                ai.standard_name_en,
                ai.standard_name_vi,
                ai.chemical_group,
                ai.pesticide_type,
                ai.is_banned_in_vn,
                al.alias_name AS matched_alias,
                similarity(al.alias_name, $1) AS score
            FROM ingredient_aliases al
            JOIN active_ingredients ai ON al.ingredient_id = ai.ingredient_id
            WHERE al.alias_name ILIKE $2 OR al.alias_name % $1
        )
        SELECT DISTINCT ON (ingredient_id)
            ingredient_id, cas_number, standard_name_en, standard_name_vi,
            chemical_group, pesticide_type, is_banned_in_vn, matched_alias
        FROM matched
        ORDER BY ingredient_id, score DESC
        ) sub
        ORDER BY standard_name_en ASC
        LIMIT $3;
    """
    async with request.app.state.pool.acquire() as conn:
        rows = await conn.fetch(sql, query_str, f"%{query_str}%", limit)
        return [dict(r) for r in rows]


@app.get("/api/v1/ingredients/{ingredient_id}/mrl-matrix", response_model=IngredientMRLMatrixResponse)
async def get_ingredient_mrl_matrix(
    request: Request,
    ingredient_id: str,
    markets: Optional[List[str]] = Query(None),
    only_changes: bool = Query(False)
):
    async with request.app.state.pool.acquire() as conn:
        ing = await resolve_ingredient(conn, ingredient_id)
        if not ing:
            raise HTTPException(status_code=404, detail="Khong tim thay hoat chat")

        records = await conn.fetch("""
            SELECT
                r.mrl_id,
                r.commodity_id,
                c.codex_code,
                c.name_vi AS commodity_name_vi,
                c.name_en AS commodity_name_en,
                r.market_code,
                r.mrl_value,
                r.unit,
                r.is_lod,
                r.is_default_mrl,
                r.status::TEXT AS status,
                r.valid_from,
                r.market_residue_definition,
                r.footnotes,
                prev.mrl_value AS previous_mrl,
                doc.document_id,
                doc.document_number
            FROM mrl_records r
            JOIN commodities c ON r.commodity_id = c.commodity_id
            LEFT JOIN mrl_records prev ON r.previous_mrl_id = prev.mrl_id
            LEFT JOIN regulatory_documents doc ON r.established_by_doc_id = doc.document_id
            WHERE r.ingredient_id = $1
              AND r.status IN ('active', 'upcoming', 'draft')
              AND ($2::VARCHAR[] IS NULL OR r.market_code = ANY($2))
            ORDER BY c.name_vi ASC, r.market_code ASC, r.valid_from ASC;
        """, ing["ingredient_id"], markets)

    matrix_map = {}
    for rec in records:
        cid = str(rec["commodity_id"])
        if cid not in matrix_map:
            matrix_map[cid] = {
                "commodity_id": rec["commodity_id"],
                "codex_code": rec["codex_code"],
                "name_vi": rec["commodity_name_vi"],
                "name_en": rec["commodity_name_en"],
                "markets": {},
                "has_alert": False
            }

        change_pct = None
        if rec["previous_mrl"] is not None and rec["mrl_value"] is not None and rec["previous_mrl"] > 0:
            change_pct = round(float((rec["mrl_value"] - rec["previous_mrl"]) / rec["previous_mrl"] * 100), 2)

        if rec["status"] in ("upcoming", "draft") or change_pct is not None:
            matrix_map[cid]["has_alert"] = True

        cell = MarketMRLCell(
            mrl_id=rec["mrl_id"],
            market_code=rec["market_code"],
            current_mrl=rec["mrl_value"],
            unit=rec["unit"],
            is_lod=rec["is_lod"],
            is_default_mrl=rec["is_default_mrl"],
            status=rec["status"],
            valid_from=rec["valid_from"],
            previous_mrl=rec["previous_mrl"],
            change_percent=change_pct,
            residue_definition=rec["market_residue_definition"],
            footnotes=rec["footnotes"],
            document_id=rec["document_id"],
            document_number=rec["document_number"]
        )
        matrix_map[cid]["markets"].setdefault(rec["market_code"], []).append(cell)

    result_rows = []
    for item in matrix_map.values():
        if only_changes and not item["has_alert"]:
            continue
        result_rows.append(CommodityMatrixRow(**item))

    return IngredientMRLMatrixResponse(
        ingredient_id=ing["slug"] or str(ing["ingredient_id"]),
        cas_number=ing["cas_number"],
        standard_name_en=ing["standard_name_en"],
        standard_name_vi=ing["standard_name_vi"],
        chemical_group=ing["chemical_group"],
        is_banned_in_vn=ing["is_banned_in_vn"],
        rows=result_rows
    )


@app.get("/api/v1/ingredients/{ingredient_id}/timeline", response_model=List[TimelineDocumentItem])
async def get_ingredient_regulatory_timeline(
    request: Request,
    ingredient_id: str,
    status_filter: Optional[str] = Query(None)
):
    async with request.app.state.pool.acquire() as conn:
        ing = await resolve_ingredient(conn, ingredient_id)
        if not ing:
            return []

        rows = await conn.fetch("""
            SELECT
                doc.document_id,
                doc.market_code,
                doc.document_number,
                doc.title,
                doc.document_type,
                doc.published_date,
                doc.effective_date,
                doc.ai_summary_vi,
                doc.source_url,
                doc.archived_pdf_url,
                COUNT(DISTINCT r.commodity_id) AS affected_commodities_count
            FROM regulatory_documents doc
            JOIN mrl_records r ON r.established_by_doc_id = doc.document_id
            WHERE r.ingredient_id = $1
              AND ($2::TEXT IS NULL OR r.status::TEXT = $2)
            GROUP BY doc.document_id
            ORDER BY COALESCE(doc.effective_date, doc.published_date) DESC;
        """, ing["ingredient_id"], status_filter)
        return [dict(r) for r in rows]


@app.get("/api/v1/documents/{document_id}", response_model=DocumentDetailResponse)
async def get_document_detail(request: Request, document_id: UUID):
    async with request.app.state.pool.acquire() as conn:
        doc = await conn.fetchrow("""
            SELECT document_id, market_code, document_number, title,
                   published_date, effective_date, ai_summary_vi,
                   source_url, archived_pdf_url
            FROM regulatory_documents
            WHERE document_id = $1
        """, document_id)

        if not doc:
            raise HTTPException(status_code=404, detail="Khong tim thay van ban")

        impacts_rows = await conn.fetch("""
            SELECT
                ai.standard_name_en AS ingredient_name,
                ai.cas_number,
                c.name_vi AS commodity_name_vi,
                c.codex_code,
                prev.mrl_value AS old_mrl,
                curr.mrl_value AS new_mrl,
                curr.is_lod,
                curr.valid_from
            FROM mrl_records curr
            JOIN active_ingredients ai ON curr.ingredient_id = ai.ingredient_id
            JOIN commodities c ON curr.commodity_id = c.commodity_id
            LEFT JOIN mrl_records prev ON curr.previous_mrl_id = prev.mrl_id
            WHERE curr.established_by_doc_id = $1
            ORDER BY ai.standard_name_en ASC, c.name_vi ASC;
        """, document_id)

    return DocumentDetailResponse(
        **dict(doc),
        impacts=[DocumentImpactRow(**dict(r)) for r in impacts_rows]
    )
