import re
import urllib.request
from datetime import datetime

from bs4 import BeautifulSoup

from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

OFFICIAL_SOURCE_URL = "https://congbao.chinhphu.vn/van-ban/thong-tu-so-50-2016-tt-byt-22705.htm"
DATA_MIRROR_URL = "https://thuvienphapluat.vn/van-ban/The-thao-Y-te/Thong-tu-50-2016-TT-BYT-gioi-han-toi-da-du-luong-thuoc-bao-ve-thuc-vat-trong-thuc-pham-337490.aspx"
DOCUMENT_NUMBER = "50/2016/TT-BYT"

TARGETS = {
    "Mango": ["xoài"],
    "Banana": ["chuối"],
    "Pineapple": ["dứa", "thơm"],
    "Passion fruit": ["chanh dây", "chanh leo"],
    "Lime": ["chanh xanh"],
    "Dragon fruit": ["thanh long"],
    "Edamame": ["đậu tương (hạt non)", "đậu nành (hạt non)"],
    "Baby corn": ["ngô ngọt", "ngô ngọt (nguyên bắp)"],
}

def fetch_html(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AgriMRL-VN-Sync/3.0 (+https://agrimrl.onrender.com)"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode("utf-8", errors="replace")

def norm(v):
    return re.sub(r"\s+", " ", str(v or "").replace("\xa0", " ")).strip()

def parse_mrl(raw):
    s = norm(raw).replace(",", ".")
    if not s or s in {"-", "—", "^"}:
        return None
    m = re.search(r"(?<!\d)(\d+(?:\.\d+)?)(?!\d)", s)
    return float(m.group(1)) if m else None

def target_for_food(food):
    low = norm(food).casefold()
    for target, aliases in TARGETS.items():
        if any(alias.casefold() in low for alias in aliases):
            return target
    return None

def parse_rows(html):
    soup = BeautifulSoup(html, "html.parser")
    records = []
    all_ingredients = set()

    for table in soup.find_all("table"):
        headers = [norm(x.get_text(" ", strip=True)).casefold() for x in table.find_all("th")]
        if headers and not any("tên thuốc" in h for h in headers):
            continue

        current_name = None
        for tr in table.find_all("tr"):
            cells = [norm(x.get_text(" ", strip=True)) for x in tr.find_all(["td", "th"])]
            if len(cells) < 7:
                continue
            name = cells[2]
            if name and name != "^" and not name.casefold().startswith("tên thuốc"):
                current_name = name
                all_ingredients.add(name)

            if not current_name:
                continue

            food = cells[5]
            value = parse_mrl(cells[6])
            target = target_for_food(food)
            if target and value is not None:
                records.append((target, current_name, value, food))

    return records, sorted(all_ingredients, key=str.casefold)

def sync_vn_mrl():
    print(f"=== VN MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    html = fetch_html(DATA_MIRROR_URL)
    if "<html" not in html.lower():
        raise RuntimeError("Vietnam MRL source did not return HTML")
    rows, master_names = parse_rows(html)
    print(f"[VN-MRL] Parsed target rows: {len(rows)}; master ingredients: {len(master_names)}")

    conn = get_db_connection()
    ing_cache = {}
    stats = {"master": len(master_names), "parsed": len(rows), "updated": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)
        doc_id = get_or_create_document(
            conn=conn,
            market_code="VN",
            document_number=DOCUMENT_NUMBER,
            title="Thong tu 50/2016/TT-BYT - MRL thuoc BVTV trong thuc pham",
            effective_date="2017-07-01",
            source_url=OFFICIAL_SOURCE_URL,
            ai_summary_vi="MRL Viet Nam theo Phu luc Thong tu 50/2016/TT-BYT; dữ liệu được trích từ bản HTML đối chiếu của toàn văn văn bản.",
        )

        # Build the VN master list first, even when an ingredient has no MRL
        # for one of the eight AgriMRL commodities.
        for name in master_names:
            get_or_create_ingredient(conn, name, ing_cache=ing_cache)

        conn.commit()

        for target, ingredient, value, food in rows:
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
                footnotes=f"TT 50/2016/TT-BYT; food={food}",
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
