import re
import urllib.request
from datetime import date, datetime
from bs4 import BeautifulSoup

from db_helper import get_db_connection, get_or_create_document, make_slug

VN_75_URL = "https://thuvienphapluat.vn/van-ban/Linh-vuc-khac/Thong-tu-75-2025-TT-BNNMT-Danh-muc-thuoc-bao-ve-thuc-vat-duoc-phep-su-dung-tai-Viet-Nam-686961.aspx?tab=2"
VN_28_URL = "https://thuvienphapluat.vn/van-ban/Linh-vuc-khac/Thong-tu-28-2026-TT-BNNMT-sua-doi-Thong-tu-75-2025-TT-BNNMT-713084.aspx"
VN_75_OFFICIAL = "https://congbao.chinhphu.vn/van-ban/thong-tu-so-75-2025-tt-bnnmt-468021.htm"
VN_28_OFFICIAL = "https://congbao.chinhphu.vn/van-ban/thong-tu-so-28-2026-tt-bnnmt-469953.htm"

def fetch_html(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/158 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read().decode("utf-8", errors="replace")

def norm(v):
    return re.sub(r"\s+", " ", str(v or "").replace("\xa0", " ")).strip()

def strip_formulation_qualifiers(value):
    s = norm(value)
    # Keep chemical names, remove concentration/purity qualifiers.
    s = re.sub(r"\([^)]*\bmin\b[^)]*\)", "", s, flags=re.I)
    s = re.sub(r"\([^)]*%[^)]*\)", "", s)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*(?:g/l|g/kg|mg/l|mg/kg|%|cfu/g|cfu/ml)\b", "", s, flags=re.I)
    s = re.sub(r"\b\d+(?:\.\d+)?\s*(?:g|kg|l)\b", "", s, flags=re.I)
    s = re.sub(r"\s+", " ", s).strip(" -+;,")
    return s

def split_common_name(raw):
    s = strip_formulation_qualifiers(raw)
    # Mixtures are represented as separate active ingredients in the master table.
    parts = re.split(r"\s*\+\s*", s)
    out = []
    for part in parts:
        part = strip_formulation_qualifiers(part)
        if not part:
            continue
        # Ignore obvious non-active adjuvant fragments.
        low = part.casefold()
        if low in {"chất an toàn", "dầu khoáng và dầu hoa tiêu", "min cu"}:
            continue
        out.append(part)
    return out

def is_number(s):
    return bool(re.fullmatch(r"\d+(?:\.\d+)?\.?", norm(s)))

def extract_rows(html):
    soup = BeautifulSoup(html, "html.parser")
    allowed = set()
    banned = set()
    current_status = "allowed"

    text = soup.get_text(" ", strip=True).casefold()
    # 75 page contains both Appendix I and Appendix II; table-level headings are safer.
    for table in soup.find_all("table"):
        table_text = norm(table.get_text(" ", strip=True)).casefold()
        if "không được phép sử dụng" in table_text or "cấm sử dụng" in table_text:
            table_status = "banned"
        elif "được phép sử dụng" in table_text or "danh mục thuốc bảo vệ thực vật được phép" in table_text:
            table_status = "allowed"
        else:
            table_status = current_status

        rows = table.find_all("tr")
        for tr in rows:
            cells = [norm(x.get_text(" ", strip=True)) for x in tr.find_all(["td", "th"])]
            if len(cells) < 2:
                continue
            if not is_number(cells[0]):
                continue

            # Common-name column is normally the second column in PPD's appendix tables.
            common = cells[1]
            if not common or common.casefold() in {"hoạt chất", "hoạt chất/thuốc bảo vệ thực vật kỹ thuật (common name)"}:
                continue

            for ingredient in split_common_name(common):
                target = banned if table_status == "banned" else allowed
                target.add(ingredient)

    # 28/2026 Appendix II adds new allowed registrations; merge the active ingredients
    # into the allowed set. It does not create a new banned list.
    soup28 = BeautifulSoup(fetch_html(VN_28_URL), "html.parser")
    for table in soup28.find_all("table"):
        for tr in table.find_all("tr"):
            cells = [norm(x.get_text(" ", strip=True)) for x in tr.find_all(["td", "th"])]
            if len(cells) < 2 or not is_number(cells[0]):
                continue
            common = cells[1]
            if not common:
                continue
            for ingredient in split_common_name(common):
                allowed.add(ingredient)

    return sorted(allowed, key=str.casefold), sorted(banned, key=str.casefold)

def ensure_status_table(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS market_ingredient_status (
                market_code VARCHAR(20) NOT NULL,
                ingredient_id TEXT NOT NULL,
                regulation_status VARCHAR(20) NOT NULL,
                source_document_id TEXT,
                notes TEXT,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (market_code, ingredient_id)
            );
        """)
    conn.commit()

def resolve_ingredient_id(cur, name):
    variants = {
        name,
        re.sub(r"\s*\(.*?\)", "", name),
        re.sub(r"\b(?:min|maximum)\s*\d+\.?\d*%?\b", "", name, flags=re.I),
    }
    for candidate in variants:
        c = norm(candidate)
        if not c:
            continue
        slug = make_slug(c)
        cur.execute(
            "SELECT ingredient_id::text AS ingredient_id FROM active_ingredients WHERE slug = %s LIMIT 1;",
            (slug,),
        )
        row = cur.fetchone()
        if row:
            return row["ingredient_id"]

    # Conservative fallback by case-insensitive name prefix/contains.
    cur.execute("""
        SELECT ingredient_id::text AS ingredient_id
        FROM active_ingredients
        WHERE lower(standard_name_en) = lower(%s)
        LIMIT 1;
    """, (name,))
    row = cur.fetchone()
    return row["ingredient_id"] if row else None

def sync_vn_status():
    print(f"=== VN regulatory status sync started {datetime.utcnow().isoformat()}Z ===")
    allowed_names, banned_names = extract_rows(fetch_html(VN_75_URL))
    print(f"[VN-STATUS] 75/2025 allowed extracted={len(allowed_names)} banned={len(banned_names)}")

    conn = get_db_connection()
    try:
        ensure_status_table(conn)
        doc75 = get_or_create_document(
            conn,
            market_code="VN",
            document_number="75/2025/TT-BNNMT",
            title="Thông tư 75/2025/TT-BNNMT - Danh mục thuốc BVTV được phép/cấm",
            effective_date="2026-02-10",
            source_url=VN_75_OFFICIAL,
            ai_summary_vi="Danh mục thuốc BVTV được phép và cấm sử dụng tại Việt Nam.",
        )
        doc28 = get_or_create_document(
            conn,
            market_code="VN",
            document_number="28/2026/TT-BNNMT",
            title="Thông tư 28/2026/TT-BNNMT - sửa đổi, bổ sung Danh mục thuốc BVTV",
            effective_date="2026-08-15",
            source_url=VN_28_OFFICIAL,
            ai_summary_vi="Thông tư sửa đổi, bổ sung Thông tư 75/2025/TT-BNNMT; bổ sung các thuốc BVTV được phép sử dụng.",
        )

        with conn.cursor() as cur:
            # Reset only VN rows; source tables are rebuilt from the latest regulations.
            cur.execute("DELETE FROM market_ingredient_status WHERE market_code = 'VN';")

            allowed_count = 0
            banned_count = 0

            for name in allowed_names:
                ing_id = resolve_ingredient_id(cur, name)
                if not ing_id:
                    # Preserve the full regulatory master list even when this name is new to the DB.
                    slug = make_slug(name)
                    cur.execute("""
                        INSERT INTO active_ingredients (slug, standard_name_en, is_banned_in_vn)
                        VALUES (%s, %s, FALSE)
                        ON CONFLICT (slug) DO UPDATE SET standard_name_en = EXCLUDED.standard_name_en
                        RETURNING ingredient_id::text AS ingredient_id;
                    """, (slug, name[:100]))
                    ing_id = cur.fetchone()["ingredient_id"]

                cur.execute("""
                    INSERT INTO market_ingredient_status (
                        market_code, ingredient_id, regulation_status, source_document_id, notes
                    ) VALUES ('VN', %s, 'allowed', %s, %s)
                    ON CONFLICT (market_code, ingredient_id)
                    DO UPDATE SET regulation_status = 'allowed',
                                  source_document_id = EXCLUDED.source_document_id,
                                  notes = EXCLUDED.notes,
                                  updated_at = NOW();
                """, (
                    ing_id, doc28, "Allowed by 75/2025 as amended by 28/2026."
                ))
                allowed_count += 1

            for name in banned_names:
                ing_id = resolve_ingredient_id(cur, name)
                if not ing_id:
                    slug = make_slug(name)
                    cur.execute("""
                        INSERT INTO active_ingredients (slug, standard_name_en, is_banned_in_vn)
                        VALUES (%s, %s, TRUE)
                        ON CONFLICT (slug) DO UPDATE SET standard_name_en = EXCLUDED.standard_name_en
                        RETURNING ingredient_id::text AS ingredient_id;
                    """, (slug, name[:100]))
                    ing_id = cur.fetchone()["ingredient_id"]

                cur.execute("""
                    INSERT INTO market_ingredient_status (
                        market_code, ingredient_id, regulation_status, source_document_id, notes
                    ) VALUES ('VN', %s, 'banned', %s, %s)
                    ON CONFLICT (market_code, ingredient_id)
                    DO UPDATE SET regulation_status = 'banned',
                                  source_document_id = EXCLUDED.source_document_id,
                                  notes = EXCLUDED.notes,
                                  updated_at = NOW();
                """, (
                    ing_id, doc75, "Banned by 75/2025."
                ))
                cur.execute(
                    "UPDATE active_ingredients SET is_banned_in_vn = TRUE WHERE ingredient_id::text = %s;",
                    (ing_id,),
                )
                banned_count += 1

        conn.commit()
        print(f"=== VN regulatory status sync finished allowed={allowed_count} banned={banned_count} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_vn_status()
