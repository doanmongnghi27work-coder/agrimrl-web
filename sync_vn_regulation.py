import io
import re
import urllib.request
from urllib.parse import urljoin
from urllib.error import HTTPError
from datetime import datetime

from bs4 import BeautifulSoup
from pypdf import PdfReader

from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

OFFICIAL_PAGE_URL = "https://congbao.chinhphu.vn/van-ban/thong-tu-so-50-2016-tt-byt-22705.htm"
OFFICIAL_SOURCE_URL = "https://congbao.chinhphu.vn/tai-ve-van-ban-so-50-2016-tt-byt-22705-17020?format=pdf"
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

def fetch_html(url, referer=None):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/158 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": referer or OFFICIAL_PAGE_URL,
        },
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode("utf-8", errors="replace")

def fetch_pdf_text():
    candidates = [OFFICIAL_SOURCE_URL]
    try:
        page = fetch_html(OFFICIAL_PAGE_URL)
        soup = BeautifulSoup(page, "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin(OFFICIAL_PAGE_URL, a["href"])
            label = norm(a.get_text(" ", strip=True))
            if ".pdf" in href.lower() or "50_2016_tt-byt" in (href.lower() + label.lower()):
                candidates.insert(0, href)
    except Exception as exc:
        print(f"[VN-MRL] Official page discovery failed: {exc}")

    last_err = None
    for url in candidates:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/158 Safari/537.36",
                    "Accept": "application/pdf,application/octet-stream,*/*",
                    "Referer": OFFICIAL_PAGE_URL,
                },
            )
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read()
            if raw[:4] != b"%PDF":
                raise RuntimeError("Official Vietnam source did not return PDF bytes.")
            reader = PdfReader(io.BytesIO(raw))
            return "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as exc:
            last_err = exc
            print(f"[VN-MRL] Official PDF candidate failed: {url} -> {exc}")

    # Mirror is a last-resort fallback, never the recorded legal source.
    try:
        html = fetch_html(DATA_MIRROR_URL)
        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text("\n", strip=True)
        if text:
            print("[VN-MRL] Using fallback mirror text because official PDF was unavailable.")
            return text
    except Exception as exc:
        last_err = exc
        print(f"[VN-MRL] Mirror fallback failed: {exc}")

    raise RuntimeError(f"Could not retrieve Vietnam MRL source. Last error: {last_err}")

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

def parse_pdf_rows(text):
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    records = []
    current_mrl_line = None
    food_cells = None
    name_cells = None

    for line in lines:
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
            max_len = min(len(food_cells), len(name_cells), len(mrl_cells))
            target_cols = find_target_columns(food_cells[:max_len])

            for target, idx in target_cols.items():
                ingredient = clean_ingredient(name_cells[idx] if idx < len(name_cells) else "")
                value = parse_mrl(mrl_cells[idx] if idx < len(mrl_cells) else "")
                if ingredient and value is not None:
                    records.append((target, ingredient, value, food_cells[idx]))

            current_mrl_line = None
            food_cells = None
            name_cells = None

    return records

def sync_vn_mrl():
    print(f"=== VN MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    text = fetch_pdf_text()
    rows = parse_pdf_rows(text)
    master_names = sorted({r[1] for r in rows}, key=str.casefold)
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
            ai_summary_vi="MRL Việt Nam theo Phụ lục Thông tư 50/2016/TT-BYT; nguồn pháp lý ghi nhận từ Công báo Chính phủ.",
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
                footnotes=f"TT 50/2016/TT-BYT; food={food}; source=Official Cong Bao",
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
