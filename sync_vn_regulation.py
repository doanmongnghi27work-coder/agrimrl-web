import io
import re
import urllib.request
from datetime import datetime

from pypdf import PdfReader

from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

SOURCE_URL = "https://congbao.chinhphu.vn/tai-ve-van-ban-so-50-2016-tt-byt-22705-17020?format=pdf#page=1"
DOCUMENT_NUMBER = "50/2016/TT-BYT"

TARGETS = {
    "Mango": ["xoài"],
    "Banana": ["chuối"],
    "Pineapple": ["dứa", "thơm"],
    "Passion fruit": ["chanh dây", "chanh leo"],
    "Lime": ["chanh xanh"],
    "Dragon fruit": ["thanh long"],
    "Edamame": ["đậu tương (hạt non)", "đậu tương hạt non", "đậu nành (hạt non)"],
    "Baby corn": ["ngô ngọt (nguyên bắp)", "ngô ngọt"],
}

def norm(v):
    return re.sub(r"\s+", " ", str(v or "").replace(" ", " ")).strip()

def split_cells(line):
    return [norm(x) for x in line.split("|")]

def parse_mrl(cell):
    s = norm(cell).replace(",", ".")
    if not s or s in {"-", "—", "None"}:
        return None
    nums = re.findall(r"(\d+(?:\.\d+)?)", s)
    if not nums:
        return None
    try:
        return float(nums[-1])
    except ValueError:
        return None

def clean_ingredient(cell):
    s = norm(cell)
    # Remove leading table annotation markers such as 6-(*), 27-PoP.
    s = re.sub(r"^\d+-(?:\(.*?\)|[A-Za-z]+)\s*", "", s)
    s = re.sub(r"^\d+\s+", "", s)
    return s.strip()

def find_target_columns(food_cells):
    found = {}
    for target, aliases in TARGETS.items():
        for idx, cell in enumerate(food_cells):
            low = cell.casefold()
            if any(alias.casefold() in low for alias in aliases):
                found[target] = idx
                break
    return found

def fetch_pdf_text():
    req = urllib.request.Request(
        SOURCE_URL,
        headers={"User-Agent": "AgriMRL-VN-Sync/2.0 (+https://agrimrl.onrender.com)"},
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    reader = PdfReader(io.BytesIO(raw))
    return "\n".join(page.extract_text() or "" for page in reader.pages)

def parse_rows(text):
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    records = []
    current_mrl_line = None
    food_cells = None
    name_cells = None

    for i, line in enumerate(lines):
        if "| MRL" in line and "(mg/kg)" in line:
            current_mrl_line = line
            food_cells = None
            name_cells = None
            continue

        if current_mrl_line is None:
            continue

        if " | | 2-Ghi chú Thực phẩm" in line or " |  | 2-Ghi chú Thực phẩm" in line:
            food_cells = split_cells(line)
            continue

        if "| Tên thuốc BVTV" in line:
            name_cells = split_cells(line)
            continue

        if food_cells is not None and name_cells is not None:
            mrl_cells = split_cells(current_mrl_line)
            # We have a complete table row once both food and pesticide names are present.
            max_len = min(len(food_cells), len(name_cells), len(mrl_cells))
            target_cols = find_target_columns(food_cells[:max_len])

            for target, idx in target_cols.items():
                ingredient = clean_ingredient(name_cells[idx] if idx < len(name_cells) else "")
                value = parse_mrl(mrl_cells[idx] if idx < len(mrl_cells) else "")
                if ingredient and value is not None:
                    records.append((target, ingredient, value))

            current_mrl_line = None
            food_cells = None
            name_cells = None

    return records

def sync_vn_mrl():
    print(f"=== VN MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    text = fetch_pdf_text()
    rows = parse_rows(text)
    print(f"[VN-MRL] Parsed target MRL rows: {len(rows)}")

    conn = get_db_connection()
    ing_cache = {}
    stats = {"parsed": len(rows), "updated": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)
        doc_id = get_or_create_document(
            conn=conn,
            market_code="VN",
            document_number=DOCUMENT_NUMBER,
            title="Thong tu 50/2016/TT-BYT - MRL thuoc BVTV trong thuc pham",
            effective_date="2017-07-01",
            source_url=SOURCE_URL,
            ai_summary_vi="MRL Viet Nam theo Phu luc Thong tu 50/2016/TT-BYT, don vi mg/kg.",
        )

        for target, ingredient, value in rows:
            comm = comm_map.get(target.lower())
            if not comm:
                stats["skipped"] += 1
                continue

            ing_id = get_or_create_ingredient(conn, ingredient, ing_cache=ing_cache)
            result = upsert_mrl_record(
                conn=conn,
                ingredient_id=ing_id,
                commodity_id=comm["commodity_id"],
                market_code="VN",
                mrl_value=value,
                is_lod=False,
                is_default_mrl=False,
                status="active",
                valid_from="2017-07-01",
                document_id=doc_id,
                residue_definition=ingredient,
                footnotes=f"TT 50/2016/TT-BYT; food={target}",
            )
            if result == "updated":
                stats["updated"] += 1
            elif result == "unchanged":
                stats["unchanged"] += 1
            else:
                stats["skipped"] += 1

            if (stats["updated"] + stats["unchanged"]) % 500 == 0:
                conn.commit()

        conn.commit()
        print(f"=== VN MRL Sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_vn_mrl()
