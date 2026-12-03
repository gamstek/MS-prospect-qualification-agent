"""Age-eligibility sanity check for talent programmes (hard rules)."""
import json, re

d = json.load(open(r"E:\材料科学项目\audit\audit_final.json", encoding="utf-8"))

def num(v):
    m = re.search(r"\d+", str(v or ""))
    return int(m.group(0)) if m else None

LIMITS = {"大杰青": (25, 48), "大长江": (28, 58), "大千人": (25, 62), "材料领域院士": (32, 90)}
hits = []
for x in d:
    b, y = num(x["出生年"]), num(x["入选年"])
    if not b or not y:
        continue
    age_at = y - b
    lo, hi = LIMITS[x["工作表"]]
    if age_at < lo or age_at > hi:
        hits.append((x["工作表"], x["行号"], x["姓名"], x["出生年"], x["入选年"], age_at, x["单位"], x["正式称号或学部"]))

print("超出通常年龄区间的记录:", len(hits))
for h in hits:
    print("  %s R%s %s 生于%s 入选%s → %d岁 | %s | %s" % h)
