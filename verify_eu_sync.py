"""Audit raw EU XML, Neon rows, and the public Render API after an import."""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path

import psycopg2
from psycopg2.extras import RealDictCursor

from import_eu_xml import ingredient_name, iter_records

ROOT = Path(__file__).resolve().parent
API_BASE = os.environ.get("RENDER_API_URL", "https://agrimrls.onrender.com/api/v1").rstrip("/")
CROPS = {
    "Mango": ("0163030", ("mango",)),
    "Dragon fruit": ("0162040", ("dragon fruit", "pitahaya", "pitaya")),
    "Passion fruit": ("0162030", ("passion fruit", "maracuja")),
    "Banana": ("0163020", ("banana",)),
    "Seedless lime": ("0110040", ("lime",)),
}


def get_json(path):
    request = urllib.request.Request(API_BASE + path, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=45) as response:
        return json.load(response)


def all_xml(paths):
    for path in paths:
        with open(path, "rb") as stream:
            for item in iter_records(stream):
                yield path.name, item


def pick_current(rows):
    winners = {}
    for item in rows:
        key = ingredient_name(item["name"])
        old = winners.get(key)
        order = (item["valid_from"], item["effective"] or dt.date.min)
        if old is None or order > old[0]:
            winners[key] = (order, item)
    return {name: pair[1] for name, pair in winners.items()}


def format_value(item):
    if not item:
        return "MISSING"
    value, _ = item["mrl"]
    return f"{value}{'*' if item.get('is_default_mrl') else ''}"


def mismatch(lines, label, expected, actual):
    if expected != actual:
        lines.append(f"{label}: expected={expected} actual={actual}")


def decimal_equal(left, right):
    if left is None or right is None or right == "MISSING":
        return left is right
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except Exception:
        return False


def main():
    paths = sorted((ROOT / "data").glob("eu_mrl*.xml"))
    if len(paths) != 8:
        print(f"Expected 8 XML files; found {len(paths)}")
        print("RESULT=DATA_MISMATCH")
        return 1

    raw_by_file = {}
    docs = set()
    union_names = set()
    crop_rows = {name: [] for name in CROPS}
    for path in paths:
        substances, documents = set(), set()
        for _, item in all_xml([path]):
            substances.add(item["name"])
            if item["document"]:
                documents.add(item["document"])
            union_names.add(item["name"])
            for crop, (code, _) in CROPS.items():
                if item["code"] == code and item["mrl"] and item["valid_from"]:
                    crop_rows[crop].append(item)
        raw_by_file[path.name] = (len(substances), len(documents))
        docs.update(documents)

    print("RAW XML AUDIT")
    for name, (substances, documents) in raw_by_file.items():
        print(f"{name}: unique_substances={substances} unique_documents={documents}")
    print(f"XML_SUBSTANCE_TOTAL={len(union_names)}")
    print(f"XML_DOCUMENT_TOTAL={len(docs)}")

    mismatches = []
    try:
        with psycopg2.connect(os.environ["DATABASE_URL"], cursor_factory=RealDictCursor,
                              connect_timeout=20) as conn, conn.cursor() as cur:
            cur.execute("""SELECT commodity_id::text AS id, name_en, name_vi FROM commodities""")
            commodities = cur.fetchall()
            crop_ids = {}
            for crop, (_, aliases) in CROPS.items():
                found = [c for c in commodities if (c["name_en"] or "").casefold() in aliases]
                if len(found) != 1:
                    raise RuntimeError(f"Could not uniquely map {crop} to Neon commodity: {found}")
                crop_ids[crop] = found[0]["id"]

            live_commodities = get_json("/commodities").get("items", [])
            mismatch(mismatches, "dropdown commodity total", len(commodities), len(live_commodities))
            print(f"COMMODITIES: Neon={len(commodities)} Render={len(live_commodities)}")
            cur.execute("SELECT COUNT(DISTINCT ingredient_id) AS total FROM mrl_records WHERE market_code='EU'")
            neon_active = cur.fetchone()["total"]
            print(f"EU_INGREDIENTS: raw_XML={len(union_names)} Neon={neon_active} "
                  "(raw export includes products outside the five audited crops)")

            selected_pairs = []
            xml_current_by_crop, neon_by_crop, live_by_crop, docs_by_crop = {}, {}, {}, {}
            for crop in CROPS:
                commodity_id = crop_ids[crop]
                xml_current = pick_current(crop_rows[crop])
                cur.execute("""SELECT ai.standard_name_en, mr.mrl_value, mr.is_lod,
                                    mr.is_default_mrl, mr.valid_from, rd.document_number,
                                    rd.effective_date
                             FROM mrl_records mr
                             JOIN active_ingredients ai USING (ingredient_id)
                             LEFT JOIN regulatory_documents rd ON rd.document_id=mr.established_by_doc_id
                             WHERE mr.commodity_id::text=%s AND mr.market_code='EU'
                               AND mr.valid_from<=CURRENT_DATE
                               AND (mr.status::text='active' OR mr.status::text='past')
                             ORDER BY ai.standard_name_en, mr.valid_from DESC,
                                      rd.effective_date DESC NULLS LAST""", (commodity_id,))
                neon_rows = cur.fetchall()
                neon = {}
                for row in neon_rows:
                    neon.setdefault(row["standard_name_en"], row)
                xml_current_by_crop[crop] = xml_current
                neon_by_crop[crop] = neon
                matrix = get_json(f"/commodities/{commodity_id}/matrix?markets=EU&only_regulated=true")
                live_rows = {}
                for row in matrix.get("rows", []):
                    live_rows[row["standard_name_en"]] = row.get("markets", {}).get("EU")
                live_by_crop[crop] = live_rows
                live_docs = get_json("/documents?" + urllib.parse.urlencode({
                    "markets": "EU", "commodity_id": commodity_id,
                }))
                docs_by_crop[crop] = live_docs
                doc_count = len({d["document_number"] for d in live_docs.get("active", []) + live_docs.get("upcoming", [])})
                xml_doc_count = len({item["document"] for item in xml_current.values()
                                     if item["document"]})
                xml_non_default = sum(1 for i in xml_current.values()
                                      if i["mrl"][0] != Decimal("0.01"))
                xml_default = sum(1 for i in xml_current.values() if i.get("is_default_mrl"))
                neon_non_default = sum(1 for r in neon.values() if Decimal(str(r["mrl_value"])) != Decimal("0.01"))
                neon_default = sum(1 for r in neon.values() if r["is_default_mrl"])
                live_non_default = sum(1 for r in live_rows.values() if r and r["current_mrl"] is not None
                                       and Decimal(str(r["current_mrl"])) != Decimal("0.01"))
                live_default = sum(1 for r in live_rows.values() if r and r["is_default_mrl"])
                print(f"{crop}: XML={len(xml_current)} Neon={len(neon)} Render={len(live_rows)} "
                      f"non_0.01 XML/Neon/Render={xml_non_default}/{neon_non_default}/{live_non_default} "
                      f"default_0.01* XML/Neon/Render={xml_default}/{neon_default}/{live_default} "
                      f"docs XML/Render={xml_doc_count}/{doc_count}")
                mismatch(mismatches, f"{crop} ingredient rows", len(xml_current), len(neon))
                mismatch(mismatches, f"{crop} Render ingredient rows", len(xml_current), len(live_rows))
                mismatch(mismatches, f"{crop} quantitative MRL rows", xml_non_default, neon_non_default)
                mismatch(mismatches, f"{crop} Render quantitative MRL rows", xml_non_default, live_non_default)
                mismatch(mismatches, f"{crop} default 0.01* rows", xml_default, neon_default)
                mismatch(mismatches, f"{crop} Render default 0.01* rows", xml_default, live_default)
                mismatch(mismatches, f"{crop} document count", xml_doc_count, doc_count)
                for ingredient, item in xml_current.items():
                    if item["mrl"][0] == Decimal("0.01"):
                        continue
                    selected_pairs.append((crop, ingredient, item, neon.get(ingredient), live_rows.get(ingredient)))

            mango_docs = docs_by_crop["Mango"].get("active", []) + docs_by_crop["Mango"].get("upcoming", [])
            dragon_docs = docs_by_crop["Dragon fruit"].get("active", []) + docs_by_crop["Dragon fruit"].get("upcoming", [])
            mango_transition = any(d.get("document_number") == "Reg. (EU) 2026/1546" for d in mango_docs)
            dragon_transition = any(d.get("document_number") == "Reg. (EU) 2026/1546" for d in dragon_docs)
            print(f"2026/1546 scope: Mango={mango_transition} Dragon fruit={dragon_transition}")
            mismatch(mismatches, "2026/1546 Mango upcoming document", True, mango_transition)
            mismatch(mismatches, "2026/1546 leaked to Dragon fruit", False, dragon_transition)

            selected_pairs.sort(key=lambda x: (x[0], x[1]))
            by_crop = collections.defaultdict(list)
            for pair in selected_pairs:
                by_crop[pair[0]].append(pair)
            selected_pairs = [by_crop[crop][index]
                              for index in range(3)
                              for crop in CROPS if len(by_crop[crop]) > index]
            selected_pairs = selected_pairs[:15]
            print("15 XML_VALUE | NEON_VALUE | RENDER_VALUE checks (with flags and source)")
            for crop, ingredient, item, n, live in selected_pairs:
                value, lod = item["mrl"]
                nv = n["mrl_value"] if n else "MISSING"
                lv = live.get("current_mrl") if live else "MISSING"
                doc = n["document_number"] if n else "MISSING"
                effective = n["effective_date"] if n else "MISSING"
                print(f"{crop} | {ingredient} | XML={value} lod={lod} | Neon={nv} lod={n and n['is_lod']} "
                      f"| Render={lv} lod={live and live['is_lod']} | XML_doc={item['document']} "
                      f"Neon_doc={doc} Render_doc={live and live['document'] and live['document']['number']} "
                      f"XML_effective={item['effective']} Neon_effective={effective} "
                      f"Render_effective={live and live['document'] and live['document']['effective_date']}")
                if not decimal_equal(value, nv):
                    mismatches.append(f"pair {crop}/{ingredient} Neon value: expected={value} actual={nv}")
                if not decimal_equal(value, lv):
                    mismatches.append(f"pair {crop}/{ingredient} Render value: expected={value} actual={lv}")
                mismatch(mismatches, f"pair {crop}/{ingredient} Neon LOD", lod, n and n["is_lod"])
                mismatch(mismatches, f"pair {crop}/{ingredient} Render LOD", lod, live and live["is_lod"])
                mismatch(mismatches, f"pair {crop}/{ingredient} Neon default", item["is_default_mrl"],
                         n and n["is_default_mrl"])
                mismatch(mismatches, f"pair {crop}/{ingredient} Render default", item["is_default_mrl"],
                         live and live["is_default_mrl"])
                mismatch(mismatches, f"pair {crop}/{ingredient} Neon document", item["document"], doc)
                mismatch(mismatches, f"pair {crop}/{ingredient} Render document",
                         item["document"], live and live["document"] and live["document"]["number"])
                mismatch(mismatches, f"pair {crop}/{ingredient} Neon effective date",
                         str(item["effective"]), str(effective))
                mismatch(mismatches, f"pair {crop}/{ingredient} Render effective date",
                         str(item["effective"]), str(live and live["document"]
                                                     and live["document"]["effective_date"]))

            print("SPECIAL BENOMYL / CARBENDAZIM / THIOPHANATE-METHYL")
            for crop in ("Mango", "Dragon fruit"):
                for wanted in ("Benomyl", "Carbendazim", "Thiophanate-methyl"):
                    xml_item = xml_current_by_crop[crop].get(wanted)
                    n = neon_by_crop[crop].get(wanted)
                    live = live_by_crop[crop].get(wanted)
                    print(f"{crop} {wanted}: XML={format_value(xml_item)} "
                          f"Neon={n and n['mrl_value']} lod={n and n['is_lod']} "
                          f"doc={n and n['document_number']} effective={n and n['effective_date']} "
                          f"Render={live and live['current_mrl']} lod={live and live['is_lod']}")
    except Exception as exc:
        mismatches.append(f"audit could not complete: {type(exc).__name__}: {exc}")

    if mismatches:
        print("RESULT=DATA_MISMATCH")
        for line in mismatches:
            print("MISMATCH: " + line)
        return 1
    print("RESULT=ALL_VERIFIED_OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
