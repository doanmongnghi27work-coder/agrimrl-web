#!/usr/bin/env python3
"""
Replace-snapshot synchronization script for the 8 core export commodities across 8 markets.

Safety guarantees:
- Never hardcodes passwords or DATABASE_URL (reads DATABASE_URL from environment).
- Queries commodities using only (commodity_id, codex_code, name_vi, name_en).
- Always provides a non-null regulatory_documents.published_date.
- Never references mrl_records.record_id or mrl_status_enum = 'historical'.
- Only INSERTs missing rows into active_ingredients; NEVER deletes from active_ingredients.
- Preserves 100% of original active ingredient names including (R), (F), (R,F).
- Preserves qualitative/symbolic MRL strings such as "0.01*", "Not Detected",
  and "No more than physiological level contained naturally".
- Runs Replace Snapshot inside one PostgreSQL transaction per (commodity_id, market_code).
  If a source fails or returns 0 valid rows, existing DB rows are NOT deleted (logged as SKIPPED).
"""

import argparse
import asyncio
import glob
import hashlib
import os
from collections import Counter, defaultdict
import re
import sys
import unicodedata
import xml.etree.ElementTree as ET
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

import openpyxl
import psycopg2
from psycopg2.extras import RealDictCursor, execute_values

CORE_8_COMMODITIES = [
    {"codex_code": "FI 0345", "name_vi": "Xoài", "name_en": "Mango", "eu_code": "0163030"},
    {"codex_code": "FI 0332", "name_vi": "Thanh long", "name_en": "Dragon fruit", "eu_code": "0162040"},
    {"codex_code": "FI 0351", "name_vi": "Chanh dây", "name_en": "Passion fruit", "eu_code": "0162030"},
    {"codex_code": "FI 0353", "name_vi": "Khóm (Dứa)", "name_en": "Pineapple", "eu_code": "0163080"},
    {"codex_code": "FC 0004", "name_vi": "Chanh không hạt", "name_en": "Lime", "eu_code": "0110040"},
    {"codex_code": "FI 0327", "name_vi": "Chuối", "name_en": "Banana", "eu_code": "0163020"},
    {"codex_code": "VP 0526", "name_vi": "Đậu nành rau", "name_en": "Edamame", "eu_code": "0401070"},
    {"codex_code": "VO 0447", "name_vi": "Bắp non", "name_en": "Baby corn", "eu_code": "0234000"},
]

MARKETS = ["VN", "EU", "US", "JP", "KR", "CN", "AUS", "CODEX"]

EU_CODE_TO_EN = {item["eu_code"]: item["name_en"] for item in CORE_8_COMMODITIES}
CORE_BY_CODEX = {item["codex_code"].upper(): item for item in CORE_8_COMMODITIES}
CORE_BY_EN = {item["name_en"].lower(): item for item in CORE_8_COMMODITIES}

EMPTY_TOKENS = {"", "-", "—", "–", "n/a", "na", "none", "null"}

EU_SHEET_ALIASES = {
    "mango": "Mango",
    "mangoes": "Mango",
    "xoai": "Mango",
    "dragon fruit": "Dragon fruit",
    "dragonfruit": "Dragon fruit",
    "pitaya": "Dragon fruit",
    "thanh long": "Dragon fruit",
    "passion fruit": "Passion fruit",
    "passionfruit": "Passion fruit",
    "chanh day": "Passion fruit",
    "pineapple": "Pineapple",
    "pineapples": "Pineapple",
    "khom": "Pineapple",
    "dua": "Pineapple",
    "lime": "Lime",
    "limes": "Lime",
    "seedless lime": "Lime",
    "chanh khong hat": "Lime",
    "banana": "Banana",
    "bananas": "Banana",
    "chuoi": "Banana",
    "edamame": "Edamame",
    "green soybean": "Edamame",
    "green soybeans": "Edamame",
    "soybean": "Edamame",
    "dau nanh rau": "Edamame",
    "baby corn": "Baby corn",
    "babycorn": "Baby corn",
    "sweet corn": "Baby corn",
    "bap non": "Baby corn",
}


def clean_raw_name(value) -> str:
    """Normalize only whitespace; NEVER strip qualifiers such as (R), (F), or (R,F)."""
    return re.sub(r"\s+", " ", str(value or "").replace("\xa0", " ")).strip()


def make_exact_slug(raw_name: str) -> str:
    """Create a stable slug that distinguishes exact names (including (R)/(F)/(R,F))."""
    cleaned = clean_raw_name(raw_name)
    ascii_text = unicodedata.normalize("NFKD", cleaned).encode("ascii", "ignore").decode("ascii")
    base = re.sub(r"[^a-z0-9]+", "-", ascii_text.lower()).strip("-")
    if not base:
        base = "ingredient"
    # Hash only when original has non-ASCII or qualifier characters that could collide
    digest = hashlib.sha1(cleaned.casefold().encode("utf-8")).hexdigest()[:8]
    if re.search(r"[^a-zA-Z0-9\s\-]", cleaned) or len(base) > 80:
        return f"{base[:78]}-{digest}"
    return base[:90]


def normalize_header(value) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def normalize_ascii_key(value) -> str:
    text = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def parse_mrl_raw(raw, market_code: str = ""):
    """
    Parse an MRL cell while preserving exact textual/symbolic values.
    Returns dict: {mrl_value, mrl_value_text, is_lod, is_default_mrl} or None if empty.
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float, Decimal)):
        try:
            dec = Decimal(str(raw))
        except InvalidOperation:
            return None
        val = float(dec)
        return {
            "mrl_value": val,
            "mrl_value_text": None,
            "is_lod": False,
            "is_default_mrl": False,
        }

    text = clean_raw_name(raw)
    if text.lower() in EMPTY_TOKENS:
        return None

    # Normalize decimal comma only for numeric detection, keep original text intact if symbolic
    num_candidate = text.replace(",", ".")
    is_lod = "*" in text

    # Strict numeric (optional trailing asterisk / LOD marker)
    m_exact_num = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:\*|\(\s*\*\s*\))?", num_candidate)
    if m_exact_num:
        val = float(m_exact_num.group(1))
        mrl_text = text if is_lod else None
        is_default = (market_code == "EU" and is_lod and abs(val - 0.01) < 1e-9)
        return {
            "mrl_value": val,
            "mrl_value_text": mrl_text,
            "is_lod": is_lod,
            "is_default_mrl": is_default,
        }

    # Textual/qualitative value (e.g., "Not Detected", "No more than physiological level contained naturally")
    # Preserve the exact original string in mrl_value_text.
    return {
        "mrl_value": None,
        "mrl_value_text": text,
        "is_lod": is_lod,
        "is_default_mrl": False,
    }


def _infer_eu_commodity_from_text(text: str):
    norm = normalize_ascii_key(text)
    if not norm:
        return None
    for code, en_name in EU_CODE_TO_EN.items():
        if code in norm.replace(" ", ""):
            return en_name
    for alias, en_name in sorted(EU_SHEET_ALIASES.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(alias)}\b", norm):
            return en_name
    return None


def find_eu_excel_files(explicit_paths=None):
    if explicit_paths:
        return [str(Path(p)) for p in explicit_paths if os.path.isfile(p)]
    patterns = [
        "Export_Pesticide_residue_CurrentMR[lL]*.xlsx",
        "data/Export_Pesticide_residue_CurrentMR[lL]*.xlsx",
        "/home/antigravity/upload/Export_Pesticide_residue_CurrentMR[lL]*.xlsx",
        "/home/antigravity/Export_Pesticide_residue_CurrentMR[lL]*.xlsx",
    ]
    found = []
    for pat in patterns:
        found.extend(sorted(glob.glob(pat)))
    # Deduplicate preserving order
    return list(dict.fromkeys(found))


def parse_eu_excel(path: str, source_counts=None):
    """
    Parse official EU Excel export (Export_Pesticide_residue_CurrentMRl*.xlsx).
    Recognizes headers [Code, Pesticide residue, Maximum residue level]
    and keeps every row with a non-empty MRL value (including 0.01*).
    Skips rows with blank MRL cells (e.g. Triflumezopyrim).
    Returns dict: {commodity_en: [row_dict, ...]}.
    """
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    by_commodity = {}
    seen_rows = set()
    raw_counts = Counter()
    try:
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            header_idx = None
            col_map = {}
            preamble_texts = [os.path.basename(path), sheet_name]
            row_buffer = list(ws.iter_rows(values_only=True))

            for idx, row in enumerate(row_buffer[:25]):
                vals = [normalize_header(c) for c in row]
                code_col = next((i for i, v in enumerate(vals) if v in ("code", "code number", "product code", "pesticide id")), None)
                pest_col = next((i for i, v in enumerate(vals) if "pesticide residue" in v or v == "pesticide" or v == "active substance"), None)
                mrl_col = next((i for i, v in enumerate(vals) if "maximum residue level" in v or v in ("mrl", "current mrl")), None)
                if pest_col is not None and mrl_col is not None and pest_col != mrl_col:
                    header_idx = idx
                    col_map = {"code": code_col, "pesticide": pest_col, "mrl": mrl_col}
                    # Optional product/commodity column for multi-crop sheets
                    prod_col = next((i for i, v in enumerate(vals) if ("product" in v or "commodity" in v or "crop" in v) and i not in (pest_col, mrl_col)), None)
                    col_map["product"] = prod_col
                    break
                preamble_texts.extend(str(c) for c in row if c not in (None, ""))

            if header_idx is None:
                continue

            sheet_commodity = _infer_eu_commodity_from_text(" ".join(preamble_texts))
            for row in row_buffer[header_idx + 1 :]:
                if not row or len(row) <= max(col_map["pesticide"], col_map["mrl"]):
                    continue
                pest_name = clean_raw_name(row[col_map["pesticide"]])
                if not pest_name:
                    continue
                raw_mrl = row[col_map["mrl"]]
                parsed = parse_mrl_raw(raw_mrl, market_code="EU")
                if parsed is None:
                    continue

                target_en = sheet_commodity
                if not target_en and col_map["product"] is not None and col_map["product"] < len(row):
                    target_en = _infer_eu_commodity_from_text(str(row[col_map["product"]] or ""))
                if not target_en:
                    continue
                raw_counts[target_en] += 1
                if source_counts is not None:
                    source_counts[target_en] += 1

                # Repeated export rows are not separate regulations. Keep distinct
                # values and residue qualifiers, including (R), (F) and (R,F).
                row_key = (target_en, pest_name.casefold(), parsed["mrl_value"],
                           parsed["mrl_value_text"], parsed["is_lod"], parsed["is_default_mrl"])
                if row_key in seen_rows:
                    continue
                seen_rows.add(row_key)

                eu_code = ""
                if col_map["code"] is not None and col_map["code"] < len(row) and row[col_map["code"]] is not None:
                    eu_code = str(row[col_map["code"]]).strip()

                by_commodity.setdefault(target_en, []).append({
                    "ingredient_name": pest_name,
                    "mrl_value": parsed["mrl_value"],
                    "mrl_value_text": parsed["mrl_value_text"],
                    "is_lod": parsed["is_lod"],
                    "is_default_mrl": parsed["is_default_mrl"],
                    "valid_from": date.today().isoformat(),
                    "residue_definition": pest_name,
                    "footnotes": f"EU official export ({os.path.basename(path)}); code={eu_code}" if eu_code else f"EU official export ({os.path.basename(path)})",
                    "doc_number": "Reg. (EC) No 396/2005 (EU Export)",
                    "doc_title": f"EU Pesticides Database Export - {os.path.basename(path)}",
                    "source_url": "https://food.ec.europa.eu/plants/pesticides/eu-pesticides-database_en",
                })
    finally:
        wb.close()
    for commodity, count in raw_counts.items():
        print(f"[EU EXCEL] {commodity}: source={count}, unique={len(by_commodity.get(commodity, []))}, duplicates={count - len(by_commodity.get(commodity, []))}")
    return by_commodity


def load_eu_xml_fallback(data_dir: str = "data"):
    """Fallback EU official source from local data/eu_mrl*.xml exports, keeping (R)/(F)/(R,F) intact."""
    xml_files = sorted(glob.glob(os.path.join(data_dir, "eu_mrl*.xml")))
    if not xml_files:
        return {}, "no EU Excel or eu_mrl*.xml found"

    by_commodity = {c["name_en"]: [] for c in CORE_8_COMMODITIES}
    seen_key = set()

    for path in xml_files:
        for _ev, elem in ET.iterparse(path, events=("end",)):
            if elem.tag != "Substances":
                continue
            raw_name = clean_raw_name(elem.findtext("Name") or "")
            if not raw_name:
                elem.clear()
                continue
            directive = clean_raw_name(elem.findtext("directive") or "") or "Reg. (EC) No 396/2005"
            entry_force = clean_raw_name(elem.findtext("entry_force") or "")
            sub_ft = clean_raw_name(elem.findtext("Substances_ft") or "")

            for prod in elem.findall("Product"):
                pcode = re.sub(r"\D", "", (prod.findtext("Product_code") or "")).zfill(7)
                target_en = EU_CODE_TO_EN.get(pcode)
                if not target_en:
                    continue
                raw_mrl = prod.findtext("MRL")
                parsed = parse_mrl_raw(raw_mrl, market_code="EU")
                if parsed is None:
                    continue
                app_date = clean_raw_name(prod.findtext("ApplicationDate") or "")
                mrl_ft = clean_raw_name(prod.findtext("MRL_ft") or "")
                dedup_k = (target_en, raw_name.casefold())
                if dedup_k in seen_key:
                    continue
                seen_key.add(dedup_k)

                valid_from = None
                for cand in (app_date, entry_force):
                    m = re.match(r"(\d{4}-\d{2}-\d{2})", cand)
                    if m:
                        valid_from = m.group(1)
                        break
                    m2 = re.match(r"(\d{2})/(\d{2})/(\d{4})", cand)
                    if m2:
                        valid_from = f"{m2.group(3)}-{m2.group(2)}-{m2.group(1)}"
                        break

                note = "; ".join(x for x in (f"product_code={pcode}", mrl_ft, sub_ft) if x)
                by_commodity[target_en].append({
                    "ingredient_name": raw_name,
                    "mrl_value": parsed["mrl_value"],
                    "mrl_value_text": parsed["mrl_value_text"],
                    "is_lod": parsed["is_lod"],
                    "is_default_mrl": parsed["is_default_mrl"],
                    "valid_from": valid_from or date.today().isoformat(),
                    "residue_definition": raw_name,
                    "footnotes": note or f"EU XML export ({os.path.basename(path)})",
                    "doc_number": directive,
                    "doc_title": f"EU Pesticides Database XML ({directive})",
                    "source_url": "https://food.ec.europa.eu/plants/pesticides/eu-pesticides-database_en",
                })
            elem.clear()

    return by_commodity, f"eu_mrl*.xml ({len(xml_files)} files)"


def fetch_eu_source(eu_excel_paths=None, source_counts=None):
    excel_files = find_eu_excel_files(eu_excel_paths)
    if excel_files:
        merged = {}
        for path in excel_files:
            part_counts = Counter()
            part = parse_eu_excel(path, part_counts)
            for en_name, rows in part.items():
                # Single official Excel source per commodity: keep first file that covers it
                if en_name not in merged and rows:
                    merged[en_name] = rows
                    if source_counts is not None:
                        source_counts[en_name] = part_counts[en_name]
        return merged, f"excel:{','.join(os.path.basename(p) for p in excel_files)}"
    return load_eu_xml_fallback()


def fetch_us_source():
    try:
        from sync_us_ecfr import (
            get_latest_title40_date,
            fetch_part180_xml,
            clean_xml_text,
            parse_section_header,
            match_target_commodities,
            parse_ppm_value,
        )
        as_of = get_latest_title40_date()
        xml_bytes = fetch_part180_xml(as_of)
        root = ET.fromstring(xml_bytes)
        by_comm = {}
        for div8 in root.findall(".//DIV8"):
            head_text = clean_xml_text(div8.find("HEAD"))
            sec_num, subst_name = parse_section_header(head_text)
            if not sec_num or not subst_name:
                continue
            name = clean_raw_name(subst_name)
            best_by_comm = {}
            for tbl in div8.findall(".//TABLE"):
                for tr in tbl.findall(".//TR"):
                    cells = [clean_xml_text(td) for td in tr.findall("./TD")]
                    if len(cells) < 2:
                        continue
                    us_comm = cells[0]
                    ppm_val = parse_ppm_value(cells[1])
                    if ppm_val is None:
                        continue
                    for target_en in match_target_commodities(us_comm):
                        if target_en not in best_by_comm:
                            best_by_comm[target_en] = (ppm_val, us_comm, cells[2] if len(cells) >= 3 else "")
            for target_en, (ppm_val, us_comm, exp_date) in best_by_comm.items():
                footnote = f"US EPA Commodity: {us_comm}"
                if exp_date and exp_date not in ("None", "—", "-"):
                    footnote += f" (Het han/thu hoi: {exp_date})"
                by_comm.setdefault(target_en, []).append({
                    "ingredient_name": name,
                    "mrl_value": ppm_val,
                    "mrl_value_text": None,
                    "is_lod": False,
                    "is_default_mrl": False,
                    "valid_from": as_of or date.today().isoformat(),
                    "residue_definition": name,
                    "footnotes": footnote,
                    "doc_number": f"40 CFR § {sec_num}",
                    "doc_title": head_text[:450],
                    "source_url": f"https://www.ecfr.gov/current/title-40/chapter-I/subchapter-E/part-180/subpart-C/section-{sec_num}",
                })
        return by_comm, f"eCFR:{as_of}"
    except Exception as exc:
        return {}, f"ERROR:{exc}"


def fetch_jp_source():
    try:
        from sync_jp_ffcr import (
            make_session,
            discover_food_groups,
            validate_food_group_page,
            parse_food_group,
            resolve_ffcr_english_names,
            parse_future,
        )
        opener = make_session()
        groups = discover_food_groups(opener)
        if not groups:
            return {}, "SKIPPED:no verified FFCR groups"
        by_comm = {}
        name_map = {}
        snapshot = date.today().isoformat()
        for target, url in groups.items():
            try:
                resolved_url, soup = validate_food_group_page(opener, url, target)
                rows = parse_food_group(soup)
                if not rows:
                    continue
                name_map = resolve_ffcr_english_names(opener, {r["chemical"] for r in rows}, name_map)
                out = []
                for row in rows:
                    chem_ja = clean_raw_name(row["chemical"])
                    chem = clean_raw_name(name_map.get(chem_ja) or chem_ja)
                    if not chem:
                        continue
                    parsed = parse_mrl_raw(row.get("mrl"), market_code="JP")
                    if parsed is not None:
                        out.append({
                            "ingredient_name": chem,
                            "mrl_value": parsed["mrl_value"],
                            "mrl_value_text": parsed["mrl_value_text"],
                            "is_lod": parsed["is_lod"],
                            "is_default_mrl": False,
                            "status": "active",
                            "valid_from": snapshot,
                            "residue_definition": chem,
                            "footnotes": f"FFCR; group={target}; ja={chem_ja}; basis={row.get('basis','')}; note={row.get('note','')}",
                            "doc_number": f"FFCR MRL live table {target} {snapshot}",
                            "doc_title": f"Japan FFCR MRL table - {target} - {snapshot}",
                            "source_url": resolved_url,
                        })
                    else:
                        f_val, f_date = parse_future(row.get("future"))
                        if f_val is not None and f_date:
                            out.append({
                                "ingredient_name": chem,
                                "mrl_value": f_val,
                                "mrl_value_text": None,
                                "is_lod": "*" in str(row.get("future") or ""),
                                "is_default_mrl": False,
                                "status": "upcoming",
                                "valid_from": f_date,
                                "residue_definition": chem,
                                "footnotes": f"FFCR future; group={target}; ja={chem_ja}",
                                "doc_number": f"FFCR MRL live table {target} {snapshot}",
                                "doc_title": f"Japan FFCR MRL table - {target} - {snapshot}",
                                "source_url": resolved_url,
                            })
                if out:
                    by_comm[target] = out
            except Exception as exc:
                print(f"[JP] SKIPPED {target}: {exc}")
        return by_comm, f"FFCR:{snapshot}"
    except Exception as exc:
        return {}, f"ERROR:{exc}"


def fetch_cn_source():
    try:
        from sync_cn_gb2763 import discover_pages, parse_page, DOC_NUMBER, OFFICIAL_SOURCE_URL
        pages = discover_pages()
        by_comm = {}
        for target, url in pages.items():
            try:
                rows = parse_page(target, url)
                out = []
                for row in rows:
                    name = clean_raw_name(row.get("en_name") or row.get("cn_name"))
                    parsed = parse_mrl_raw(row.get("mrl"), market_code="CN")
                    if not name or parsed is None:
                        continue
                    out.append({
                        "ingredient_name": name,
                        "mrl_value": parsed["mrl_value"],
                        "mrl_value_text": parsed["mrl_value_text"],
                        "is_lod": "*" in str(row.get("footnote") or "") or parsed["is_lod"],
                        "is_default_mrl": False,
                        "valid_from": "2026-03-01",
                        "residue_definition": name,
                        "footnotes": f"GB 2763-2026; target={target}; source_food={row.get('cn_name','')}",
                        "doc_number": DOC_NUMBER,
                        "doc_title": "GB 2763-2026 Maximum residue limits for pesticides in food",
                        "source_url": OFFICIAL_SOURCE_URL,
                    })
                if out:
                    by_comm[target] = out
            except Exception as exc:
                print(f"[CN] SKIPPED {target}: {exc}")
        return by_comm, DOC_NUMBER
    except Exception as exc:
        return {}, f"ERROR:{exc}"


def fetch_vn_source():
    try:
        from sync_vn_regulation import fetch_pdf_text, parse_pdf_rows, DOCUMENT_NUMBER, OFFICIAL_SOURCE_URL
        text = fetch_pdf_text()
        raw_rows = parse_pdf_rows(text)
        by_comm = {}
        for target, ingredient, value, food in raw_rows:
            name = clean_raw_name(ingredient)
            parsed = parse_mrl_raw(value, market_code="VN")
            if not name or parsed is None:
                continue
            by_comm.setdefault(target, []).append({
                "ingredient_name": name,
                "mrl_value": parsed["mrl_value"],
                "mrl_value_text": parsed["mrl_value_text"],
                "is_lod": parsed["is_lod"],
                "is_default_mrl": False,
                "valid_from": "2017-07-01",
                "residue_definition": name,
                "footnotes": f"TT 50/2016/TT-BYT; food={food}",
                "doc_number": DOCUMENT_NUMBER,
                "doc_title": "Thong tu 50/2016/TT-BYT - MRL thuoc BVTV trong thuc pham",
                "source_url": OFFICIAL_SOURCE_URL,
            })
        return by_comm, DOCUMENT_NUMBER
    except Exception as exc:
        return {}, f"ERROR:{exc}"


def fetch_kr_source():
    if not os.environ.get("MFDS_API_KEY", "").strip():
        return {}, "SKIPPED:missing MFDS_API_KEY"
    try:
        from sync_kr_mfds import fetch_rows, match_target
        rows = fetch_rows()
        by_comm = {}
        for r in rows:
            target = match_target(r)
            if not target:
                continue
            name = clean_raw_name(r.get("ingredient_name") or r.get("PRDLST_NM") or r.get("PESTICIDE_NM"))
            raw_mrl = r.get("mrl_value") or r.get("MRL_VAL") or r.get("RL_VAL")
            parsed = parse_mrl_raw(raw_mrl, market_code="KR")
            if not name or parsed is None:
                continue
            by_comm.setdefault(target, []).append({
                "ingredient_name": name,
                "mrl_value": parsed["mrl_value"],
                "mrl_value_text": parsed["mrl_value_text"],
                "is_lod": parsed["is_lod"],
                "is_default_mrl": False,
                "valid_from": date.today().isoformat(),
                "residue_definition": name,
                "footnotes": "MFDS official OpenAPI",
                "doc_number": f"MFDS MRL {date.today().isoformat()}",
                "doc_title": "Korea MFDS Pesticide MRL Database",
                "source_url": "https://www.foodsafetykorea.go.kr/residue/prd/mrls/list.do",
            })
        return by_comm, "MFDS-API"
    except Exception as exc:
        return {}, f"ERROR:{exc}"


def fetch_market_source(market_code: str, eu_excel_paths=None, source_counts=None):
    if market_code == "EU":
        return fetch_eu_source(eu_excel_paths, source_counts)
    if market_code == "US":
        return fetch_us_source()
    if market_code == "JP":
        return fetch_jp_source()
    if market_code == "CN":
        return fetch_cn_source()
    if market_code == "VN":
        return fetch_vn_source()
    if market_code == "KR":
        return fetch_kr_source()
    return {}, f"SKIPPED:no official live source for {market_code}"


def introspect_mrl_columns(cur):
    cur.execute("""
        SELECT column_name, is_nullable, data_type
        FROM information_schema.columns
        WHERE table_schema = ANY(current_schemas(false))
          AND table_name = 'mrl_records';
    """)
    cols = {r["column_name"]: r for r in cur.fetchall()}
    return cols


def ensure_doc(cur, market_code: str, doc_number: str, title: str, effective_date: str, source_url: str) -> str:
    cur.execute("""
        SELECT document_id::text AS document_id
        FROM regulatory_documents
        WHERE market_code = %s AND document_number = %s
        LIMIT 1;
    """, (market_code, doc_number))
    row = cur.fetchone()
    if row:
        return row["document_id"]
    pub_date = effective_date if re.match(r"^\d{4}-\d{2}-\d{2}$", str(effective_date or "")) else date.today().isoformat()
    cur.execute("""
        INSERT INTO regulatory_documents (
            market_code, document_number, title, published_date, effective_date, source_url
        )
        VALUES (%s, %s, %s, %s::date, %s::date, %s)
        RETURNING document_id::text AS document_id;
    """, (market_code, doc_number, title[:450], pub_date, pub_date, source_url))
    return cur.fetchone()["document_id"]


def ensure_ingredients_append_only(cur, raw_names):
    """
    Append missing ingredients to active_ingredients using exact raw names.
    NEVER deletes from active_ingredients and NEVER strips (R)/(F)/(R,F).
    Returns dict: {raw_name.casefold(): ingredient_id_str}.
    """
    cur.execute("SELECT ingredient_id::text AS ingredient_id, slug, standard_name_en FROM active_ingredients;")
    by_exact = {}
    existing_slugs = set()
    for row in cur.fetchall():
        nm = clean_raw_name(row["standard_name_en"])
        if nm:
            by_exact.setdefault(nm.casefold(), row["ingredient_id"])
        existing_slugs.add(row["slug"])

    to_insert = []
    for raw in raw_names:
        cleaned = clean_raw_name(raw)
        if not cleaned or cleaned.casefold() in by_exact:
            continue
        slug = make_exact_slug(cleaned)
        if slug in existing_slugs:
            suffix = hashlib.sha1(cleaned.encode("utf-8")).hexdigest()[:6]
            slug = f"{slug[:80]}-{suffix}"
        existing_slugs.add(slug)
        by_exact[cleaned.casefold()] = None
        to_insert.append((slug, cleaned, False))

    if to_insert:
        execute_values(
            cur,
            """
            INSERT INTO active_ingredients (slug, standard_name_en, is_banned_in_vn)
            VALUES %s
            ON CONFLICT (slug) DO NOTHING;
            """,
            to_insert,
            page_size=500,
        )
        cur.execute("SELECT ingredient_id::text AS ingredient_id, standard_name_en FROM active_ingredients;")
        by_exact = {
            clean_raw_name(r["standard_name_en"]).casefold(): r["ingredient_id"]
            for r in cur.fetchall()
            if clean_raw_name(r["standard_name_en"])
        }
    return by_exact


def apply_pair_snapshot(conn, commodity_id: str, market_code: str, rows: list, mrl_cols: dict):
    """
    In a single transaction for (commodity_id, market_code):
    1. Ensure regulatory_documents exist (published_date NOT NULL).
    2. Append missing active_ingredients (NEVER delete).
    3. DELETE existing mrl_records for (commodity_id, market_code).
    4. Bulk INSERT new snapshot rows.
    """
    has_text_col = "mrl_value_text" in mrl_cols
    mrl_val_nullable = (mrl_cols.get("mrl_value", {}).get("is_nullable", "YES") == "YES")

    with conn.cursor() as cur:
        # 1. Ensure docs
        doc_ids = {}
        for r in rows:
            dnum = r.get("doc_number") or f"{market_code} Snapshot {date.today().isoformat()}"
            if dnum not in doc_ids:
                doc_ids[dnum] = ensure_doc(
                    cur,
                    market_code=market_code,
                    doc_number=dnum,
                    title=r.get("doc_title") or dnum,
                    effective_date=r.get("valid_from") or date.today().isoformat(),
                    source_url=r.get("source_url"),
                )

        # 2. Ensure ingredients (append-only)
        ing_map = ensure_ingredients_append_only(cur, [r["ingredient_name"] for r in rows])

        # 3. Prepare replacement rows before deleting the old snapshot.
        insert_cols = [
            "ingredient_id",
            "commodity_id",
            "market_code",
            "mrl_value",
            "is_lod",
            "is_default_mrl",
            "status",
            "valid_from",
            "established_by_doc_id",
            "market_residue_definition",
            "footnotes",
        ]
        if has_text_col:
            insert_cols.append("mrl_value_text")

        values = []
        for r in rows:
            ing_id = ing_map.get(clean_raw_name(r["ingredient_name"]).casefold())
            if not ing_id:
                raise ValueError("Ingredient could not be resolved; existing snapshot retained")
            m_val = r["mrl_value"]
            if m_val is None and not has_text_col:
                raise ValueError("Text MRL cannot be stored in this schema; existing snapshot retained")
            dnum = r.get("doc_number") or f"{market_code} Snapshot {date.today().isoformat()}"
            if m_val is None and not mrl_val_nullable:
                raise ValueError("Schema cannot store text MRL without a numeric value; existing snapshot retained")
            status = r.get("status") or "active"
            if status not in ("active", "upcoming"):
                status = "active"
            valid_from = r.get("valid_from") or date.today().isoformat()
            tup = [
                ing_id,
                commodity_id,
                market_code,
                m_val,
                bool(r.get("is_lod")),
                bool(r.get("is_default_mrl")),
                status,
                valid_from,
                doc_ids[dnum],
                r.get("residue_definition") or r["ingredient_name"],
                r.get("footnotes"),
            ]
            if has_text_col:
                tup.append(r.get("mrl_value_text"))
            values.append(tuple(tup))

        if not values:
            raise ValueError("No insertable MRL rows; existing snapshot retained")
        cur.execute(
            "DELETE FROM mrl_records WHERE commodity_id::text = %s AND market_code = %s;",
            (commodity_id, market_code),
        )
        if values:
            col_sql = ", ".join(insert_cols)
            execute_values(
                cur,
                f"INSERT INTO mrl_records ({col_sql}) VALUES %s;",
                values,
                page_size=500,
            )
    conn.commit()
    return len(values)


def fetch_db_row_count(conn, commodity_id: str, market_code: str) -> int:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM mrl_records
            WHERE commodity_id::text = %s
              AND market_code = %s;
            """,
            (commodity_id, market_code),
        )
        return int(cur.fetchone()["cnt"])


def load_database_url():
    """Read the local .env without logging its contents. Environment takes precedence."""
    if os.environ.get("DATABASE_URL", "").strip():
        return os.environ["DATABASE_URL"].strip()
    env_path = Path(__file__).with_name(".env")
    if not env_path.is_file():
        return ""
    for line in env_path.read_text(encoding="utf-8-sig").splitlines():
        match = re.match(r"^\s*(?:export\s+)?DATABASE_URL\s*=\s*(.*?)\s*$", line)
        if match:
            value = match.group(1)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value.strip()
    return ""


def compare_snapshot(conn, commodity_id, market_code, source_rows):
    """Count logical changes to MRL values, flags and status without writing."""
    with conn.cursor() as cur:
        cur.execute("""
            SELECT ai.standard_name_en, mr.mrl_value, mr.is_lod, mr.is_default_mrl,
                   mr.status, to_jsonb(mr)->>'mrl_value_text' AS mrl_value_text
            FROM mrl_records mr JOIN active_ingredients ai ON ai.ingredient_id = mr.ingredient_id
            WHERE mr.commodity_id::text = %s AND mr.market_code = %s
        """, (commodity_id, market_code))
        existing = cur.fetchall()

    def signature(name, value, lod, default, status, text):
        number = Decimal(str(value)).normalize() if value is not None else None
        return (str(name).strip().casefold(), number, bool(lod), bool(default),
                str(status or "active"), str(text or "").strip())

    old = Counter(signature(r["standard_name_en"], r["mrl_value"], r["is_lod"],
                            r["is_default_mrl"], r["status"], r["mrl_value_text"]) for r in existing)
    new = Counter(signature(r["ingredient_name"], r["mrl_value"], r.get("is_lod"),
                            r.get("is_default_mrl"), r.get("status"), r.get("mrl_value_text")) for r in source_rows)
    removed, added = old - new, new - old
    old_names, new_names = Counter(), Counter()
    for key, count in removed.items():
        old_names[key[0]] += count
    for key, count in added.items():
        new_names[key[0]] += count
    changed = sum((old_names & new_names).values())
    return {"db_rows": len(existing), "add": sum(added.values()) - changed,
            "update": changed, "delete": sum(removed.values()) - changed}


def deduplicate_source_rows(rows):
    """Remove identical source records while retaining distinct dates and definitions."""
    seen = set()
    result = []
    for row in rows:
        key = (clean_raw_name(row["ingredient_name"]).casefold(), row.get("mrl_value"),
               row.get("mrl_value_text"), bool(row.get("is_lod")), bool(row.get("is_default_mrl")),
               row.get("status") or "active", row.get("valid_from"), row.get("doc_number"),
               row.get("residue_definition"))
        if key not in seen:
            seen.add(key)
            result.append(row)
    return result


def fetch_api_matrix_rows(commodity_id: str, market_code: str, api_base: str = "") -> int:
    if api_base:
        import json
        import urllib.request
        url = f"{api_base.rstrip('/')}/api/v1/commodities/{commodity_id}/matrix?markets={market_code}&only_regulated=true"
        req = urllib.request.Request(url, headers={"User-Agent": "AgriMRL-Reconcile/1.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return int(data.get("total_ingredients", len(data.get("rows", []))))
    import main as api_main
    result = asyncio.run(
        api_main.get_commodity_matrix(
            commodity_id=commodity_id,
            markets=market_code,
            q="",
            only_banned_vn=False,
            only_regulated=True,
        )
    )
    return int(result.get("total_ingredients", len(result.get("rows", []))))


def load_core8_from_db(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT commodity_id::text AS commodity_id, codex_code, name_vi, name_en FROM commodities;")
        rows = cur.fetchall()
    by_codex = {str(r["codex_code"] or "").strip().upper(): r for r in rows}
    by_en = {str(r["name_en"] or "").strip().lower(): r for r in rows}
    resolved = []
    for item in CORE_8_COMMODITIES:
        row = by_codex.get(item["codex_code"].upper()) or by_en.get(item["name_en"].lower())
        if row:
            resolved.append(row)
        else:
            resolved.append({
                "commodity_id": None,
                "codex_code": item["codex_code"],
                "name_vi": item["name_vi"],
                "name_en": item["name_en"],
            })
    return resolved


def main(argv=None):
    parser = argparse.ArgumentParser(description="Replace-snapshot sync for 8 core commodities across 8 markets.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="Parse sources and print reconciliation without modifying DB.")
    mode.add_argument("--apply", action="store_true", help="Replace snapshot per (commodity_id, market_code) in PostgreSQL.")
    parser.add_argument("--markets", default=",".join(MARKETS), help="Comma-separated market codes.")
    parser.add_argument("--commodities", default="", help="Optional comma-separated Codex codes or English names.")
    parser.add_argument("--eu-excel", action="append", default=[], help="Path to official EU Export_Pesticide_residue_CurrentMRl*.xlsx file.")
    parser.add_argument("--api-base", default="", help="Optional base URL for verifying live /matrix API.")
    args = parser.parse_args(argv)

    selected_markets = [m.strip().upper() for m in args.markets.split(",") if m.strip()]
    selected_filters = [c.strip().upper() for c in args.commodities.split(",") if c.strip()]

    db_url = load_database_url()
    if db_url:
        os.environ.setdefault("DATABASE_URL", db_url)
    if args.apply and not db_url:
        print("ERROR: DATABASE_URL environment variable is required for --apply.", file=sys.stderr)
        return 2

    conn = None
    mrl_cols = {}
    if db_url:
        try:
            conn = psycopg2.connect(db_url, cursor_factory=RealDictCursor)
        except psycopg2.Error:
            print("ERROR: Could not connect to PostgreSQL; check DATABASE_URL and connectivity.", file=sys.stderr)
            return 2
        if args.dry_run:
            conn.set_session(readonly=True, autocommit=False)
        with conn.cursor() as cur:
            mrl_cols = introspect_mrl_columns(cur)
        core_commodities = load_core8_from_db(conn)
    else:
        print("[WARN] DATABASE_URL not set; running offline dry-run (source parsing only).")
        core_commodities = [
            {"commodity_id": None, "codex_code": c["codex_code"], "name_vi": c["name_vi"], "name_en": c["name_en"]}
            for c in CORE_8_COMMODITIES
        ]

    if selected_filters:
        core_commodities = [
            c for c in core_commodities
            if c["codex_code"].upper() in selected_filters or c["name_en"].upper() in selected_filters
        ]

    print(f"=== sync_core8_snapshot ({'APPLY' if args.apply else 'DRY-RUN'}) at {datetime.utcnow().isoformat()}Z ===")
    report_rows = []

    try:
        for market_code in selected_markets:
            source_counts = Counter()
            try:
                data_by_en, source_label = fetch_market_source(market_code, eu_excel_paths=args.eu_excel,
                                                               source_counts=source_counts)
            except Exception as exc:
                data_by_en, source_label = {}, f"ERROR:{exc}"
            print(f"[SOURCE] {market_code}: {source_label} (commodities={len(data_by_en)})")

            for comm in core_commodities:
                comm_id = comm.get("commodity_id")
                en_name = comm["name_en"]
                codex = comm["codex_code"]
                raw_rows = data_by_en.get(en_name, [])
                raw_count = source_counts.get(en_name, len(raw_rows))
                src_rows = deduplicate_source_rows(raw_rows)
                src_count = len(src_rows)

                db_count = "-"
                api_count = "-"
                changes = "- / - / -"
                status = "SKIPPED"

                if src_count == 0 or source_label.startswith("ERROR:") or source_label.startswith("SKIPPED:"):
                    status = f"SKIPPED ({source_label})" if src_count == 0 else "SKIPPED"
                elif args.dry_run:
                    status = "DRY_RUN_READY"
                elif args.apply:
                    if not comm_id:
                        status = "SKIPPED (missing commodity_id)"
                    else:
                        try:
                            inserted = apply_pair_snapshot(conn, comm_id, market_code, src_rows, mrl_cols)
                            status = f"APPLIED ({inserted})"
                        except Exception as exc:
                            conn.rollback()
                            status = f"SKIPPED (DB error: {exc})"

                if conn and comm_id:
                    try:
                        db_count = fetch_db_row_count(conn, comm_id, market_code)
                        if args.dry_run and src_count and not source_label.startswith(("ERROR:", "SKIPPED:")):
                            diff = compare_snapshot(conn, comm_id, market_code, src_rows)
                            changes = f"{diff['add']} / {diff['update']} / {diff['delete']}"
                        if args.api_base or not args.dry_run:
                            api_count = fetch_api_matrix_rows(comm_id, market_code, api_base=args.api_base)
                    except Exception as exc:
                        api_count = f"ERR:{exc}"

                report_rows.append((f"{comm['name_vi']} / {en_name}", codex, market_code, raw_count, src_count, db_count, api_count, changes, status))
    finally:
        if conn:
            conn.close()

    print("\n| Commodity | Codex | Market | source_rows | unique_rows | db_rows | api_matrix_rows | add / update / delete | status |")
    print("|---|---|---|---:|---:|---:|---:|---|---|")
    for label, codex, m_code, raw_c, src_c, db_c, api_c, changes, st in report_rows:
        print(f"| {label} | {codex} | {m_code} | {raw_c} | {src_c} | {db_c} | {api_c} | {changes} | {st} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
