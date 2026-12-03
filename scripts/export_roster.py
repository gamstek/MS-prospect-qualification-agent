"""Export roster rows with hyperlinks to JSON + CSV for auditing."""
import json, csv, re
from openpyxl import load_workbook

PATH = r"E:\材料科学项目\dataset\materials_talent_roster_更新版.xlsx"
OUT_JSON = r"E:\材料科学项目\audit\roster_rows.json"
OUT_CSV = r"E:\材料科学项目\audit\roster_rows.csv"

SHEETS = ["材料领域院士", "大杰青", "大长江", "大千人"]
COLS = {
    "name": 1, "age": 2, "birth": 3, "year": 4, "unit": 5, "field": 6,
    "title": 7, "unit_basis": 8, "note": 9, "p_label": 10, "s_label": 11,
}

wb = load_workbook(PATH, data_only=True)
rows = []
for sheet in SHEETS:
    ws = wb[sheet]
    for r in range(5, ws.max_row + 1):
        rec = {"sheet": sheet, "row": r}
        empty = True
        for key, c in COLS.items():
            cell = ws.cell(r, c)
            v = cell.value
            if v is not None:
                v = str(v).strip()
                if v:
                    empty = False
            rec[key] = v if v not in ("", None) else None
            rec[key + "_url"] = cell.hyperlink.target if cell.hyperlink is not None else None
        # status column L for the 3 project sheets
        if ws.max_column >= 12:
            rec["status"] = ws.cell(r, 12).value
        if empty and rec["name"] is None:
            continue
        rows.append(rec)

with open(OUT_JSON, "w", encoding="utf-8") as f:
    json.dump(rows, f, ensure_ascii=False, indent=1)

fields = ["sheet", "row", "name", "age", "birth", "year", "unit", "field", "title",
          "unit_basis", "note", "p_label", "p_label_url", "s_label", "s_label_url", "status"]
with open(OUT_CSV, "w", encoding="utf-8-sig", newline="") as f:
    w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)

from collections import Counter
print("rows:", len(rows), Counter(r["sheet"] for r in rows))
print("rows with name:", sum(1 for r in rows if r["name"]))
urls = set()
for r in rows:
    for k in ("p_label_url", "s_label_url"):
        if r.get(k):
            urls.add(r[k])
print("unique urls:", len(urls))
print("rows missing birth:", sum(1 for r in rows if not r["birth"]))
print("rows missing age:", sum(1 for r in rows if not r["age"]))
print("rows missing unit:", sum(1 for r in rows if not r["unit"]))
print("rows missing field:", sum(1 for r in rows if not r["field"]))
print("rows missing title:", sum(1 for r in rows if not r["title"]))
print("rows missing p_url:", sum(1 for r in rows if not r["p_label_url"]))
print("rows missing s_url:", sum(1 for r in rows if not r["s_label_url"]))
for s in SHEETS:
    sub = [r for r in rows if r["sheet"] == s]
    print(s, len(sub),
          "no_birth", sum(1 for r in sub if not r["birth"]),
          "no_age", sum(1 for r in sub if not r["age"]),
          "no_purl", sum(1 for r in sub if not r["p_label_url"]),
          "no_surl", sum(1 for r in sub if not r["s_label_url"]))
