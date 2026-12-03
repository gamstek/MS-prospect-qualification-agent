import json, collections
d = json.load(open(r"E:\材料科学项目\audit\audit_final.json", encoding="utf-8"))

bad = [x for x in d if x["判定"] == "存在问题"]
hard = [x for x in bad if x["问题类型"] == "事实或结构冲突"]
soft = [x for x in bad if x["问题类型"] != "事实或结构冲突"]
pend = [x for x in d if x["判定"] == "待补证"]
ok = [x for x in d if x["判定"] == "完全可信"]

print("总", len(d), "可信", len(ok), "问题", len(bad), "待补", len(pend))
print("硬", len(hard), "软", len(soft), collections.Counter(x["工作表"] for x in soft))

cause = collections.Counter()
for x in soft:
    p = x["主来源"] or ""
    s = x["补充来源"] or ""
    if "contmusic" in p:
        cause["主来源=共享PDF"] += 1
    elif "letpub" in p:
        cause["主来源=LetPub"] += 1
    elif "wikipedia" in p:
        cause["主来源=维基列表"] += 1
    elif "kknews" in p:
        cause["主来源=内容聚合站"] += 1
    elif not x["主来源可读"]:
        cause["主来源失效"] += 1
    elif "kd.nsfc" in s:
        cause["补充来源=基金委门户"] += 1
    elif not x["姓名见于主来源"]:
        cause["页面无本人姓名"] += 1
    else:
        cause["其他"] += 1
print(cause)
print("含基金委门户（任一列）:", sum(1 for x in d if "kd.nsfc.cn" in ((x["主来源"] or "") + (x["补充来源"] or ""))))
print("含共享PDF（任一列）:", sum(1 for x in d if "contmusic" in ((x["主来源"] or "") + (x["补充来源"] or ""))))
print("含维基（任一列）:", sum(1 for x in d if "wikipedia" in ((x["主来源"] or "") + (x["补充来源"] or ""))))
print("含LetPub（任一列）:", sum(1 for x in d if "letpub" in ((x["主来源"] or "") + (x["补充来源"] or ""))))
print("原表状态×判定:")
for st in ["已核实", "待复核", None]:
    sub = [x for x in d if x["原表核验状态"] == st]
    if sub:
        print("  ", st, len(sub), collections.Counter(x["判定"] for x in sub))
print("\n硬问题名单:")
for x in hard:
    print(" %s R%d %s | %s" % (x["工作表"], x["行号"], x["姓名"], x["冲突项"]))
