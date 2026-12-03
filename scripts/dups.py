import json, collections
d = json.load(open(r"E:\材料科学项目\audit\audit_final.json", encoding="utf-8"))

print("== 同名多条（同一工作表内） ==")
for sh in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    cnt = collections.Counter(x["姓名"] for x in d if x["工作表"] == sh)
    dups = {k: v for k, v in cnt.items() if v > 1}
    print(sh, len(dups))
    for k, v in list(dups.items())[:12]:
        recs = [x for x in d if x["工作表"] == sh and x["姓名"] == k]
        print("  ", k, v, [(r["行号"], r["出生年"], r["入选年"], r["单位"]) for r in recs])

print("\n== 跨表同名不同单位/出生 ==")
byname = collections.defaultdict(list)
for x in d:
    byname[x["姓名"]].append(x)
n = 0
for k, rs in byname.items():
    sheets = {r["工作表"] for r in rs}
    if len(sheets) < 2:
        continue
    us = {r["单位"] for r in rs}
    bs = {r["出生年"] for r in rs if r["出生年"]}
    if len(us) > 1 or len(bs) > 1:
        print(" ", k, [(r["工作表"], r["行号"], r["单位"], r["出生年"], r["备注"]) for r in rs])
        n += 1
        if n >= 15:
            break
