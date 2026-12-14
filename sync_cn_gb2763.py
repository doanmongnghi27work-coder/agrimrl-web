import io
import re
import urllib.request
from datetime import date, datetime

from pypdf import PdfReader

from db_helper import get_db_connection, get_commodity_map, get_or_create_document, get_or_create_ingredient, upsert_mrl_record

SOURCE_URL = "https://www.aqsc.agri.cn/zlbz/bzgg/202602/P020260225608246362644.pdf"
DOC_NUMBER = "GB 2763-2026"

TARGETS = {
    "Mango": ["杧果", "芒果"],
    "Dragon fruit": ["火龙果"],
    "Pineapple": ["菠萝"],
    "Banana": ["香蕉"],
    "Edamame": ["菜用大豆"],
    "Baby corn": ["玉米笋"],
    "Lime": ["青柠"],
    "Passion fruit": ["百香果", "西番莲"],
}

CATEGORY_WORDS = set("谷物 油料和油脂 蔬菜 水果 干制水果 坚果 糖料 饮料类 调味料 药用植物 食用菌 哺乳动物肉类(海洋哺乳动物除外) 哺乳动物内脏(海洋哺乳动物除外) 禽肉类 禽类内脏 蛋类 生乳 水产类".split())

def fetch_pdf():
    req = urllib.request.Request(SOURCE_URL, headers={"User-Agent": "AgriMRL-CN-Sync/1.0"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        return resp.read()

def fullwidth_to_ascii(s):
    trans = str.maketrans("０１２３４５６７８９．－", "0123456789.-")
    return s.translate(trans)

def parse_nums(s):
    s = fullwidth_to_ascii(s).replace("∗", "*")
    tokens = re.findall(r"(?:(?:\d+\.\d+)|(?:\d+)|(?:\.\d+))(?:\*?)", s)
    vals=[]
    for t in tokens:
        try:
            vals.append((float(t.rstrip("*")), "*" in t))
        except ValueError:
            pass
    return vals

def sectionize(text):
    lines = [re.sub(r"\s+", " ", x).strip() for x in text.splitlines() if x.strip()]
    sections=[]
    cur=None
    for line in lines:
        m = re.match(r"^４?\.?\s*(\d{1,3})\s+.+?\(([A-Za-z][A-Za-z0-9+_-]+)\)", line)
        if m:
            if cur: sections.append(cur)
            cur={"number":m.group(1),"heading":line,"lines":[]}
        elif cur:
            cur["lines"].append(line)
    if cur: sections.append(cur)
    return sections

def parse_target_from_segment(segment, target):
    if "最大残留限量,mg/kg" not in segment:
        return None
    left,right=segment.split("最大残留限量,mg/kg",1)
    left=left.replace("食品类别/名称"," ")
    right=right.replace("---"," ")
    names=re.split(r"\s+", left.strip())
    vals=parse_nums(right)
    names=[n for n in names if n and n not in CATEGORY_WORDS]
    for idx,name in enumerate(names):
        if any(alias == name for alias in TARGETS[target]):
            if idx < len(vals):
                return vals[idx]
    return None

def parse_section(section, target):
    relevant=[]
    joined=" ".join(section["lines"])
    if not any(alias in joined for alias in TARGETS[target]):
        return None
    for piece in re.split(r"(?=食品类别/名称)", joined):
        val=parse_target_from_segment(piece, target)
        if val is not None:
            return val
    return None

def sync_cn_gb2763():
    print(f"=== CN GB 2763-2026 Sync started at {datetime.utcnow().isoformat()}Z ===")
    raw=fetch_pdf()
    reader=PdfReader(io.BytesIO(raw))
    text="\n".join(page.extract_text() or "" for page in reader.pages)
    sections=sectionize(text)
    print(f"[CN-GB2763] Parsed sections: {len(sections)}")

    conn=get_db_connection()
    ing_cache={}
    snapshot=date(2026,3,1).isoformat()
    stats={"sections":len(sections),"matched":0,"updated":0,"unchanged":0,"skipped":0}

    try:
        comm_map=get_commodity_map(conn)
        doc_id=get_or_create_document(
            conn=conn, market_code="CN", document_number=DOC_NUMBER,
            title="GB 2763-2026 National food safety standard - Maximum residue limits for pesticides in food",
            effective_date=snapshot, source_url=SOURCE_URL,
            ai_summary_vi="Tieu chuan quoc gia Trung Quoc GB 2763-2026, ap dung tu 01/03/2026.",
        )

        for sec in sections:
            for target in TARGETS:
                if target not in comm_map:
                    continue
                parsed=parse_section(sec,target)
                if parsed is None:
                    continue
                stats["matched"] += 1
                ing_match=re.search(r"\(([A-Za-z][A-Za-z0-9+_-]+)\)", sec["heading"])
                if not ing_match:
                    stats["skipped"] += 1
                    continue
                ingredient_name=ing_match.group(1)
                ing_id=get_or_create_ingredient(conn, ingredient_name, ing_cache=ing_cache)
                val,is_temp=parsed
                res=upsert_mrl_record(
                    conn=conn, ingredient_id=ing_id, commodity_id=comm_map[target]["commodity_id"],
                    market_code="CN", mrl_value=val, is_lod=False, is_default_mrl=False,
                    status="active", valid_from=snapshot, document_id=doc_id,
                    residue_definition=ingredient_name,
                    footnotes=f"GB 2763-2026; section={sec['heading']}; temporary_limit={is_temp}",
                )
                if res=="updated": stats["updated"]+=1
                elif res=="unchanged": stats["unchanged"]+=1
            if stats["matched"] % 100 == 0:
                conn.commit()
        conn.commit()
        print(f"=== CN GB2763 Sync finished: {stats} ===")
    finally:
        conn.close()

if __name__ == "__main__":
    sync_cn_gb2763()
