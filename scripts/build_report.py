"""Build the audit deliverable workbook."""
import json, os, re
from collections import Counter, defaultdict
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

BASE = r"E:\材料科学项目\audit"
OUT = r"E:\材料科学项目\材料人才名单审查结果_2026-11-30.xlsx"

d = json.load(open(os.path.join(BASE, "audit_final.json"), encoding="utf-8"))
field = {x[0]: x for x in json.load(open(os.path.join(BASE, "field_check.json"), encoding="utf-8"))}

HEAD_FILL = PatternFill("solid", fgColor="1F4E79")
HEAD_FONT = Font(color="FFFFFF", bold=True, size=10)
TITLE_FONT = Font(bold=True, size=14, color="1F4E79")
GREEN = PatternFill("solid", fgColor="E2EFDA")
AMBER = PatternFill("solid", fgColor="FFF2CC")
RED = PatternFill("solid", fgColor="FCE4E4")
GREY = PatternFill("solid", fgColor="F2F2F2")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)


def src_kind(url, name_ok, ok, sheet):
    if not url:
        return "未提供"
    if not ok:
        return "链接失效或无法读取"
    if "contmusic.com" in url:
        return "共享PDF（历史汇编，域名已失效）"
    if "kd.nsfc.cn" in url:
        return "基金委大数据门户首页（检索入口）"
    if "letpub.com.cn" in url:
        return "LetPub 项目检索页"
    if "wikipedia.org" in url:
        return "维基百科列表（含锚点）"
    if "kknews.cc" in url:
        return "内容聚合站"
    if not name_ok:
        return "页面未出现本人姓名"
    return "机构页面"


rows = []
for x in d:
    pk = src_kind(x["主来源"], x["姓名见于主来源"], x["主来源可读"], x["工作表"])
    sk = src_kind(x["补充来源"], x["姓名见于补充来源"], x["补充来源可读"], x["工作表"])
    issue = x["冲突项"] or x["待核项"]
    action = ""
    if x["判定"] == "完全可信":
        action = "无需处理"
    elif x["问题类型"] == "事实或结构冲突":
        if "同表同名" in (x["冲突项"] or ""):
            action = "确认是否同一人，去重或加区分标识"
        elif "年龄条件" in (x["冲突项"] or ""):
            action = "核实称号，疑为错误收录"
        else:
            action = "把称号字段改为确定表述或移出正式名单"
    elif x["判定"] == "待补证":
        action = "补录年龄/出生年或补一条含单位的来源"
    else:
        action = "更换权威来源后重新核验"
    rows.append({
        "工作表": x["工作表"], "行号": x["行号"], "姓名": x["姓名"],
        "年龄": x["年龄"], "出生年": x["出生年"], "入选年": x["入选年"],
        "单位": x["单位"], "研究领域": x["研究领域"], "正式称号或学部": x["正式称号或学部"],
        "判定": x["判定"], "问题类型": x["问题类型"], "具体问题": issue,
        "建议动作": action,
        "主来源类型": pk, "主来源": x["主来源"], "主来源等级": x["主来源等级"],
        "补充来源类型": sk, "补充来源": x["补充来源"],
        "原表核验状态": x["原表核验状态"], "备注": x["备注"],
    })

wb = Workbook()

# ---------------- 总览 ----------------
ws = wb.active
ws.title = "审查总览"
ws.column_dimensions["A"].width = 4
ws.column_dimensions["B"].width = 30
ws.column_dimensions["C"].width = 16
ws.column_dimensions["D"].width = 16
ws.column_dimensions["E"].width = 16
ws.column_dimensions["F"].width = 16
ws.column_dimensions["G"].width = 40

ws["B2"] = "材料领域人才名单 · 逐人核验结果"
ws["B2"].font = TITLE_FONT
ws["B3"] = "核验对象：dataset/materials_talent_roster_更新版.xlsx 全部 4 张数据表、1795 条人员记录；核验时间 2026-11-30"
ws["B3"].font = Font(size=9, color="595959")

ws["B5"] = "一、结论分布"
ws["B5"].font = Font(bold=True, size=11)
hdr = ["工作表", "记录数", "完全可信", "存在问题", "待补证", "可信占比"]
for i, h in enumerate(hdr):
    c = ws.cell(6, 2 + i, h)
    c.fill = HEAD_FILL; c.font = HEAD_FONT; c.alignment = Alignment(horizontal="center")
    c.border = BORDER
r = 7
tot = Counter()
for sheet in ["材料领域院士", "大杰青", "大长江", "大千人"]:
    sub = [x for x in d if x["工作表"] == sheet]
    c = Counter(x["判定"] for x in sub)
    vals = [sheet, len(sub), c["完全可信"], c["存在问题"], c["待补证"], f"{c['完全可信']/len(sub)*100:.0f}%"]
    for i, v in enumerate(vals):
        cell = ws.cell(r, 2 + i, v)
        cell.border = BORDER
        if i in (2, 3, 4):
            cell.alignment = Alignment(horizontal="center")
    tot.update(c)
    r += 1
vals = ["合计", len(d), tot["完全可信"], tot["存在问题"], tot["待补证"], f"{tot['完全可信']/len(d)*100:.0f}%"]
for i, v in enumerate(vals):
    cell = ws.cell(r, 2 + i, v)
    cell.font = Font(bold=True); cell.fill = GREY; cell.border = BORDER
    if i in (2, 3, 4):
        cell.alignment = Alignment(horizontal="center")

# ---------------- 方法 ----------------
ws["B15"] = "二、核验方法"
ws["B15"].font = Font(bold=True, size=11)
steps = [
    ("1. 链接实抓", "对表内 930 个主/补充来源链接逐一抓取（含重定向、编码修正），缓存正文后再做证据比对，避免凭印象判断。"),
    ("2. 权威对照", "抓取中国科学院 6 个学部与全院 969 人正式名单，逐人比对姓名与学部归属。"),
    ("3. 字段比对", "姓名是否见于来源、来源所载出生年/单位/称号年度是否与表内一致；年龄与出生年是否自洽。"),
    ("4. 来源定级", "A=政府与两院官网；B=高校/院所页面；C=百科、LetPub、内容站、共享网盘式PDF。"),
    ("5. 人工复核", "对自动判定为冲突的条目逐条打开页面人工确认，剔除正则误判后形成最终结论。"),
]
r = 16
for k, v in steps:
    ws.cell(r, 2, k).font = Font(bold=True, size=10)
    ws.cell(r, 3, v).alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=7)
    ws.row_dimensions[r].height = 30
    r += 1

# ---------------- 关键发现 ----------------
ws["B23"] = "三、需要优先处理的问题"
ws["B23"].font = Font(bold=True, size=11)
finds = [
    ("A1", "809 条记录引用同一份 PDF（其中 485 条把它作为唯一主来源）", "该 PDF 托管在 contmusic.com（非学术域名），现已无法访问；一份文件被当作数百人的逐人依据。"),
    ("A2", "562 条记录的补充来源是基金委大数据门户首页", "是检索入口而非个人记录，点开无法直接看到该人的项目信息。"),
    ("A3", "356 条记录的主来源是 LetPub 项目检索页", "第三方聚合站，且为通用查询页，不含任何个人记录。"),
    ("A4", "262 条记录引用中文维基百科“长江学者特聘教授列表”", "其中 219 条作为主来源；该表为志愿者维护的二手汇编，链接只定位到年度锚点。"),
    ("A5", "1059 条记录缺年龄与出生年", "占全表 59%；杰青表 841/997、长江表 182/345、千人表 36/37 均为空白。"),
    ("B1", "26 条“千人计划”记录的称号字段自带“（创新长期待复核）”", "称号列本身就是不确定状态，却被当作成稿数据。"),
    ("B2", "邱定蕃（1941 年生）同时出现在杰青与长江两表", "两个项目均有年龄上限（杰青 45 岁、长江 55 岁），按其出生年不可能获得，疑为错误收录。"),
    ("B3", "7 组同名多条记录", "刘刚、李峰、王峰、石峰、傅强、罗毅（杰青表）、刘刚（长江表）各出现 2–3 次，需确认是否同一人被重复收录。"),
    ("B4", "15 个来源链接已失效（404/410/500）", "涉及 15 条记录的核验依据，需换源。"),
    ("B5", "76 位院士的“研究领域”与两院官方简介的表述侧重不同", "多为非材料学科院士被改写为材料交叉方向，用于选人时需确认口径。"),
]
r = 24
for tag, t, det in finds:
    c0 = ws.cell(r, 2, tag)
    c0.font = Font(bold=True, size=9)
    c0.alignment = Alignment(vertical="top")
    c = ws.cell(r, 3, f"{t} —— {det}")
    c.alignment = Alignment(wrap_text=True, vertical="top")
    c.font = Font(size=10)
    ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=7)
    ws.row_dimensions[r].height = 34
    r += 1

ws["B36"] = "四、使用建议"
ws["B36"].font = Font(bold=True, size=11)
tips = [
    "“完全可信”的 442 条可直接用于对外材料；“存在问题”的 1146 条在换源前不要作为对外依据。",
    "杰青、长江两表的“已核实”标记只覆盖 267 条，其余均为“待复核”，本表判定与其自标状态高度一致。",
    "院士表质量最好：416 人全部与两院正式名单的姓名、学部吻合，未发现姓名或学部错误。",
    "建议把来源规范写进流程：一条记录至少一条 A/B 级、且页面含本人姓名的链接。",
]
r = 37
for t in tips:
    ws.cell(r, 2, "·").font = Font(bold=True)
    ws.cell(r, 3, t).alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=7)
    ws.row_dimensions[r].height = 26
    r += 1

# ---------------- 全部记录 ----------------
ws2 = wb.create_sheet("全部记录")
cols = list(rows[0].keys())
for i, h in enumerate(cols, 1):
    c = ws2.cell(1, i, h)
    c.fill = HEAD_FILL; c.font = HEAD_FONT
    c.alignment = Alignment(horizontal="center", vertical="center")
ws2.freeze_panes = "D2"
ws2.auto_filter.ref = f"A1:{get_column_letter(len(cols))}{len(rows)+1}"
widths = [10, 6, 10, 6, 7, 7, 26, 30, 28, 10, 12, 46, 24, 26, 52, 8, 26, 52, 10, 40]
for i, w in enumerate(widths[:len(cols)], 1):
    ws2.column_dimensions[get_column_letter(i)].width = w
for ri, row in enumerate(rows, 2):
    for ci, h in enumerate(cols, 1):
        cell = ws2.cell(ri, ci, row[h])
        cell.alignment = Alignment(vertical="top", wrap_text=h in ("具体问题", "研究领域", "备注"))
        if h == "判定":
            fill = GREEN if row[h] == "完全可信" else (AMBER if row[h] == "待补证" else RED)
            cell.fill = fill
            cell.alignment = Alignment(horizontal="center")
    ws2.row_dimensions[ri].height = 28

# ---------------- 分类清单 ----------------
def add_sheet(title, subset, cols_sub, note):
    w = wb.create_sheet(title)
    w["A1"] = note
    w["A1"].font = Font(size=9, italic=True, color="595959")
    for i, h in enumerate(cols_sub, 1):
        c = w.cell(3, i, h)
        c.fill = HEAD_FILL; c.font = HEAD_FONT
        c.alignment = Alignment(horizontal="center", vertical="center")
    w.freeze_panes = "A4"
    for ri, row in enumerate(subset, 4):
        for ci, h in enumerate(cols_sub, 1):
            cell = w.cell(ri, ci, row.get(h))
            cell.alignment = Alignment(vertical="top", wrap_text=h in ("具体问题", "研究领域", "正式称号或学部", "建议动作"))
        w.row_dimensions[ri].height = 34
    for i, h in enumerate(cols_sub, 1):
        w.column_dimensions[get_column_letter(i)].width = {
            "姓名": 11, "单位": 28, "研究领域": 32, "正式称号或学部": 30,
            "具体问题": 60, "建议动作": 26, "主来源": 52, "补充来源": 52,
            "工作表": 12, "行号": 6, "年龄": 6, "出生年": 7, "入选年": 8,
            "主来源类型": 26, "名称": 40, "次数": 8, "说明": 46, "官方简介表述": 40,
        }.get(h, 12)

cols_sub = ["工作表", "行号", "姓名", "年龄", "出生年", "入选年", "单位", "研究领域",
            "正式称号或学部", "具体问题", "建议动作", "主来源", "补充来源"]

hard = [r for r in rows if r["判定"] == "存在问题" and r["问题类型"] == "事实或结构冲突"]
add_sheet("需审-事实与结构", hard, cols_sub,
          "下列记录存在字段自相矛盾、跨表重复或与项目资格相悖等结构性问题，应优先人工处理。")

weak = [r for r in rows if r["判定"] == "存在问题" and r["问题类型"] != "事实或结构冲突"]
add_sheet("需审-来源不可核验", weak, cols_sub + ["主来源类型", "补充来源类型"],
          "下列记录所附链接无法逐人证明表内信息（检索入口、共享PDF、百科、内容站或已失效），事实未必错误，但必须换源复核。")

pend = [r for r in rows if r["判定"] == "待补证"]
add_sheet("待补证-仅缺字段", pend, cols_sub,
          "下列记录与来源无冲突，但缺年龄/出生年，或所附链接未出现所列单位，属补录问题。")

# 院士领域差异
diff = []
for x in rows:
    if x["工作表"] != "材料领域院士":
        continue
    f = field.get(x["行号"])
    if f and f[3] and f[4] < 0.12 and len(f[3]) >= 8:
        diff.append({"姓名": x["姓名"], "行号": x["行号"], "单位": x["单位"],
                     "研究领域": x["研究领域"], "官方简介表述": f[3], "判定": x["判定"]})
add_sheet("院士-领域表述差异", sorted(diff, key=lambda r: r["姓名"]),
          ["行号", "姓名", "单位", "研究领域", "官方简介表述", "判定"],
          "两院官方简介的“主要从事……”表述与表内“研究领域”侧重不同（76 人），供选人时确认口径，不代表错误。")

# 来源问题汇总
cnt = Counter()
for x in d:
    for u, lab in ((x["主来源"], "主来源"), (x["补充来源"], "补充来源")):
        if u:
            cnt[u] += 1
ws6 = wb.create_sheet("来源问题汇总")
ws6["A1"] = "按链接统计的被引用次数（同一链接被大量记录共用，是本次最主要的证据缺陷）"
ws6["A1"].font = Font(size=9, italic=True, color="595959")
for i, h in enumerate(["名称", "次数", "说明"], 1):
    c = ws6.cell(3, i, h); c.fill = HEAD_FILL; c.font = HEAD_FONT
ws6.column_dimensions["A"].width = 62
ws6.column_dimensions["B"].width = 10
ws6.column_dimensions["C"].width = 60
NOTES = {
    "https://www.contmusic.com/kyguanwangmanbetx/uploadfile/file/20230528/560104b89.pdf": "非学术域名托管的《历史汇编》PDF，现已无法访问，却被 809 条记录共用",
    "https://kd.nsfc.cn/": "基金委大数据知识管理门户首页，检索入口，无个人记录",
    "https://www.letpub.com.cn/index.php?page=grant": "LetPub 项目检索页，第三方聚合站",
}
r = 4
for u, c in cnt.most_common(25):
    ws6.cell(r, 1, u).alignment = Alignment(wrap_text=True, vertical="top")
    ws6.cell(r, 2, c).alignment = Alignment(horizontal="center")
    ws6.cell(r, 3, NOTES.get(u, "维基百科列表锚点" if "wikipedia" in u else "")).alignment = Alignment(wrap_text=True, vertical="top")
    ws6.row_dimensions[r].height = 26
    r += 1

wb.save(OUT)
print("saved", OUT, os.path.getsize(OUT))
