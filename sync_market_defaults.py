import os
from datetime import date, datetime

from db_helper import get_db_connection, get_or_create_document

TARGET_MARKETS = {
    "JP": {
        "document_number": "JFCRF Uniform Limit 0.01 mg/kg",
        "title": "Japan Positive List System - Uniform Limit (0.01 ppm)",
        "effective_date": "2006-05-29",
        "source_url": "https://www.ffcr.or.jp/en/zanryu/the-japanese-positive/positive-list-system---uniform-limit.html",
        "summary": "Japan Positive List System applies a uniform limit of 0.01 ppm where no specific MRL is established, subject to applicable exemptions/non-detect rules.",
    },
    "KR": {
        "document_number": "MFDS Food Code Annex 4 - Default 0.01 mg/kg",
        "title": "Korea MFDS Food Code - default pesticide MRL 0.01 mg/kg",
        "effective_date": None,
        "source_url": "https://www.foodsafetykorea.go.kr/residue/prd/mrls/list.do",
        "summary": "For agricultural commodities, Korea applies a default MRL of 0.01 mg/kg when Annex 4 does not specify a separate pesticide MRL.",
    },
}

def populate_defaults():
    print(f"=== Market default MRL sync started at {datetime.utcnow().isoformat()}Z ===")
    conn = get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT commodity_id::text AS commodity_id
                FROM commodities;
            """)
            commodities = [r["commodity_id"] for r in cur.fetchall()]

        stats = {}

        for market_code, cfg in TARGET_MARKETS.items():
            doc_id = get_or_create_document(
                conn=conn,
                market_code=market_code,
                document_number=cfg["document_number"],
                title=cfg["title"],
                effective_date=cfg["effective_date"],
                source_url=cfg["source_url"],
                ai_summary_vi=cfg["summary"],
            )

            with conn.cursor() as cur:
                placeholders = ",".join(["%s"] * len(commodities))
                params = [market_code] + commodities
                sql = f"""
                    INSERT INTO mrl_records (
                        ingredient_id,
                        commodity_id,
                        market_code,
                        mrl_value,
                        is_lod,
                        is_default_mrl,
                        status,
                        valid_from,
                        established_by_doc_id,
                        market_residue_definition,
                        footnotes
                    )
                    SELECT
                        ai.ingredient_id,
                        c.commodity_id,
                        %s,
                        0.01,
                        FALSE,
                        TRUE,
                        'active',
                        COALESCE(%s::date, CURRENT_DATE),
                        %s,
                        ai.standard_name_en,
                        %s
                    FROM active_ingredients ai
                    CROSS JOIN commodities c
                    WHERE c.commodity_id::text IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1
                          FROM mrl_records mr
                          WHERE mr.ingredient_id = ai.ingredient_id
                            AND mr.commodity_id = c.commodity_id
                            AND mr.market_code = %s
                            AND mr.status IN ('active', 'upcoming')
                      );
                """
                footnote = (
                    "DEFAULT MRL 0.01 mg/kg - Japan Uniform Limit. "
                    "Not a substance-specific MRL; use official source for exemptions/non-detect provisions."
                    if market_code == "JP"
                    else
                    "DEFAULT MRL 0.01 mg/kg - Korea MFDS Food Code Annex 4 fallback. "
                    "Applied only where no active/upcoming specific MRL exists."
                )
                cur.execute(
                    sql,
                    [
                        market_code,
                        cfg["effective_date"],
                        doc_id,
                        footnote,
                        *commodities,
                        market_code,
                    ],
                )
                stats[market_code] = cur.rowcount

            conn.commit()

        print(f"=== Market default MRL sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    populate_defaults()
