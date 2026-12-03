"""Audit v3: final per-row verdict with source tiers and explicit reasons."""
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


def norm(s):
    s = (s or "").replace("\u3000", " ")
    s = s.replace("（", "(").replace("）", ")")
    return re.sub(r"\s+", "", s).lower()


UNIT_SUFFIX = ["股份有限公司", "有限责任公司", "有限公司", "集团有限公司", "研究院", "研究所",
               "大学", "学院", "中心", "集团", "公司", "实验室"]


def unit_parts(unit):
    out = []
    for p in (re.split(r"[、,，/;；]", unit or "")):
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
JQ_RE = re.compile(r"((?:19|20)\d{2})年[^。；]{0,14}?(?:国家杰出青年|杰出青年|杰青|青年科学基金)")
CJ_RE = re.compile(r"((?:19|20)\d{2})年[^。；]{0,14}?(?:长江学者|特聘教授)")
QR_RE = re.compile(r"((?:19|20)\d{2})年[^。；]{0,18}?(?:千人计划|海外高层次人才引进)")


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


def num(v):
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None


def all_years(v):
    return [int(x) for x in re.findall(r"(?:19|20)\d{2}", str(v or ""))]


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
    readable = (p_ok and p_t in "AB") or (s_ok and s_t in "AB")
    named_by_authority = (p_ok and np_ and p_t in "AB") or (s_ok and ns and s_t in "AB")

    win = near(both, name)
    b_src = birth_of(win) or (birth_of(both) if np_ or ns else None)

    unit_hit = None
    for full, core in unit_parts(r.get("unit")):
        if norm(full) and norm(full) in norm(both):
            unit_hit = full
            break
        if len(core) >= 6 and norm(core) in norm(both):
            unit_hit = full
            break

    # --- birth contradiction
    b_num = num(r.get("birth"))
    if b_num and b_src and b_num != b_src:
        hard.append(f"出生年不一致：表{b_num}／源{b_src}")
    # --- age self-consistency
    a_num = num(r.get("age"))
    if a_num and b_num and abs(a_num - (CUR_YEAR - b_num)) > 1:
        hard.append(f"年龄与出生年不自洽：{a_num}岁／{b_num}年生")
    # --- year contradiction (strict project phrasing only)
    y_num = num(r.get("year"))
    rx = JQ_RE if "杰青" in sheet or "杰出青年" in title or "青年科学基金" in title else (
        CJ_RE if "长江" in title else QR_RE)
    if y_num and win:
        my = [int(x) for x in rx.findall(win)]
        if my and y_num not in my and len(my) >= 1 and all(abs(y - y_num) > 1 for y in my):
            weak.append(f"所附页面提到的年份{my[:3]}与表{y_num}不一致（需人工确认是否同一事由）")
    # --- academy roster
    if sheet == "材料领域院士":
        divs = [d.strip() for d in re.findall(r"(?:中国科学院院士|中国工程院院士) · ([^/]+)", title)]
        if "中国科学院院士" in title:
            got = [d for d, u in cas_names.get(name, [])]
            if name not in cas_names:
                hard.append("中国科学院正式名单中无此人")
            for d in divs:
                if d in CAS_DIV and d not in got:
                    hard.append(f"中科院学部不符：表{d}／名单{got}")
        if "中国工程院院士" in title:
            got = cae_names.get(name, [])
            if not got:
                hard.append("中国工程院正式名单中无此人")
            for d in divs:
                if d not in CAS_DIV and d not in got:
                    hard.append(f"工程院学部不符：表{d}／名单{got}")

    if "待复核" in title or "存疑" in (r.get("note") or "") or "存疑" in title:
        weak.append("称号/备注自带“待复核/存疑”标记")
    if not (np_ or ns):
        if p_ok or s_ok:
            hard.append("所附页面未出现该姓名")
        else:
            weak.append("来源链接无法读取，姓名无从核验")
    elif not named_by_authority:
        weak.append("无权威（政府/院所/高校）来源指名")
    if unit_hit is None:
        weak.append("来源未载该单位")
    if not (p_ok or s_ok):
        weak.append("主、补来源均无法读取")
    elif not readable:
        weak.append("有效来源仅为二手聚合页")

    # source quality note
    if p_t == "C" and s_t == "C":
        weak.append("主、补来源均为二手聚合页")

    if hard:
        verdict = "存在问题"
        kind = "事实冲突"
    elif any("二手聚合页" in w for w in weak):
        verdict = "存在问题"
        kind = "来源不可核验"
    elif not named_by_authority:
        verdict = "存在问题"
        kind = "证据不足"
    elif weak:
        verdict = "待补证"
        kind = "部分字段未印证"
    else:
        verdict = "完全可信"
        kind = ""

    results.append({
        "工作表": sheet, "行号": r["row"], "姓名": name,
        "年龄": r.get("age"), "出生年": r.get("birth"), "入选年": r.get("year"),
        "单位": r.get("unit"), "研究领域": r.get("field"), "正式称号或学部": title,
        "原核验状态": r.get("status"), "备注": r.get("note"),
        "主来源": p_url, "主来源等级": p_t, "主来源可读": p_ok,
        "补充来源": s_url, "补充来源等级": s_t, "补充来源可读": s_ok,
        "姓名见于主来源": np_, "姓名见于补充来源": ns,
        "源载出生年": b_src, "源载单位": unit_hit,
        "判定": verdict, "问题类型": kind,
        "冲突项": "；".join(hard), "待核项": "；".join(dict.fromkeys(weak)),
    })

json.dump(results, open(os.path.join(BASE, "audit_final.json"), "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

print(f"{'sheet':<8}{'total':>6}{'可信':>6}{'待补证':>7}{'问题':>6}")
for sheet in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    sub = [x for x in results if x["工作表"] == sheet]
    c = Counter(x["判定"] for x in sub)
    print(f"{sheet:<8}{len(sub):>6}{c['完全可信']:>6}{c['待补证']:>7}{c['存在问题']:>6}")
    print("   kinds:", Counter(x["问题类型"] for x in sub if x["判定"] == "存在问题").most_common())
    print("   weak:", Counter(w.split("：")[0] for x in sub for w in x["待核项"].split("；") if w).most_common(6))
tot = Counter(x["判定"] for x in results)
print("TOTAL", dict(tot))
