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
    "https://api.datalake.sante.service.ec.europa.eu/sante/pesticides/pesticide-residues-mrls-download?language_code=EN&format=json&api-version=v3.0",
    "https://ec.europa.eu/food/plant/pesticides/eu-pesticides-database/start/screen/mrls/download?format=csv",
]


def normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


def get_field(row: dict, aliases):
    normalized = {normalize_key(k): v for k, v in row.items()}
    for alias in aliases:
        value = normalized.get(normalize_key(alias))
        if value not in (None, ""):
            return value
    return ""


def find_text_field(row: dict, tokens):
    for key, value in row.items():
        if value in (None, ""):
            continue
        nk = normalize_key(key)
        if any(normalize_key(token) in nk for token in tokens):
            return str(value).strip()
    return ""


EU_COMMODITY_ALIASES = {
    "Mango": ["mango", "mangoes"],
    "Dragon fruit": ["dragon fruit", "pitaya"],
    "Passion fruit": ["passion fruit", "passionfruit"],
    "Pineapple": ["pineapple"],
    "Lime": ["lime", "limes"],
    "Banana": ["banana", "bananas"],
    "Edamame": ["edamame", "green soybean", "vegetable soybean"],
    "Baby corn": ["baby corn", "sweet corn", "maize, sweet"],
}


def resolve_target_commodity(row: dict):
    code_raw = get_field(row, ["Product code", "product_code", "Code number", "Product_Code", "Product code number", "Annex I code"])
    digits = re.sub(r"\D", "", str(code_raw or ""))
    if digits:
        prod_code = digits.zfill(7)
        mapped = EU_ANNEX_I_CODE_TO_COMMODITY.get(prod_code)
        if mapped:
            return mapped, prod_code

    text_fields = " ".join(
        filter(
            None,
            [
                get_field(row, ["product_name", "Product name", "product"]),

                find_text_field(row, ["commodity"]),
                find_text_field(row, ["food"]),
                find_text_field(row, ["crop"]),
                find_text_field(row, ["group"]),
            ],
        )
    ).lower()

    for target, aliases in EU_COMMODITY_ALIASES.items():
        if any(alias in text_fields for alias in aliases):
            return target, prod_code if digits else ""

    return None, prod_code if digits else ""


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
    """Tai MRL tu EU DataLake API v3.0 (NDJSON), fallback legacy endpoint."""
    local_path = os.environ.get("EU_CSV_PATH", "").strip()
    if local_path and os.path.exists(local_path):
        print(f"[EU-BULK] Reading local EU export file: {local_path}")
        with open(local_path, "rb") as f:
            raw_bytes = f.read()
        return decode_csv_or_zip(raw_bytes)

    headers = {
        "User-Agent": "AgriMRL-Sync/2.0 (+https://agrimrl.onrender.com)",
        "Accept": "application/x-ndjson,application/json,text/csv,application/zip,*/*",
        "Accept-Encoding": "gzip, deflate",
    }

    last_err = None

    # Prefer the current official DataLake API. It is an NDJSON stream.
    api_url = EU_MRL_EXPORT_URLS[0]
    try:
        print(f"[EU-BULK] Streaming official EU DataLake API v3.0: {api_url}")
        req = urllib.request.Request(api_url, headers=headers)
        with urllib.request.urlopen(req, timeout=180) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            rows = []
            for raw_line in resp:
                line = raw_line.decode("utf-8-sig", errors="replace").strip()
                if not line:
                    continue
                # Never parse an HTML error page as CSV data.
                if line.lower().startswith("<!doctype") or line.lower().startswith("<html"):
                    raise RuntimeError("EU DataLake returned HTML instead of data")
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
                elif isinstance(obj, list):
                    rows.extend(x for x in obj if isinstance(x, dict))

        if rows:
            print(f"[EU-BULK] Loaded {len(rows)} NDJSON rows from official DataLake API.")
            return rows
        raise RuntimeError(f"EU DataLake returned no JSON rows (content-type={content_type})")
    except Exception as exc:
        last_err = exc
        print(f"[EU-BULK] DataLake API fallback: {exc}")

    # Legacy endpoint fallback (kept for resilience).
    url = EU_MRL_EXPORT_URLS[1]
    try:
        print(f"[EU-BULK] Fallback legacy EU MRL download: {url}")
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            raw_bytes = resp.read()
        if raw_bytes.lstrip().lower().startswith(b"<!doctype") or raw_bytes.lstrip().lower().startswith(b"<html"):
            raise RuntimeError("EU legacy endpoint returned HTML instead of data")
        rows = decode_csv_or_zip(raw_bytes)
        if rows:
            return rows
    except Exception as exc:
        last_err = exc
        print(f"[EU-BULK] Legacy endpoint failed: {exc}")

    raise RuntimeError(f"Could not download official EU MRL dataset. Last error: {last_err}")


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
        get_field(row, [
            "Regulation",
            "regulation_number",
            "Legislation",
            "Reg.",
        ])
        or "Reg. (EC) No 396/2005"
    ).strip()

    eff_raw = (
        get_field(row, [
            "Application Date",
            "Entry into force",
            "Valid from",
            "effective_date",
            "Effective date",
        ])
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
    if rows:
        print(f"[EU-BULK] Dataset columns: {list(rows[0].keys())}")

    # The official export contains >500k rows. The application only tracks eight
    # target commodities, so reduce and deduplicate before opening PostgreSQL.
    candidates = {}
    today_str = datetime.utcnow().strftime("%Y-%m-%d")

    for row in rows:
        target_comm, prod_code = resolve_target_commodity(row)
        if not target_comm:
            continue

        subst_name = get_field(
            row,
            [
                "Pesticide residue",
                "pesticide_residue_name",
                "Active substance",
                "Substance",
                "Pesticide",
                "Pesticide name",
                "Pesticide residue name",
            ],
        ).strip()
        if not subst_name:
            subst_name = find_text_field(
                row,
                ["pesticide residue", "active substance", "substance", "pesticide"],
            ).strip()
        if not subst_name:
            continue

        parsed = parse_eu_mrl_string(
            get_field(
                row,
                [
                    "MRL (mg/kg)",
                    "mrl_value",
                    "MRL",
                    "MRL value",
                    "Maximum residue level",
                    "Residue level",
                    "Value",
                ],
            )
        )
        if not parsed:
            continue

        eff_date = (
            get_field(row, ["Application Date", "application_date", "Effective date", "effective_date"])
            or ""
        ).strip()[:10]

        key = (target_comm.lower(), subst_name.lower())
        old = candidates.get(key)
        # Keep the newest application/effective date for the commodity + substance
        # pair because the UI stores one current MRL per market/commodity.
        if old is None or eff_date >= old["eff_date"]:
            candidates[key] = {
                "target_comm": target_comm,
                "prod_code": prod_code,
                "subst_name": subst_name,
                "mrl": parsed,
                "row": row,
                "eff_date": eff_date,
            }

    print(f"[EU-BULK] Target rows after filtering/deduplication: {len(candidates)}")

    conn = get_db_connection()
    ing_cache = {}
    doc_cache = {}
    stats = {"candidate_rows": len(candidates), "updated": 0, "upcoming": 0, "unchanged": 0, "skipped": 0}

    try:
        comm_map = get_commodity_map(conn)

        for idx, item in enumerate(candidates.values(), start=1):
            target_comm = item["target_comm"]
            comm_obj = comm_map.get(target_comm.lower())
            if not comm_obj:
                stats["skipped"] += 1
                continue

            subst_name = item["subst_name"]
            mrl_val, is_lod, is_default = item["mrl"]
            row = item["row"]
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
                f"EU Annex I ({item['prod_code']}) - Mac dinh 0.01* theo Dieu 18(1)(b) Reg. 396/2005"
                if is_default
                else f"EU Annex I ({item['prod_code']}) - {doc_num}"
            )

            try:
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
            except Exception as exc:
                print(f"[EU-BULK] Row {idx} failed for {subst_name}/{target_comm}: {exc}")
                conn.rollback()
                stats["skipped"] += 1
                continue

            if res == "updated":
                stats["updated"] += 1
            elif res == "upcoming_saved":
                stats["upcoming"] += 1
            else:
                stats["unchanged"] += 1

            if idx % 250 == 0:
                conn.commit()
                print(f"[EU-BULK] Processed {idx}/{len(candidates)}... {stats}")

        conn.commit()
        print(f"=== Module 1 Finished: {stats} ===")
    finally:
        conn.close()



if __name__ == "__main__":
    sync_eu_bulk()
