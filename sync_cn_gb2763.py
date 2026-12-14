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

OFFICIAL_SOURCE_URL = "https://www.aqsc.agri.cn/zlbz/bzgg/202602/P020260225608246362644.pdf"
DATA_INDEX_URL = "https://2763.foodvip.net/category.html"
PESTICIDE_INDEX_HINTS = ["农药名称", "Pesticide name", "pesticide"]
DOC_NUMBER = "GB 2763-2026"

TARGET_ALIASES = {
    "Mango": ["杧果", "芒果"],
    "Dragon fruit": ["火龙果"],
    "Pineapple": ["菠萝"],
    "Banana": ["香蕉"],
    "Edamame": ["菜用大豆"],
    "Baby corn": ["玉米笋"],
    # Do not map Lemon/柠檬 to Lime; they are different commodities.
    "Passion fruit": ["西番莲", "百香果"],
}

KNOWN_URLS = {
    "Mango": "https://2763.foodvip.net/category/limit/291.html",
    "Dragon fruit": "https://2763.foodvip.net/category/limit/306.html",
    "Passion fruit": "https://2763.foodvip.net/category/limit/275.html",
    "Banana": "https://2763.foodvip.net/category/limit/299.html",
}

def fetch(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AgriMRL-CN-Sync/3.0 (+https://agrimrl.onrender.com)"},
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        return resp.read().decode("utf-8", errors="replace")

def normalize(v):
    return re.sub(r"\s+", " ", str(v or "")).strip()

def parse_mrl(v):
    s = normalize(v).replace(",", ".")
    m = re.search(r"(?<!\d)(\d+(?:\.\d+)?)(?:\*)?(?!\d)", s)
    return float(m.group(1)) if m else None

def discover_pages():
    result = {}
    try:
        soup = BeautifulSoup(fetch(DATA_INDEX_URL), "html.parser")
        for a in soup.find_all("a", href=True):
            label = normalize(a.get_text(" ", strip=True))
            href = a["href"]
            if not href:
                continue
            if href.startswith("/"):
                href = "https://2763.foodvip.net" + href
            for target, aliases in TARGET_ALIASES.items():
                if any(alias in label for alias in aliases) and "/category/limit/" in href:
                    result.setdefault(target, href)
        # Retain known working pages as fallback.
        for target, url in KNOWN_URLS.items():
            result.setdefault(target, url)
    except Exception as exc:
        print(f"[CN-GB2763] Index discovery warning: {exc}")
        result.update(KNOWN_URLS)
    return result

def discover_pesticide_master():
    names = set()
    try:
        soup = BeautifulSoup(fetch(DATA_INDEX_URL), "html.parser")
        for a in soup.find_all("a", href=True):
            label = normalize(a.get_text(" ", strip=True))
            href = a["href"]
            if any(hint.casefold() in label.casefold() for hint in PESTICIDE_INDEX_HINTS):
                if href.startswith("/"):
                    href = "https://2763.foodvip.net" + href
                if "/category/limit/" in href or "/pesticide" in href:
                    page = BeautifulSoup(fetch(href), "html.parser")
                    for row in page.find_all("tr"):
                        cells = [normalize(x.get_text(" ", strip=True)) for x in row.find_all(["td", "th"])]
                        if len(cells) >= 2 and cells[0] not in {"农药中文名称", "农药名称"}:
                            candidate = cells[1] or cells[0]
                            if candidate and len(candidate) > 2:
                                names.add(candidate)
                    break
    except Exception as exc:
        print(f"[CN-GB2763] Pesticide master discovery warning: {exc}")
    return sorted(names, key=str.casefold)

def parse_page(target, url):
    soup = BeautifulSoup(fetch(url), "html.parser")
    rows = []
    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = [normalize(x.get_text(" ", strip=True)) for x in tr.find_all(["td", "th"])]
            if len(cells) < 4:
                continue
            if cells[0] in {"农药中文名称", "食品类别/名称"}:
                continue
            # Standard target pages have: Chinese name | English name | function | MRL | ...
            value = parse_mrl(cells[3])
            if value is None:
                continue
            cn_name = cells[0]
            en_name = cells[1] if len(cells) > 1 else ""
            rows.append({
                "cn_name": cn_name,
                "en_name": en_name,
                "mrl": value,
                "footnote": cells[-1] if cells else "",
            })
    return rows

def sync_cn_gb2763():
    print(f"=== CN GB 2763-2026 Sync started at {datetime.utcnow().isoformat()}Z ===")
    pages = discover_pages()
    print(f"[CN-GB2763] Target pages: {pages}")

    conn = get_db_connection()
    ing_cache = {}
    stats = {"master": 0, "parsed": 0, "updated": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)
        # Populate the China master list independently of the eight tracked commodities.
        for name in discover_pesticide_master():
            get_or_create_ingredient(conn, name, ing_cache=ing_cache)
        conn.commit()

        doc_id = get_or_create_document(
            conn=conn,
            market_code="CN",
            document_number=DOC_NUMBER,
            title="GB 2763-2026 National food safety standard - Maximum residue limits for pesticides in food",
            effective_date="2026-03-01",
            source_url=OFFICIAL_SOURCE_URL,
            ai_summary_vi="GB 2763-2026, du lieu MRL du Trung Quoc theo phien ban co hieu luc tu 01/03/2026.",
        )

        for target, url in pages.items():
            rows = parse_page(target, url)
            print(f"[CN-GB2763] {target}: {len(rows)} MRL rows")
            comm = comm_map.get(target.lower())
            for row in rows:
                name = row["en_name"] or row["cn_name"]
                if not name:
                    continue

                ing_id = get_or_create_ingredient(conn, name, ing_cache=ing_cache)
                stats["master"] += 1
                stats["parsed"] += 1

                if not comm:
                    stats["skipped"] += 1
                    continue

                result = upsert_mrl_record(
                    conn=conn,
                    ingredient_id=ing_id,
                    commodity_id=comm["commodity_id"],
                    market_code="CN",
                    mrl_value=row["mrl"],
                    is_lod="*" in row["footnote"],
                    is_default_mrl=False,
                    status="active",
                    valid_from="2026-03-01",
                    document_id=doc_id,
                    residue_definition=name,
                    footnotes=f"GB 2763-2026; target={target}; mirror_row={row['cn_name']}",
                )
                if result == "updated":
                    stats["updated"] += 1
                elif result == "unchanged":
                    stats["unchanged"] += 1
                else:
                    stats["skipped"] += 1

            conn.commit()

        print(f"=== CN GB2763 Sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_cn_gb2763()
