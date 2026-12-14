import os
import re
import json
import gzip
import zlib
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

ECFR_TITLES_API = "https://www.ecfr.gov/api/versioner/v1/titles.json"

# Anh xa ten nong san trong bang 40 CFR Part 180 (US EPA) sang 8 nong san chu luc
US_COMMODITY_RULES = [
    ("Mango", [r"\bmango\b", r"\bmangoes\b"]),
    ("Dragon fruit", [r"\bdragon\s*fruit\b", r"\bpitaya\b"]),
    ("Passion fruit", [r"\bpassion\s*fruit\b", r"\bpassionfruit\b"]),
    ("Pineapple", [r"\bpineapple\b"]),
    ("Lime", [r"\blime\b", r"\bfruit,\s*citrus,\s*group\s*10"]),
    ("Banana", [r"\bbanana\b"]),
    ("Edamame", [r"\bsoybean,\s*seed\b", r"\bsoybean,\s*vegetable\b", r"\bedamame\b", r"\bsoybean\b"]),
    ("Baby corn", [r"\bcorn,\s*sweet,\s*kernel\s*plus\s*cob\b", r"\bsweet\s*corn\b"]),
]


def get_latest_title40_date() -> str:
    """Lay ngay cap nhat moi nhat cua Title 40 tu eCFR Versioner API."""
    req = urllib.request.Request(ECFR_TITLES_API, headers={"User-Agent": "AgriMRL-US-Sync/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    for t in data.get("titles", []):
        if int(t.get("number", 0)) == 40:
            return t.get("up_to_date_as_of") or t.get("latest_issue_date")
    return datetime.utcnow().strftime("%Y-%m-%d")


def fetch_part180_xml(as_of_date: str) -> bytes:
    """Tai toan bo XML cua 40 CFR Part 180 tai ngay as_of_date."""
    url = f"https://www.ecfr.gov/api/versioner/v1/full/{as_of_date}/title-40.xml?part=180"
    print(f"[US-ECFR] Downloading 40 CFR Part 180 XML from: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "AgriMRL-US-Sync/1.2 (+https://agrimrl.onrender.com)",
            "Accept": "application/xml,text/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            # eCFR versioner may return HTTP 406 unless compression is accepted.
            "Accept-Encoding": "gzip, deflate",
            "Connection": "close",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        payload = resp.read()
        encoding = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in encoding:
            payload = gzip.decompress(payload)
        elif "deflate" in encoding:
            payload = zlib.decompress(payload)
        return payload


def clean_xml_text(elem) -> str:
    if elem is None:
        return ""
    return re.sub(r"\s+", " ", "".join(elem.itertext())).strip()


def parse_section_header(head_text: str):
    """
    Tach so dieu khoan va ten hoat chat tu <HEAD>:
    VD: '§ 180.507 Azoxystrobin; tolerances for residues.' -> ('180.507', 'Azoxystrobin')
    """
    m = re.search(r"180\.(\d+[a-z]?)\s+([^;.\n]+)", head_text, flags=re.IGNORECASE)
    if not m:
        return None, None

    sec_num = f"180.{m.group(1)}"
    raw_name = m.group(2).strip()

    # Bo qua cac muc dinh nghia chung hoac mien tru chung khong phai hoat chat cu the
    skip_prefixes = (
        "general", "definitions", "contents", "scope", "analytical",
        "procedural", "crop groupings", "tolerances for related", "inert ingredients"
    )
    if raw_name.lower().startswith(skip_prefixes):
        return None, None

    return sec_num, raw_name


def match_target_commodities(us_comm_text: str) -> list:
    low = us_comm_text.lower()
    # Loai tru cac phu pham chan nuoi khong phai trai cay/nong san tuoi
    if any(x in low for x in ("forage", "hay", "stover", "fodder", "hulls", "aspirated grain", "oil", "meal")):
        return []

    matched = []
    for target_en, patterns in US_COMMODITY_RULES:
        for pat in patterns:
            if re.search(pat, low):
                matched.append(target_en)
                break
    return matched


def parse_ppm_value(raw_ppm: str):
    if not raw_ppm:
        return None
    s = raw_ppm.strip()
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return None
    return float(m.group(1))


def sync_us_ecfr():
    print(f"=== Module 2: US EPA eCFR 40 CFR Part 180 Sync started at {datetime.utcnow().isoformat()}Z ===")
    as_of_date = get_latest_title40_date()
    print(f"[US-ECFR] Latest Title 40 effective date: {as_of_date}")

    xml_bytes = fetch_part180_xml(as_of_date)
    root = ET.fromstring(xml_bytes)

    conn = get_db_connection()
    ing_cache = {}
    doc_cache = {}
    stats = {"sections_scanned": 0, "updated": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)

        for div8 in root.findall(".//DIV8"):
            head_el = div8.find("HEAD")
            head_text = clean_xml_text(head_el)
            sec_num, subst_name = parse_section_header(head_text)
            if not sec_num or not subst_name:
                continue

            stats["sections_scanned"] += 1
            tables = div8.findall(".//TABLE")
            if not tables:
                continue

            # Gom gia tri MRL theo tung nong san trong dieu khoan nay (uu tien muc General/thap nhat neu trung)
            best_by_comm = {}

            for tbl in tables:
                for tr in tbl.findall(".//TR"):
                    cells = [clean_xml_text(td) for td in tr.findall("./TD")]
                    if len(cells) < 2:
                        continue

                    us_comm = cells[0]
                    ppm_val = parse_ppm_value(cells[1])
                    exp_date = cells[2] if len(cells) >= 3 and cells[2] not in ("", "None", "—", "-") else ""

                    if ppm_val is None:
                        continue

                    targets = match_target_commodities(us_comm)
                    if not targets:
                        continue

                    for target_en in targets:
                        prev = best_by_comm.get(target_en)
                        # Neu cung 1 nong san co nhieu dong (VD: general vs regional), giu ban ghi dau tien (General)
                        if prev is None:
                            best_by_comm[target_en] = {
                                "ppm": ppm_val,
                                "us_comm": us_comm,
                                "exp_date": exp_date,
                            }

            if not best_by_comm:
                continue

            ing_id = get_or_create_ingredient(conn, subst_name, ing_cache=ing_cache)
            if not ing_id:
                continue

            doc_number = f"40 CFR § {sec_num}"
            if doc_number not in doc_cache:
                doc_url = f"https://www.ecfr.gov/current/title-40/chapter-I/subchapter-E/part-180/subpart-C/section-{sec_num}"
                doc_cache[doc_number] = get_or_create_document(
                    conn=conn,
                    market_code="US",
                    document_number=doc_number,
                    title=head_text[:450],
                    effective_date=as_of_date,
                    source_url=doc_url,
                    ai_summary_vi=f"Muc dung sai du luong (Tolerance) tai Hoa Ky cho {subst_name} theo {doc_number}.",
                )
            doc_id = doc_cache[doc_number]

            for target_en, info in best_by_comm.items():
                comm_obj = comm_map.get(target_en.lower())
                if not comm_obj:
                    continue

                footnote = f"US EPA Commodity: {info['us_comm']}"
                if info["exp_date"]:
                    footnote += f" (Het han/thu hoi: {info['exp_date']})"

                res = upsert_mrl_record(
                    conn=conn,
                    ingredient_id=ing_id,
                    commodity_id=comm_obj["commodity_id"],
                    market_code="US",
                    mrl_value=info["ppm"],
                    is_lod=False,
                    is_default_mrl=False,
                    status="active",
                    valid_from=as_of_date,
                    document_id=doc_id,
                    residue_definition=subst_name,
                    footnotes=footnote,
                )
                if res == "updated":
                    stats["updated"] += 1
                else:
                    stats["unchanged"] += 1

            if stats["sections_scanned"] % 50 == 0:
                conn.commit()

        conn.commit()
        print(f"=== Module 2 Finished: {stats} ===")
    finally:
        conn.close()


if __name__ == "__main__":
    sync_us_ecfr()
