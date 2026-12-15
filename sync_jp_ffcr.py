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
FFCR_HOME = "https://db.ffcr.or.jp/front/?m=g"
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

def discover_food_groups(opener):
    result = {}
    configured_ids = {}
    if JP_FOOD_GROUP_IDS:
        for item in JP_FOOD_GROUP_IDS.split(","):
            if ":" in item:
                target, ident = item.split(":", 1)
                configured_ids[target.strip()] = ident.strip()

    configured_ids.update({
        k: v for k, v in KNOWN_FOOD_GROUP_IDS.items()
        if k not in configured_ids
    })

    fetch(opener, FFCR_ROOT)

    kana_groups = {
        "Mango": "ま",
        "Dragon fruit": "た",
        "Passion fruit": "は",
        "Pineapple": "は",
        "Lime": "ら",
        "Banana": "は",
        "Edamame": "あ",
        "Baby corn": "や",
    }

    for target, aliases in TARGETS.items():
        kana = kana_groups.get(target)
        if not kana:
            continue

        _, html = fetch(
            opener,
            FFCR_HOME,
            {"group_class": kana},
            referer=FFCR_ROOT,
        )
        soup = BeautifulSoup(html, "html.parser")

        candidates = []
        for a in soup.find_all("a", href=True):
            href = a.get("href", "")
            if "food_group_detail" not in href:
                continue
            label = norm(a.get_text(" ", strip=True))
            if not label:
                continue

            absolute = (
                "https://db.ffcr.or.jp" + href
                if href.startswith("/")
                else urllib.parse.urljoin(FFCR_ROOT, href)
            )
            match = re.search(r"[?&]id=(\d+)", absolute)
            group_id = match.group(1) if match else None
            candidates.append((label, absolute, group_id))

        preferred_id = configured_ids.get(target)
        preferred = [
            item for item in candidates
            if preferred_id and item[2] == preferred_id
        ]
        if preferred:
            result[target] = preferred[0][1]
            print(f"[JP-FFCR] {target}: verified official group id={preferred_id} via FFCR form search")
            continue

        alias_cf = [norm(x).casefold() for x in aliases]
        exact = [
            item for item in candidates
            if any(
                item[0].casefold() == alias or alias in item[0].casefold()
                for alias in alias_cf
            )
        ]
        if exact:
            exact.sort(key=lambda item: (len(item[0]), item[0]))
            result[target] = exact[0][1]

    return result

def validate_food_group_page(opener, url, target):
    if "food_group_detail?id=" not in url:
        raise ValueError(f"Invalid FFCR food-group URL for {target}: {url}")

    final_url, html = fetch(opener, url, referer=FFCR_HOME)
    soup = BeautifulSoup(html, "html.parser")

    table = None
    for candidate in soup.find_all("table"):
        headers = [norm(x.get_text(" ", strip=True)).casefold() for x in candidate.find_all("th")]
        header_text = " ".join(headers)
        if (
            (
                "agricultural chemical" in header_text
                or "農薬" in header_text
                or "品目名" in header_text
            )
            and (
                "mrl" in header_text
                or "残留" in header_text
                or "基準値" in header_text
            )
        ):
            table = candidate
            break

    if table is None:
        raise ValueError(
            f"FFCR food-group {target} resolved to {final_url} but did not expose the MRL table."
        )

    return final_url, soup


def build_ffcr_pesticide_name_map(opener):
    """Build exact Japanese -> English pesticide name mapping from FFCR itself."""
    result = {}
    english_by_id = {}
    japanese_by_id = {}

    def post_pesticide_class(value):
        _, html = fetch(
            opener,
            "https://db.ffcr.or.jp/index.php/../front/?m=p",
            {"pesticide_class": value},
            referer=FFCR_ROOT,
        )
        return BeautifulSoup(html, "html.parser")

    soup_en = post_pesticide_class("1")
    for a in soup_en.find_all("a", href=True):
        href = a.get("href", "")
        if "pesticide_detail" not in href or "ex=excel" in href:
            continue
        label = norm(a.get_text(" ", strip=True))
        match = re.search(r"[?&]id=(\d+)", href)
        if match and label:
            english_by_id[match.group(1)] = label

    for kana in ("あ", "か", "さ", "た", "な", "は", "ま", "や", "ら", "わ"):
        soup_jp = post_pesticide_class(kana)
        for a in soup_jp.find_all("a", href=True):
            href = a.get("href", "")
            if "pesticide_detail" not in href or "ex=excel" in href:
                continue
            label = norm(a.get_text(" ", strip=True))
            match = re.search(r"[?&]id=(\d+)", href)
            if match and label:
                japanese_by_id[match.group(1)] = label

    for pid, jp_name in japanese_by_id.items():
        en_name = english_by_id.get(pid)
        if en_name:
            result[jp_name] = en_name

    print(
        f"[JP-FFCR] pesticide name map: English={len(english_by_id)}, "
        f"Japanese={len(japanese_by_id)}, mapped={len(result)}"
    )
    return result


def parse_food_group(soup):
    table = None
    for candidate in soup.find_all("table"):
        headers = [norm(x.get_text(" ", strip=True)).casefold() for x in candidate.find_all("th")]
        header_text = " ".join(headers)
        if (
            (
                "agricultural chemical" in header_text
                or "農薬" in header_text
                or "品目名" in header_text
            )
            and (
                "mrl" in header_text
                or "残留" in header_text
                or "基準値" in header_text
            )
        ):
            table = candidate
            break

    if not table:
        return []

    rows = []
    for tr in table.find_all("tr"):
        cells = [norm(td.get_text(" ", strip=True)) for td in tr.find_all(["td", "th"])]
        if len(cells) < 5:
            continue
        if cells[0].casefold() in {"agricultural chemical", "農薬", "品目名"}:
            continue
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
    opener = make_session()
    groups = discover_food_groups(opener)
    pesticide_name_map = build_ffcr_pesticide_name_map(opener)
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
                resolved_url, soup = validate_food_group_page(opener, url, target)
                url = resolved_url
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
                chemical_ja = norm(row["chemical"])
                chemical = pesticide_name_map.get(chemical_ja) or chemical_ja
                if not chemical or not make_slug(chemical):
                    print(f"[JP-FFCR] SKIP unresolved pesticide name: {chemical_ja}")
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
                        footnotes=f"FFCR food_group_id={url.split('id=')[1].split('&')[0]}; food group={target}; source_chemical_ja={chemical_ja}; basis={row['basis']}; note={row['note']}",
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
                        footnotes=f"FFCR future MRL; food_group_id={url.split('id=')[1].split('&')[0]}; food group={target}; source_chemical_ja={chemical_ja}; basis={row['basis']}; note={row['note']}",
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
