"""Offline review publication checks with synthetic, unscored material."""

from __future__ import annotations

import csv
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from mca_harness.config import default_config_dir, load_config
from mca_harness.domain import (
    AccessLevel,
    Dimension,
    DimensionScore,
    DocType,
    DocumentVersion,
    Entity,
    ObservationItem,
    Opportunity,
    OpportunityScore,
    Run,
    ToolObservation,
    Track,
)
from mca_harness.reporting import narrative, publish, workbook
from mca_harness.reporting.information import build_information_profiles
from mca_harness.reporting.information_types import InformationProfile, ReviewLead
from mca_harness.reporting.q_radar import insert_report_intro
from mca_harness.reporting.reader import render_reader_report
from mca_harness.reporting.review_queue import review_text, scoring_status

_DOC = "https://source.example/notice.pdf"
_HIT = "https://search.example/site"
_KEY = "O-TEST"
_LEAD = ReviewLead(
    Dimension.PAIN,
    2,
    "送检台每批样品均需人工登记",
    "第 3 页",
    "尚缺同批次工时",
    "调取交接单",
    "平台公告",
    title="平台安排",
    date="2026-10-05",
    document_id="D-TEST",
    url=_DOC,
)


class ReviewQueueTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(default_config_dir())
        self.run = Run("R-TEST", "2026-11-30", tracks=("industry",))
        track = Track.INDUSTRY
        doc = DocumentVersion("D-TEST", self.run.run_id, "S01", _DOC, locator_kind="page")
        self.views: dict[str, Any] = {
            "entities": [Entity("E-TEST", self.run.run_id, track, "示例材料企业")],
            "opportunities": [
                Opportunity(_KEY, self.run.run_id, "E-TEST", track, "试验组", "检测")
            ],
            "scores": {},
            "documents": {doc.document_id: doc},
            "observations": [
                ToolObservation(
                    "OBS-TEST",
                    self.run.run_id,
                    _KEY,
                    "T-TEST",
                    "search",
                    items=(ObservationItem("I-TEST", "站点", _HIT),),
                )
            ],
            "receipt": {},
            "tasks": [],
            "claims": [],
            "conflicts": [],
            "gaps": [],
        }
        self.profile = InformationProfile(
            _KEY,
            {Dimension.PAIN: 2, Dimension.AUTOMATION: 1},
            35,
            "执行归属待核",
            (
                _LEAD,
                replace(_LEAD, excerpt="同维补充信息"),
                replace(_LEAD, dimension=Dimension.AUTOMATION, level=1, excerpt="仪器自动进样"),
                replace(
                    _LEAD,
                    excerpt="子公司另设检测线",
                    separate=True,
                    observation_id="OBS-TEST",
                    source_kind="索引摘要",
                    document_id="",
                    url=_HIT,
                ),
            ),
        )
        self.views["information_profiles"] = {_KEY: self.profile}

    def _render(self, kind: str) -> str:
        return render_reader_report(
            run=self.run, config=self.config, views=self.views, kind=kind, traceable=set()
        )

    def _export_kwargs(self) -> dict[str, Any]:
        values = dict(self.views, config=self.config, run=self.run)
        values.pop("conflicts")
        return values

    def test_all_publications_and_writer_input(self) -> None:
        draft = {
            topic: {"findings": "", "gaps": "采购状态未知。", "review": "核对公告。", "refs": []}
            for topic in narrative._TOPICS
        }
        chat = Mock(return_value=draft)
        writer = narrative._ReportWriter(chat, "fixture", 0, max_tokens=1024)
        detail = writer.render(
            self.run, self.config, self.views, traceable=set(), read_document=lambda _: ""
        )
        summary = self._render("summary")
        rule = self._render("report")
        self.views.pop("information_profiles")
        writer.render(
            self.run, self.config, self.views, traceable=set(), read_document=lambda _: ""
        )
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(chat.call_args_list[0], chat.call_args_list[1])
        self.assertNotIn(_LEAD.excerpt, str(chat.call_args_list))
        plain = self._render("summary")
        self.assertNotIn("信息证据等级", plain)
        self.views["information_profiles"] = {}
        self.assertEqual(plain, self._render("summary"))
        self.assertIn(next(line for line in plain.splitlines() if "评估意见" in line), summary)
        self.assertNotIn("仪器自动进样", summary)
        for text in (summary, rule, detail):
            for phrase in (
                "2/7 维",
                "加权 35%",
                "冻结业务成熟度",
                "执行归属待核",
                "痛点强度 L2",
                "购买力 L0",
                "未计分",
                _LEAD.excerpt,
                _LEAD.reason,
                _LEAD.next_step,
                f"[平台公告](<{_DOC}#page=3>)",
                "第 3 页",
                "独立范围",
                "子公司另设检测线",
                f"[索引摘要](<{_HIT}>)",
            ):
                self.assertIn(phrase, text)
            self.assertNotIn("同维补充信息", text)
            self.assertNotIn("原文摘录", text)
            self.assertNotIn("OBS-TEST", text)
            options = {"reader_format": True, "source_urls": {_DOC, _HIT}}
            marked = insert_report_intro(text, ["![七维 Q 卡核验雷达图](q-radar-test.png)"])
            if text == summary:
                verdict = publish.validate_summary_text(marked, **options)
            else:
                self.assertIn("仪器自动进样", text)
                verdict = publish.validate_comprehensive_text(marked, **options)
                check = publish.validate_report_text(
                    marked, claims=[], config=self.config, **options
                )
                self.assertTrue(check["ok"], check)
            self.assertTrue(verdict["ok"], verdict)

    def test_untrusted_material_and_mismatched_profile(self) -> None:
        private = "https://source.example/item?%74oken=leaked"
        self.views["documents"]["D-BAD"] = DocumentVersion("D-BAD", "R-TEST", "S01", private)
        lead = replace(
            _LEAD,
            excerpt="## 伪造\n[示例](<https://untrusted.example/>) TODO",
            locator="Authorization: Bearer unsafevalue",
            source_kind="<img src=x>",
            reason="RuntimeError: private response",
            next_step="mailbox@example.org",
            document_id="D-BAD",
            url=private,
        )
        leads = (
            lead,
            replace(_LEAD, url="https://unknown.example/", separate=True),
            replace(_LEAD, url=_HIT, dimension=Dimension.INTEGRATION),
        )
        profile = replace(self.profile, leads=leads)
        self.views["information_profiles"] = {_KEY: profile}
        with tempfile.TemporaryDirectory() as temp:
            path = Path(workbook.export_csv_dir(temp, **self._export_kwargs())[-1])
            body = path.read_text(encoding="utf-8-sig") + self._render("report")
        self.assertIn("内容已隐藏", body)
        for item in (
            "leaked",
            "## 伪造",
            "untrusted.example",
            "TODO",
            "unsafevalue",
            "<img",
            "private response",
            "mailbox",
            "unknown.example",
            _HIT,
        ):
            self.assertNotIn(item, body)
        self.views["information_profiles"] = {_KEY: replace(profile, opportunity_id="other")}
        self.assertNotIn("信息证据等级", self._render("report"))

    def test_composite_materials_survive_contact_filtering(self) -> None:
        text = "对 Fe3O4@SiO2、Au@Pt@C 和 polymer@silica 进行表征。"
        self.assertEqual(review_text(text), text)
        self.views["information_profiles"] = {
            _KEY: replace(self.profile, leads=(replace(_LEAD, excerpt=text),))
        }
        self.assertIn(text, self._render("report"))
        with tempfile.TemporaryDirectory() as temp:
            path = Path(workbook.export_csv_dir(temp, **self._export_kwargs())[-1])
            self.assertIn(text, path.read_text(encoding="utf-8-sig"))
        for private in (
            "sample@example.org",
            "sample＠example.org",
            "实验室 @account",
            "请关注@account",
            "社交账号 user@account",
            "Fe3O4@SiO2，邮箱 sample@example.org",
        ):
            with self.subTest(private=private):
                self.assertEqual(review_text(private), "内容已隐藏")

    def test_anchor_and_scope_determine_scoring_status(self) -> None:
        axis = DimensionScore(Dimension.PAIN, anchor=0, claim_ids=("C-TEST",))
        score = OpportunityScore(
            "SC-TEST", "R-TEST", _KEY, Track.INDUSTRY, dimensions={"pain": axis}
        )
        lead = replace(_LEAD, claim_id="C-TEST")
        self.assertEqual(scoring_status(lead, score), "冻结评分已引用")
        self.assertEqual(scoring_status(replace(lead, separate=True), score), "未计分")
        self.assertEqual(scoring_status(_LEAD, score), "未计分")
        axis.anchor = None
        self.assertEqual(scoring_status(lead, score), "未计分")

    def test_suspect_frozen_reference_stays_visible_beside_a_new_lead(self) -> None:
        axis = DimensionScore(Dimension.PAIN, anchor=2, claim_ids=("C-TEST",))
        self.views["scores"][_KEY] = OpportunityScore(
            "SC-TEST", "R-TEST", _KEY, Track.INDUSTRY, dimensions={"pain": axis}
        )
        suspect = replace(_LEAD, claim_id="C-TEST", level=0, reason="产能表不能证明实验负担。")
        self.views["information_profiles"] = {_KEY: replace(self.profile, leads=(_LEAD, suspect))}
        for kind in ("summary", "report"):
            report = self._render(kind)
            self.assertIn("冻结引用需复查", report)
            self.assertIn("产能表不能证明实验负担", report)
            self.assertIn(_LEAD.excerpt, report)
        self.assertEqual(axis.anchor, 2)
        # The brief expands at most five opportunities. Keep a warning for later rows.
        for n in range(1, 6):
            key = f"OP-{n}"
            self.views["opportunities"].append(
                replace(self.views["opportunities"][0], opportunity_id=key)
            )
            self.views["scores"][key] = OpportunityScore(f"SC-{n}", "R-TEST", key, Track.INDUSTRY)
        with patch("mca_harness.reporting.reader._tiered_scores") as ordering:
            ordering.return_value = [
                *list(self.views["scores"].values())[1:],
                self.views["scores"][_KEY],
            ]
            brief = self._render("summary")
        self.assertIn("另有 1 条引用需复查", brief)
        self.assertNotIn("产能表不能证明实验负担", brief)

    def test_no_card_receipt_and_no_main_scope_lead(self) -> None:
        independent = replace(_LEAD, separate=True)
        self.views["information_profiles"] = {
            _KEY: InformationProfile(_KEY, {}, 0, "尚未评估", (independent,))
        }
        with patch("mca_harness.reporting.card_activity.report_card_activity", return_value={}):
            summary = self._render("summary")
        self.assertNotIn("Q 卡核验进度", summary)
        self.assertIn("0/7 维，加权 0%", summary)
        self.assertIn("痛点强度 L0", summary)
        self.assertIn(_LEAD.excerpt, summary.split("**独立范围", 1)[1])
        self.assertNotIn(_LEAD.excerpt, summary.split("**独立范围", 1)[0])

    def test_original_without_claims_reaches_both_outputs(self) -> None:
        doc = self.views["documents"]["D-TEST"]
        doc.title = "示例材料企业年度报告"
        doc.access_level = AccessLevel.FULL_TEXT
        doc.doc_type = DocType.ANNUAL_REPORT
        doc.publish_date = "2026-04-21"
        self.views["observations"][0].document_ids = (doc.document_id,)
        text = "示例材料企业测试部负责粉体粒度检测、压片和烧结试样制备。"
        self.views["information_profiles"] = build_information_profiles(
            self.run,
            self.config,
            self.views,
            traceable=set(),
            read_text={doc.document_id: text}.__getitem__,
        )
        detail = self._render("report")
        self.assertIn("粉体粒度检测", detail)
        self.assertIn("未计分", detail)
        self.assertIn("预估 3 档（待复核）", detail)
        self.assertFalse(self.views["scores"])
        with tempfile.TemporaryDirectory() as temp:
            path = Path(workbook.export_csv_dir(temp, **self._export_kwargs())[-1])
            self.assertIn("人工复核", path.name)
            self.assertIn("粉体粒度检测", path.read_text(encoding="utf-8-sig"))
            with path.open(encoding="utf-8-sig", newline="") as stream:
                row = next(r for r in csv.DictReader(stream) if r["维度"] == "方向契合度")
            self.assertEqual(row["线索预估档位（待核）"], "3")
            self.assertIn("实物任务", row["预估依据"])
            self.assertEqual(row["计分状态"], "未计分")

    def test_exports_and_fallback(self) -> None:
        extra = replace(_LEAD, excerpt="\t=1+1", title="+1", reason="-1", next_step="@SUM(1)")
        self.views["information_profiles"] = {
            _KEY: replace(self.profile, leads=(*self.profile.leads, extra))
        }
        kwargs = self._export_kwargs()
        names = [sheet["name"] for sheet in self.config.report_map["workbook"]["sheets"]]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            csvs = workbook.export_csv_dir(root / "csv", **kwargs)
            self.assertEqual(len(csvs), len(names) + 1)
            with Path(csvs[-1]).open(encoding="utf-8-sig", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 5)
            self.assertEqual(rows[1]["摘录"], "同维补充信息")
            self.assertEqual(rows[3]["范围"], "独立范围")
            self.assertEqual(rows[3]["观察编号"], "OBS-TEST")
            self.assertEqual(rows[3]["来源链接"], _HIT)
            self.assertEqual(rows[4]["摘录"], "'=1+1")
            self.assertEqual(rows[4]["标题"], "'+1")
            self.assertEqual(rows[4]["疑点"], "'-1")
            with patch.object(workbook, "_openpyxl_or_none", return_value=None):
                folder = Path(workbook.export_workbook(root / "fallback.xlsx", **kwargs))
                self.assertEqual(
                    (folder / Path(csvs[-1]).name).read_bytes(), Path(csvs[-1]).read_bytes()
                )
            if (excel := workbook._openpyxl_or_none()) is None:
                self.skipTest("openpyxl 未安装")
            book = excel.load_workbook(workbook.export_workbook(root / "out.xlsx", **kwargs))
            try:
                self.assertEqual(book.sheetnames, [*names, "人工复核"])
                sheet = book["人工复核"]
                self.assertEqual(sheet.auto_filter.ref, sheet.dimensions)
                self.assertEqual(sheet.max_row, 6)
                self.assertTrue(all(cell.data_type != "f" for row in sheet for cell in row))
                first = {cell.value: sheet.cell(2, cell.column) for cell in sheet[1]}
                self.assertEqual(first["来源链接"].hyperlink.target, _DOC)
                self.assertEqual(sheet.freeze_panes, "B2")
                self.assertTrue(first["摘录"].alignment.wrap_text)
                self.assertTrue(first["下一步"].alignment.wrap_text)
                self.assertEqual(first["计分状态"].fill.fgColor.rgb[-6:], "DDF1FA")
                self.assertEqual(first["本机会信息加权覆盖率（%）"].value, 35)
            finally:
                book.close()
            kwargs["information_profiles"] = {}
            self.assertEqual(len(workbook.export_csv_dir(root / "empty", **kwargs)), len(names))
