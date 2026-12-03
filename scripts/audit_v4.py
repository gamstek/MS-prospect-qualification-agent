"""Audit v4: high-precision error detection + coverage grading."""
import hashlib
import json
import os
import re
import urllib.parse as up
from collections import Counter, defaultdict

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
CUR_YEAR = 2026

rows = json.load(open(os.path.join(BASE, "roster_rows.json"), encoding="utf-8"))
off = json.load(open(os.path.join(BASE, "official_rosters.json"), encoding="utf-8"))
cas_names, cae_names = off["cas"], off["cae"]
CAS_DIV = {"数学物理学部", "化学部", "生命科学和医学学部", "地学部", "信息技术科学部", "技术科学部"}

A_DOM = ("gov.cn", "cas.cn", "cae.cn", "nsfc.cn", "moe.gov.cn")
B_DOM = ("edu.cn", "sciencenet.cn", "chemsoc.org.cn", "ckcest.cn")
C_DOM = ("wikipedia.org", "letpub.com.cn", "kknews.cc", "contmusic.com", "huaxuejia.cn",
         "youzy.cn", "eol.cn", "xincailiao.com", "cloud.tencent.com", "chinatoday.com.cn",
         "googlegroups.com", "baike.com", "sohu.com", "163.com", "qq.com", "sina.com.cn",
         "cnki.net", "wanfangdata.com.cn")


def key_of(url):
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:20]


def load(url):
    if not url:
        return "", {}
    k = key_of(url)
    tp, mp = os.path.join(CACHE, k + ".txt"), os.path.join(CACHE, k + ".json")
    text = open(tp, encoding="utf-8").read() if os.path.exists(tp) else ""
    meta = json.load(open(mp, encoding="utf-8")) if os.path.exists(mp) else {}
    return text, meta


def tier(url):
    if not url:
        return "-"
    host = up.urlsplit(url).netloc.lower()
    for d in A_DOM:
        if d in host:
            return "A"
    for d in B_DOM:
        if d in host:
            return "B"
    for d in C_DOM:
        if d in host:
            return "C"
    return "B"


GENERIC = ("kd.nsfc.cn", "letpub.com.cn", "contmusic.com", "wikipedia.org")


def is_generic(url):
    if not url:
        return False
    sp = up.urlsplit(url)
    if any(g in sp.netloc for g in GENERIC):
        return True
    if sp.path in ("", "/") or sp.path.endswith("/index.html"):
        return True
    return False


def norm(s):
    s = (s or "").replace("\u3000", " ")
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", s).lower()


UNIT_SUFFIX = ["股份有限公司", "有限责任公司", "有限公司", "集团有限公司", "研究院", "研究所",
               "大学", "学院", "中心", "集团", "公司", "实验室"]


def unit_parts(unit):
    out = []
    for p in re.split(r"[、,，/;；]", unit or ""):
        p = p.strip()
        if not p:
            continue
        core = p
        for suf in UNIT_SUFFIX:
            if core.endswith(suf) and len(core) - len(suf) >= 4:
                core = core[: -len(suf)]
                break
        out.append((p, core))
    return out


BIRTH_RE = [
    re.compile(r"(1[89]\d{2})年(?:\d{1,2}月(?:\d{1,2}日)?)?(?:出生|生于|生[，,。；;])"),
    re.compile(r"出生(?:于|年月|日期)?[：:]?\s*(1[89]\d{2})年"),
    re.compile(r"(1[89]\d{2})年生人"),
]


def near(text, name, w=900):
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


def birth_close(text, name):
    """Birth year appearing closest after a mention of name (same paragraph)."""
    best = None
    start = 0
    while True:
        i = text.find(name, start)
        if i < 0:
            break
        seg = text[i + len(name): i + len(name) + 400]
        for rx in BIRTH_RE:
            m = rx.search(seg)
            if m:
                if best is None or m.start() < best[0]:
                    best = (m.start(), int(m.group(1)))
        start = i + len(name)
    return best[1] if best else None


def num(v):
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def all_years(v):
    return [int(x) for x in re.findall(r"(?:19|20)\d{2}", str(v or ""))]


# cross-sheet consistency
by_name = defaultdict(list)
for r in rows:
    by_name[r["name"]].append(r)

conflicts = defaultdict(list)
for nm, rs in by_name.items():
    if len(rs) < 2:
        continue
    b = {x["birth"] for x in rs if x.get("birth")}
    if len(b) > 1:
        conflicts[nm].append(f"跨表出生年不一致：{sorted(b)}")
    u = {x["unit"] for x in rs if x.get("unit")}
    if len(u) > 1 and not any(x.get("note") for x in rs):
        conflicts[nm].append(f"跨表单位不一致：{sorted(u)}")

# duplicate names within one sheet
dup_flag = {}
_dup = defaultdict(Counter)
for r in rows:
    _dup[r["sheet"]][r["name"]] += 1
for sheet_name, c in _dup.items():
    for nm, n in c.items():
        if n > 1:
            dup_flag[(sheet_name, nm)] = n

results = []
for r in rows:
    name, sheet, title = r["name"], r["sheet"], r.get("title") or ""
    p_url, s_url = r.get("p_label_url"), r.get("s_label_url")
    p_text, p_meta = load(p_url)
    s_text, s_meta = load(s_url)
    both = p_text + "\n" + s_text
    p_t, s_t = tier(p_url), tier(s_url)
    p_ok = p_meta.get("status") == 200 and len(p_text) > 150
    s_ok = s_meta.get("status") == 200 and len(s_text) > 150

    hard, weak = [], []
    np_, ns = name in p_text, name in s_text
    named_authority = (p_ok and np_ and p_t in "AB") or (s_ok and ns and s_t in "AB")
    win = near(both, name)

    b_src = None
    for txt, t_ in ((p_text, p_t), (s_text, s_t)):
        if name in txt:
            v = birth_close(txt, name)
            if v:
                b_src = v if t_ in "AB" else (b_src or v)
                if t_ in "AB":
                    break
    b_num = num(r.get("birth"))
    a_num = num(r.get("age"))

    # 1) academy membership / division
    if sheet == "材料领域院士":
        divs = [d.strip() for d in re.findall(r"(?:中国科学院院士|中国工程院院士) · ([^/]+)", title)]
        if "中国科学院院士" in title:
            got = [d for d, u in cas_names.get(name, [])]
            if name not in cas_names:
                hard.append("中国科学院正式名单无此人")
            for d in divs:
                if d in CAS_DIV and d not in got:
                    hard.append(f"中科院学部不符（表：{d}／正式名单：{got}）")
        if "中国工程院院士" in title:
            got = cae_names.get(name, [])
            if not got:
                hard.append("中国工程院正式名单无此人")
            for d in divs:
                if d not in CAS_DIV and d not in got:
                    hard.append(f"工程院学部不符（表：{d}／正式名单：{got}）")

    # 2) birth year contradiction (only from a page that names the person)
    if b_num and b_src and b_num != b_src:
        hard.append(f"出生年不一致（表：{b_num}／来源：{b_src}）")
    # 3) age arithmetic
    if a_num and b_num and abs(a_num - (CUR_YEAR - b_num)) > 1:
        hard.append(f"年龄与出生年不自洽（{a_num}岁／{b_num}年生）")
    # 4) title self-contradiction
    if "待复核" in title:
        hard.append("称号字段仍含“待复核”字样")
    # 4b) structurally impossible title given birth year
    if b_num and sheet == "大杰青" and b_num <= 1948:
        hard.append(f"按出生年（{b_num}）不具备杰青申报年龄条件（1994 年启动时已超 45 岁）")
    if b_num and sheet == "大长江" and b_num <= 1941:
        hard.append(f"按出生年（{b_num}）不具备特聘教授申报年龄条件（项目启动时已远超上限）")
    # 4c) duplicate names within the same sheet
    if dup_flag.get((sheet, name)):
        hard.append(f"同表同名 {dup_flag[(sheet, name)]} 条，需确认是否同一人被重复收录")
    # 5) cross-sheet conflicts
    for c in conflicts.get(name, []):
        hard.append(c)

    # coverage weaknesses
    if not (p_ok or s_ok):
        if is_generic(p_url) or is_generic(s_url):
            weak.append("所附链接为检索入口或共享文件，无法直接读取")
        else:
            weak.append("所附链接全部无法打开")
    if not (np_ or ns) and (p_ok or s_ok):
        weak.append("所附页面未见本人姓名")
    if is_generic(p_url) and is_generic(s_url):
        weak.append("仅提供检索入口/共享文件，非本人专属来源")
    if not named_authority:
        weak.append("无政府、院所或高校来源指名")
    # program + year evidence from an authoritative source
    prog_kw = []
    if sheet == "大杰青":
        prog_kw = ["国家杰出青年", "杰出青年科学基金", "杰青", "青年科学基金"]
    elif sheet == "大长江":
        prog_kw = ["长江学者", "特聘教授"]
    elif sheet == "大千人":
        prog_kw = ["千人计划", "海外高层次人才引进"]
    ev_src = None
    if prog_kw:
        for txt, t_ in ((p_text, p_t), (s_text, s_t)):
            if t_ not in "AB" or not txt:
                continue
            if name in txt and any(k in txt for k in prog_kw):
                ev_src = txt
                break
        if ev_src is None:
            weak.append("权威来源未印证该称号")
        else:
            y = num(r.get("year"))
            yrs = all_years(r.get("year"))
            if y and not any(str(x) in ev_src for x in yrs):
                weak.append("权威来源未见对应年度")
    unit_hit = None
    for full, core in unit_parts(r.get("unit")):
        if norm(full) and norm(full) in norm(both):
            unit_hit = full
            break
        if len(core) >= 6 and norm(core) in norm(both):
            unit_hit = full
            break
    if unit_hit is None:
        weak.append("来源未出现所列单位")
    if sheet != "材料领域院士" and not b_num:
        weak.append("未收录年龄/出生年")
    if sheet != "材料领域院士" and not num(r.get("year")):
        weak.append("未收录入选年度")

    SERIOUS = ("所附链接为检索入口", "所附链接全部无法打开", "所附页面未见本人姓名",
               "仅提供检索入口", "无政府、院所或高校来源指名",
               "权威来源未印证该称号", "权威来源未见对应年度")
    if hard:
        verdict, kind = "存在问题", "事实或结构冲突"
    elif any(any(s in w for s in SERIOUS) for w in weak):
        verdict, kind = "存在问题", "证据链不足"
    elif weak:
        verdict, kind = "待补证", "字段待补"
    else:
        verdict, kind = "完全可信", ""

    results.append({
        "工作表": sheet, "行号": r["row"], "姓名": name,
        "年龄": r.get("age"), "出生年": r.get("birth"), "入选年": r.get("year"),
        "单位": r.get("unit"), "研究领域": r.get("field"), "正式称号或学部": title,
        "单位口径": r.get("unit_basis"), "原表核验状态": r.get("status"), "备注": r.get("note"),
        "主来源": p_url, "主来源等级": p_t, "主来源可读": p_ok,
        "补充来源": s_url, "补充来源等级": s_t, "补充来源可读": s_ok,
        "姓名见于主来源": np_, "姓名见于补充来源": ns,
        "来源所载出生年": b_src, "来源所载单位": unit_hit,
        "判定": verdict, "问题类型": kind,
        "冲突项": "；".join(dict.fromkeys(hard)),
        "待核项": "；".join(dict.fromkeys(weak)),
    })

json.dump(results, open(os.path.join(BASE, "audit_final.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

for sheet in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    sub = [x for x in results if x["工作表"] == sheet]
    c = Counter(x["判定"] for x in sub)
    print(f"{sheet:<8}{len(sub):>6}  可信 {c['完全可信']:>4}  待补证 {c['待补证']:>4}  问题 {c['存在问题']:>4}")
    print("     问题类型:", Counter(x["问题类型"] for x in sub if x["判定"] == "存在问题").most_common())
print("TOTAL", dict(Counter(x["判定"] for x in results)))
print("\n冲突明细:")
for x in results:
    if x["冲突项"]:
        print(f"  {x['工作表']} R{x['行号']} {x['姓名']}: {x['冲突项']}")
