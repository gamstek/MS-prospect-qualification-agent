import json
d = json.load(open(r"E:\材料科学项目\audit\audit_final.json", encoding="utf-8"))

print("=== 原标已核实 但判为问题 ===")
for sh in ["大杰青", "大长江", "大千人"]:
    for x in d:
        if x["工作表"] == sh and x["原表核验状态"] == "已核实" and x["判定"] == "存在问题":
            print(sh, "R" + str(x["行号"]), x["姓名"], "|", x["待核项"], "|", x["主来源"])

print("\n=== 原标已核实 但待补证 ===")
for sh in ["大杰青", "大长江", "大千人"]:
    for x in d:
        if x["工作表"] == sh and x["原表核验状态"] == "已核实" and x["判定"] == "待补证":
            print(sh, "R" + str(x["行号"]), x["姓名"], "|", x["待核项"])

print("\n=== 院士 待补证 前 15 ===")
n = 0
for x in d:
    if x["工作表"] == "材料领域院士" and x["判定"] == "待补证":
        print("R" + str(x["行号"]), x["姓名"], x["单位"], "|", x["待核项"], "|", (x["补充来源"] or "")[:60])
        n += 1
        if n >= 15:
            break
