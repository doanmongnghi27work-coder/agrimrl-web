import os
import re
import urllib.request
import urllib.parse
import http.cookiejar
from datetime import date, datetime
from html import unescape

from bs4 import BeautifulSoup

from db_helper import get_db_connection, get_commodity_map, get_or_create_document, get_or_create_ingredient, upsert_mrl_record

FFCR_ROOT = "https://db.ffcr.or.jp/front/"
FFCR_HOME = "https://db.ffcr.or.jp/front/?m=f"
# Known FFCR food-group page from the Foundation's published search-system documentation.
# Additional IDs can be supplied as JP_FOOD_GROUP_IDS=Target:Id,Target:Id.
# Verified official FFCR food-group IDs. Do not substitute a fuzzy-matched group.
KNOWN_FOOD_GROUP_IDS = {
    "Mango": "11600",
}
JP_FOOD_GROUP_IDS = os.environ.get("JP_FOOD_GROUP_IDS", "").strip()

# Japan food classification used by the official FFCR Positive List.
# Important: AgriMRL commodity names are mapped to the Japanese regulatory
# food-group labels, not translated 1:1 from Vietnamese/English.
TARGETS = {
    "Mango": [
        "Mango",
        "マンゴー",
    ],
    "Dragon fruit": [
        "Other fruits",
        "Dragon fruit",
        "Pitaya",
    ],
    "Passion fruit": [
        "Passion fruit and papaya",
        "Passion fruit",
    ],
    "Pineapple": [
        "Pineapple",
    ],
    "Lime": [
        "Orange (including navel orange), grapefruit, citrus natsudaidai (whole), lime and lemon",
        "Lime",
    ],
    "Banana": [
        "Banana",
    ],
    "Edamame": [
        "Green soybeans, kidney beans (immature, with pods) and peas (immature, with pods)",
        "Green soybeans",
        "Green soybean",
        "Edamame",
    ],
    "Baby corn": [
        "Other vegetables",
        "Baby corn",
        "Sweet corn",
    ],
}

def make_session():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    return opener

def fetch(opener, url, data=None, referer=None):
    headers = {
        "User-Agent": "AgriMRL-JP-Sync/2.0",
        "Accept": "text/html,application/xhtml+xml,*/*",
    }
    if referer:
        headers["Referer"] = referer

    body = None
    method = "GET"
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        method = "POST"

    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with opener.open(req, timeout=60) as resp:
        return resp.geturl(), resp.read().decode("utf-8", errors="replace")

def norm(v):
    return re.sub(r"\s+", " ", unescape(str(v or ""))).strip()

def parse_number(raw):
    s = norm(raw).replace(",", ".")
    if not s or s in {"-", "—", "–"}:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    return (float(m.group(1)) if m else None)

def parse_future(raw):
    s = norm(raw)
    val = parse_number(s)
    if val is None:
        return None, None
    m = re.search(r"(20\d{2}[./-]\d{1,2}[./-]\d{1,2})", s)
    if not m:
        return val, None
    return val, m.group(1).replace(".", "-").replace("/", "-")

def discover_food_groups():
    result = {}
    configured = {}
    if JP_FOOD_GROUP_IDS:
        for item in JP_FOOD_GROUP_IDS.split(","):
            if ":" in item:
                target, ident = item.split(":", 1)
                configured[target.strip()] = ident.strip()
    configured.update({k: v for k, v in KNOWN_FOOD_GROUP_IDS.items() if k not in configured})

    for target, ident in configured.items():
        if target not in TARGETS or not ident.isdigit():
            continue
        result[target] = f"https://db.ffcr.or.jp/front/food_group_detail?id={ident}&lng=en"
    return result

def validate_food_group_page(url, target):
    if "food_group_detail?id=" not in url:
        raise ValueError(f"Invalid FFCR food-group URL for {target}: {url}")
    html = fetch(url)
    soup = BeautifulSoup(html, "html.parser")
    table = None
    for candidate in soup.find_all("table"):
        headers = [norm(x.get_text(" ", strip=True)).lower() for x in candidate.find_all("th")]
        if headers and "agricultural chemical" in " ".join(headers):
            table = candidate
            break
    if table is None:
        raise ValueError(
            f"FFCR food-group {url} did not expose the Agricultural Chemical MRL table."
        )
    return soup


def parse_food_group(soup):
    table = None
    for candidate in soup.find_all("table"):
        headers = [norm(x.get_text(" ", strip=True)).lower() for x in candidate.find_all("th")]
        if headers and "agricultural chemical" in " ".join(headers):
            table = candidate
            break
    if not table:
        return []
    rows = []
    for tr in table.find_all("tr"):
        cells = [norm(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if len(cells) >= 5 and cells[0].lower() != "agricultural chemical":
            rows.append({
                "chemical": cells[0],
                "mrl": cells[1],
                "basis": cells[2],
                "note": cells[3],
                "future": cells[4],
            })
    return rows

def sync_jp_ffcr():
    print(f"=== JP FFCR MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    groups = discover_food_groups()
    print(f"[JP-FFCR] Discovered groups: {groups}")

    if not groups:
        print("[JP-FFCR] No target food groups discovered; aborting without DB changes.")
        return

    conn = get_db_connection()
    cache = {}
    doc_cache = {}
    stats = {"groups": len(groups), "rows": 0, "updated": 0, "upcoming": 0, "unchanged": 0, "skipped": 0}
    snapshot = date.today().isoformat()

    try:
        comm_map = get_commodity_map(conn)
        for target, url in groups.items():
            doc_num = f"FFCR MRL live table {target} {snapshot}"
            doc_cache[target] = get_or_create_document(
                conn=conn,
                market_code="JP",
                document_number=doc_num,
                title=f"Japan FFCR MRL table - {target} - {snapshot}",
                effective_date=snapshot,
                source_url=url,
                ai_summary_vi=f"Bang MRL Nhat Ban theo he thong tra cuu FFCR; nhom hang {target}.",
            )
            try:
                soup = validate_food_group_page(url, target)
                rows = parse_food_group(soup)
            except Exception as exc:
                print(f"[JP-FFCR] REFUSING TO SYNC {target}: {exc}")
                continue

            if not rows:
                print(f"[JP-FFCR] REFUSING TO SYNC {target}: official food-group page has no MRL rows.")
                continue

            stats["rows"] += len(rows)
            comm_obj = comm_map.get(target.lower())
            if not comm_obj:
                print(f"[JP-FFCR] Commodity not found in AgriMRL mapping: {target}")
                continue

            with conn.cursor() as cur:
                cur.execute("""
                    UPDATE mrl_records
                    SET status = 'superseded'
                    WHERE market_code = 'JP'
                      AND commodity_id::text = %s
                      AND status IN ('active', 'upcoming');
                """, (comm_obj["commodity_id"],))

            for row in rows:
                chemical = norm(row["chemical"])
                if not chemical:
                    stats["skipped"] += 1
                    continue

                current = parse_number(row["mrl"])
                future_val, future_date = parse_future(row["future"])
                ing_id = get_or_create_ingredient(conn, chemical, ing_cache=cache)

                if current is not None:
                    res = upsert_mrl_record(
                        conn=conn, ingredient_id=ing_id, commodity_id=comm_obj["commodity_id"],
                        market_code="JP", mrl_value=current,
                        is_lod="*" in row["mrl"], is_default_mrl=False, status="active",
                        valid_from=snapshot, document_id=doc_cache[target],
                        residue_definition=chemical,
                        footnotes=f"FFCR food_group_id={url.split('id=')[1].split('&')[0]}; food group={target}; basis={row['basis']}; note={row['note']}",
                    )
                    if res == "updated": stats["updated"] += 1
                    elif res == "unchanged": stats["unchanged"] += 1
                elif future_val is not None and future_date:
                    res = upsert_mrl_record(
                        conn=conn, ingredient_id=ing_id, commodity_id=comm_obj["commodity_id"],
                        market_code="JP", mrl_value=future_val,
                        is_lod="*" in row["future"], is_default_mrl=False, status="upcoming",
                        valid_from=future_date, document_id=doc_cache[target],
                        residue_definition=chemical,
                        footnotes=f"FFCR future MRL; food_group_id={url.split('id=')[1].split('&')[0]}; food group={target}; basis={row['basis']}; note={row['note']}",
                    )
                    if res == "upcoming_saved": stats["upcoming"] += 1
                else:
                    stats["skipped"] += 1

            conn.commit()

        print(f"=== JP FFCR Sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_jp_ffcr()
