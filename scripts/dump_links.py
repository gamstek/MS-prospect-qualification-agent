"""Dump hyperlinks and full row data for the roster workbook."""
import json
from openpyxl import load_workbook

PATH = r"E:\材料科学项目\dataset\materials_talent_roster_更新版.xlsx"
wb = load_workbook(PATH, data_only=True)

for ws in wb.worksheets:
    links = []
    for row in ws.iter_rows():
        for cell in row:
            if cell.hyperlink is not None:
                links.append((cell.coordinate, cell.value, cell.hyperlink.target))
    print("=" * 80)
    print(ws.title, "hyperlinks:", len(links))
    for coord, val, target in links[:20]:
        print("  ", coord, repr(val), "->", target)
