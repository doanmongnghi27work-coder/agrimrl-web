    return {"items": sources}


@app.get("/api/v1/commodities")
async def list_commodities(response: Response):
    response.headers["Cache-Control"] = "public, max-age=300"
    with db_session() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en
                FROM commodities
                ORDER BY name_vi ASC;
            """)
            return {"items": cur.fetchall()}


@app.get("/api/v1/documents")
async def list_regulatory_documents(
    markets: Optional[str] = Query(default="VN,EU,US,KR,JP,CN,CODEX"),
    ingredient_slug: Optional[str] = Query(default=None),
    commodity_id: Optional[str] = Query(default=None),
):
    market_list = [m.strip().upper() for m in (markets or "").split(",") if m.strip()]
    if not market_list:
        market_list = ["VN", "EU", "US", "KR", "JP", "CN", "CODEX"]
    document_limit = 500

    with db_session() as conn:
        with conn.cursor() as cur:
            upcoming_docs = []
            active_docs = []

            if ingredient_slug:
                cur.execute("""
                    SELECT ingredient_id::text AS ingredient_id, standard_name_en
                    FROM active_ingredients
                    WHERE slug = %s;
                """, (ingredient_slug,))
                ing = cur.fetchone()

                if ing:
                    kw = f"%{ing['standard_name_en']}%"

                    # 1. Van ban sap cong bo cua RIENG hop chat nay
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
                                        AND mr.status = 'upcoming'
                                  )
                                  OR rd.title ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                              )
                            ORDER BY rd.document_id, rd.effective_date ASC, rd.market_code ASC
                        ) d
                        ORDER BY d.effective_date ASC NULLS LAST, d.market_code ASC, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, ing["ingredient_id"], market_list, kw, kw, document_limit))
                    upcoming_docs = cur.fetchall()

                    # 2. Van ban hien hanh quy dinh RIENG hop chat nay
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
                                        AND mr.status = 'active'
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
                    kw_vi = f"%{comm['name_vi']}%"

                    # 1. Van ban sap cong bo lien quan den nong san dang chon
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
                                        AND mr.status = 'upcoming'
                                  )
                                  OR rd.title ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                                  OR COALESCE(rd.ai_summary_vi, '') ILIKE %s
                              )
                            ORDER BY rd.document_id, rd.effective_date ASC, rd.market_code ASC
                        ) d
                        ORDER BY d.effective_date ASC NULLS LAST, d.market_code ASC, d.document_number ASC
                        LIMIT %s;
                    """, (market_list, commodity_id, market_list, kw_en, kw_en, kw_vi, document_limit))