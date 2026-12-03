"""Analyse URL patterns and internal consistency, offline."""
import json, re, collections
rows = json.load(open(r"E:\材料科学项目\audit\roster_rows.json", encoding="utf-8"))

# 1) casad 学部 code vs title 学部
pref = collections.defaultdict(collections.Counter)
for r in rows:
    if r["sheet"] != "材料领域院士":
        continue
    u = r.get("p_label_url") or ""
    m = re.search(r"casad\.cas\.cn/ysxx2022/ysmd/([a-z]+)/", u)
    if m:
        pref[m.group(1)][r["title"]] += 1
for code, c in pref.items():
    print(code, dict(c))

print("\n--- 院士 title distribution")
for t, c in collections.Counter(r["title"] for r in rows if r["sheet"]=="材料领域院士").most_common():
    print(c, t)
