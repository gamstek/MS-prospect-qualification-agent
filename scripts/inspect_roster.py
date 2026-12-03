"""Inspect the talent roster workbook: sheets, headers, row counts."""
from openpyxl import load_workbook

PATH = r"E:\材料科学项目\dataset\materials_talent_roster_更新版.xlsx"

wb = load_workbook(PATH, data_only=True)
print("sheets:", wb.sheetnames)
for ws in wb.worksheets:
    print("=" * 80)
    print(f"sheet={ws.title!r} dims={ws.dimensions} max_row={ws.max_row} max_col={ws.max_column}")
    for r in range(1, min(ws.max_row, 8) + 1):
        vals = []
        for c in range(1, ws.max_column + 1):
            v = ws.cell(r, c).value
            if v is not None:
                s = str(v).replace("\n", "\\n")
                vals.append(f"{ws.cell(r, c).coordinate}={s[:80]}")
        print(f"  R{r}: " + " | ".join(vals))
