"""Write claims.json annotations for the captured public-record fixtures.

Each annotated claim is a *candidate fact* for deterministic replay: the quote
must appear verbatim (after whitespace normalisation) in the fixture's
``text.txt``.  The script fails loudly when a quote cannot be located, so a
fixture can never carry a claim that the captured original does not support.

These annotations are not model output; they are the human/agent reading step
used by the offline replay connector (``fixtures/.../claims.json`` ->
``ObservationItem.raw["claims"]``).  The verifier re-checks every field
anyway (document exists, quote matches, scope, date, window, independence).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from mca_harness import util  # noqa: E402


def claim(judgment_key: str, dimension: str, fact: str, quote: str, locator: str,
          proposed_anchor: int | None, applicable_unit: str, fact_class: str,
          *, support: str = "support", claim_scope: str = "unit",
          device_row: str | None = None, device_version: str | None = None,
          notes: str = "") -> dict:
    return {
        "judgment_key": judgment_key,
        "dimension": dimension,
        "fact": fact,
        "quote": quote,
        "locator": locator,
        "proposed_anchor": proposed_anchor,
        "applicable_unit": applicable_unit,
        "claim_scope": claim_scope,
        "fact_class": fact_class,
        "support": support,
        "device_row": device_row,
        "device_version": device_version,
        "notes": notes,
    }


ANNOTATIONS: dict[str, list[dict]] = {
    # 2025-02-06 北京工商大学大型仪器设备共享中心 XRD 试运行通知
    "PE-BTBU-2025-02-06": [
        claim(
            "PAIN-RULE-ONLY", "pain",
            "通知规定送样须至少提前 3 天预约；该句是预约规则，只证明规则存在，不能当作实际积压或平均排队时长。",
            "送样请至少提前3天预约，并说明测试条件及内容，本设备支持协同测试",
            "p2", 1, "北京工商大学大型仪器设备共享中心", "pain.claim_only",
            notes="预约规则≠积压；实际周转须另取时间戳。",
        ),
        claim(
            "DIR-PARTIAL", "direction",
            "校级共享中心提供 X 射线衍射（多晶衍射、材料特性分析）测试服务，方法与服务可定位；具体课题组实物任务未披露。",
            "多晶衍射，材料特性分析",
            "p2", 2, "北京工商大学大型仪器设备共享中心", "direction.partial",
        ),
        claim(
            "DIR-PARTIAL", "direction",
            "通知载明仪器型号 X'Pert 3 Powder（帕纳科），可定位到具体设备与服务口径。",
            "仪器型号：X’Pert 3 Powder",
            "p2", 2, "北京工商大学大型仪器设备共享中心", "direction.partial",
        ),
        claim(
            "AUT-IN-USE", "automation",
            "校内师生通过学校大型仪器共享平台在线预约测试，说明预约环节已数字化；样品 ID、仪器状态与数据回传未披露。",
            "欢迎校内师生通过学校大型仪器共享平台（http://sbgx.btbu.edu.cn）进行预约测试",
            "p1", 3, "北京工商大学大型仪器设备共享中心", "automation.in_use",
        ),
    ],
    # 2026-06-24 中国科学院物理研究所 高通量自动化 XRD 采购项目中标公告（人工转录）
    "PE-CCGP-2026-06-24": [
        claim(
            "WIL-PROC-AWARDED", "willingness",
            "项目编号 OITC-G260571611 的高通量自动化 X 射线衍射仪采购项目为第二次招标，已发布中标公告，金额 120 万元；该机会的原新购窗口由此关闭，公告未载明验收状态。",
            "项目编号：OITC-G260571611。\n采购阶段：第二次招标的中标结果公告。\n金额：120 万元。",
            "p1", None, "中国科学院物理研究所", "willingness.procurement_event",
            notes="这条公告关闭该标包的原新购机会。独立改造或服务公告须另建机会。人工转录的锚点上限为 4 分。",
        ),
        claim(
            "WIL-PROC-AWARDED", "willingness",
            "公告类型为中标公告，发布日期 2026-06-24。",
            "公告类型：中标公告。",
            "p1", None, "中国科学院物理研究所", "willingness.procurement_event",
            notes="与上一条同源，仅作事件类型补证。",
        ),
    ],
    # 2026-04-21 万华化学 2025 年年度报告（巨潮资讯，节选）
    "PE-CNINFO-2026-04-21-WANHUA": [
        claim(
            "PUR-GROUP-REVENUE", "purchasing_power",
            "万华化学 2025 年合并口径销售收入 2032.35 亿元（人民币，集团口径，财年 2025），满足产业客户营收资格门槛。",
            "2025 年公司实现销售收入 2,032.35 亿元，同比增加 11.62%",
            "p1", None, "万华化学集团股份有限公司", "purchase.group_revenue",
            claim_scope="group",
            notes="集团口径仅用于资格门槛，不能计入基地购买力。",
        ),
        claim(
            "PUR-PROJECT-FUND", "purchasing_power",
            "集团全年研发投入 48.65 亿元、占营业收入 2.39%，属集团披露口径；未分配到具体基地或仪器预算。",
            "2025 年,公司全年研发投入 48.65 亿元",
            "p1", None, "万华化学集团股份有限公司", "purchase.project_fund_general",
            support="background", claim_scope="group",
            notes="背景事实，不计分；基地预算须另证。",
        ),
        claim(
            "WIL-PARTIAL", "willingness",
            "年报披露公司实现两大高通量自动化平台上线，作用域首先是集团披露；未说明哪个基地、哪类材料或是否新建。",
            "实现两大高通量自动化平台上线",
            "p1", 2, "万华化学集团股份有限公司", "willingness.partial_intent",
            support="background", claim_scope="group",
            notes="背景事实，不计分；须派 Q08 定位执行单元，再按 Q16 查独立改造任务。",
        ),
        claim(
            "AUT-TRACE-HINT", "automation",
            "年报称上线高通量自动化平台、强化数字化与智能化研发能力；未披露样品 ID、仪器接口或数据回传责任。",
            "上线高通量自动化平台，强化数字化与智能化研发能力",
            "p1", 4, "万华化学集团股份有限公司", "automation.trace_hint",
            support="background", claim_scope="group",
            notes="背景事实，不计分；不能据集团称号给基地数字化分。",
        ),
    ],
    # 2024-11-06 Nature 论文（利物浦大学模块化自主实验平台）
    "PE-NATURE-2024-11-06": [
        claim(
            "INT-CUSTOMER-EVIDENCE", "integration",
            "论文披露利物浦团队以移动机器人操作 Chemspeed ISynth 合成平台、UPLC-MS 与台式 NMR，并按测量反馈推进实验；可据此核对样品 ID、仪器状态与数据关联，但不构成采购意向。",
            "It uses mobile robots to operate a Chemspeed ISynth synthesis platform",
            "p1", 3, "University of Liverpool", "integration.customer_side_evidence",
            notes="仅作接口核对标杆；论文与大学新闻属同一研究事件。",
        ),
        claim(
            "DIR-PARTIAL", "direction",
            "论文主题为探索性合成化学的自主移动机器人平台，属材料/化学实验方法；未披露独立样品量口径。",
            "Autonomous mobile robots for exploratory synthetic chemistry",
            "p1", 2, "University of Liverpool", "direction.partial",
        ),
    ],
    # 2024-11-06 利物浦大学新闻（与论文同一研究事件）
    "PE-LIVERPOOL-2024-11-06": [
        claim(
            "INT-CUSTOMER-EVIDENCE", "integration",
            "大学发布稿称利物浦团队开发了可执行化学合成研究的 AI 移动机器人；与 Nature 论文为同一研究事件，不增加独立来源数。",
            "Researchers at the University of Liverpool have developed AI-driven mobile robots that can carry out chemical synthesis research",
            "p1", 3, "University of Liverpool", "integration.customer_side_evidence",
        ),
    ],
    # 同一 DOI 的两个索引入口
    "PE-INDEX-OPENALEX-08173": [
        claim(
            "DIR-MENTION", "direction",
            "OpenAlex 索引记录显示该论文标题、DOI、出版日与期刊；索引记录只能支持方向提及，不能支持实物样品细节。",
            "Autonomous mobile robots for exploratory synthetic chemistry",
            "p1", 1, "University of Liverpool", "direction.mention",
            notes="索引入口：与 Crossref 记录同源。",
        ),
    ],
    "PE-INDEX-CROSSREF-08173": [
        claim(
            "DIR-MENTION", "direction",
            "Crossref 元数据记录显示同一 DOI、标题、期刊与出版社；与 OpenAlex 记录同源。",
            "Autonomous mobile robots for exploratory synthetic chemistry",
            "p1", 1, "University of Liverpool", "direction.mention",
            notes="索引入口：与 OpenAlex 记录同源。",
        ),
    ],
}


def main() -> int:
    base = ROOT / "fixtures" / "public_events"
    failures = 0
    for event_id, claims in ANNOTATIONS.items():
        directory = base / event_id
        text_path = directory / "text.txt"
        if not text_path.exists():
            print(f"[FAIL] {event_id}: missing text.txt")
            failures += 1
            continue
        text = text_path.read_text(encoding="utf-8")
        for index, item in enumerate(claims, start=1):
            parts = [item["quote"], item["fact"], item["applicable_unit"]]
            missing = [p for p in parts if not p]
            if missing:
                print(f"[FAIL] {event_id}#{index}: empty fields {missing}")
                failures += 1
                continue
            match = util.find_quote(item["quote"], text)
            if not match.found:
                print(f"[FAIL] {event_id}#{index}: quote not found: {item['quote'][:90]!r}")
                failures += 1
            if len(util.norm_text(item["quote"])) < 8:
                print(f"[FAIL] {event_id}#{index}: quote too short")
                failures += 1
        if not failures:
            payload = {
                "event_id": event_id,
                "annotated_at": "2026-11-25",
                "annotation_method": "offline_replay_reading",
                "note": "候选事实由离线回放阅读步骤标注；核验器仍会逐项检查原文、主体、时间窗与独立性。",
                "claims": claims,
            }
            (directory / "claims.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8", newline="\n")
            print(f"[ok] {event_id}: {len(claims)} claims")
    if failures:
        print(f"\n{failures} annotation problem(s); claims.json not written for affected events.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
