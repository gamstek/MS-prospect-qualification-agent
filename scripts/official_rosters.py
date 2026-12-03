"""Fetch authoritative academy rosters (CAS 6 divisions, CAE all-members) and
compare with the 材料领域院士 sheet.
"""
import json, re, ssl, os
import urllib.request
from lxml import html as LH

BASE = r"E:\材料科学项目\audit"
ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0"}

CAS_DIV = {
    "sxwl": "数学物理学部", "hxb": "化学部", "smkx": "生命科学和医学学部",
    "dxb": "地学部", "xxjs": "信息技术科学部", "jskx": "技术科学部",
}

def get(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        return r.read().decode("utf-8", "ignore")

def text_of(d):
    doc = LH.fromstring(d)
    for bad in doc.xpath("//script|//style"):
        bad.getparent().remove(bad)
    return doc, re.sub(r"[ \t\r]+", " ", doc.text_content())

cas = {}  # name -> list of (division, detail_url)
for code, div in CAS_DIV.items():
    url = f"https://casad.cas.cn/ysxx2022/ysmd/{code}/"
    d = get(url)
    doc, _ = text_of(d)
    n = 0
    for a in doc.xpath("//a"):
        name = " ".join(a.text_content().split())
        href = a.get("href") or ""
        if re.search(r"/t20\d{6}_\d+\.s?html", href) and 2 <= len(name) <= 5:
            cas.setdefault(name, []).append((div, href))
            n += 1
    print(div, n, flush=True)

cae = {}  # name -> division
d = get("https://www.cae.cn/cae/html/main/col48/column_48_1.html")
doc, t = text_of(d)
body = t
# section headers like 一、机械与运载工程学部(136人)
parts = re.split(r"([一二三四五六七八九十]+、[^（(]{2,30}学部)\s*[（(](\d+)人[）)]", body)
cur = None
cae_div = {}
for i in range(1, len(parts), 3):
    cur = parts[i].split("、", 1)[1].strip()
    seg = parts[i + 2]
    # stop at next section marker
    seg = re.split(r"[一二三四五六七八九十]+、", seg)[0]
    names = []
    for x in re.split(r"[\s\u3000]+", seg):
        x = re.sub(r"[（(](女|男)[）)]", "", x).strip()
        if 2 <= len(x) <= 5 and re.fullmatch(r"[\u4e00-\u9fa5·]+", x):
            names.append(x)
    for nm in names:
        cae_div.setdefault(nm, []).append(cur)
    print(cur, len(names), flush=True)

json.dump({"cas": cas, "cae": cae_div}, open(os.path.join(BASE, "official_rosters.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)
print("CAS names", len(cas), "CAE names", len(cae_div))
