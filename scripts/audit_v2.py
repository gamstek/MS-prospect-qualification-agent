"""Full audit: per-row evidence grading, source tiers, verdicts."""
import hashlib
import json
import os
import re
import urllib.parse as up
from collections import Counter

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
CUR_YEAR = 2026

rows = json.load(open(os.path.join(BASE, "roster_rows.json"), encoding="utf-8"))
off = json.load(open(os.path.join(BASE, "official_rosters.json"), encoding="utf-8"))
cas_names, cae_names = off["cas"], off["cae"]
CAS_DIV = {"数学物理学部", "化学部", "生命科学和医学学部", "地学部", "信息技术科学部", "技术科学部"}

A_DOM = ("gov.cn", "cas.cn", "cae.cn", "nsfc.cn", "moe.gov.cn", "cae.org.cn")
B_DOM = ("edu.cn", "sciencenet.cn", "chemsoc.org.cn", "ckcest.cn", "casad.cas.cn",
         "sioc.ac.cn", "cas.cn")
C_DOM = ("wikipedia.org", "letpub.com.cn", "kknews.cc", "contmusic.com", "huaxuejia.cn",
         "youzy.cn", "eol.cn", "xincailiao.com", "cloud.tencent.com", "chinatoday.com.cn",
         "googlegroups.com", "baike.com", "sohu.com", "163.com", "qq.com", "sina.com.cn")


def key_of(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]


def load(url):
    if not url:
        return "", {}
    k = key_of(url)
    tp = os.path.join(CACHE, k + ".txt")
    mp = os.path.join(CACHE, k + ".json")
    text = open(tp, encoding="utf-8").read() if os.path.exists(tp) else ""
    meta = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {}
    return text, meta


def tier(url):
    if not url:
        return "none"
    host = up.urlsplit(url).netloc.lower()
    if any(host.endswith(d) or d in host for d in A_DOM):
        return "A"
    if any(host.endswith(d) or d in host for d in B_DOM):
        return "B"
    if any(d in host for d in C_DOM):
        return "C"
    return "B"


def norm(s):
    s = (s or "").replace("\u3000", " ")
    s = re.sub(r"[（(]", "(", s)
    s = re.sub(r"[）)]", ")", s)
    return re.sub(r"\s+", "", s).lower()


UNIT_SUFFIX = ["股份有限公司", "有限责任公司", "有限公司", "集团有限公司", "研究院", "研究所", "大学", "学院", "中心", "集团", "公司"]


def unit_parts(unit):
    parts = [p.strip() for p in re.split(r"[、,，/;；]", unit or "") if p.strip()]
    out = []
    for p in parts:
        core = p
        for suf in UNIT_SUFFIX:
            if core.endswith(suf) and len(core) - len(suf) >= 4:
                core = core[: -len(suf)]
                break
        out.append((p, core))
    return out


BIRTH_RE = [re.compile(r"(1[89]\d{2})年(?:\d{1,2}月)?(?:出生|生[，,。])"),
            re.compile(r"出生(?:于|年月[：:]?|日期[：:]?)?\s*(1[89]\d{2})年")]
ELECT_RE = re.compile(r"((?:19|20)\d{2})年(?:度)?(?:当选|入选|获评|获批|增选|受聘|聘任|评为)")


def near(text, name, w=800):
    out, i = [], 0
    while True:
        j = text.find(name, i)
        if j < 0:
            break
        out.append(text[max(0, j - w): j + w])
        i = j + len(name)
        if len(out) >= 8:
            break
    return "\n".join(out)


def birth_of(t):
    for rx in BIRTH_RE:
        m = rx.search(t)
        if m:
            return int(m.group(1))
    return None


def num(v):
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def elec_years(t):
    return sorted({int(x) for x in ELECT_RE.findall(t)})


results = []
for r in rows:
    name = r["name"]
    p_url, s_url = r.get("p_label_url"), r.get("s_label_url")
    p_text, p_meta = load(p_url)
    s_text, s_meta = load(s_url)
    both = p_text + "\n" + s_text

    p_t, s_t = tier(p_url), tier(s_url)
    p_ok = p_meta.get("status") == 200 and len(p_text) > 150
    s_ok = s_meta.get("status") == 200 and len(s_text) > 150

    hard, weak, gaps = [], [], []

    # name evidence
    np_ = name in p_text
    ns = name in s_text

    # birth
    b_src = birth_of(near(both, name) or both)
    # unit
    unit_hit = None
    for full, core in unit_parts(r.get("unit")):
        if norm(full) and norm(full) in norm(both):
            unit_hit = full; break
        if len(core) >= 6 and norm(core) in norm(both):
            unit_hit = full; break
    # year
    years = elec_years(both)
    year_hit = r.get("year")
    wyrs = elec_years(near(both, name))

    # ---- contradictions
    a_num, b_num, y_num = num(r.get("age")), num(r.get("birth")), num(r.get("year"))
    all_years = [int(x) for x in re.findall(r"(?:19|20)\d{2}", str(r.get("year") or ""))]
    if b_num and b_src and b_num != b_src:
        hard.append(f"出生年表{b_num}≠源{b_src}")
    if y_num and wyrs and all(y not in wyrs for y in all_years):
        hard.append(f"入选年表{r['year']}≠源{wyrs[:3]}")
    if a_num and b_num:
        calc = CUR_YEAR - b_num
        if abs(a_num - calc) > 1:
            hard.append(f"年龄{a_num}与出生年{b_num}不自洽")

    # ---- academy roster check
    title = r.get("title") or ""
    if r["sheet"] == "材料领域院士":
        divs = [d.strip() for d in re.findall(r"(?:中国科学院院士|中国工程院院士) · ([^/]+)", title)]
        if "中国科学院院士" in title:
            got = [d for d, u in cas_names.get(name, [])]
            if name not in cas_names:
                hard.append("中科院正式名单无此人")
            for d in divs:
                if d in CAS_DIV and d not in got:
                    hard.append(f"中科院学部不符(表{d}/名{got})")
        if "中国工程院院士" in title:
            got = cae_names.get(name, [])
            if not got:
                hard.append("工程院正式名单无此人")
            for d in divs:
                if d not in CAS_DIV and d not in got:
                    hard.append(f"工程院学部不符(表{d}/名{got})")

    # title-string sanity
    if "待复核" in title or "存疑" in title:
        weak.append("称号字段含待复核/存疑字样")

    # ---- evidence strength
    good_name_src = (p_ok and np_ and p_t in "AB") or (s_ok and ns and s_t in "AB")
    if not (np_ or ns):
        hard.append("来源页面未出现该姓名")
    elif not good_name_src:
        weak.append("无权威来源指名")
    if unit_hit is None:
        weak.append("来源未载单位")
    if not (p_ok or s_ok):
        weak.append("来源链接无法访问")

    results.append({
        "sheet": r["sheet"], "row": r["row"], "name": name,
        "age": r.get("age"), "birth": r.get("birth"), "year": r.get("year"),
        "unit": r.get("unit"), "field": r.get("field"), "title": title,
        "note": r.get("note"), "status": r.get("status"),
        "p_label": r.get("p_label"), "p_url": p_url, "p_tier": p_t, "p_ok": p_ok,
        "s_label": r.get("s_label"), "s_url": s_url, "s_tier": s_t, "s_ok": s_ok,
        "name_in_p": np_, "name_in_s": ns,
        "birth_src": b_src, "year_src": years[:8], "unit_src": unit_hit,
        "hard": hard, "weak": weak, "gaps": gaps,
    })

json.dump(results, open(os.path.join(BASE, "audit_v2.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

for sheet in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    sub = [x for x in results if x["sheet"] == sheet]
    h = [x for x in sub if x["hard"]]
    w = [x for x in sub if x["weak"] and not x["hard"]]
    n = [x for x in sub if not x["hard"] and not x["weak"]]
    print(f"{sheet}: total {len(sub)}  hard {len(h)}  weak {len(w)}  clean {len(n)}")
    print("   hard:", Counter(x["hard"][0].split("(")[0].split("表")[0] for x in h).most_common(8))
    print("   weak:", Counter(x["weak"][0] for x in w).most_common(8))
