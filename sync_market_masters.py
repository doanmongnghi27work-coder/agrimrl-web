import re
import urllib.request
from datetime import date, datetime

from bs4 import BeautifulSoup

from db_helper import get_db_connection, get_or_create_document, get_or_create_ingredient

KR_BASE = "https://www.foodsafetykorea.go.kr/residue/prd/mrls/list.do"
KR_SOURCE = "https://www.foodsafetykorea.go.kr/residue/prd/mrls/list.do?currentPageNo={page}&menuKey=1&searchFlag=prd&subMenuKey=161"
KR_PAGES = 120

# Official JFCRF revision notices published during 2026.
JP_2026_SUBSTANCES = [
    "Carbaryl", "Kasugamycin", "Mepronil", "Prosulfocarb", "Tetraniliprole", "Triforine",
    "Propamocarb", "Quinoclamine", "Spirodiclofen", "Spiropidion",
    "Afidopyropen", "Dinitolmide", "Ferimzone", "Glufosinate", "Mepiquat-chloride", "Pentoxazone",
    "Benzyl adenine", "Oxolinic acid", "Phenmedipham", "Pyflubumide", "Quizalofop-ethyl", "Quizalofop-P-tefuryl",
    "Isocycloseram", "Broflanilide", "Clofentezine", "Isotianil", "Validamycin", "Cyclopyranil",
]

def fetch_html(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AgriMRL-MarketMaster/1.0 (+https://agrimrl.onrender.com)"},
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8", errors="replace")

def crawl_kr_pesticides():
    found = {}
    for page in range(1, KR_PAGES + 1):
        html = fetch_html(KR_SOURCE.format(page=page))
        soup = BeautifulSoup(html, "html.parser")
        table_rows = soup.select("table tbody tr") or soup.select("table tr")
        before = len(found)
        for tr in table_rows:
            cells = [re.sub(r"\s+", " ", x.get_text(" ", strip=True)) for x in tr.find_all(["td", "th"])]
            if len(cells) < 3:
                continue
            # The current MFDS page exposes No. / Korean name / English name.
            en = cells[2].strip()
            if not en or en.lower() in {"pesticide english name", "농약 영문명"}:
                continue
            if re.fullmatch(r"[0-9.,\-]+", en):
                continue
            found[en.lower()] = en
        print(f"[KR-MASTER] page={page} found={len(found)} (+{len(found)-before})")
    return sorted(found.values(), key=str.casefold)

def sync_market_masters():
    # Crawl external sources before opening the DB connection so a slow
    # public site cannot leave the PostgreSQL SSL session idle for minutes.
    kr_names = crawl_kr_pesticides()
    conn = get_db_connection()
    stats = {}

    def reconnect():
        nonlocal conn
        try:
            conn.close()
        except Exception:
            pass
        conn = get_db_connection()

    try:
        try:
            kr_doc = get_or_create_document(
            conn=conn,
            market_code="KR",
            document_number=f"MFDS pesticide master snapshot {date.today().isoformat()}",
            title="Korea MFDS pesticide master list - MRLs in Pesticide",
            effective_date=date.today().isoformat(),
            source_url=KR_BASE,
            ai_summary_vi="Danh sách hoạt chất/thuốc BVTV của MFDS dùng làm master list; MRL cụ thể được lấy riêng từ bảng MRL.",
        )
        except Exception as exc:
            print(f"[KR-MASTER] DB reconnect after snapshot document error: {exc}")
            reconnect()
            kr_doc = get_or_create_document(
                conn=conn,
                market_code="KR",
                document_number=f"MFDS pesticide master snapshot {date.today().isoformat()}",
                title="Korea MFDS pesticide master list - MRLs in Pesticide",
                effective_date=date.today().isoformat(),
                source_url=KR_BASE,
                ai_summary_vi="Danh sách hoạt chất/thuốc BVTV của MFDS dùng làm master list; MRL cụ thể được lấy riêng từ bảng MRL.",
            )

        kr_created = 0
        for idx, name in enumerate(kr_names, start=1):
            before = conn.cursor()
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            before.execute("SELECT 1 FROM active_ingredients WHERE slug = %s LIMIT 1", (slug,))
            exists = before.fetchone()
            before.close()
            try:
                get_or_create_ingredient(conn, name)
            except Exception as exc:
                print(f"[KR-MASTER] reconnect on ingredient {idx}: {exc}")
                reconnect()
                get_or_create_ingredient(conn, name)
            if not exists:
                kr_created += 1
            if idx % 200 == 0:
                conn.commit()


        jp_doc = get_or_create_document(
            conn=conn,
            market_code="JP",
            document_number=f"JFCRF 2026 revision master {date.today().isoformat()}",
            title="Japan JFCRF 2026 pesticide MRL revision master list",
            effective_date=date.today().isoformat(),
            source_url="https://www.ffcr.or.jp/en/zanryu/",
            ai_summary_vi="Hoạt chất xuất hiện trong các thông báo sửa đổi/thiết lập MRL chính thức của JFCRF năm 2026.",
        )
        jp_created = 0
        for idx, name in enumerate(JP_2026_SUBSTANCES, start=1):
            before = conn.cursor()
            slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
            before.execute("SELECT 1 FROM active_ingredients WHERE slug = %s LIMIT 1", (slug,))
            exists = before.fetchone()
            before.close()
            get_or_create_ingredient(conn, name)
            if not exists:
                jp_created += 1
            if idx % 50 == 0:
                conn.commit()

        conn.commit()
        stats = {"KR_master_found": len(kr_names), "KR_created": kr_created, "JP_revision_master_created": jp_created}
        print(f"=== Market master sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_market_masters()
