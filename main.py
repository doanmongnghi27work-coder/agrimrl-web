from contextlib import contextmanager
import os
import re
import logging
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
import threading
import tempfile
from typing import Optional
import bcrypt
import jwt
import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor
from fastapi import Depends, FastAPI, HTTPException, Query, Response, UploadFile, File
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel
from psycopg2.extras import Json
from db_helper import (
    create_mrl_bulletin,
    delete_mrl_bulletin,
    ensure_mrl_bulletins_table,
    list_mrl_bulletins,
    update_mrl_bulletin,
)

# Giu nguyen chuoi ket noi Neon PostgreSQL cua ban tai day:
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if not DATABASE_URL:
    raise RuntimeError("Missing DATABASE_URL environment variable.")

app = FastAPI(title="AgriMRL API", version="2.5.0")
logger = logging.getLogger("agrimrl.api")

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

_pool_lock = threading.Lock()
_db_pool: Optional[pool.ThreadedConnectionPool] = None
_bulletin_schema_lock = threading.Lock()
_bulletin_schema_ready = False
_admin_bearer = HTTPBearer(auto_error=False)
_BULLETIN_MARKETS = {"VN", "EU", "US", "KR", "JP", "CN", "CODEX", "AUS", "ALL"}


class MrlBulletinInput(BaseModel):
    period: str
    market: str
    title: str
    doc_number: Optional[str] = None
    status: str = "active"
    effective_date: Optional[date] = None
    affected_commodities: Optional[str] = None
    summary: Optional[str] = None
    content_text: Optional[str] = None
    comparison_rows: list = []
    image_data_url: Optional[str] = None
    source_url: Optional[str] = None
    is_published: bool = False


class AdminLoginInput(BaseModel):
    username: str
    password: str


class AdminMrlInput(BaseModel):
    commodity_id: str
    ingredient_id: str
    market_code: str
    mrl_value: float
    is_lod: bool = False
    is_default_mrl: bool = False
    valid_from: Optional[date] = None
    status: str = "active"


def _ensure_bulletin_schema(conn):
    global _bulletin_schema_ready
    if _bulletin_schema_ready:
        return
    with _bulletin_schema_lock:
        if not _bulletin_schema_ready:
            ensure_mrl_bulletins_table(conn)
            _bulletin_schema_ready = True


def _validate_bulletin(values):
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", values["period"]):
        raise HTTPException(status_code=422, detail="period must use YYYY-MM format")
    values["market"] = values["market"].strip().upper()
    if values["market"] not in _BULLETIN_MARKETS:
        raise HTTPException(status_code=422, detail="Unsupported market")
    values["status"] = values["status"].strip().lower()
    if values["status"] not in {"active", "upcoming"}:
        raise HTTPException(status_code=422, detail="status must be active or upcoming")
    values["title"] = values["title"].strip()
    if not values["title"]:
        raise HTTPException(status_code=422, detail="title is required")
    return values


def require_admin(credentials: Optional[HTTPAuthorizationCredentials] = Depends(_admin_bearer)):
    secret = os.environ.get("ADMIN_SECRET_KEY", "").strip()
    username = os.environ.get("ADMIN_USERNAME", "").strip()
    if not secret or not username:
        raise HTTPException(status_code=503, detail="Admin authentication is not configured")
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=401, detail="Admin login required", headers={"WWW-Authenticate": "Bearer"})
    try:
        claims = jwt.decode(credentials.credentials, secret, algorithms=["HS256"])
    except jwt.PyJWTError as exc:
        raise HTTPException(status_code=401, detail="Invalid or expired admin token", headers={"WWW-Authenticate": "Bearer"}) from exc
    if claims.get("sub") != username:
        raise HTTPException(status_code=401, detail="Invalid admin token", headers={"WWW-Authenticate": "Bearer"})
    return username


def _get_pool() -> pool.ThreadedConnectionPool:
    global _db_pool
    if _db_pool is None:
        with _pool_lock:
            if _db_pool is None:
                _db_pool = pool.ThreadedConnectionPool(
                    minconn=1,
                    maxconn=10,
                    dsn=DATABASE_URL,
                    cursor_factory=RealDictCursor,
                    connect_timeout=10,
                )
    return _db_pool


def get_db():
    """Borrow a live connection from the pool, or open a fallback connection if needed."""
    conn, _ = _acquire_conn()
    return conn


def _acquire_conn():
    db_pool = _get_pool()
    conn = db_pool.getconn()
    try:
        if conn.closed:
            raise psycopg2.OperationalError("Closed connection")
        with conn.cursor() as cur:
            cur.execute("SELECT 1;")
        conn.commit()
        return conn, True
    except Exception:
        try:
            db_pool.putconn(conn, close=True)
        except Exception:
            pass
        fallback = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor, connect_timeout=10)
        return fallback, False


@contextmanager
def db_session():
    """Context manager that safely returns or closes pooled DB connections."""
    conn, from_pool = _acquire_conn()
    db_pool = _get_pool()
    broken = False
    try:
        yield conn
        if not conn.closed:
            conn.commit()
    except Exception:
        broken = True
        try:
            if not conn.closed:
                conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            if from_pool:
                db_pool.putconn(conn, close=broken or bool(conn.closed))
            elif not conn.closed:
                conn.close()
        except Exception:
            try:
                if not conn.closed:
                    conn.close()
            except Exception:
                pass


@app.get("/")
async def serve_frontend():
    return FileResponse(
        Path(__file__).resolve().with_name("test_mrl_frontend.html"),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@app.get("/health")
async def health_check():
    try:
        with db_session() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok;")
                cur.fetchone()
        return {"status": "ok", "db": "connected"}
    except Exception as exc:
        # Keep connection strings and provider details out of public responses.
        logger.error("Health check database query failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Database unavailable") from exc


@app.post("/api/v1/admin/login")
async def admin_login(payload: AdminLoginInput):
    username = os.environ.get("ADMIN_USERNAME", "").strip()
    password_hash = os.environ.get("ADMIN_PASSWORD_HASH", "").strip()
    secret = os.environ.get("ADMIN_SECRET_KEY", "").strip()
    if not username or not password_hash or not secret:
        raise HTTPException(status_code=503, detail="Admin authentication is not configured")
    try:
        password_ok = bcrypt.checkpw(payload.password.encode("utf-8"), password_hash.encode("utf-8"))
    except (ValueError, TypeError):
        password_ok = False
    if payload.username != username or not password_ok:
        raise HTTPException(status_code=401, detail="Invalid username or password")
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {"sub": username, "iat": now, "exp": now + timedelta(hours=12)},
        secret,
        algorithm="HS256",
    )
    return {"access_token": token, "token_type": "bearer", "expires_in": 43200}


@app.get("/api/v1/bulletins")
async def get_public_bulletins(
    period: Optional[str] = Query(default=None),
    market: str = Query(default="all"),
):
    clean_period = None if not period or period.lower() == "all" else period
    if clean_period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", clean_period):
        raise HTTPException(status_code=422, detail="period must use YYYY-MM format")
    clean_market = market.strip().upper()
    if clean_market not in _BULLETIN_MARKETS:
        raise HTTPException(status_code=422, detail="Unsupported market")
    with db_session() as conn:
        _ensure_bulletin_schema(conn)
        return list_mrl_bulletins(conn, clean_period, clean_market, published_only=True)


@app.get("/api/v1/admin/bulletins")
async def get_admin_bulletins(
    period: str = Query(default="all"),
    market: str = Query(default="all"),
    _admin: str = Depends(require_admin),
):
    clean_period = None if period.lower() == "all" else period
    if clean_period and not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", clean_period):
        raise HTTPException(status_code=422, detail="period must use YYYY-MM format")
    clean_market = market.strip().upper()
    if clean_market not in _BULLETIN_MARKETS:
        raise HTTPException(status_code=422, detail="Unsupported market")
    with db_session() as conn:
        _ensure_bulletin_schema(conn)
        return list_mrl_bulletins(conn, clean_period, clean_market, published_only=False)


@app.post("/api/v1/admin/bulletins")
async def post_admin_bulletin(payload: MrlBulletinInput, _admin: str = Depends(require_admin)):
    values = _validate_bulletin(payload.dict())
    values["comparison_rows"] = Json(values.get("comparison_rows") or [])
    with db_session() as conn:
        _ensure_bulletin_schema(conn)
        return create_mrl_bulletin(conn, values)


@app.put("/api/v1/admin/bulletins/{bulletin_id}")
async def put_admin_bulletin(
    bulletin_id: int,
    payload: MrlBulletinInput,
    _admin: str = Depends(require_admin),
):
    values = _validate_bulletin(payload.dict())
    values["comparison_rows"] = Json(values.get("comparison_rows") or [])
    with db_session() as conn:
        _ensure_bulletin_schema(conn)
        row = update_mrl_bulletin(conn, bulletin_id, values)
        if not row:
            raise HTTPException(status_code=404, detail="Bulletin not found")
        return row


@app.delete("/api/v1/admin/bulletins/{bulletin_id}")
async def delete_admin_bulletin(bulletin_id: int, _admin: str = Depends(require_admin)):
    with db_session() as conn:
        _ensure_bulletin_schema(conn)
        row = delete_mrl_bulletin(conn, bulletin_id)
        if not row:
            raise HTTPException(status_code=404, detail="Bulletin not found")
        return {"deleted": row["id"]}


@app.post("/api/v1/admin/mrl-records")
async def save_admin_mrl(payload: AdminMrlInput, _admin: str = Depends(require_admin)):
    market = payload.market_code.strip().upper()
    status = payload.status.strip().lower()
    if market not in _BULLETIN_MARKETS - {"ALL"} or status not in {"active", "upcoming"}:
        raise HTTPException(status_code=422, detail="Unsupported market or status")
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE mrl_records ADD COLUMN IF NOT EXISTS mrl_value_text TEXT")
            cur.execute("""
                SELECT 1 FROM mrl_records
                WHERE ingredient_id::text = %s AND commodity_id::text = %s
                  AND market_code = %s AND status::text = %s
                LIMIT 1;
            """, (payload.ingredient_id, payload.commodity_id, market, status))
            exists = cur.fetchone()
            if exists:
                cur.execute("""
                    UPDATE mrl_records SET mrl_value = %s, mrl_value_text = NULL, is_lod = %s, is_default_mrl = %s,
                        valid_from = COALESCE(%s::date, valid_from)
                    WHERE ingredient_id::text = %s AND commodity_id::text = %s
                      AND market_code = %s AND status::text = %s;
                """, (payload.mrl_value, payload.is_lod, payload.is_default_mrl, payload.valid_from,
                      payload.ingredient_id, payload.commodity_id, market, status))
            else:
                cur.execute("""
                    INSERT INTO mrl_records
                        (ingredient_id, commodity_id, market_code, mrl_value, mrl_value_text, is_lod,
                         is_default_mrl, status, valid_from)
                    VALUES (%s::uuid, %s::uuid, %s, %s, NULL, %s, %s, %s, COALESCE(%s::date, CURRENT_DATE));
                """, (payload.ingredient_id, payload.commodity_id, market, payload.mrl_value,
                      payload.is_lod, payload.is_default_mrl, status, payload.valid_from))
    return {"saved": True, "market_code": market, "status": status}


async def _run_excel_import(file: UploadFile, dry_run: bool):
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=415, detail="Upload an .xlsx workbook")
    from import_mrl_excel import import_workbook
    suffix_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".xlsx") as temp_file:
            suffix_path = temp_file.name
            temp_file.write(await file.read())
        counts, digest = import_workbook(suffix_path, dry_run=dry_run)
        summary = {f"{crop}/{market}": dict(values) for (crop, market), values in sorted(counts.items())}
        return {"dry_run": dry_run, "digest": digest, "counts": summary}
    except Exception as exc:
        logger.exception("Admin Excel import failed")
        raise HTTPException(status_code=400, detail="Excel import failed; check workbook and server log") from exc
    finally:
        if suffix_path and os.path.exists(suffix_path):
            os.unlink(suffix_path)


@app.post("/api/v1/admin/import-mrl/preview")
async def preview_admin_mrl_import(file: UploadFile = File(...), _admin: str = Depends(require_admin)):
    return await _run_excel_import(file, dry_run=True)


@app.post("/api/v1/admin/import-mrl/confirm")
async def confirm_admin_mrl_import(file: UploadFile = File(...), _admin: str = Depends(require_admin)):
    return await _run_excel_import(file, dry_run=False)


@app.get("/api/v1/stats")
async def get_stats(response: Response):
    response.headers["Cache-Control"] = "public, max-age=120"
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    (SELECT COUNT(*) FROM active_ingredients) AS ingredients_count,
                    (SELECT COUNT(*) FROM commodities) AS commodities_count,
                    (SELECT COUNT(*) FROM markets) AS markets_count,
                    (SELECT COUNT(*) FROM mrl_records WHERE status::text = 'active') AS active_records_count,
                    (SELECT COUNT(*) FROM mrl_records WHERE status::text = 'upcoming') AS upcoming_records_count,
                    (SELECT COUNT(*) FROM regulatory_documents) AS documents_count,
                    (SELECT MAX(COALESCE(effective_date, published_date))::text FROM regulatory_documents) AS latest_document_date;
            """)
            return cur.fetchone()


@app.get("/api/v1/market-sources")
async def get_market_sources(response: Response):
    response.headers["Cache-Control"] = "public, max-age=300"
    sources = {
        "EU": {"name": "EU Pesticides Database", "url": "https://food.ec.europa.eu/plants/pesticides/eu-pesticides-database_en"},
        "US": {"name": "US eCFR 40 CFR Part 180", "url": "https://www.ecfr.gov/current/title-40/chapter-I/subchapter-E/part-180"},
        "JP": {"name": "Japan Food Chemical Research Foundation", "url": "https://www.ffcr.or.jp/en/zanryu/"},
        "KR": {"name": "MFDS Food Code / Pesticide MRL", "url": "https://www.foodsafetykorea.go.kr/residue/prd/mrls/list.do"},
        "VN": {"name": "Việt Nam – 75/2025/TT-BNNMT + 28/2026/TT-BNNMT", "url": "https://congbao.chinhphu.vn/van-ban/thong-tu-so-28-2026-tt-bnnmt-469953.htm"},
        "CN": {"name": "GB 2763-2026", "url": "https://www.aqsc.agri.cn/zlbz/bzgg/202602/P020260225608246362644.pdf"},
        "CODEX": {"name": "Codex Pesticide Database", "url": "https://www.fao.org/fao-who-codexalimentarius/codex-texts/dbs/pestres/en/"},
        "AUS": {"name": "Australia APVMA / FSANZ", "url": "https://portal.apvma.gov.au/pubcris", "secondary_url": "https://www.foodstandards.gov.au/"},
    }
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT market_code, MAX(COALESCE(effective_date, published_date))::text AS latest_document_date
                FROM regulatory_documents
                WHERE market_code = ANY(%s)
                GROUP BY market_code;
            """, (list(sources.keys()),))
            latest = {r["market_code"]: r["latest_document_date"] for r in cur.fetchall()}
    for code, item in sources.items():
        item["latest_document_date"] = latest.get(code)
    return {"items": sources}


@app.get("/api/v1/market-coverage")
async def get_market_coverage(response: Response):
    response.headers["Cache-Control"] = "public, max-age=60"
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT
                    market_code,
                    COUNT(DISTINCT ingredient_id) AS ingredients_with_mrl,
                    COUNT(*) FILTER (WHERE status::text = 'active') AS active_records
                FROM mrl_records
                WHERE market_code = ANY(%s)
                GROUP BY market_code
                ORDER BY market_code;
            """, (["VN", "EU", "US", "KR", "JP", "CN", "CODEX", "AUS"],))
            rows = cur.fetchall()
    return {"items": rows}


@app.get("/api/v1/commodities")
async def list_commodities(response: Response, q: Optional[str] = Query(default="")):
    response.headers["Cache-Control"] = "public, max-age=300"
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
                FROM commodities
                WHERE (%s = '%%' OR name_vi ILIKE %s OR name_en ILIKE %s OR COALESCE(codex_code, '') ILIKE %s)
                ORDER BY name_vi ASC;
            """, (f"%{(q or '').strip()}%",) * 4)
            rows = cur.fetchall()
            return {"total": len(rows), "items": rows}


@app.get("/api/v1/documents")
async def list_regulatory_documents(
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX,AUS"),
    ingredient_slug: Optional[str] = Query(default=None),
    commodity_id: Optional[str] = Query(default=None),
    year: Optional[int] = Query(default=None, ge=1900, le=2200),
    month: Optional[int] = Query(default=None, ge=1, le=12),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX", "AUS"]
    document_limit = 500

    with db_session() as conn:
        with conn.cursor() as cur:
            upcoming_docs = []
            active_docs = []

            if not ingredient_slug and not commodity_id:
                news_limit = 5000
                cur.execute("""
                    SELECT rd.document_id::text AS document_id, rd.market_code,
                           rd.document_number, rd.title,
                           rd.published_date::text AS published_date,
                           rd.effective_date::text AS effective_date,
                           rd.source_url, rd.ai_summary_vi,
                           CASE WHEN rd.effective_date > CURRENT_DATE THEN 'upcoming' ELSE 'active' END AS status
                    FROM regulatory_documents rd
                    WHERE rd.market_code = ANY(%s)
                      AND (%s IS NULL OR EXTRACT(YEAR FROM COALESCE(rd.published_date, rd.effective_date)) = %s)
                      AND (%s IS NULL OR EXTRACT(MONTH FROM COALESCE(rd.published_date, rd.effective_date)) = %s)
                    ORDER BY COALESCE(rd.effective_date, rd.published_date) DESC NULLS LAST,
                             rd.market_code, rd.document_number
                    LIMIT %s;
                """, (market_list, year, year, month, month, news_limit))
                docs = cur.fetchall()
                upcoming_docs = [doc for doc in docs if doc["status"] == "upcoming"]
                active_docs = [doc for doc in docs if doc["status"] == "active"]

            if ingredient_slug:
                cur.execute("""
                    SELECT ingredient_id::text AS ingredient_id, standard_name_en
                    FROM active_ingredients
                    WHERE slug = %s;
                """, (ingredient_slug,))
                ing = cur.fetchone()

                if ing:
                    kw = f"%{ing['standard_name_en']}%"                    # 1. Van ban sap cong bo cua RIENG hop chat nay
                    cur.execute("""
                        SELECT *
                        FROM (
                            SELECT DISTINCT ON (rd.document_id)
                                rd.document_id::text AS document_id,
                                rd.market_code,
                                rd.document_number,
                                rd.title,
                                rd.published_date::text AS published_date,
                                rd.effective_date::text AS effective_date,
                                rd.source_url,
                                rd.ai_summary_vi
                            FROM regulatory_documents rd
                            WHERE rd.market_code = ANY(%s)
                              AND rd.effective_date > CURRENT_DATE
                              AND (
                                  EXISTS (
                                      SELECT 1 FROM mrl_records mr
                                      WHERE mr.established_by_doc_id = rd.document_id
                                        AND mr.ingredient_id::text = %s
                                        AND mr.market_code = ANY(%s)
                                  )
                                  OR rd.title ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                              )
                            ORDER BY rd.document_id, rd.effective_date ASC, rd.market_code ASC
                        ) d
                        ORDER BY d.effective_date ASC NULLS LAST, d.market_code ASC, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, ing["ingredient_id"], market_list, kw, kw, document_limit))
                    upcoming_docs = cur.fetchall()                    # 2. Van ban hien hanh quy dinh RIENG hop chat nay
                    cur.execute("""
                        SELECT *
                        FROM (
                            SELECT DISTINCT ON (rd.document_id)
                                rd.document_id::text AS document_id,
                                rd.market_code,
                                rd.document_number,
                                rd.title,
                                rd.published_date::text AS published_date,
                                rd.effective_date::text AS effective_date,
                                rd.source_url,
                                rd.ai_summary_vi
                            FROM regulatory_documents rd
                            WHERE rd.market_code = ANY(%s)
                              AND (rd.effective_date IS NULL OR rd.effective_date <= CURRENT_DATE)
                              AND (
                                  EXISTS (
                                      SELECT 1 FROM mrl_records mr
                                      WHERE mr.established_by_doc_id = rd.document_id
                                        AND mr.ingredient_id::text = %s
                                        AND mr.market_code = ANY(%s)
                                        AND mr.status::text = 'active'
                                  )
                                  OR rd.title ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                              )
                            ORDER BY rd.document_id, rd.effective_date DESC NULLS LAST, rd.market_code ASC
                        ) d
                        ORDER BY d.market_code ASC, d.effective_date DESC NULLS LAST, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, ing["ingredient_id"], market_list, kw, kw, document_limit))
                    active_docs = cur.fetchall()

            elif commodity_id:
                cur.execute("""
                    SELECT commodity_id::text AS commodity_id, name_vi, name_en
                    FROM commodities
                    WHERE commodity_id::text = %s;
                """, (commodity_id,))
                comm = cur.fetchone()

                if comm:
                    kw_en = f"%{comm['name_en']}%"
                    kw_vi = f"%{comm['name_vi']}%"                    # 1. Van ban sap cong bo lien quan den nong san dang chon
                    cur.execute("""
                        SELECT *
                        FROM (
                            SELECT DISTINCT ON (rd.document_id)
                                rd.document_id::text AS document_id,
                                rd.market_code,
                                rd.document_number,
                                rd.title,
                                rd.published_date::text AS published_date,
                                rd.effective_date::text AS effective_date,
                                rd.source_url,
                                rd.ai_summary_vi
                            FROM regulatory_documents rd
                            WHERE rd.market_code = ANY(%s)
                              AND rd.effective_date > CURRENT_DATE
                              AND (
                                  EXISTS (
                                      SELECT 1 FROM mrl_records mr
                                      WHERE mr.established_by_doc_id = rd.document_id
                                        AND mr.commodity_id::text = %s
                                        AND mr.market_code = ANY(%s)
                                  )
                                  OR rd.title ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                              )
                            ORDER BY rd.document_id, rd.effective_date ASC, rd.market_code ASC
                        ) d
                        ORDER BY d.effective_date ASC NULLS LAST, d.market_code ASC, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, commodity_id, market_list, kw_en, kw_vi, document_limit))
                    upcoming_docs = cur.fetchall()                    # 2. Van ban hien hanh ap dung cho nong san dang chon
                    cur.execute("""
                        SELECT *
                        FROM (
                            SELECT DISTINCT ON (rd.document_id)
                                rd.document_id::text AS document_id,
                                rd.market_code,
                                rd.document_number,
                                rd.title,
                                rd.published_date::text AS published_date,
                                rd.effective_date::text AS effective_date,
                                rd.source_url,
                                rd.ai_summary_vi
                            FROM regulatory_documents rd
                            WHERE rd.market_code = ANY(%s)
                              AND (rd.effective_date IS NULL OR rd.effective_date <= CURRENT_DATE)
                              AND EXISTS (
                                  SELECT 1 FROM mrl_records mr
                                  WHERE mr.established_by_doc_id = rd.document_id
                                    AND mr.commodity_id::text = %s
                                    AND mr.market_code = ANY(%s)
                                    AND mr.status::text = 'active'
                              )
                            ORDER BY rd.document_id, rd.effective_date DESC NULLS LAST, rd.market_code ASC
                        ) d
                        ORDER BY d.market_code ASC, d.effective_date DESC NULLS LAST, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, commodity_id, market_list, document_limit))
                    active_docs = cur.fetchall()

            return {
                "upcoming": upcoming_docs,
                "active": active_docs,
            }


@app.get("/api/v1/ingredients/search")
async def search_ingredients(
    response: Response,
    q: Optional[str] = Query(default="", description="Tu khoa tim kiem"),
    limit: int = Query(default=1500, ge=1, le=3000),
):
    if not (q or "").strip():
        response.headers["Cache-Control"] = "public, max-age=120"
    with db_session() as conn:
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
                    AND mr.status::text = 'active'
                WHERE (%s = '%%' OR ai.standard_name_en ILIKE %s OR ai.cas_number ILIKE %s)
                GROUP BY ai.ingredient_id, ai.slug, ai.cas_number, ai.standard_name_en, ai.is_banned_in_vn
                ORDER BY ai.standard_name_en ASC
                LIMIT %s;
            """, (keyword, keyword, keyword, limit))
            rows = cur.fetchall()
            return {"total": len(rows), "items": rows}


def numeric_mrl_value(record):
    """Expose numeric limits alongside their original text without interpreting qualitative labels."""
    if not record or record.get("mrl_value") is None:
        return None
    text = str(record.get("mrl_value_text") or "").strip()
    if text and not re.fullmatch(r"[<>=]?\s*\d+(?:[.,]\d+)?\s*(?:\*|\(\*\)|LOD|LOQ)?", text, re.I):
        return None
    return float(record["mrl_value"])


def build_cell_payload(records_for_cell, row_key, m_code, market_status=None):
    active_records = []
    previous_records = []
    upcoming_records = []

    for r in records_for_cell:
        st = (r.get("status") or "active").lower()
        start = r.get("valid_from") or r.get("effective_date")
        if st in ("upcoming", "scheduled", "pending"):
            st = "upcoming"
        if st in ("active", "upcoming") and start:
            st = "upcoming" if str(start)[:10] > date.today().isoformat() else "active"
        if st == "active":
            active_records.append(r)
        elif st == "upcoming":
            upcoming_records.append(r)
        elif st in ("superseded", "revoked", "historical", "archived", "replaced", "inactive"):
            previous_records.append(r)

    def record_date(record):
        value = record.get("valid_from") or record.get("effective_date")
        return str(value)[:10] if value else "0000-00-00"

    if m_code == "EU":
        official = lambda record: bool(re.match(r"^Reg\. \((?:EU|EC)\)",
                                                 str(record.get("document_number") or "")))
        official_active = [r for r in active_records if official(r)]
        official_upcoming = [r for r in upcoming_records if official(r)]
        if official_active:
            active_records = official_active
        if official_upcoming:
            upcoming_records = official_upcoming

    # Keep the current legal value and the next effective value as separate slots.
    active_rec = max(active_records, key=record_date, default=None)
    upcoming_rec = min(upcoming_records, key=record_date, default=None)
    previous_rec = max(previous_records, key=record_date, default=None)

    base = active_rec or upcoming_rec or previous_rec

    if not base and market_status:
        status = market_status.get("regulation_status")
        if status in ("allowed", "banned"):
            return {
                "record_id": f"{row_key}_{m_code}",
                "current_mrl": None,
                "previous_mrl": None,
                "previous_is_lod": False,
                "previous_doc_number": None,
                "upcoming_mrl": None,
                "upcoming_is_default_mrl": False,
                "upcoming_is_lod": False,
                "upcoming_effective_date": None,
                "upcoming_doc_number": None,
                "upcoming_doc_title": None,
                "upcoming_doc_url": None,
                "upcoming_summary_vi": None,
                "upcoming_footnotes": None,
                "unit": "mg/kg",
                "is_lod": False,
                "is_default_mrl": False,
                "market_status": status,
                "residue_definition": None,
                "footnotes": (
                    "Vietnam allowed list but no substance-specific MRL for this commodity."
                    if status == "allowed"
                    else "Vietnam banned list."
                ),
                "valid_from": None,
                "document": {
                    "number": market_status.get("document_number"),
                    "title": market_status.get("document_title"),
                    "effective_date": market_status.get("effective_date"),
                    "source_url": market_status.get("source_url"),
                    "summary_vi": market_status.get("ai_summary_vi"),
                },
            }
        return None

    if not base:
        return None

    return {
        "record_id": f"{row_key}_{m_code}",
        "current_mrl": numeric_mrl_value(active_rec),
        "current_mrl_text": active_rec.get("mrl_value_text") if active_rec else None,
        "previous_mrl": float(previous_rec["mrl_value"]) if (previous_rec and previous_rec["mrl_value"] is not None) else None,
        "previous_is_lod": bool(previous_rec["is_lod"]) if previous_rec else False,
        "previous_doc_number": previous_rec["document_number"] if previous_rec else None,
        "upcoming_mrl": numeric_mrl_value(upcoming_rec),
        "upcoming_mrl_text": upcoming_rec.get("mrl_value_text") if upcoming_rec else None,
        "upcoming_is_default_mrl": bool(upcoming_rec["is_default_mrl"]) if upcoming_rec else False,
        "upcoming_is_lod": bool(upcoming_rec["is_lod"]) if upcoming_rec else False,
        "upcoming_effective_date": str(upcoming_rec["valid_from"] or upcoming_rec["effective_date"]) if upcoming_rec and (upcoming_rec["valid_from"] or upcoming_rec["effective_date"]) else None,
        "upcoming_doc_number": upcoming_rec["document_number"] if upcoming_rec else None,
        "upcoming_doc_title": upcoming_rec["document_title"] if upcoming_rec else None,
        "upcoming_doc_url": upcoming_rec["source_url"] if upcoming_rec else None,
        "upcoming_summary_vi": upcoming_rec["ai_summary_vi"] if upcoming_rec else None,
        "upcoming_footnotes": upcoming_rec["footnotes"] if upcoming_rec else None,
        "unit": "mg/kg",
        "is_lod": bool(base["is_lod"]),
        "is_default_mrl": bool(base["is_default_mrl"]),
        "market_status": (market_status or {}).get("regulation_status"),
        "residue_definition": base["market_residue_definition"],
        "footnotes": base["footnotes"],
        "valid_from": str(base["valid_from"]) if base["valid_from"] else None,
        "document": {
            "number": base["document_number"],
            "title": base["document_title"],
            "effective_date": str(base["effective_date"]) if base["effective_date"] else None,
            "source_url": base["source_url"],
            "summary_vi": base["ai_summary_vi"],
        },
    }


@app.get("/api/v1/ingredients/{slug}/matrix")
async def get_ingredient_matrix(
    slug: str,
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX,AUS"),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX", "AUS"]

    with db_session() as conn:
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
                    mr.status,
                    mr.mrl_value,
                    to_jsonb(mr)->>'mrl_value_text' AS mrl_value_text,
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
                  AND mr.market_code = ANY(%s)
                ORDER BY mr.valid_from DESC NULLS LAST, rd.effective_date DESC NULLS LAST;
            """, (ing["ingredient_id"], market_list))
            records = cur.fetchall()

            grouped = {}
            for r in records:
                key = (r["commodity_id"], r["market_code"])
                grouped.setdefault(key, []).append(r)

            matrix_rows = []
            for c in commodities:
                cells = {}
                for m_code in market_list:
                    cell_recs = grouped.get((c["commodity_id"], m_code), [])
                    cells[m_code] = build_cell_payload(cell_recs, c["commodity_id"], m_code)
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


def ensure_market_status_table(conn):
    """Create the regulatory-status table lazily so the API stays backward-compatible."""
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS market_ingredient_status (
                market_code VARCHAR(20) NOT NULL,
                ingredient_id TEXT NOT NULL,
                regulation_status VARCHAR(20) NOT NULL,
                source_document_id TEXT,
                notes TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (market_code, ingredient_id)
            );
        """)
    conn.commit()


@app.get("/api/v1/commodities/{commodity_id}/matrix")
async def get_commodity_matrix(
    commodity_id: str,
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX,AUS"),
    q: Optional[str] = Query(default="", description="Loc nhanh ten hoat chat"),
    only_banned_vn: bool = Query(default=False, description="Chi hien hoat chat cam tai VN"),
    only_regulated: bool = Query(default=True, description="Chi hien hoat chat co quy dinh tai thi truong dang chon"),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX", "AUS"]

    with db_session() as conn:
        ensure_market_status_table(conn)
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
                WITH ids AS (
                    SELECT DISTINCT mr.ingredient_id::text AS ingredient_id
                    FROM mrl_records mr
                    WHERE mr.commodity_id::text = %s
                      AND mr.market_code = ANY(%s)
                      AND (
                          mr.mrl_value IS NOT NULL
                          OR NULLIF(BTRIM(COALESCE(to_jsonb(mr)->>'mrl_value_text', '')), '') IS NOT NULL
                      )
                      AND NOT (
                          mr.market_code IN ('JP', 'KR') AND mr.is_default_mrl IS TRUE
                          AND EXISTS (
                              SELECT 1 FROM regulatory_documents rd
                              WHERE rd.document_id = mr.established_by_doc_id
                                AND rd.document_number IN ('JFCRF Uniform Limit 0.01 mg/kg',
                                    'MFDS Food Code Annex 4 - Default 0.01 mg/kg')
                          )
                      )
                )
                SELECT
                    ai.ingredient_id::text AS ingredient_id,
                    ai.slug,
                    ai.cas_number,
                    ai.standard_name_en,
                    ai.is_banned_in_vn,
                    COALESCE(to_jsonb(ai)->>'pesticide_type', '') AS pesticide_type
                FROM active_ingredients ai
                WHERE (%s = FALSE OR ai.ingredient_id::text IN (SELECT ingredient_id FROM ids))
                  AND (%s = '%%' OR ai.standard_name_en ILIKE %s OR ai.cas_number ILIKE %s)
                  AND (%s = FALSE OR ai.is_banned_in_vn = TRUE)
                ORDER BY ai.standard_name_en ASC;
            """, (commodity_id, market_list, only_regulated, keyword, keyword, keyword, only_banned_vn))
            ingredient_rows = cur.fetchall()

            cur.execute("""
                SELECT
                    mr.ingredient_id::text AS ingredient_id,
                    mr.market_code,
                    mr.status,
                    mr.mrl_value,
                    to_jsonb(mr)->>'mrl_value_text' AS mrl_value_text,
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
                WHERE mr.commodity_id::text = %s
                  AND mr.market_code = ANY(%s)
                  AND NOT (
                      mr.market_code IN ('JP', 'KR') AND mr.is_default_mrl IS TRUE
                      AND COALESCE(rd.document_number, '') IN ('JFCRF Uniform Limit 0.01 mg/kg',
                          'MFDS Food Code Annex 4 - Default 0.01 mg/kg')
                  )
                ORDER BY mr.valid_from DESC NULLS LAST, rd.effective_date DESC NULLS LAST;
            """, (commodity_id, market_list))
            records = cur.fetchall()

            cur.execute("""
                SELECT
                    mis.ingredient_id,
                    mis.market_code,
                    mis.regulation_status,
                    rd.document_number,
                    rd.title AS document_title,
                    rd.effective_date,
                    rd.source_url,
                    rd.ai_summary_vi
                FROM market_ingredient_status mis
                LEFT JOIN regulatory_documents rd
                    ON mis.source_document_id = rd.document_id::text
                WHERE mis.market_code = ANY(%s)
                  AND mis.regulation_status IN ('allowed', 'banned');
            """, (market_list,))
            statuses = cur.fetchall()

            grouped = {}
            for r in records:
                grouped.setdefault((r["ingredient_id"], r["market_code"]), []).append(r)

            status_map = {(r["ingredient_id"], r["market_code"]): r for r in statuses}

            rows = []
            for ing in ingredient_rows:
                ing_id = ing["ingredient_id"]
                markets_obj = {}
                has_regulation = False
                for m_code in market_list:
                    cell_records = grouped.get((ing_id, m_code), [])
                    cell = build_cell_payload(
                        cell_records,
                        ing_id,
                        m_code,
                        status_map.get((ing_id, m_code)),
                    )
                    markets_obj[m_code] = cell
                    has_current_mrl = bool(cell) and (
                        cell.get("current_mrl") is not None or bool(cell.get("current_mrl_text")))
                    has_upcoming_mrl = bool(cell) and (
                        cell.get("upcoming_mrl") is not None or bool(cell.get("upcoming_mrl_text")))
                    if has_current_mrl or has_upcoming_mrl:
                        has_regulation = True

                if only_regulated and not has_regulation:
                    continue

                rows.append({
                    **ing,
                    "markets": markets_obj,
                    "regulated_in_selected_markets": has_regulation,
                })

            return {
                "commodity": comm,
                "selected_markets": market_list,
                "total_ingredients": len(rows),
                "rows": rows,
            }

