import os
import json
import re
import urllib.request
from datetime import date, datetime

from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

MFDS_API_KEY = os.environ.get("MFDS_API_KEY", "").strip()
MFDS_BASE_URL = os.environ.get(
    "MFDS_MRL_API_URL",
    "https://openapi.foodsafetykorea.go.kr/api"
).rstrip("/")

TARGET_COMMODITIES = {
    "Mango": ["mango", "mangoes", "망고"],
    "Dragon fruit": ["dragon fruit", "pitaya", "용과", "드래곤프루트"],
    "Passion fruit": ["passion fruit", "passionfruit", "패션프루트"],
    "Pineapple": ["pineapple", "파인애플"],
    "Lime": ["lime", "라임"],
    "Banana": ["banana", "바나나"],
    "Edamame": ["edamame", "green soybean", "vegetable soybean", "풋콩", "풋대두", "미숙대두"],
    "Baby corn": ["baby corn", "sweet corn", "corn, sweet", "초당옥수수", "미숙옥수수"],
}

def _pick(row, aliases):
    for alias in aliases:
        if alias in row and row[alias] not in (None, ""):
            return row[alias]
    lowered = {str(k).lower(): v for k, v in row.items()}
    for alias in aliases:
        val = lowered.get(alias.lower())
        if val not in (None, ""):
            return val
    return ""

def _find_value(row, patterns):
    for key, value in row.items():
        lk = str(key).lower()
        if any(p in lk for p in patterns) and value not in (None, ""):
            return value
    return ""

def _norm_text(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()

def _parse_float(value):
    m = re.search(r"(\d+(?:[\.,]\d+)?)", str(value or ""))
    if not m:
        return None
    return float(m.group(1).replace(",", "."))

def _parse_date(value):
    text = _norm_text(value)
    for fmt in ("%Y-%m-%d", "%Y.%m.%d", "%Y/%m/%d", "%Y%m%d"):
        try:
            return datetime.strptime(text[:10], fmt).date().isoformat()
        except ValueError:
            pass
    return None

def _matches_target(food_en, food_kr):
    haystack = f"{food_en} {food_kr}".lower()
    for target, aliases in TARGET_COMMODITIES.items():
        if any(alias.lower() in haystack for alias in aliases):
            return target
    return None

def fetch_mfds_rows(start_idx=1, end_idx=500):
    if not MFDS_API_KEY:
        print("[KR-MFDS] MFDS_API_KEY is not configured; skipping Korea sync.")
        return []

    url = (
        f"{MFDS_BASE_URL}/{MFDS_API_KEY}/I1050/json/"
        f"{start_idx}/{end_idx}"
    )
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AgriMRL-KR-Sync/1.0", "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if isinstance(payload, dict) and "I1050" in payload:
        block = payload["I1050"]
        if isinstance(block, dict):
            return block.get("row") or block.get("rows") or []
    if isinstance(payload, list):
        return payload
    return []

def fetch_all_mfds_rows():
    rows = []
    start = 1
    page_size = 500
    while True:
        page = fetch_mfds_rows(start, start + page_size - 1)
        if not page:
            break
        rows.extend(page)
        if len(page) < page_size:
            break
        start += page_size
    return rows

def sync_kr_mfds():
    print(f"=== KR MFDS MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    rows = fetch_all_mfds_rows()
    if not rows:
        print("[KR-MFDS] No rows returned; nothing to update.")
        return

    conn = get_db_connection()
    ing_cache = {}
    doc_cache = {}
    stats = {"rows": len(rows), "updated": 0, "upcoming": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)
        snapshot_date = date.today().isoformat()
        doc_number = f"MFDS I1050 snapshot {snapshot_date}"
        doc_id = get_or_create_document(
            conn=conn,
            market_code="KR",
            document_number=doc_number,
            title=f"Korea MFDS Food Pesticide MRL dataset (I1050) - {snapshot_date}",
            effective_date=snapshot_date,
            source_url="https://www.foodsafetykorea.go.kr/api/openApiInfo.do?svc_no=I1050",
            ai_summary_vi="Du lieu MRL thuoc BVTV theo OpenAPI I1050 cua Bo An toan Thuc pham va Duoc pham Han Quoc (MFDS).",
        )

        for row in rows:
            food_en = _norm_text(_pick(row, ["FOOD_ENG_NM", "FOOD_NM_EN", "FOOD_EN"]))
            food_kr = _norm_text(_pick(row, ["FOOD_KOR_NM", "FOOD_NM_KR", "FOOD_KR", "식품한글명"]))
            target = _matches_target(food_en, food_kr)
            if not target:
                continue

            pesticide = _norm_text(_pick(row, ["AGCHM_KOR_NM", "PRDLST_NM", "PESTICIDE_NM", "농약명"]))
            if not pesticide:
                pesticide = _norm_text(_find_value(row, ["pesticide", "농약"]))
            if not pesticide:
                stats["skipped"] += 1
                continue

            mrl_raw = _pick(row, ["MRL_VAL", "MRL", "MRL_VALUE", "잔류허용기준"])
            if not mrl_raw:
                mrl_raw = _find_value(row, ["mrl", "잔류허용"])
            mrl_value = _parse_float(mrl_raw)
            if mrl_value is None:
                stats["skipped"] += 1
                continue

            effective_date = _parse_date(
                _pick(row, ["OPERTN_CITYPOINT", "ENFC_DT", "APPLY_DT", " 시행시점", "시행시점"])
            ) or snapshot_date

            comm_obj = comm_map.get(target.lower())
            if not comm_obj:
                stats["skipped"] += 1
                continue

            ing_id = get_or_create_ingredient(
                conn, pesticide, ing_cache=ing_cache
            )
            status = "upcoming" if effective_date > snapshot_date else "active"
            result = upsert_mrl_record(
                conn=conn,
                ingredient_id=ing_id,
                commodity_id=comm_obj["commodity_id"],
                market_code="KR",
                mrl_value=mrl_value,
                is_lod=False,
                is_default_mrl=False,
                status=status,
                valid_from=effective_date,
                document_id=doc_id,
                residue_definition=pesticide,
                footnotes=f"MFDS Food Pesticide MRL API I1050; food={food_kr or food_en}",
            )
            if result == "updated":
                stats["updated"] += 1
            elif result == "upcoming_saved":
                stats["upcoming"] += 1
            elif result == "unchanged":
                stats["unchanged"] += 1
            else:
                stats["skipped"] += 1

            if (stats["updated"] + stats["upcoming"] + stats["unchanged"]) % 1000 == 0:
                conn.commit()

        conn.commit()
        print(f"=== KR MFDS Sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_kr_mfds()
