from openpyxl import load_workbook
from collections import Counter

p = r"E:\材料科学项目\材料人才名单审查结果_2026-11-30.xlsx"
wb = load_workbook(p, data_only=True)
print("sheets:", wb.sheetnames)
for ws in wb.worksheets:
    print(f"  {ws.title}: {ws.max_row} rows x {ws.max_column} cols")

ws = wb["全部记录"]
hdr = [c.value for c in ws[1]]
print("\nheader:", hdr)
idx = {h: i for i, h in enumerate(hdr)}
c = Counter()
for r in ws.iter_rows(min_row=2, values_only=True):
    c[(r[idx["工作表"]], r[idx["判定"]])] += 1
for k, v in sorted(c.items()):
    print("  ", k, v)

print("\n样例：")
for r in list(ws.iter_rows(min_row=2, max_row=4, values_only=True)):
    print("  ", r[idx["姓名"]], r[idx["判定"]], "|", r[idx["具体问题"]][:60], "|", r[idx["主来源类型"]])
