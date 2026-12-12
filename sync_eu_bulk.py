import io
import os
import re
import csv
import json
import zipfile
import urllib.request
from datetime import datetime
from db_helper import (
    get_db_connection,
    get_commodity_map,
    get_or_create_document,
    get_or_create_ingredient,
    upsert_mrl_record,
)

# Ma san pham chinh thuc trong EU Annex I (Reg. (EC) No 396/2005)
EU_ANNEX_I_CODE_TO_COMMODITY = {
    "0110040": "Lime",
    "0162030": "Passion fruit",
    "0162040": "Dragon fruit",
    "0163020": "Banana",
    "0163030": "Mango",
    "0163080": "Pineapple",
    "0234000": "Baby corn",
    "0401070": "Edamame",
}

# Cac endpoint xuat du lieu MRL cong khai cua EU Pesticides Database
EU_MRL_EXPORT_URLS = [
    "https://ec.europa.eu/food/plant/pesticides/eu-pesticides-database/start/screen/mrls/download?format=csv",
    "https://api.datalake.sante.service.ec.europa.eu/eupesticides/mrls/export?format=csv",
]


def parse_eu_mrl_string(raw_val: str):
    """
    Phan tich chuoi MRL cua EU, vi du:
    - '0,01*' hoac '0.01 (*)' -> (0.01, True, True)
    - '2' hoac '4,0' -> (2.0, False, False)
    - 'no MRL required' / rong -> None
    """
    if not raw_val:
        return None
    s = str(raw_val).strip().replace(",", ".")
    if not s or s.lower() in ("n/a", "-", "no mrl required", "not applicable"):
        return None

    is_lod = "*" in s
    num_match = re.search(r"(\d+(?:\.\d+)?)", s)
    if not num_match:
        return None

    val = float(num_match.group(1))
    is_default = is_lod and abs(val - 0.01) < 1e-9
    return val, is_lod, is_default


def fetch_eu_csv_rows():
    """Tai file CSV (hoac ZIP chua CSV) tu EU Pesticides Database hoac doc tu file local EU_CSV_PATH neu co."""
    local_path = os.environ.get("EU_CSV_PATH", "").strip()
    if local_path and os.path.exists(local_path):
        print(f"[EU-BULK] Reading local EU export file: {local_path}")
        with open(local_path, "rb") as f:
            raw_bytes = f.read()
        return decode_csv_or_zip(raw_bytes)

    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; AgriMRL-Sync/1.0)",
        "Accept": "text/csv,application/zip,application/octet-stream,*/*",
    }
    last_err = None
    for url in EU_MRL_EXPORT_URLS:
        try:
            print(f"[EU-BULK] Downloading official EU MRL dataset from: {url}")
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=90) as resp:
                raw_bytes = resp.read()
            rows = decode_csv_or_zip(raw_bytes)
            if rows:
                return rows
        except Exception as exc:
            last_err = exc
            print(f"[EU-BULK] Endpoint fallback ({url}): {exc}")

    raise RuntimeError(f"Could not download EU MRL dataset automatically. Last error: {last_err}")


def decode_csv_or_zip(raw_bytes: bytes):
    if raw_bytes[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
            if not csv_names:
                return []
            text = zf.read(csv_names[0]).decode("utf-8-sig", errors="replace")
    else:
        text = raw_bytes.decode("utf-8-sig", errors="replace")

    sample = text[:4096]
    delimiter = ";" if sample.count(";") > sample.count(",") else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    return list(reader)


def extract_regulation_info(row: dict):
    """Trich xuat so hieu van ban EU va ngay hieu luc tu cac cot metadata cua file EU."""
    reg_raw = (
        row.get("Regulation")
        or row.get("Legislation")
        or row.get("Reg.")
        or "Reg. (EC) No 396/2005"
    ).strip()

    eff_raw = (
        row.get("Application Date")
        or row.get("Entry into force")
        or row.get("Valid from")
        or ""
    ).strip()

    eff_date = None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y"):
        try:
            eff_date = datetime.strptime(eff_raw[:10], fmt).strftime("%Y-%m-%d")
            break
        except ValueError:
            continue

    reg_match = re.search(r"\((?:EU|EC)\)\s*(?:No\s*)?(\d{4}/\d+|\d+/\d{4})", reg_raw)
    if reg_match:
        code = reg_match.group(1)
        doc_num = f"Reg. (EU) {code}" if "20" in code.split("/")[0] else f"Reg. (EC) No {code}"
        eli_url = f"http://data.europa.eu/eli/reg/{code}/oj"
    else:
        doc_num = reg_raw[:80] if reg_raw else "Reg. (EC) No 396/2005"
        eli_url = "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:02005R0396-20260709"

    return doc_num, eff_date, eli_url


def sync_eu_bulk():
    print(f"=== Module 1: EU Bulk MRL Sync started at {datetime.utcnow().isoformat()}Z ===")
    rows = fetch_eu_csv_rows()
    print(f"[EU-BULK] Loaded {len(rows)} raw rows from EU dataset.")

    conn = get_db_connection()
    ing_cache = {}
    doc_cache = {}
    stats = {"updated": 0, "upcoming": 0, "unchanged": 0, "skipped": 0}
    today_str = datetime.utcnow().strftime("%Y-%m-%d")

    try:
        comm_map = get_commodity_map(conn)

        for idx, row in enumerate(rows, start=1):
            prod_code = (
                row.get("Product code")
                or row.get("Code number")
                or row.get("Product_Code")
                or ""
            ).strip()
            prod_code = re.sub(r"\D", "", prod_code).zfill(7) if prod_code else ""

            if prod_code not in EU_ANNEX_I_CODE_TO_COMMODITY:
                stats["skipped"] += 1
                continue

            target_comm_en = EU_ANNEX_I_CODE_TO_COMMODITY[prod_code].lower()
            comm_obj = comm_map.get(target_comm_en)
            if not comm_obj:
                stats["skipped"] += 1
                continue

            subst_name = (
                row.get("Pesticide residue")
                or row.get("Active substance")
                or row.get("Substance")
                or ""
            ).strip()
            if not subst_name:
                stats["skipped"] += 1
                continue

            mrl_raw = (
                row.get("MRL (mg/kg)")
                or row.get("MRL")
                or row.get("Value")
                or ""
            )
            parsed = parse_eu_mrl_string(mrl_raw)
            if not parsed:
                stats["skipped"] += 1
                continue

            mrl_val, is_lod, is_default = parsed
            ing_id = get_or_create_ingredient(conn, subst_name, ing_cache=ing_cache)
            if not ing_id:
                stats["skipped"] += 1
                continue

            doc_num, eff_date, eli_url = extract_regulation_info(row)
            if doc_num not in doc_cache:
                doc_cache[doc_num] = get_or_create_document(
                    conn,
                    market_code="EU",
                    document_number=doc_num,
                    title=f"EU MRL Regulation - {doc_num} (amending Reg. (EC) No 396/2005)",
                    effective_date=eff_date,
                    source_url=eli_url,
                    ai_summary_vi=f"Quy dinh du luong toi da (MRL) tai thi truong Chau Au theo {doc_num}.",
                )
            doc_id = doc_cache[doc_num]

            status = "upcoming" if (eff_date and eff_date > today_str) else "active"
            footnote_text = (
                f"EU Annex I ({prod_code}) - Mac dinh 0.01* theo Dieu 18(1)(b) Reg. 396/2005"
                if is_default
                else f"EU Annex I ({prod_code}) - {doc_num}"
            )

            res = upsert_mrl_record(
                conn=conn,
                ingredient_id=ing_id,
                commodity_id=comm_obj["commodity_id"],
                market_code="EU",
                mrl_value=mrl_val,
                is_lod=is_lod,
                is_default_mrl=is_default,
                status=status,
                valid_from=eff_date,
                document_id=doc_id,
                residue_definition=subst_name,
                footnotes=footnote_text,
            )
            if res == "updated":
                stats["updated"] += 1
            elif res == "upcoming_saved":
                stats["upcoming"] += 1
            else:
                stats["unchanged"] += 1

            if idx % 2000 == 0:
                conn.commit()
                print(f"[EU-BULK] Processed {idx} rows... {stats}")

        conn.commit()
        print(f"=== Module 1 Finished: {stats} ===")
    finally:
        conn.close()


if __name__ == "__main__":
    sync_eu_bulk()
