"""Import EU Pesticides XML exports. No database credentials are stored here."""
import argparse
import datetime as dt
import glob
import json
import unicodedata
from collections import defaultdict
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from decimal import Decimal

from db_helper import (canonical_ingredient_key, ensure_full_ingredient_names, get_db_connection,
                       ingredient_names_match, make_slug)
from psycopg2 import sql
from psycopg2.extras import execute_values
from eu_required_columns import RequiredDefaults, load_required_columns, insert_row
from eu_import_schema import introspect_schema, status_policy
from eu_import_plan import ImportPlan, BASE


def ingredient_name(residue_name):
    # Preserve the source spelling and residue qualifiers for display.
    return re.sub(r"\s+", " ", str(residue_name or "")).strip()


def parse_date(value):
    if not value:
        return None
    value = value.strip()
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return dt.datetime.strptime(value, fmt).date()
        except ValueError:
            pass
    raise ValueError("Unrecognized date: " + value)


def document_publication(element):
    # Entry into force and the export Creation_Date are not publication dates.
    fields = {}
    for key, value in element.attrib.items():
        fields[re.sub(r"[^a-z]", "", key.lower())] = value
    for child in element:
        if child.text:
            fields[re.sub(r"[^a-z]", "", child.tag.lower())] = child.text
    for key in ("publicationdate", "publisheddate", "dateofpublication",
                "adoptiondate", "dateofadoption", "issuancedate"):
        if fields.get(key, "").strip():
            return parse_date(fields[key])
    return None


def parse_mrl(value):
    if not value:
        return None
    value = value.strip().replace(",", ".")
    lod = bool(re.search(r"\*|\b(?:LOD|LOQ)\b|<", value, re.I))
    match = re.fullmatch(r"\s*[<*=]?\s*(\d+(?:\.\d+)?|\.\d+)\s*(?:\(\*\)|\*|LOD|LOQ)?\s*", value, re.I)
    if not match:
        return None
    return Decimal(match.group(1)), lod


def document_info(raw):
    raw = (raw or "").strip()
    match = re.search(r"(?:\((EU|EC)\)\s*)?(?:No\s*)?(\d{1,4})/(\d{1,4})\b", raw, re.I)
    if not match:
        return raw or None, None
    kind, first, second = match.groups()
    kind = (kind or "EU").upper()
    if kind == "EU" and len(first) == 4 and 2000 <= int(first) <= 2100:
        year, number = first, second
    else:
        number, year = first, second
    if len(year) != 4:
        return raw or None, None
    label = f"Reg. (EU) {year}/{number}" if kind == "EU" else f"Reg. (EC) No {number}/{year}"
    return label, f"https://data.europa.eu/eli/reg/{year}/{number}/oj"


def xml_streams(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            names = sorted(n for n in archive.namelist() if n.lower().endswith(".xml"))
            if not names:
                raise ValueError("No XML in " + path)
            for name in names:
                with archive.open(name) as stream:
                    yield name, stream
    else:
        with open(path, "rb") as stream:
            yield path, stream


def iter_records(stream):
    # Products are processed when their enclosing Substances element ends.
    # Remove completed substances from the root to bound memory use.
    root = None
    for event, element in ET.iterparse(stream, events=("start", "end")):
        if root is None:
            root = element
            if root.tag != "Pesticides":
                raise ValueError("Expected Pesticides root, got " + root.tag)
        if event != "end" or element.tag != "Substances":
            continue
        name = (element.findtext("Name") or "").strip()
        doc, url = document_info(element.findtext("directive"))
        effective = parse_date(element.findtext("entry_force"))
        published = document_publication(element)
        sub_notes = [x.text.strip() for x in element.findall("Substances_ft/Footnotes_sub") if x.text and x.text.strip()]
        for product in element.findall("Product"):
            code = (product.findtext("Product_code") or "").strip()
            product_name = (product.findtext("Product_name") or "").strip()
            raw = product.findtext("MRL")
            start = parse_date(product.findtext("ApplicationDate")) or effective
            if start and effective:
                start = max(start, effective)
            notes = sub_notes + [x.text.strip() for x in product.findall("MRL_ft/Footnotes_MRL") if x.text and x.text.strip()]
            # A dated NewMRL is a separate change. Undated NewMRL values
            # are frequently placeholders and must not replace the current MRL.
            changes = [(raw, start)]
            for change in product.findall("MRL_ft"):
                new_date = parse_date(change.findtext("ApplicationDate"))
                new_value = change.findtext("NewMRL")
                if new_date and new_value and new_value.strip():
                    changes.append((new_value, new_date))
            for value, valid_from in changes:
                parsed = parse_mrl(value)
                yield {
                    "name": name, "code": code, "product_name": product_name, "mrl": parsed,
                    "document": doc, "url": url, "effective": effective,
                    "published": published, "cas": None, "valid_from": valid_from,
                    "residue": name, "notes": "\n".join(notes) or None,
                }
        element.clear()
        root.remove(element)


def input_paths(patterns):
    paths = sorted({p for pattern in patterns for p in glob.glob(pattern, recursive=True)
                    if os.path.isfile(p) and p.lower().endswith((".xml", ".zip"))})
    if not paths:
        raise ValueError("No XML or ZIP files found")
    return paths


def iter_sources(paths):
    for path in paths:
        for name, stream in xml_streams(path):
            yield name, iter_records(stream)
    # EUR-Lex Annex V sets 0.01* for the three substances at 0100000.
    # Materialize only named leaf rows used by this application. The Article 2
    # exception applies to carbendazim in mangoes, not to every leaf in 0100000.
    leaves = (("0163030", "Mangoes"), ("0163020", "Bananas"),
              ("0163080", "Pineapples"), ("0110040", "Limes"),
              ("0162030", "Passionfruits/maracujas"),
              ("0162040", "Prickly pears/cactus fruits"),
              ("0110010", "Grapefruits"), ("0110020", "Oranges"),
              ("0162010", "Papayas"))
    for name in ("Benomyl", "Carbendazim", "Thiophanate-methyl"):
        rows = []
        for code, product_name in leaves:
            exception_note = None
            if name == "Carbendazim" and code in {"0163030", "0110010", "0110020", "0162010"}:
                exception_note = "Article 2 transitional exception: previous MRL provisions do not apply to carbendazim in mangoes, grapefruits, oranges, or papayas."
            rows.append({
                "name": name, "code": code, "product_name": product_name,
                "mrl": (Decimal("0.01"), True), "document": "Reg. (EU) 2026/1546",
                "url": "https://data.europa.eu/eli/reg/2026/1546/oj",
                "title": "Commission Regulation (EU) 2026/1546 on MRLs for benomyl, carbendazim and thiophanate-methyl",
                "effective": dt.date(2027, 1, 29), "published": dt.date(2026, 7, 9),
                "cas": None, "valid_from": dt.date(2027, 1, 29), "residue": name,
                "notes": exception_note,
            })
        yield "EUR-Lex 2026/1546 Annex V supplement", iter(rows)


CODE_COLUMNS = ("eu_annex_code", "eu_code", "eu_annex_i_code", "product_code",
                "annex_i_code", "annex_code", "eu_product_code", "codex_code")
NAME_COLUMNS = ("name_en", "aliases", "name_vi")


def normalize_code(value):
    if value is None or isinstance(value, bool):
        return None
    text = re.sub(r"\s+", "", str(value)).strip("[](){}#'\"")
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".")[0]
    match = re.fullmatch(r"(?:(?:EU|P)[\s:/._-]*)*(\d+)(?:-[A-Za-z0-9]+)?", text, re.I)
    if not match:
        return None
    digits = match.group(1).lstrip("0")
    # Annex I product codes have six or seven significant digits.
    if len(digits) not in (6, 7):
        return None
    return digits.zfill(7)


def normalize_name(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold().replace("đ", "d"))
    return "".join(ch for ch in text if ch.isalnum() and not unicodedata.combining(ch))


def name_keys(value):
    text = unicodedata.normalize("NFKD", str(value or "").casefold().replace("đ", "d"))
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    words = re.findall(r"[a-z0-9]+", text)
    if not words:
        return set()
    keys = {"".join(words)}
    # Singularize the last word only. Never match substrings of product names.
    last = words[-1]
    forms = set()
    if len(last) > 4 and last.endswith("ies"):
        forms.add(last[:-3] + "y")
    if len(last) > 4 and last.endswith("oes"):
        forms.add(last[:-2])
    if len(last) > 3 and last.endswith("s") and not last.endswith("ss"):
        forms.add(last[:-1])
    keys.update("".join(words[:-1] + [form]) for form in forms)
    return keys


def product_name_forms(value):
    # Preserve meaningful qualifiers such as with/without pods and root/leaf.
    text = re.sub(r"^\s*\([a-z]\)\s*", "", value or "", flags=re.I)
    if text.strip():
        yield text.strip()
    for part in re.split(r"/|;", text):
        if part.strip():
            yield part.strip()
            if not re.search(r"\b(with|without|root|roots|leaf|leaves|seed|seeds|spice|infusion)\b", part, re.I):
                without_parentheses = re.sub(r"\([^)]*\)", "", part).strip()
                if without_parentheses:
                    yield without_parentheses


# Explicit equivalences for Annex I leaves. A code denotes the whole EU
# residue group; only include names explicitly covered by that group.
EU_NAME_MAP = {
    "0163030": ("mango", "xoai"),
    "0163020": ("banana", "chuoi"),
    "0163080": ("pineapple", "khom"),
    "0162030": ("passion fruit", "chanh day", "maracuja"),
    "0162040": ("dragon fruit", "pitahaya", "pitaya", "thanh long", "prickly pear"),
    "0110040": ("lime", "chanh khong hat"),
    "0260010": ("beans with pods",),
    "0401070": ("soybean", "soya bean", "dau nanh"),
    "0234000": ("sweet corn", "sweetcorn", "bap ngot"),
}


# Named examples in Annex I, Regulation (EU) 2018/62. These are not
# interchangeable names for the same crop; each existing DB row may receive
# the MRL for its explicitly listed Annex I group.
EU_MEMBER_NAMES = {
    "0162040": (("dragon fruit", "pitahaya", "pitaya", "thanh long"),
                ("prickly pear", "cactus fruit")),
    "0260010": (("edamame", "vegetable soybean", "dau nanh rau"),),
    "0234000": (("baby corn", "bap non"),),
}


def read_product_catalog(paths):
    catalog = defaultdict(set)
    for path in paths:
        for _, stream in xml_streams(path):
            root = None
            for event, element in ET.iterparse(stream, events=("start", "end")):
                if root is None:
                    root = element
                    if root.tag != "Pesticides":
                        raise ValueError("Expected Pesticides root, got " + root.tag)
                if event != "end" or element.tag != "Substances":
                    continue
                for product in element.findall("Product"):
                    code = normalize_code(product.findtext("Product_code"))
                    name = (product.findtext("Product_name") or "").strip()
                    if code:
                        catalog[code].add(name)
                element.clear()
                root.remove(element)
    return dict(catalog)


def group_codes(catalog):
    codes = set(catalog)
    groups = set()
    for code in codes:
        prefix = code.rstrip("0")
        names = catalog[code]
        if any(other != code and other.startswith(prefix) for other in codes):
            groups.add(code)
        elif any(re.search(r"\bothers?\b", name, re.I) for name in names):
            groups.add(code)
    return groups


def parent_codes(code):
    """Return EU product groups nearest-first for a seven digit Annex I leaf."""
    code = normalize_code(code)
    if not code:
        return []
    candidates = (code[:4] + "000", code[:3] + "0000", code[:2] + "00000")
    return list(dict.fromkeys(parent for parent in candidates if parent != code))


def inherit_missing_leaf_rows(records, leaf_codes, catalog):
    """Copy a group's MRL to a leaf only when that leaf has no MRL row for the key."""
    explicit = set()
    grouped = defaultdict(dict)
    for item in records:
        code = normalize_code(item.get("code"))
        if not code or not item.get("mrl"):
            continue
        key = (normalize_name(ingredient_name(item.get("name", ""))), item.get("document"), item.get("valid_from"))
        explicit.add((key, code))
        grouped[code][key] = item
    inherited = []
    seen = set()
    for leaf in sorted(leaf_codes):
        names = sorted(catalog.get(leaf, ()))
        for parent in parent_codes(leaf):
            for key, source in grouped.get(parent, {}).items():
                if (key, leaf) in explicit or (key, leaf) in seen:
                    continue
                copy = dict(source)
                copy["code"] = leaf
                copy["product_name"] = names[0] if names else leaf
                copy["notes"] = "\n".join(part for part in (source.get("notes"),
                    f"Inherited from EU Annex I group {parent} because the leaf has no specific MRL.") if part)
                inherited.append(copy)
                seen.add((key, leaf))
    return records + inherited


def alias_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from alias_values(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from alias_values(item)
    elif isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, (list, dict)):
            yield from alias_values(parsed)
        else:
            # PostgreSQL arrays normally arrive as lists through psycopg2.
            yield from (part.strip() for part in re.split(r"[;|]", value) if part.strip())


class CommodityMatcher:
    def __init__(self, columns, rows):
        self.columns = columns
        self.code_columns = [c for c in CODE_COLUMNS if c in columns]
        self.name_columns = [c for c in NAME_COLUMNS if c in columns]
        self.display_names = {}
        self.codes = defaultdict(set)
        self.names = defaultdict(set)
        for row in rows:
            cid = row["commodity_id"]
            self.display_names[cid] = row.get("name_en")
            for col in self.code_columns:
                code = normalize_code(row.get(col))
                if code:
                    self.codes[code].add(cid)
            for col in self.name_columns:
                for name in alias_values(row.get(col)):
                    parts = name.split(",") if col == "aliases" else [name]
                    for part in parts:
                        # Index the full name and its slash-separated synonyms.
                        for form in [part] + part.split("/"):
                            for key in name_keys(form):
                                self.names[key].add(cid)

    def match(self, code, name):
        key = normalize_code(code)
        ids = self.codes.get(key, set()) if key else set()
        if len(ids) == 1:
            return next(iter(ids)), "code"
        # Animal tissue names repeat under multiple species in the export.
        # Without a matching code, a bare tissue name cannot identify a crop.
        if key and key.startswith("10") and normalize_name(name) in {
                "muscle", "fat", "liver", "kidney", "edibleoffals"}:
            return None, "unmatched"
        name_ids = set()
        for form in product_name_forms(name):
            for name_key in name_keys(form):
                name_ids.update(self.names.get(name_key, ()))
        if len(name_ids) == 1:
            return next(iter(name_ids)), "name"
        alias_ids = set()
        for alias in EU_NAME_MAP.get(key, ()):
            for name_key in name_keys(alias):
                alias_ids.update(self.names.get(name_key, ()))
        if len(alias_ids) == 1:
            return next(iter(alias_ids)), "alias"
        return None, "unmatched"

    def member_targets(self, code, primary):
        targets = [] if primary is None else [primary]
        for aliases in EU_MEMBER_NAMES.get(normalize_code(code), ()):
            ids = set()
            for alias in aliases:
                for key in name_keys(alias):
                    ids.update(self.names.get(key, ()))
            if len(ids) == 1:
                cid = next(iter(ids))
                if cid not in targets:
                    targets.append(cid)
        return targets

    def match_catalog(self, catalog):
        groups = group_codes(catalog)
        matches = {}
        for code, names in sorted(catalog.items()):
            if code in groups:
                matches[code] = (None, "group")
                continue
            candidates = [self.match(code, name) for name in sorted(names)]
            found = {(cid, method) for cid, method in candidates if cid is not None}
            ids = {cid for cid, _ in found}
            if len(ids) == 1:
                cid = next(iter(ids))
                method = min((m for i, m in found if i == cid), key=("code", "name", "alias").index)
                matches[code] = (cid, method)
            else:
                matches[code] = (None, "unmatched")
        # A bare name shared by different Annex groups (for example fresh
        # and dried lentils) cannot identify the intended DB commodity.
        by_id = defaultdict(list)
        for code, (cid, method) in matches.items():
            if cid is not None:
                by_id[cid].append((code, method))
        for entries in by_id.values():
            if len(entries) > 1:
                coded = [code for code, method in entries if method == "code"]
                for code, _ in entries:
                    if len(coded) != 1 or code != coded[0]:
                        matches[code] = (None, "unmatched")
        return matches


def load_commodity_matcher(cur, schema, plan):
    columns = list(schema.columns["commodities"])
    plan.execute(cur, "commodities")
    rows = cur.fetchall()
    samples = [{c: row.get(c) for c in ("codex_code", "name_en", "name_vi")}
               for row in rows[:15]]

    return CommodityMatcher(columns, rows), samples


def import_files(conn, paths):
    today = dt.date.today()
    stats = dict(read=0, matched=0, unmatched=0, skipped=0, inserted=0, updated=0)
    ensure_full_ingredient_names(conn)
    with conn.cursor() as cur:
        # Serialize importer runs through the transaction, including the preflight.
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('agrimrl:eu-xml-import'))")
        schema = introspect_schema(cur)
        if schema.errors:
            raise ValueError("EU schema errors: " + "; ".join(schema.errors))
        policy = status_policy(cur, schema)
        defaults = RequiredDefaults(schema, cur, today)
        defaults.validate_insert_columns({
            "mrl_records": set(BASE) | {"market_code"},
            "active_ingredients": {"slug", "standard_name_en", "cas_number", "is_banned_in_vn"},
            "regulatory_documents": {"market_code", "document_number", "title", "published_date",
                                     "effective_date", "source_url"},
        })
        plan = ImportPlan(schema, defaults, policy)
        plan.probe(cur)
        matcher, commodity_samples = load_commodity_matcher(cur, schema, plan)
        catalog = read_product_catalog(paths)
        catalog_matches = matcher.match_catalog(catalog) if catalog else {}
        catalog_targets = {code: matcher.member_targets(code, cid)
                           for code, (cid, method) in catalog_matches.items() if method != "group"}
        xml_samples = []
        match_counts = dict(code=0, name=0, alias=0, unmatched=0, group=0)
        mrl_counts = defaultdict(int)
        mango_document_rows = 0
        if not any(method == "code" for _, method in catalog_matches.values()):
            print("commodities sample: " + json.dumps(commodity_samples, ensure_ascii=False, default=str), flush=True)
        unmatched_codes = set()
        matched_ids = set()
        plan.execute(cur, "stage")
        # Load existing slugs once to avoid a database round trip per known ingredient.
        plan.execute(cur, "ingredients")
        ingredients = {}
        for row in cur.fetchall():
            ingredients.setdefault(canonical_ingredient_key(row["standard_name_en"]), row)
        documents = {}
        batch = []

        def flush():
            if batch:
                execute_values(cur, "INSERT INTO eu_stage VALUES %s", batch, page_size=1000)
                batch.clear()

        source_records = []
        for source_name, source_iter in iter_sources(paths):
            print("Reading " + source_name, flush=True)
            source_records.extend(source_iter)
        leaf_codes = {code for code, (cid, method) in catalog_matches.items()
                      if cid is not None and method != "group"}
        source_records = inherit_missing_leaf_rows(source_records, leaf_codes, catalog)
        for item in source_records:
            stats["read"] += 1
            pair = (item["code"], item.get("product_name", ""))
            if len(xml_samples) < 10 and pair not in xml_samples:
                xml_samples.append(pair)
            code = normalize_code(pair[0])
            commodity, method = catalog_matches[code] if code in catalog_matches else matcher.match(*pair)
            targets = catalog_targets.get(code, [] if commodity is None else [commodity])
            if commodity is None and targets:
                commodity, method = targets[0], "alias"
            match_counts[method] += 1
            if commodity is None:
                stats["unmatched"] += 1
                unmatched_codes.add(code or item["code"])
                continue
            stats["matched"] += 1
            matched_ids.update(targets)
            if not item["mrl"] or not item["name"] or not item["document"] or not item["valid_from"]:
                stats["skipped"] += 1
                continue
            if item["document"] == "Reg. (EU) 2026/1546" and code == "0163030":
                mango_document_rows += 1
            standard_name = ingredient_name(item["name"])
            canonical_key = canonical_ingredient_key(standard_name)
            slug = make_slug(standard_name)
            if not canonical_key or not slug:
                stats["skipped"] += 1
                continue
            matched = ingredients.get(canonical_key)
            if matched is None:
                matched = next((row for row in ingredients.values()
                                if ingredient_names_match(standard_name, row["standard_name_en"])), None)
            if matched is None:
                plan.execute(cur, "find_ingredient", (slug,))
                found = cur.fetchone()
                if found:
                    cur.execute("SELECT ingredient_id, slug, standard_name_en FROM active_ingredients WHERE ingredient_id = %s", (found["ingredient_id"],))
                    matched = cur.fetchone()
                else:
                    insert_row(cur, "active_ingredients", {
                        "slug": slug, "standard_name_en": standard_name,
                        "cas_number": item["cas"], "is_banned_in_vn": False,
                    }, defaults, conflict_slug=True)
                    plan.execute(cur, "find_ingredient", (slug,))
                    found = cur.fetchone()
                    cur.execute("SELECT ingredient_id, slug, standard_name_en FROM active_ingredients WHERE ingredient_id = %s", (found["ingredient_id"],))
                    matched = cur.fetchone()
                if matched is None:
                    raise RuntimeError("Could not resolve inserted EU ingredient: " + standard_name)
                ingredients[canonical_ingredient_key(matched["standard_name_en"])] = matched
            ingredients[canonical_key] = matched
            # Prefer the complete qualified name from the official EU source when
            # the current canonical row is an unqualified workbook spelling.
            if re.search(r"\(\s*(?:R\s*,\s*F|R|F)\s*\)", standard_name, re.I) and not re.search(
                    r"\(\s*(?:R\s*,\s*F|R|F)\s*\)", matched["standard_name_en"] or "", re.I):
                display_name = standard_name
                cur.execute("UPDATE active_ingredients SET standard_name_en = %s WHERE ingredient_id = %s",
                            (display_name, matched["ingredient_id"]))
                matched["standard_name_en"] = display_name
                ingredients[canonical_key] = matched
            doc = item["document"]
            if doc not in documents:
                plan.execute(cur, "find_document", ("EU", doc))
                found = cur.fetchone()
                if found:
                    documents[doc] = found["document_id"]
                    plan.execute(cur, "update_document", (
                        item["effective"],
                        item["published"], item["url"], item.get("title"), documents[doc]))
                else:
                    documents[doc] = insert_row(cur, "regulatory_documents", {
                        "market_code": "EU", "document_number": doc,
                        "title": item.get("title") or doc, "published_date": item["published"],
                        "effective_date": item["effective"], "source_url": item["url"],
                    }, defaults, returning="document_id")
            value, lod = item["mrl"]
            start = item["valid_from"]
            status = policy["upcoming"] if start > today else policy["past"]
            for target in targets:
                mrl_counts[target] += 1
                row = dict(zip(BASE, (
                    matched["ingredient_id"], target, documents[doc], value, lod, False,
                    status, start, item["residue"], item["notes"],
                )))
                row["market_code"] = "EU"
                row = defaults.fill("mrl_records", row)
                batch.append(tuple(row[c] for c in plan.stage_columns))
                if len(batch) >= 1000:
                    flush()
        flush()
        group_set = {code for code, (_, method) in catalog_matches.items() if method == "group"}
        def catalog_sample(codes, limit):
            return [(code, sorted(catalog.get(code, ()))) for code in sorted(codes, key=str)[:limit]]
        leaf_unmatched = unmatched_codes - group_set
        matched_summary = []
        for cid, count in mrl_counts.items():
            matched_summary.append({"commodity_id": cid, "name_en": matcher.display_names.get(cid),
                                    "mrl_records": count})
        diagnostics = {
            "columns": matcher.columns, "commodity_samples": commodity_samples,
            "xml_samples": catalog_sample(catalog, 10) or xml_samples, "match_counts": match_counts,
            "matched_products": sorted(matched_summary, key=lambda x: str(x["name_en"])),
            "unmatched_leaves": catalog_sample(leaf_unmatched, 30),
            "unmatched_groups": catalog_sample(unmatched_codes & group_set, 15),
            "mango": catalog_matches.get("0163030"),
            "reg_2026_1546_mango_rows": mango_document_rows,
        }
        print("EU commodity matching: " + json.dumps(diagnostics, ensure_ascii=False, default=str), flush=True)
        if not stats["matched"]:
            raise ValueError("No EU Annex I commodities matched: " +
                             json.dumps(diagnostics, ensure_ascii=False, default=str))
        stats["matched_by_code"] = match_counts["code"]
        stats["matched_by_name"] = match_counts["name"]
        stats["matched_by_alias"] = match_counts["alias"]
        stats["matched_commodities"] = len(matched_ids)
        stats["unmatched_commodities"] = len(leaf_unmatched)
        plan.execute(cur, "unique")
        plan.execute(cur, "index")
        plan.execute(cur, "analyze")
        plan.execute(cur, "update")
        stats["updated"] = cur.rowcount
        plan.execute(cur, "insert")
        stats["inserted"] = cur.rowcount
        plan.execute(cur, "missing")
        missing = cur.fetchone()["missing"]
        if missing:
            raise ValueError(f"{missing} MRL rows could not be inserted due to a unique conflict; rolling back")
        for name in ("winners", "demote", "promote"):
            plan.execute(cur, name)
    defaults.report()
    stats["publication_date_fallbacks"] = defaults.publication_fallbacks
    conn.commit()
    return stats


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="*", default=["data/**/*.xml", "data/**/*.zip"])
    args = parser.parse_args()
    paths = input_paths(args.paths)
    conn = get_db_connection()
    try:
        stats = import_files(conn, paths)
        print("EU import summary: " + " ".join(f"{k}={v}" for k, v in stats.items()))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
