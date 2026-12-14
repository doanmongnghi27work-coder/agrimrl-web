import os
import urllib.request
from datetime import datetime

from db_helper import get_db_connection, get_or_create_document

SOURCE_URL = os.environ.get(
    "VN_MRL_SOURCE_URL",
    "https://congbao.chinhphu.vn/tai-ve-van-ban-so-50-2016-tt-byt-22705-17020?format=pdf#page=1"
)

def sync_vn_regulation():
    print(f"=== VN MRL source registration started at {datetime.utcnow().isoformat()}Z ===")
    req=urllib.request.Request(SOURCE_URL,headers={"User-Agent":"AgriMRL-VN-Sync/1.0"})
    with urllib.request.urlopen(req,timeout=60) as resp:
        resp.read(64)
    conn=get_db_connection()
    try:
        get_or_create_document(
            conn=conn,
            market_code="VN",
            document_number="50/2016/TT-BYT",
            title="Thong tu 50/2016/TT-BYT - Gioi han toi da du luong thuoc bao ve thuc vat trong thuc pham",
            effective_date="2017-07-01",
            source_url=SOURCE_URL,
            ai_summary_vi="Van ban MRL nen cua Viet Nam; can doi chieu phien ban sua doi/bo sung neu co truoc khi thay the cac ban ghi MRL hien tai.",
        )
        conn.commit()
        print("[VN] Official regulation source registered.")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_vn_regulation()
