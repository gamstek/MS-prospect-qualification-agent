"""Compare 材料领域院士 sheet against official CAS/CAE rosters."""
import json, re
BASE = r"E:\材料科学项目\audit"
rows = json.load(open(BASE + r"\roster_rows.json", encoding="utf-8"))
off = json.load(open(BASE + r"\official_rosters.json", encoding="utf-8"))
cas, cae = off["cas"], off["cae"]

CAS_TITLE = {
    "数学物理学部": "数学物理学部", "化学部": "化学部", "生命科学和医学学部": "生命科学和医学学部",
    "地学部": "地学部", "信息技术科学部": "信息技术科学部", "技术科学部": "技术科学部",
}

aca = [r for r in rows if r["sheet"] == "材料领域院士"]
print("rows:", len(aca))
problems = []
for r in aca:
    name, title = r["name"], r["title"]
    is_cas = "中国科学院院士" in title
    is_cae = "中国工程院院士" in title
    divs = re.findall(r"(?:中国科学院院士|中国工程院院士) · ([^/]+)", title)
    divs = [d.strip() for d in divs]
    flags = []
    if is_cas:
        got = [d for d, u in cas.get(name, [])]
        cand = [d for d in divs if d in CAS_TITLE]
        if name not in cas:
            flags.append("CAS名单未见该姓名")
        else:
            for d in cand:
                if d not in got:
                    flags.append(f"中科院学部不符: 表={d} 名单={got}")
    if is_cae:
        got = cae.get(name, [])
        cand = [d for d in divs if d not in CAS_TITLE]
        if not got:
            flags.append("工程院名单未见该姓名")
        else:
            for d in cand:
                if d not in got:
                    flags.append(f"工程院学部不符: 表={d} 名单={got}")
    if flags:
        problems.append((r, flags))

print("mismatch rows:", len(problems))
for r, f in problems:
    print(f"  R{r['row']} {r['name']} | {r['title']} | {r['unit']} | {r['note']} -> {'; '.join(f)}")
