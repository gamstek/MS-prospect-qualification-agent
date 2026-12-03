"""Rule engine: verify every roster row against its cached source pages."""
import hashlib
import json
import os
import re
from collections import Counter, defaultdict

BASE = r"E:\材料科学项目\audit"
CACHE = os.path.join(BASE, "cache")
CUR_YEAR = 2026

rows = json.load(open(os.path.join(BASE, "roster_rows.json"), encoding="utf-8"))
off = json.load(open(os.path.join(BASE, "official_rosters.json"), encoding="utf-8"))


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


def norm(s):
    s = s or ""
    s = s.replace("\u3000", " ")
    s = re.sub(r"[（(]", "(", s)
    s = re.sub(r"[）)]", ")", s)
    s = re.sub(r"\s+", "", s)
    return s.lower()


UNIT_SUFFIX = ["股份有限公司", "有限责任公司", "有限公司", "集团有限公司", "研究院", "研究所", "大学", "学院", "中心", "集团"]


def unit_cores(unit):
    parts = [p for p in re.split(r"[、,，/;；]", unit or "") if p.strip()]
    cores = []
    for p in parts:
        p = p.strip()
        core = p
        for suf in UNIT_SUFFIX:
            if core.endswith(suf) and len(core) - len(suf) >= 4:
                core = core[: -len(suf)]
                break
        cores.append((p, core))
    return cores


BIRTH_RE = [
    re.compile(r"(1[89]\d{2})年(?:\d{1,2}月)?(?:出生|生)"),
    re.compile(r"出生(?:于|年月[：:]?)?\s*(1[89]\d{2})年"),
    re.compile(r"(1[89]\d{2})年(?:\d{1,2}月)?生[，,。]"),
]
ELECT_RE = re.compile(r"((?:19|20)\d{2})年(?:度)?(?:当选|入选|获评|获批|增选|受聘|聘任)")


def find_birth(text):
    for rx in BIRTH_RE:
        m = rx.search(text)
        if m:
            return int(m.group(1)), m.group(0)
    return None, None


def near_name(text, name, width=700):
    """Return concatenated windows around every occurrence of name."""
    outs = []
    start = 0
    while True:
        i = text.find(name, start)
        if i < 0:
            break
        outs.append(text[max(0, i - width): i + width])
        start = i + len(name)
        if len(outs) >= 6:
            break
    return "\n".join(outs)


def bigrams(s):
    s = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


# ---------- authoritative roster lookups ----------
CAS_DIV = {"数学物理学部", "化学部", "生命科学和医学学部", "地学部", "信息技术科学部", "技术科学部"}
cas_names = off["cas"]
cae_names = off["cae"]

out = []
for r in rows:
    name = r["name"]
    p_text, p_meta = load(r.get("p_label_url"))
    s_text, s_meta = load(r.get("s_label_url"))
    all_text = p_text + "\n" + s_text
    record = dict(r)
    issues = []      # hard problems
    gaps = []        # missing / unverifiable
    ev = {}

    def note(code):
        issues.append(code)

    # --- source availability
    p_ok = bool(p_meta.get("status") == 200 and len(p_text) > 150)
    s_ok = bool(s_meta.get("status") == 200 and len(s_text) > 150)
    if not p_ok:
        note("主来源不可读")
    ev["p_status"] = p_meta.get("status")
    ev["s_status"] = s_meta.get("status")

    # --- name presence
    np_ = name in p_text
    ns = name in s_text
    ev["name_in_primary"] = np_
    ev["name_in_secondary"] = ns
    if p_ok and not np_:
        if not (s_ok and ns):
            note("姓名未见于所附来源")
        else:
            note("主来源未含姓名")
    elif not p_ok and not (s_ok and ns):
        note("姓名未见于可用来源")

    window = near_name(all_text, name)

    # --- birth year
    b_found, b_raw = find_birth(window if window else all_text)
    ev["birth_in_source"] = b_found
    if r.get("birth"):
        sheet_b = int(r["birth"])
        if b_found is not None:
            if b_found != sheet_b:
                note(f"出生年不符(表{sheet_b}/源{b_found})")
        else:
            gaps.append("来源未载出生年")
    else:
        gaps.append("表缺出生年")

    # --- election year
    years = [int(x) for x in re.findall(r"((?:19|20)\d{2})年(?:度)?(?:当选|入选|获评|获批|增选|受聘|聘任)", all_text)]
    ev["years_in_source"] = sorted(set(years))[:12]
    if r.get("year"):
        sheet_y = int(r["year"])
        if years and sheet_y not in years:
            # only an issue if the name window mentions an election year
            wyears = [int(x) for x in re.findall(r"((?:19|20)\d{2})年(?:度)?(?:当选|入选|获评|获批|增选|受聘|聘任)", window)]
            if wyears and sheet_y not in wyears:
                note(f"入选年不符(表{sheet_y}/源{wyears[:3]})")
    else:
        gaps.append("表缺入选年")

    # --- unit
    unit_ok = None
    for full, core in unit_cores(r.get("unit")):
        if norm(full) in norm(all_text) or (len(core) >= 6 and norm(core) in norm(all_text)):
            unit_ok = full
            break
    ev["unit_in_source"] = unit_ok
    if unit_ok is None:
        if p_ok or s_ok:
            note("来源未载该单位")

    # --- title keywords
    title = r.get("title") or ""
    tk = []
    if "中国科学院院士" in title:
        tk = ["中国科学院院士", "院士"]
    elif "中国工程院院士" in title:
        tk = ["中国工程院院士", "院士"]
    elif "青年科学基金" in title or "杰青" in title:
        tk = ["青年科学基金", "杰出青年", "杰青"]
    elif "长江学者" in title:
        tk = ["长江学者"]
    elif "千人" in title:
        tk = ["千人计划", "海外高层次人才"]
    ev["title_hit"] = [t for t in tk if t in all_text]

    # --- academy membership cross-check
    if r["sheet"] == "材料领域院士":
        divs = [d.strip() for d in re.findall(r"(?:中国科学院院士|中国工程院院士) · ([^/]+)", title)]
        bad = []
        if "中国科学院院士" in title:
            got = [d for d, u in cas_names.get(name, [])]
            if name not in cas_names:
                bad.append("中科院名单无此人")
            for d in divs:
                if d in CAS_DIV and d not in got:
                    bad.append(f"中科院学部不符({d}/名单{got})")
        if "中国工程院院士" in title:
            got = cae_names.get(name, [])
            if not got:
                bad.append("工程院名单无此人")
            for d in divs:
                if d not in CAS_DIV and d not in got:
                    bad.append(f"工程院学部不符({d}/名单{got})")
        if bad:
            issues.extend(bad)

    # --- age consistency
    if r.get("age") and r.get("birth"):
        age = int(r["age"]); b = int(r["birth"])
        ev["age_calc"] = CUR_YEAR - b
        if abs(age - (CUR_YEAR - b)) > 1:
            note(f"年龄与出生年不自洽(表{age}/算{CUR_YEAR-b})")

    record["issues"] = issues
    record["gaps"] = gaps
    record["evidence"] = ev
    out.append(record)

json.dump(out, open(os.path.join(BASE, "audit_rows.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)

for sheet in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    sub = [x for x in out if x["sheet"] == sheet]
    hard = [x for x in sub if x["issues"]]
    print(sheet, len(sub), "hard:", len(hard))
    c = Counter(i.split("(")[0] for x in sub for i in x["issues"])
    print("   ", c.most_common())
