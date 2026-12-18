"""Unit tests for mca_harness.reporting (report + workbook).

Offline, deterministic, fixture-driven: the frozen ledger view is constructed by
hand and the configuration comes from the versioned JSON files (read directly so
a concurrent edit of an unrelated config file cannot break these tests).
"""

from __future__ import annotations

import copy
import csv
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness.config import Policy, Thresholds  # noqa: E402  (core layer, read-only)
from mca_harness.domain import (  # noqa: E402
    DIMENSIONS,
    AccessLevel,
    BusinessWorkflow,
    Claim,
    ClaimStatus,
    Conflict,
    Dimension,
    DimensionScore,
    DocType,
    DocumentVersion,
    Entity,
    Gap,
    Opportunity,
    OpportunityScore,
    QueryTask,
    ResearchStatus,
    Run,
    Tier,
    Track,
    WindowStatus,
    WorkflowStep,
)
from mca_harness.errors import ConfigError, ContractError, StoreError  # noqa: E402
from mca_harness.reporting import (  # noqa: E402
    export_csv_dir,
    export_workbook,
    render_summary,
    render_track_report,
    traceability_check,
)
from mca_harness.reporting import workbook as workbook_module  # noqa: E402
from mca_harness.reporting.comprehensive import render_comprehensive_report  # noqa: E402
from mca_harness.reporting.narrative import _ReportWriter, _TOPICS  # noqa: E402
from mca_harness.reporting.publish import validate_report_text, validate_summary_text  # noqa: E402
from mca_harness.reporting.reader import render_reader_report  # noqa: E402
from mca_harness.reporting.report import business_workflow_lines, business_workflow_wait_reason  # noqa: E402


# --------------------------------------------------------------------------- #
# configuration stub (reads versioned JSON, avoids full load_config)
# --------------------------------------------------------------------------- #
def _read_config_json(name: str):
    with open(ROOT / "config" / name, "r", encoding="utf-8") as handle:
        return json.load(handle)


class _StubRubric:
    def __init__(self) -> None:
        raw = _read_config_json("rubric.v1.json")
        self.weights = dict(raw.get("weights", {}))
        self.dimensions = dict(raw.get("dimensions", {}))
        self.version = str(raw.get("version", "1.0.0"))


class _StubPlaybook:
    def __init__(self, track: str) -> None:
        self.track = track
        self.first_round = ("Q01", "Q04")
        self.targeted_rounds = ("Q03", "Q06")
        self.handoff_fields = ("对象", "执行单元", "机会", "目标判断", "缺口", "停止原因")
        self.stop_conditions = ("连续一轮无新增可用事实", "预算耗尽")


class _StubConfig:
    def __init__(self) -> None:
        self.report_map = _read_config_json("report_map.v1.json")
        thresholds_raw = _read_config_json("thresholds.v1.json")
        thresholds_raw["qualification"].pop("academic_evidence_workflow", None)
        thresholds_raw["qualification"].pop("industry_evidence_workflow", None)
        self.thresholds = Thresholds(version=str(thresholds_raw.get("version", "1.0.0")),
                                     raw=thresholds_raw)
        policy_raw = _read_config_json("policy.v1.json")
        self.policy = Policy(version=str(policy_raw.get("version", "1.0.0")), raw=policy_raw)
        self.rubric = _StubRubric()
        self.playbooks = {"academic": _StubPlaybook("academic"),
                          "industry": _StubPlaybook("industry")}
        self.device_table = None
        self.digest = "cfg-digest-report-tests"
        self.versions = {"rubric": "1.0.0", "thresholds": "1.0.0"}


# --------------------------------------------------------------------------- #
# frozen-view fixture
# --------------------------------------------------------------------------- #
_ACADEMIC_ANCHOR = 3
_INDUSTRY_ANCHOR = 4

_ACADEMIC_KEYS = {
    Dimension.DIRECTION: ("DIR-MENTION", "direction.mention"),
    Dimension.PAIN: ("PAIN-CLAIM-ONLY", "pain.claim_only"),
    Dimension.PURCHASING_POWER: ("PUR-WEAK", "purchase.weak_signal"),
    Dimension.AUTOMATION: ("AUTO-MENTION", "automation.mention"),
    Dimension.WILLINGNESS: ("WIL-GENERIC", "willingness.generic_news"),
    Dimension.INTEGRATION: ("INT-GENERIC", "integration.generic"),
    Dimension.COMPLIANCE: ("COMP-GENERIC", "compliance.generic"),
}


def _make_document(document_id: str, run_id: str, *, publisher: str,
                   publish_date: str = "2026-03-01") -> DocumentVersion:
    return DocumentVersion(
        document_id=document_id,
        run_id=run_id,
        source_id="S01",
        url=f"https://example.edu.cn/{document_id}.html",
        publisher=publisher,
        title=f"{publisher} 公开记录",
        doc_type=DocType.NEWS,
        source_family=f"{publisher}:public",
        publish_date=publish_date,
        fetched_at="2026-11-25T06:00:00Z",
        content_fingerprint=f"fp-{document_id}",
        access_level=AccessLevel.FULL_TEXT,
        locator_kind="paragraph",
        text_chars=1200,
    )


def _make_claim(claim_id: str, opportunity: Opportunity, entity: Entity,
                dimension: Dimension, document_id: str, *, index: int = 0,
                quote: str | None = None,
                status: ClaimStatus = ClaimStatus.ACCEPTED) -> Claim:
    judgment_key, fact_class = _ACADEMIC_KEYS[dimension]
    return Claim(
        claim_id=claim_id,
        run_id=opportunity.run_id,
        opportunity_id=opportunity.opportunity_id,
        entity_id=entity.entity_id,
        judgment_key=judgment_key,
        dimension=dimension,
        fact=f"{dimension.value_cn}：公开记录中的第 {index} 条事实。",
        quote=quote or f"这是第 {index} 条可在公开原件中精确定位的证据摘记，长度足够。",
        locator="p1 第2段",
        document_id=document_id,
        source_id="S01",
        support="support",
        claim_scope="unit",
        applicable_unit=entity.primary_unit or entity.canonical_name,
        fact_class=fact_class,
        status=status,
        reason_code="OK_ACCEPTED",
        validated_anchor=3,
        proposer="rule-reader",
        evidence_independence_key=f"family-{document_id}",
        created_at="2026-11-25T00:00:00",
        verified_at="2026-11-25T00:00:00",
    )


def _make_score(opportunity: Opportunity, anchor: int, claim_ids_by_dim: dict[str, tuple],
                *, tier: Tier, rank: int,
                evidence_digest: str, qualification: dict) -> OpportunityScore:
    config = _StubConfig()
    weights = config.rubric.weights[opportunity.track.value]
    dimensions: dict[str, DimensionScore] = {}
    total = 0.0
    for dimension in DIMENSIONS:
        claim_ids = tuple(claim_ids_by_dim[dimension.value])
        dimensions[dimension.value] = DimensionScore(
            dimension=dimension,
            anchor=anchor,
            claim_ids=claim_ids,
            fact_classes=(_ACADEMIC_KEYS[dimension][1],),
        )
        total += weights[dimension.value] * anchor / 5
    return OpportunityScore(
        score_id=f"SC-{opportunity.opportunity_id}",
        run_id=opportunity.run_id,
        opportunity_id=opportunity.opportunity_id,
        track=opportunity.track,
        dimensions=dimensions,
        s=total,
        l=total,
        u=total,
        coverage=1.0,
        complete=True,
        tier=tier,
        rank=rank,
        reasons=(),
        risk=(),
        qualification=qualification,
        window_status=opportunity.window_status.value,
        evidence_digest=evidence_digest,
        config_digest="cfg-digest-report-tests",
        ordering={"total_desc": total},
        computed_at="2026-11-25T00:00:00",
    )


def build_view() -> dict:
    """One academic and one industry opportunity with seven accepted claims each."""
    config = _StubConfig()
    run = Run(
        run_id="R-REP-0001",
        cutoff_date="2026-11-25",
        tracks=("academic", "industry"),
        material_scope=("电池正极与固态电解质",),
        roster_version="roster-v1",
        config_digest="cfg-digest-report-tests",
        created_at="2026-11-25T00:00:00",
        device_table_version=None,
    )
    receipt = {
        "run_id": run.run_id,
        "track": "academic",
        "raw_rows": 441,
        "valid_entities": 378,
        "duplicate_rows": 55,
        "clarify_rows": 8,
        "unsupported_rows": 0,
        "not_sampled_rows": 358,
        "sampled_entities": 20,
        "opportunity_splits": 20,
        "closure_ok": True,
        "closure_equation": "原始行 441 = 有效对象 378 + 重复合并 55 + 待澄清 8 + 暂不支持 0",
        "tracks": ["academic", "industry"],
        "input_kind": "workbook",
        "input_path": "dataset/materials_talent_roster.xlsx",
        "sampling_note": "有效对象 378 > 阈值 100：固定种子 20261125 抽取 20 个；其余 358 个未抽中。",
        "sheets": [{"sheet": "材料领域院士", "kind": "academic", "raw_rows": 140,
                    "valid": 139, "duplicates": 0, "clarify": 1, "unsupported": 0}],
        "clarifications": [{"sheet": "材料领域院士", "row_no": 6, "name": "李四",
                            "unit": "北京大学", "reason": "同名不同单位且缺少可消歧字段（出生年）"}],
        "warnings": [],
    }
    academic_entity = Entity(
        entity_id="E-ACA-00001", run_id=run.run_id, track=Track.ACADEMIC,
        canonical_name="张三", primary_unit="清华大学", raw_row_no=5,
        identity_status="pending", material_direction="高分子材料",
        title_label="教授", attrs={"research_direction": "高分子材料",
                                   "primary_source": "两院官方简介"},
        created_at=run.created_at,
    )
    industry_entity = Entity(
        entity_id="E-IND-00001", run_id=run.run_id, track=Track.INDUSTRY,
        canonical_name="示例新材料股份有限公司", primary_unit="示例新材料股份有限公司",
        raw_row_no=5, identity_status="verified", material_direction="电池正极与前驱体",
        attrs={"revenue_cny_100m": 120.5, "revenue_currency": "CNY",
               "revenue_scope": "group", "stock_code": "600000"},
        created_at=run.created_at,
    )
    academic_opp = Opportunity(
        opportunity_id="O-ACA-00001-01", run_id=run.run_id, entity_id=academic_entity.entity_id,
        track=Track.ACADEMIC, execution_unit="清华大学", experiment_stage="待定位",
        opportunity_type="research_task", title="张三：首轮研究机会",
        research_status=ResearchStatus.FROZEN, window_status=WindowStatus.IN_RESEARCH,
        created_at=run.created_at, updated_at=run.created_at,
    )
    industry_opp = Opportunity(
        opportunity_id="O-IND-00001-01", run_id=run.run_id, entity_id=industry_entity.entity_id,
        track=Track.INDUSTRY, execution_unit="示例新材料股份有限公司", experiment_stage="待定位",
        opportunity_type="research_task", buyer="示例新材料股份有限公司",
        title="示例新材料：首轮研究机会", research_status=ResearchStatus.FROZEN,
        window_status=WindowStatus.OPEN_SOLICITATION,
        created_at=run.created_at, updated_at=run.created_at,
    )
    documents = [
        _make_document("D-ACA-0001", run.run_id, publisher="清华大学"),
        _make_document("D-IND-0001", run.run_id, publisher="示例新材料股份有限公司",
                       publish_date="2026-04-21"),
    ]
    claims: list[Claim] = []
    academic_claim_ids: dict[str, tuple[str, ...]] = {}
    industry_claim_ids: dict[str, tuple[str, ...]] = {}
    for index, dimension in enumerate(DIMENSIONS):
        claim_id = f"C-ACA-{index + 1:04d}"
        claims.append(_make_claim(claim_id, academic_opp, academic_entity, dimension,
                                  "D-ACA-0001", index=index))
        academic_claim_ids[dimension.value] = (claim_id,)
    for index, dimension in enumerate(DIMENSIONS):
        claim_id = f"C-IND-{index + 1:04d}"
        claims.append(_make_claim(claim_id, industry_opp, industry_entity, dimension,
                                  "D-IND-0001", index=index + 10))
        industry_claim_ids[dimension.value] = (claim_id,)
    academic_score = _make_score(
        academic_opp, _ACADEMIC_ANCHOR, academic_claim_ids, tier=Tier.VERIFY, rank=2,
        evidence_digest="digest-academic",
        qualification={"status": "pending", "reasons": ["营收/项目经费待核"]})
    industry_score = _make_score(
        industry_opp, _INDUSTRY_ANCHOR, industry_claim_ids, tier=Tier.PRIORITY, rank=1,
        evidence_digest="digest-industry",
        qualification={"status": "pass", "revenue": 120.5, "revenue_scope": "group"})
    gaps = [
        Gap(gap_id="G-ACA-0001", run_id=run.run_id, opportunity_id=academic_opp.opportunity_id,
            reason_code="R_DATE_MISSING", description="购买力缺证：缺可对应的执行单元项目经费",
            dimension=Dimension.PURCHASING_POWER, judgment_key="PUR-WEAK",
            suggested_cards=("Q08", "Q16"), priority=150.0),
        Gap(gap_id="G-IND-0001", run_id=run.run_id, opportunity_id=industry_opp.opportunity_id,
            reason_code="R_DEVICE_TABLE_REQUIRED", description="集成维度 4 分需公司设备表版本",
            dimension=Dimension.INTEGRATION, judgment_key="INT-BOTH-SIDES",
            suggested_cards=("Q20",), priority=100.0),
    ]
    conflicts = [
        Conflict(conflict_id="CF-ACA-0001", run_id=run.run_id,
                 opportunity_id=academic_opp.opportunity_id, judgment_key="PAIN-CLAIM-ONLY",
                 claim_ids=(academic_claim_ids[Dimension.PAIN.value][0],
                            academic_claim_ids[Dimension.WILLINGNESS.value][0]),
                 status="open"),
    ]
    tasks = [
        QueryTask(task_id="T-ACA-0001", run_id=run.run_id,
                  opportunity_id=academic_opp.opportunity_id, card_id="Q01",
                  target_gap="方向与实物边界", tool="search_papers", sources=("S01", "S02"),
                  status="done", idempotency_key="idem-aca-1"),
        QueryTask(task_id="T-IND-0001", run_id=run.run_id,
                  opportunity_id=industry_opp.opportunity_id, card_id="Q15",
                  target_gap="采购窗口", tool="search_records", sources=("S08",),
                  status="blocked", stop_reason="S_ACCESS_BLOCKED",
                  idempotency_key="idem-ind-1"),
    ]

    class _FakeObservation:
        def __init__(self, obs_id: str, task_id: str, opp_id: str, document_id: str) -> None:
            self.observation_id = obs_id
            self.run_id = run.run_id
            self.opportunity_id = opp_id
            self.task_id = task_id
            self.tool = "search_papers"
            self.status = "ok"
            self.per_source = {"S01": "ok", "S02": "empty"}
            self.items = (object(), object())
            self.document_ids = (document_id,)
            self.request_count = 2
            self.latency_ms = 150
            self.stop_reason = None

    observations = [
        _FakeObservation("TO-ACA-0001", "T-ACA-0001", academic_opp.opportunity_id,
                         "D-ACA-0001"),
        _FakeObservation("TO-IND-0001", "T-IND-0001", industry_opp.opportunity_id,
                         "D-IND-0001"),
    ]
    scores = {academic_opp.opportunity_id: academic_score,
              industry_opp.opportunity_id: industry_score}
    return {
        "config": config,
        "run": run,
        "receipt": receipt,
        "entities": [academic_entity, industry_entity],
        "opportunities": [academic_opp, industry_opp],
        "claims": claims,
        "documents": documents,
        "scores": scores,
        "gaps": gaps,
        "conflicts": conflicts,
        "observations": observations,
        "tasks": tasks,
    }


def render(view: dict, track: str = "academic", generated_at: str = "2026-11-25T12:00:00") -> str:
    return render_track_report(
        run=view["run"], receipt=view["receipt"], entities=view["entities"],
        opportunities=view["opportunities"], claims=view["claims"],
        documents=view["documents"], scores=view["scores"], gaps=view["gaps"],
        conflicts=view["conflicts"], observations=view["observations"],
        tasks=view["tasks"], config=view["config"], track=track,
        generated_at=generated_at,
    )


def _rebuild_score(view: dict, opportunity_id: str, **overrides) -> None:
    score = copy.deepcopy(view["scores"][opportunity_id])
    for key, value in overrides.items():
        setattr(score, key, value)
    view["scores"][opportunity_id] = score


def _claim_map(view: dict) -> dict[str, Claim]:
    return {claim.claim_id: claim for claim in view["claims"]}


# --------------------------------------------------------------------------- #
# traceability
# --------------------------------------------------------------------------- #
class TraceabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.opp = "O-ACA-00001-01"

    def check(self):
        return traceability_check(scores=self.view["scores"], claims=self.view["claims"],
                                  documents=self.view["documents"], config=self.view["config"])

    def test_valid_view_passes(self) -> None:
        self.assertEqual([], self.check())

    def test_report_allows_intent_ahead_of_material_task_only_with_parallel_scope(self) -> None:
        qualification = self.view["config"].thresholds.raw["qualification"]
        score = self.view["scores"][self.opp]
        for parallel, bound, has_evidence, valid in (
                (False, True, True, False), (True, False, True, False),
                (True, True, False, False), (True, True, True, True)):
            with self.subTest(parallel=parallel, bound=bound, has_evidence=has_evidence):
                qualification["parallel_evidence_workflow"] = parallel
                intent_claims = score.dimensions["willingness"].claim_ids if has_evidence else ()
                score.academic_workflow = BusinessWorkflow(
                    WorkflowStep("pending", "材料任务待核"),
                    WorkflowStep("passed", "改造意愿已核", intent_claims),
                    WorkflowStep("pending", "需补实际瓶颈"),
                    scope_bound=bound,
                )
                self.assertEqual(not self.check(), valid)
                if valid:
                    self.assertIn("② 改造意愿已核", business_workflow_wait_reason(score))

    def test_report_shows_early_need_research_before_intent_passes(self) -> None:
        qualification = self.view["config"].thresholds.raw["qualification"]
        qualification.update(parallel_evidence_workflow=True, academic_evidence_workflow=True)
        score = self.view["scores"][self.opp]
        score.academic_workflow = BusinessWorkflow(
            WorkflowStep("pending", "材料任务待核"), WorkflowStep("pending", "补采购窗口"),
            WorkflowStep("waiting", "可收集实际使用记录"), scope_bound=True,
        )
        opportunities = {op.opportunity_id: op for op in self.view["opportunities"]}
        lines = business_workflow_lines(opportunities, self.view["scores"], _claim_map(self.view), self.view["config"])
        report = "\n".join(lines)
        self.assertIn("归属已核，任务待补", report)
        self.assertIn("可预研，正式需求待核", report)
        reason = business_workflow_wait_reason(score)
        self.assertIn("② 补采购窗口", reason)
        self.assertIn("③ 可收集实际使用记录", reason)
        self.assertEqual([], self.check())

    def test_unknown_claim_rejected(self) -> None:
        score = self.view["scores"][self.opp]
        score.dimensions["pain"].claim_ids = ("C-NOT-EXIST",)
        problems = self.check()
        self.assertTrue(any("C-NOT-EXIST" in problem and "不在冻结证据集" in problem
                            for problem in problems), problems)

    def test_rejected_claim_rejected(self) -> None:
        _claim_map(self.view)["C-ACA-0002"].status = ClaimStatus.REJECTED
        problems = self.check()
        self.assertTrue(any("C-ACA-0002" in problem and "不能作为评分依据" in problem
                            for problem in problems), problems)

    def test_missing_document_rejected(self) -> None:
        _claim_map(self.view)["C-ACA-0001"].document_id = "D-NOT-EXIST"
        problems = self.check()
        self.assertTrue(any("D-NOT-EXIST" in problem and "不在冻结文档集" in problem
                            for problem in problems), problems)

    def test_short_quote_rejected(self) -> None:
        _claim_map(self.view)["C-ACA-0001"].quote = "太短"
        problems = self.check()
        self.assertTrue(any("原文摘记过短" in problem for problem in problems), problems)

    def test_anchor_without_claim_rejected(self) -> None:
        self.view["scores"][self.opp].dimensions["direction"].claim_ids = ()
        problems = self.check()
        self.assertTrue(any("未绑定任何 claim_id" in problem for problem in problems), problems)

    def test_formal_score_with_missing_dimension_rejected(self) -> None:
        del self.view["scores"][self.opp].dimensions["compliance"]
        problems = self.check()
        self.assertTrue(any("缺少维度 compliance" in problem for problem in problems), problems)

    def test_rank_without_formal_score_rejected(self) -> None:
        _rebuild_score(self.view, self.opp, s=None, complete=False, coverage=None,
                       tier=None, rank=3)
        problems = self.check()
        self.assertTrue(any("无正式总分却赋了名次" in problem for problem in problems), problems)

    def test_total_mismatch_rejected(self) -> None:
        _rebuild_score(self.view, self.opp, s=99.0)
        problems = self.check()
        self.assertTrue(any("复算" in problem for problem in problems), problems)

    def test_active_quote_with_metadata_access_rejected(self) -> None:
        for document in self.view["documents"]:
            if document.document_id == "D-ACA-0001":
                document.access_level = AccessLevel.METADATA
        problems = self.check()
        self.assertTrue(any("读取层级为 metadata" in problem for problem in problems), problems)

    def test_only_a_same_cutoff_day_shared_catalog_background_can_use_observation_date(self) -> None:
        from mca_harness.reporting.publish import check_original_evidence

        claim = _claim_map(self.view)["C-ACA-0001"]
        claim.judgment_key = "AUT-MENTION"
        claim.support = "background"
        claim.validated_anchor = None
        claim.quote = "设备名称：粉末X射线衍射仪"
        claim.locator = "登记字段：设备名称"
        document = next(doc for doc in self.view["documents"] if doc.document_id == claim.document_id)
        document.publish_date = None
        document.fetched_at = "2026-11-24T18:30:00Z"
        document.source_id = "S08"
        document.doc_type = DocType.FACILITY_NOTICE
        document.access_level = AccessLevel.ARTICLE_TEXT
        document.identifiers = {"facility_scope": "shared_inventory", "facility_record_id": "15",
                                "facility_name": "粉末X射线衍射仪", "catalog_institution": "测试大学"}
        documents = {document.document_id: document}

        def inspect(cutoff="2026-11-25", read=lambda _: "设备名称：粉末X射线衍射仪"):
            return check_original_evidence([claim], documents, read_text=read, min_quote=8, cutoff=cutoff)

        self.assertEqual(inspect(), ([], {claim.claim_id}))
        self.assertIn("日期依据", inspect("2026-11-24")[0][0])
        self.assertIn("冻结正文定位", inspect(read=lambda _: "设备名称：其他试验仪器")[0][0])

        def bad_fingerprint(_document_id):
            raise StoreError("原件指纹不一致")

        self.assertIn("原件指纹不一致", inspect(read=bad_fingerprint)[0][0])
        claim.support = "support"
        self.assertIn("日期依据", inspect()[0][0])
        claim.support = "background"
        document.source_id = "S40"
        self.assertIn("日期依据", inspect()[0][0])


# --------------------------------------------------------------------------- #
# track report
# --------------------------------------------------------------------------- #
class TrackReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.config = self.view["config"]
        self.sections = list(self.config.report_map["sections"])

    def test_executive_summary_precedes_eight_sections(self) -> None:
        markdown = render(self.view)
        self.assertIn("## 0. 执行摘要（先看这一页）", markdown)
        self.assertIn("### 机会速览", markdown)
        self.assertIn("### 来源与阻塞", markdown)
        self.assertLess(markdown.index("## 0."), markdown.index("## 1."))

    def test_eight_sections_present_in_order(self) -> None:
        markdown = render(self.view)
        positions = []
        for section in self.sections:
            title = f"## {section['no']}. {section['title']}"
            self.assertIn(title, markdown)
            positions.append(markdown.index(title))
        self.assertEqual(sorted(positions), positions)
        self.assertEqual(8, len(self.sections))

    def test_evidence_ids_and_documents_appear(self) -> None:
        markdown = render(self.view)
        self.assertIn("C-ACA-0001", markdown)
        self.assertIn("D-ACA-0001", markdown)
        self.assertIn("C-ACA-0007", markdown)
        self.assertIn("claim_id/document_id", markdown)

    def test_long_demand_card_preserves_complete_evidence_bindings(self) -> None:
        from mca_harness.reporting.publish import validate_report_text

        example = next(claim for claim in self.view["claims"] if claim.opportunity_id == "O-ACA-00001-01")
        new_claims = []
        for seq in range(1, 10):
            claim = copy.copy(example)
            claim.claim_id = f"C-O-ACA-00001-01-{seq:04d}"
            new_claims.append(claim)
        self.view["claims"].extend(new_claims)
        markdown = render(self.view)
        evidence_row = next(line for line in markdown.splitlines() if line.startswith("| 依据证据 ID |"))
        for claim in new_claims:
            self.assertIn(f"{claim.claim_id}（{claim.document_id}）", evidence_row)
        result = validate_report_text(markdown, claims=self.view["claims"], config=self.view["config"])
        self.assertTrue(result["ok"], result["errors"])

    def test_inference_is_labelled(self) -> None:
        markdown = render(self.view)
        self.assertIn("假设/待核", markdown)
        self.assertNotIn("chain-of-thought", markdown)

    def test_scores_and_tiers_rendered(self) -> None:
        markdown = render(self.view)
        self.assertIn("总分 S：60", markdown)
        self.assertIn("待验证名单", markdown)
        self.assertIn("名次", markdown)
        self.assertIn("O-ACA-00001-01", markdown)

    def test_research_table_shows_first_and_retry_versions(self) -> None:
        first = self.view["tasks"][0]
        retry = replace(first, task_id="T-ACA-0002", idempotency_key="idem-aca-2", query_version=2)
        self.view["tasks"].append(retry)
        table = render(self.view).split("### 3.1 检索任务", 1)[1].split("### 3.2", 1)[0]
        self.assertIn("| 卡号 | 尝试版本 | 目标缺口 |", table)
        for task in (first, retry):
            self.assertIn(f"| {task.task_id} | {task.opportunity_id} | Q01 | {task.query_version} |", table)

    def test_empty_sections_use_configured_marker(self) -> None:
        empty_view = build_view()
        empty_view["entities"] = []
        empty_view["opportunities"] = []
        empty_view["claims"] = []
        empty_view["documents"] = []
        empty_view["scores"] = {}
        empty_view["gaps"] = []
        empty_view["conflicts"] = []
        empty_view["observations"] = []
        empty_view["tasks"] = []
        markdown = render(empty_view)
        for section in self.sections[1:]:
            self.assertIn(section["empty"], markdown,
                          msg=f"section {section['id']} missing empty marker")
        self.assertIn("无／不适用", markdown)
        table = markdown.split("### 3.1 检索任务", 1)[1].split("\n## ", 1)[0]
        self.assertIn("| 卡号 | 尝试版本 | 目标缺口 |", table)
        self.assertEqual(sum(line.startswith("| ") for line in table.splitlines()), 2)

    def test_track_filtering_keeps_tracks_separate(self) -> None:
        academic = render(self.view, "academic")
        industry = render(self.view, "industry")
        self.assertNotIn("示例新材料股份有限公司", academic)
        self.assertNotIn("张三", industry)
        self.assertIn("C-IND-0001", industry)
        self.assertNotIn("C-ACA-0001", industry)
        self.assertIn("优先名单", industry)
        self.assertIn("80", industry)

    def test_render_is_deterministic(self) -> None:
        self.assertEqual(render(self.view), render(self.view))

    def test_traceability_failure_raises_contract_error(self) -> None:
        _claim_map(self.view)["C-ACA-0003"].status = ClaimStatus.PROPOSED
        with self.assertRaises(ContractError):
            render(self.view)

    def test_broken_report_map_raises_config_error(self) -> None:
        view = build_view()
        view["config"].report_map = {"sections": []}
        with self.assertRaises(ConfigError):
            render(view)

    def test_unsampled_entities_are_summarised_not_listed(self) -> None:
        view = build_view()
        from mca_harness.domain import Entity
        view["entities"].append(Entity(
            entity_id="E-ACA-00002", run_id=view["run"].run_id, track=Track.ACADEMIC,
            canonical_name="未抽中学者", primary_unit="北京大学", raw_row_no=6,
            identity_status="pending"))
        markdown = render(view)
        self.assertNotIn("未抽中学者", markdown)
        self.assertIn("未抽中 1 个记为未评估", markdown)

    def test_qualification_revenue_mapping_is_readable(self) -> None:
        # industry: nested revenue dict must be expanded with field names
        industry_view = build_view()
        industry_score = industry_view["scores"]["O-IND-00001-01"]
        industry_score.qualification = {
            "status": "pass",
            "revenue": {"cny_100m": 2032.35, "currency": "CNY",
                        "fiscal_year": "2025", "scope": "group",
                        "basis": "entity.attrs"},
        }
        industry_markdown = render(industry_view, "industry")
        self.assertIn("集团合并口径 2032.35 亿元（CNY，财年 2025）", industry_markdown)
        self.assertNotIn("{'basis'", industry_markdown)
        self.assertNotIn("营收 2032.35 亿元{'", industry_markdown)

        # academic: empty revenue dict must not leak “{}”
        academic_view = build_view()
        academic_view["scores"]["O-ACA-00001-01"].qualification = {
            "status": "pass", "revenue": {},
        }
        academic_markdown = render(academic_view, "academic")
        self.assertIn("营收未披露（待核）", academic_markdown)
        self.assertNotIn("{}", academic_markdown)

    def test_soft_risk_code_is_not_an_exclusion_reason(self) -> None:
        view = build_view()
        view["scores"]["O-ACA-00001-01"].risk = ("COMPLIANCE_LOW",)
        markdown = render(view)
        profile = markdown[markdown.index("## 2."):markdown.index("## 3.")]
        self.assertNotIn("COMPLIANCE_LOW", profile)
        risk_section = markdown[markdown.index("## 7."):markdown.index("## 8.")]
        self.assertIn("合规与数据安全证据偏低", risk_section)
        self.assertIn("权限、留存与部署边界尚不可审查", risk_section)
        self.assertIn("待核风险", risk_section)
        self.assertIn("禁项（ban）：无／不适用", risk_section)

    def test_hard_exclusion_shows_in_profile_and_ban(self) -> None:
        from mca_harness.domain import WindowStatus
        view = build_view()
        view["opportunities"][0].window_status = WindowStatus.AWARDED
        view["scores"]["O-ACA-00001-01"].qualification = {
            "status": "fail", "reasons": ({"code": "REVENUE_BELOW", "detail": "2025 年营收低于门槛"},),
        }
        view["scores"]["O-ACA-00001-01"].risk = ("COMPLIANCE_BLOCKED",)
        markdown = render(view)
        profile = markdown[markdown.index("## 2."):markdown.index("## 3.")]
        self.assertIn("窗口已中标", profile)
        self.assertIn("资格不通过", profile)
        self.assertIn("硬阻断", profile)
        self.assertIn("REVENUE_BELOW", profile)
        self.assertIn("2025 年营收低于门槛", profile)
        self.assertNotIn("{", profile)  # no raw dict repr may leak into the report
        risk_section = markdown[markdown.index("## 7."):markdown.index("## 8.")]
        self.assertIn("硬阻断", risk_section)
        self.assertIn("禁项（ban）", risk_section)
        self.assertNotIn("禁项（ban）：无／不适用", risk_section)

    def test_next_question_column_is_actionable(self) -> None:
        markdown = render(self.view)
        next_section = markdown[markdown.index("## 8."):]
        self.assertIn("按建议卡 Q08、Q16 补证：", next_section)
        self.assertIn("购买力缺证", next_section)
        self.assertIn("R_DATE_MISSING", next_section)

    def test_source_status_dict_is_readable(self) -> None:
        view = build_view()
        view["observations"][0].per_source = {
            "S01": {"status": "empty", "count": 0, "error": None, "limited": False},
            "S02": {"status": "blocked", "count": 0, "error": "预算耗尽", "limited": True},
        }
        markdown = render(view)
        research = markdown[markdown.index("## 3."):markdown.index("## 4.")]
        self.assertIn("S01:empty", research)
        self.assertIn("S02:blocked（受限，预算耗尽）", research)
        self.assertNotIn("{'status'", research)

    def test_window_gap_dimension_and_stop_reason(self) -> None:
        from mca_harness.domain import Gap
        view = build_view()
        view["gaps"].append(Gap(
            gap_id="G-ACA-WINDOW", run_id=view["run"].run_id,
            opportunity_id="O-ACA-00001-01", reason_code="G_WINDOW_UNKNOWN",
            description="窗口未核：尚未确认本机会的采购/建设窗口状态与有效期限"))
        markdown = render(view)
        next_section = markdown[markdown.index("## 8."):]
        self.assertIn("| 窗口 |", next_section)
        self.assertEqual(1, next_section.count("G_WINDOW_UNKNOWN"))
        self.assertIn("补证：窗口未核", next_section)

    def test_no_python_dict_repr_leaks(self) -> None:
        view = build_view()
        view["scores"]["O-IND-00001-01"].qualification = {
            "status": "pass",
            "revenue": {"basis": "entity.attrs", "cny_100m": 2032.35,
                        "currency": "CNY", "fiscal_year": "2025", "scope": "group"},
            "reasons": ({"code": "COMPLIANCE_LOW", "note": "边界待核"},),
        }
        view["scores"]["O-IND-00001-01"].risk = (
            {"code": "COMPLIANCE_LOW", "detail": "权限与部署边界待核"},
        )
        markdown = render(view, "industry")
        self.assertNotIn("{'", markdown)  # Python dict repr must never appear
        self.assertIn("边界待核", markdown)

    def test_combined_receipt_resolves_per_track(self) -> None:
        view = build_view()
        industry_receipt = dict(view["receipt"])
        industry_receipt.update({"track": "industry", "raw_rows": 139,
                                 "valid_entities": 139, "duplicate_rows": 0,
                                 "clarify_rows": 0, "not_sampled_rows": 119,
                                 "sampled_entities": 20,
                                 "closure_equation": "原始行 139 = 有效对象 139 + 重复合并 0 + 待澄清 0 + 暂不支持 0"})
        view["receipt"] = {"tracks": ["academic", "industry"],
                           "receipts": {"academic": view["receipt"],
                                        "industry": industry_receipt}}
        academic = render(view, "academic")
        industry = render(view, "industry")
        self.assertIn("| raw_rows | 441 |", academic)
        self.assertIn("| raw_rows | 139 |", industry)


# --------------------------------------------------------------------------- #
# summary
# --------------------------------------------------------------------------- #
class ReaderReportTests(unittest.TestCase):
    def test_q_card_receipt_distinguishes_unsent_cards_and_keeps_local_proof(self):
        view = build_view()
        view["documents"] = {doc.document_id: doc for doc in view["documents"]}
        academic, _ = view["opportunities"]
        view["events"] = [{"event_type": "q_card_coverage",
            "opportunity_id": academic.opportunity_id,
            "payload": {"attempted": 0, "cards": [
                {"card_id": "Q24", "task": "核接口", "status": "unavailable",
                 "first_probe_status": "no_source", "first_probe_reason": "暂无可用来源"},
                {"card_id": "Q15", "task": "核标包", "status": "pending",
                 "first_probe_status": "prerequisite", "first_probe_reason": "缺标包号"},
                {"card_id": "Q28", "task": "核运行基线", "status": "verified",
                 "reason": "已有原文支持", "first_probe_status": "pending",
                 "first_probe_reason": "尚未发出请求"},
            ]}}]
        detail = render_reader_report(run=view["run"], config=view["config"], views=view,
                                      track="academic")
        self.assertIn("已实查 0 张，有支持证据 1 张", detail)
        self.assertIn("| Q24 | 核接口 | 待首查 · 无可用入口 | 暂无可用来源 |", detail)
        self.assertIn("| Q15 | 核标包 | 缺首查前置条件 | 缺标包号 |", detail)
        self.assertIn("| Q28 | 核运行基线 | 有支持证据 / 待首查 | 已有原文支持 尚未发出请求 |", detail)

    def test_q_card_coverage_preserves_path_order_and_distinguishes_missing_evidence(self):
        view = build_view()
        view["documents"] = {doc.document_id: doc for doc in view["documents"]}
        academic, industry = view["opportunities"]
        event = {"event_type": "q_card_coverage", "opportunity_id": academic.opportunity_id,
                 "payload": {"total": 5, "attempted": 3, "cards": [
                     {"card_id": "Q01", "task": "身份核验", "status": "verified",
                      "supporting_claims": 1, "observations": 1},
                     {"card_id": "Q04", "task": "共享仪器", "status": "no_support",
                      "reason": "未找到该团队的上机记录", "observations": 1},
                     {"card_id": "Q03", "task": "实验流程", "status": "unavailable",
                      "reason": "出版方访问受限", "observations": 1},
                     {"card_id": "Q05", "task": "经费归口", "status": "pending",
                      "reason": "请求预算已用完", "observations": 0},
                     {"card_id": "Q16", "task": "设备改造", "status": "not_applicable",
                      "reason": "本机会没有已购设备", "observations": 0},
                 ]}}
        view["events"] = [
            {**event, "payload": {"attempted": 0, "cards": [
                {"card_id": "Q99", "task": "旧回执", "status": "pending"}]}},
            {**event, "opportunity_id": industry.opportunity_id, "payload": {"attempted": 1, "cards": [
                {"card_id": "Q09", "task": "企业财报", "status": "no_support"}]}},
            event,
        ]
        kwargs = {"run": view["run"], "config": view["config"], "views": view, "track": "academic"}
        summary = render_reader_report(**kwargs, kind="summary")
        self.assertIn("登记 5 张，已实查 3 张，其中 1 张取得支持证据", summary)
        self.assertNotIn("企业财报", summary)
        source_urls = [doc.url for doc in view["documents"].values()]
        self.assertTrue(validate_summary_text(summary, source_urls=source_urls, reader_format=True)["ok"])

        detail = render_reader_report(**kwargs)
        scope = detail.split("## 评估范围与依据", 1)[1].split("\n## ", 1)[0]
        self.assertLess(scope.index("| Q04 |"), scope.index("| Q03 |"))
        self.assertIn("| Q04 | 共享仪器 | 已查，未获支持证据 | 未找到该团队的上机记录 |", scope)
        self.assertIn("| Q03 | 实验流程 | 来源受限 | 出版方访问受限 |", scope)
        self.assertIn("| Q05 | 经费归口 | 待核验 | 请求预算已用完 |", scope)
        self.assertIn("| Q16 | 设备改造 | 当前机会不适用 | 本机会没有已购设备 |", scope)
        self.assertNotIn("旧回执", detail)
        self.assertNotIn("企业财报", detail)

        view["observations"] = []
        writer = _ReportWriter(mock.Mock(), "fixture", 0, max_tokens=1024)
        mock_draft = {topic: {"refs": [], "findings": "", "gaps": "待补原件。", "review": ""}
                      for topic in _TOPICS}
        with mock.patch.object(writer, "draft", return_value=mock_draft):
            published = writer.render(view["run"], view["config"], view,
                                      traceable=set(), read_document=lambda _: "")
        self.assertIn("| Q03 | 实验流程 | 来源受限 | 出版方访问受限 |", published)
        self.assertIn("| Q09 | 企业财报 | 已查，未获支持证据", published)

        view.pop("events")
        self.assertNotIn("Q 卡核验进度", render_reader_report(**kwargs))

    def test_detailed_report_treats_cross_source_comparison_as_a_verification_question(self):
        view = build_view()
        opportunity, entity = view["opportunities"][0], view["entities"][0]
        first = replace(view["documents"][0], url="https://example.edu.cn/paper.pdf")
        second = replace(first, document_id="D-independent", url="https://other.edu.cn/equipment")
        method = _make_claim("C-method", opportunity, entity, Dimension.DIRECTION, first.document_id)
        capacity = _make_claim("C-capacity", opportunity, entity, Dimension.INTEGRATION, second.document_id)
        view["claims"] = [method, capacity]
        view["documents"] = {doc.document_id: doc for doc in (first, second)}
        view["events"] = [{"event_type": "evidence_decision", "opportunity_id": opportunity.opportunity_id,
                           "payload": {"comparison": {"claim_ids": [method.claim_id, capacity.claim_id],
                               "hypotheses": ["课题组在本单位完成测试", "测量由共享平台执行"],
                               "discriminator": "同编号的测试记录及操作责任单位",
                               "if_present": "核对组内运行负荷", "if_conflicting": "转查委托交接"}}}]
        text = render_reader_report(run=view["run"], config=view["config"], views=view, track="academic",
                                    traceable={method.claim_id, capacity.claim_id})
        section = text.split("## 后续核实与推进条件", 1)[1]
        self.assertIn("本轮对照验证", section)
        self.assertIn("测量由共享平台执行", section)
        self.assertIn("同编号的测试记录及操作责任单位", section)
        self.assertIn(first.url, section)
        self.assertIn(second.url, section)
        self.assertTrue(validate_report_text(text, claims=view["claims"], config=view["config"], track="academic",
                        reader_format=True, source_urls=[first.url, second.url])["ok"])
        withheld = render_reader_report(run=view["run"], config=view["config"], views=view, track="academic",
                                        traceable={method.claim_id})
        self.assertNotIn("本轮对照验证", withheld)

    def test_reader_selects_business_findings_and_links_to_pdf_instead_of_quoting(self):
        view = build_view()
        opportunity, entity = view["opportunities"][0], view["entities"][0]
        paper = replace(view["documents"][0], url="https://example.edu.cn/paper.pdf",
                        locator_kind="page", doc_type=DocType.PAPER)
        method = replace(_make_claim("C-METHOD", opportunity, entity, Dimension.DIRECTION, paper.document_id),
                         fact="论文明确实测中使用了低温测量系统。", fact_class="direction.partial",
                         quote="FIG. 2. Top view and side view of a material specimen.", locator="第 4 页图2说明")
        contribution = replace(method, claim_id="C-ROLE", locator="第 9 页作者贡献",
                               fact="作者贡献载明：AB负责执行实验；CD负责红外测量；ZS（张三）负责理论模型和研究指导。")
        theory = replace(method, claim_id="C-THEORY", fact_class="direction.mention",
                         fact="另一份读到的说明属于理论工作，未见实测。")
        unrelated = replace(_make_claim("C-HONOR", opportunity, entity, Dimension.WILLINGNESS, paper.document_id),
                            fact="该校物理学科入选国家一流学科建设名单。", judgment_key="WIL-TASK")
        view["claims"] = [method, contribution, theory, unrelated]
        view["documents"] = {paper.document_id: paper}
        text = render_reader_report(run=view["run"], config=view["config"], views=view, track="academic")
        overview = text.split("## 评估范围与依据", 1)[0]
        self.assertIn("使用了低温测量系统开展实验", overview)
        self.assertIn("](<https://example.edu.cn/paper.pdf#page=4>)", text)
        self.assertIn("**执行归属核实要求**", text)
        experiments = text.split("**合作论文中的实验流程与作者分工**", 1)[1].split("**计算与理论工作**", 1)[0]
        self.assertIn("张三负责理论模型和研究指导", experiments)
        self.assertIn("执行实验、红外测量由其他合作者承担", experiments)
        self.assertNotIn("未见实测", experiments)
        summary = render_reader_report(run=view["run"], config=view["config"], views=view,
                                       track="academic", kind="summary")
        self.assertIn("张三负责理论模型和研究指导", summary)
        self.assertIn("## 主要依据及业务含义", summary)
        self.assertIn("**核实投资及采购条件**", summary)
        self.assertNotIn("## 评估范围与依据", summary)
        for discarded in ("FIG. 2.", "第 4 页图2说明", "国家一流学科建设名单"):
            self.assertNotIn(discarded, text)

        args = {"claims": view["claims"], "config": view["config"], "track": "academic",
                "reader_format": True, "source_urls": [paper.url]}
        self.assertTrue(validate_report_text(text, **args)["ok"])
        self.assertFalse(validate_report_text(text.replace("example.edu.cn", "unknown.edu.cn"), **args)["ok"])

        retained = ("【正文节：Growth and preparation】\nThe epitaxial growth of Bi adlayers on Silicon (Si) substrates was conducted.\n"
                    "【正文节：Experimental characterization】\nThe morphology was measured using an atomic force microscope.\n"
                    "The GIWAXS data were obtained at Beijing Synchrotron Radiation Facility.\n"
                    "【正文节：Acknowledgements】\nWe are grateful to Advanced Materials Experiment Center of Beijing Institute of Technology for assistance with XPS analyses.")
        expanded = render_reader_report(run=view["run"], config=view["config"], views=view,
                                       track="academic", read_document=lambda _: retained)
        self.assertIn("在硅基底上外延生长", expanded)
        self.assertIn("原子力显微镜（AFM）表征样品形貌", expanded)
        self.assertIn("在北京同步辐射装置取得", expanded)
        self.assertIn("北京理工大学先进材料实验中心协助", expanded)
        self.assertNotIn("The epitaxial growth", expanded)
        self.assertNotIn("原子力显微镜", summary)


class SummaryTests(unittest.TestCase):
    def test_summary_contains_track_rows_and_priority_preview(self) -> None:
        view = build_view()
        markdown = render_summary(run=view["run"], receipt=view["receipt"],
                                  scores=view["scores"], config=view["config"])
        self.assertIn("# 材料领域潜在商业客户：批次摘要", markdown)
        self.assertIn("学术客户", markdown)
        self.assertIn("产业客户", markdown)
        self.assertIn("优先名单", markdown)
        self.assertIn("O-IND-00001-01", markdown)
        self.assertEqual(markdown,
                         render_summary(run=view["run"], receipt=view["receipt"],
                                        scores=view["scores"], config=view["config"]))

    def test_summary_one_page_view_uses_views(self) -> None:
        view = build_view()
        view["tasks"].append(replace(view["tasks"][0], task_id="T-ACA-0002",
                                     idempotency_key="idem-aca-2", query_version=2))
        markdown = render_summary(run=view["run"], receipt=view["receipt"],
                                  scores=view["scores"], config=view["config"],
                                  views=view)
        self.assertIn("## 0. 一眼结论（先看这一页）", markdown)
        self.assertIn("### 机会速览", markdown)
        self.assertIn("### 来源与阻塞", markdown)
        self.assertLess(markdown.index("## 0."), markdown.index("## 1."))
        self.assertIn("重试任务 1 个", markdown.split("## 1.", 1)[0])

    def test_empty_summary_uses_marker(self) -> None:
        view = build_view()
        markdown = render_summary(run=view["run"], receipt={}, scores={},
                                  config=view["config"])
        self.assertIn("无／不适用", markdown)


# --------------------------------------------------------------------------- #
# workbook export
# --------------------------------------------------------------------------- #
class WorkbookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.specs = list(self.view["config"].report_map["workbook"]["sheets"])
        self.tmp = tempfile.TemporaryDirectory(prefix="mca_report_test_")
        self.addCleanup(self.tmp.cleanup)

    def export_kwargs(self, view: dict) -> dict:
        return dict(run=view["run"], receipt=view["receipt"], entities=view["entities"],
                    opportunities=view["opportunities"], claims=view["claims"],
                    documents=view["documents"], scores=view["scores"], gaps=view["gaps"],
                    observations=view["observations"], tasks=view["tasks"],
                    config=view["config"])

    def test_workbook_has_all_sheets_and_columns(self) -> None:
        import openpyxl  # local import: optional dependency
        target = Path(self.tmp.name) / "report.xlsx"
        result = export_workbook(target, **self.export_kwargs(self.view))
        self.assertEqual(str(target), result)
        self.assertTrue(target.exists())
        workbook = openpyxl.load_workbook(result)
        self.assertEqual([spec["name"] for spec in self.specs], workbook.sheetnames)
        for spec in self.specs:
            worksheet = workbook[spec["name"]]
            header = [cell.value for cell in worksheet[1]]
            self.assertEqual(list(spec["columns"]), header)
        workbook.close()

    def test_numeric_cells_and_no_formulas(self) -> None:
        import openpyxl
        view = copy.deepcopy(self.view)
        # external content that looks like a formula must be stored as text
        _claim_map(view)["C-ACA-0002"].fact = "=1+1"
        _claim_map(view)["C-ACA-0003"].fact = "=cmd|' /C calc'!A0"
        target = Path(self.tmp.name) / "safe.xlsx"
        export_workbook(target, **self.export_kwargs(view))
        workbook = openpyxl.load_workbook(result := str(target))
        formula_cells = []
        text_cells = []
        for worksheet in workbook.worksheets:
            for row in worksheet.iter_rows():
                for cell in row:
                    if cell.data_type == "f":
                        formula_cells.append(cell.coordinate)
                    if isinstance(cell.value, str) and "cmd" in cell.value:
                        text_cells.append(cell.value)
        self.assertEqual([], formula_cells)
        self.assertTrue(text_cells and all(value.startswith("'=") for value in text_cells))
        score_sheet = workbook[self.specs[4]["name"]]
        anchor_column = list(self.specs[4]["columns"]).index("锚点") + 1
        anchor_cell = score_sheet.cell(row=2, column=anchor_column)
        self.assertIsInstance(anchor_cell.value, (int, float))
        workbook.close()

    def test_empty_view_still_exports_seven_sheets(self) -> None:
        import openpyxl
        view = build_view()
        view.update({"receipt": {}, "entities": [], "opportunities": [], "claims": [],
                     "documents": [], "scores": {}, "gaps": [], "observations": [],
                     "tasks": []})
        target = Path(self.tmp.name) / "empty.xlsx"
        export_workbook(target, **self.export_kwargs(view))
        workbook = openpyxl.load_workbook(str(target))
        self.assertEqual(len(self.specs), len(workbook.sheetnames))
        for worksheet in workbook.worksheets:
            self.assertEqual(1, worksheet.max_row)  # header only
        workbook.close()

    def test_csv_dir_fallback(self) -> None:
        directory = Path(self.tmp.name) / "csv"
        files = export_csv_dir(directory, **self.export_kwargs(self.view))
        self.assertEqual(len(self.specs), len(files))
        self.assertTrue(all(Path(path).exists() for path in files))
        with open(files[0], "r", encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle))
        self.assertEqual(list(self.specs[0]["columns"]), rows[0])

    def test_openpyxl_missing_falls_back_to_csv(self) -> None:
        target = Path(self.tmp.name) / "fallback.xlsx"
        with mock.patch.object(workbook_module, "_openpyxl_or_none", return_value=None):
            result = export_workbook(target, **self.export_kwargs(self.view))
        directory = Path(result)
        self.assertTrue(directory.is_dir())
        self.assertTrue(any(path.suffix == ".csv" for path in directory.iterdir()))
        self.assertTrue((directory / "README.txt").exists())

    def test_combined_receipt_exports_one_row_per_track(self) -> None:
        import openpyxl
        view = build_view()
        industry_receipt = dict(view["receipt"])
        industry_receipt.update({"track": "industry", "raw_rows": 139, "valid_entities": 139})
        view["receipt"] = {"receipts": {"academic": view["receipt"],
                                        "industry": industry_receipt}}
        target = Path(self.tmp.name) / "combined.xlsx"
        export_workbook(target, **self.export_kwargs(view))
        workbook = openpyxl.load_workbook(str(target))
        worksheet = workbook[self.specs[0]["name"]]
        self.assertEqual(3, worksheet.max_row)  # header + two track receipts
        raw_column = list(self.specs[0]["columns"]).index("原始行") + 1
        values = [worksheet.cell(row=row, column=raw_column).value
                  for row in (2, 3)]
        self.assertEqual({441, 139}, set(values))
        workbook.close()


# --------------------------------------------------------------------------- #
# real config smoke (skipped while another task is still editing config)
# --------------------------------------------------------------------------- #
class RealConfigSmokeTests(unittest.TestCase):
    def test_full_config_renders(self) -> None:
        from mca_harness import config as config_module
        try:
            config = config_module.load_config(ROOT / "config")
        except Exception as exc:  # pragma: no cover - config may be mid-edit
            self.skipTest(f"config not loadable yet: {exc}")
        view = build_view()
        view["config"] = config
        markdown = render(view)
        self.assertIn("## 1. 输入校验与研究回执", markdown)
        self.assertIn("## 8. 下一步行动与补证队列", markdown)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class ComprehensiveReportTests(unittest.TestCase):
    def test_full_page_html_fallback_is_visible_in_both_document_tables(self):
        view = build_view()
        document = view["documents"][0]
        document.access_level = AccessLevel.ARTICLE_TEXT
        document.identifiers = {"html_body_fallback": "full_page"}
        combined = render_comprehensive_report(run=view["run"], config=view["config"], views=view)
        for markdown, label in ((combined, "article_text"), (render(view), "正文节选")):
            with self.subTest(label=label):
                row = next(line for line in markdown.splitlines() if line.startswith(f"| {document.document_id} |"))
                self.assertIn(f"| {label}（整页文本回退） |", row)

    def test_task_table_and_analysis_show_retry_versions_and_count(self):
        view = build_view()
        first = view["tasks"][0]
        retry = replace(first, task_id="T-ACA-0002", idempotency_key="idem-aca-2", query_version=2)
        view["tasks"].append(retry)
        markdown = render_comprehensive_report(run=view["run"], config=view["config"], views=view)
        table = markdown.split("### 3.1 任务", 1)[1].split("### 3.2", 1)[0]
        self.assertIn("| 任务 | 卡 | 尝试版本 | 工具 |", table)
        for task in (first, retry):
            self.assertIn(f"| {task.task_id} | {task.card_id} | {task.query_version} |", table)
        self.assertIn("重试任务 1 个", markdown.split("## 1.", 1)[0])

    def test_empty_task_table_keeps_attempt_version_column(self):
        view = build_view()
        view["tasks"].clear()
        view["observations"].clear()
        markdown = render_comprehensive_report(run=view["run"], config=view["config"], views=view)
        table = markdown.split("### 3.1 任务", 1)[1].split("### 3.2", 1)[0]
        self.assertIn("| 任务 | 卡 | 尝试版本 | 工具 |", table)
        self.assertEqual(sum(line.startswith("|") for line in table.splitlines()), 2)
        self.assertIn("重试任务 0 个", markdown.split("## 1.", 1)[0])

    def test_awarded_lots_without_formal_scores_count_as_excluded_and_stop_followup(self):
        view = build_view()
        original = view["opportunities"][1]
        formal = view["scores"][original.opportunity_id]
        for index, project in enumerate(("TEST-LOT-ALPHA", "TEST-LOT-BETA"), start=2):
            closed = copy.deepcopy(original)
            closed.opportunity_id = f"O-IND-00001-0{index}"
            closed.opportunity_type = "procurement_lot"
            closed.project_ref = project
            closed.window_status = WindowStatus.AWARDED
            view["opportunities"].append(closed)
            score = copy.deepcopy(formal)
            score.opportunity_id, score.window_status = closed.opportunity_id, "awarded"
            score.s, score.l, score.u, score.coverage = None, 0.0, 100.0, 0.0
            score.tier, score.rank, score.complete, score.dimensions = Tier.EXCLUDED, None, False, {}
            view["scores"][closed.opportunity_id] = score
            gap = copy.deepcopy(view["gaps"][0])
            gap.opportunity_id = closed.opportunity_id
            gap.description = "关闭标包不应补查这项资料"
            view["gaps"].append(gap)
        summary = render_summary(run=view["run"], receipt=view["receipt"], scores=view["scores"],
                                 config=view["config"], views=view)
        self.assertIn("| 产业客户 | 3 | 1 | 0 | 2 | 0 | 2 |", summary)
        combined = render_comprehensive_report(run=view["run"], config=view["config"], views=view)
        industry = render(view, "industry")
        for text in (summary, combined, industry):
            with self.subTest(report=text[:30]):
                for project in ("TEST-LOT-ALPHA", "TEST-LOT-BETA"):
                    self.assertIn(project, text)
                self.assertIn("采购标包", text)
                self.assertIn("无正式分", text)
                self.assertIn("停止原新购跟进", text)
                self.assertNotIn("关闭标包不应补查这项资料", text)

    def test_report_contains_analysis_tools_and_evidence_sections(self):
        view = build_view()
        markdown = render_comprehensive_report(
            run=view["run"], config=view["config"], views=view,
            generated_at="2026-11-26T00:00:00Z")
        for heading in (
            "# 研究执行综合报告（report.md）",
            "## 0. 总体分析（Agent 本次审查结论）",
            "## 2. 机会速览",
            "## 3. 工具调用与返回",
            "### 3.3 网页候选被拒绝原因",
            "## 4. 原件与事实",
            "## 5. 缺口与下一步",
        ):
            self.assertIn(heading, markdown)
        self.assertIn("**结论**", markdown)
        self.assertTrue(("未形成可核事实" in markdown) or ("已形成可核事实" in markdown))
