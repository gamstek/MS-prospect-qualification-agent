"""Business deliverables of the reporting layer (report + workbook).

Offline, deterministic, fixture-driven tests for the fields that the business audit
found missing from §2 / §3.3 / §3.4 / §5 / §6 / §8 and from the workbook:

* procurement decision roles + opportunity stage/site/buyer/project_ref (§2);
* document version url/event_date/fiscal_year/fetched_at (§3.3) and evidence
  source type/name columns (§3.4);
* representative-opportunity marker and the “never merge dimension maxima”
  sentence (§5);
* full device mapping, interface four-layer check and structured demand card
  (§6);
* touch-before-preparation role handoff, pilot card template and the
  auto-computed evidence traceability rate (§8);
* the appended workbook columns (original order kept) with empty cells empty
  and formula-looking text escaped.

The tests build their own ``Run`` / ``Entity`` / ``Opportunity`` / ``Claim`` /
``DocumentVersion`` / ``OpportunityScore`` view; they never touch the ledger,
the network or the clock.  Config JSON files are read directly (versioned
sources in ``config/``), so an unrelated config edit cannot make them flaky.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_module  # noqa: E402  (core layer, read-only)
from mca_harness.config import Policy, Scenario, Thresholds  # noqa: E402
from mca_harness.domain import (  # noqa: E402
    DIMENSIONS,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DimensionScore,
    DocType,
    DocumentVersion,
    Entity,
    Gap,
    Opportunity,
    OpportunityScore,
    QueryTask,
    RequiredModule,
    ResearchStatus,
    Run,
    Tier,
    Track,
    WindowStatus,
)
from mca_harness.reporting import (  # noqa: E402
    export_workbook,
    render_summary,
    render_track_report,
)
from mca_harness.reporting.report import _pilot_plan  # noqa: E402

TRACK = "academic"
OLD_TIERED_COLUMNS = [
    "路径", "档位", "名次", "对象", "执行单元", "机会 ID", "总分/区间",
    "窗口", "资格", "风险", "排序键",
]
NEW_TIERED_COLUMNS = ["采购主体", "痛点", "试点配置", "代表机会", "下一步", "岗位", "复核日"]
NEW_LEDGER_COLUMNS = ["来源类型", "来源名称", "事件日"]


# --------------------------------------------------------------------------- #
# configuration stub (versioned JSON read directly)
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
        self.handoff_fields = ("对象", "执行单元", "机会", "缺口", "停止原因")
        self.stop_conditions = ("连续一轮无新增可用事实", "预算耗尽或访问受限")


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
        scenarios_raw = _read_config_json("scenarios.v1.json")
        self.scenarios = {
            item["scenario_id"]: Scenario.from_dict(item)
            for item in scenarios_raw.get("scenarios", [])
        }
        self.playbooks = {"academic": _StubPlaybook("academic"),
                          "industry": _StubPlaybook("industry")}
        self.device_table = config_module.load_device_table(
            ROOT / "config" / "device_table" / "ciqtek_v2026_04.json")
        self.digest = "cfg-digest-deliverable-tests"
        self.versions = {"rubric": "1.1.0", "thresholds": "1.0.4"}


# --------------------------------------------------------------------------- #
# frozen-view fixture
# --------------------------------------------------------------------------- #
_DIMENSION_KEYS = {
    Dimension.DIRECTION: ("DIR-MATERIAL-TASK", "direction.material_method_task"),
    Dimension.PAIN: ("PAIN-BOTTLENECK", "pain.bottleneck_located"),
    Dimension.PURCHASING_POWER: ("PUR-UNIT-FUND", "purchase.unit_project_fund"),
    Dimension.AUTOMATION: ("AUT-IN-USE", "automation.in_use"),
    Dimension.WILLINGNESS: ("WIL-TASK", "willingness.owned_task"),
    Dimension.INTEGRATION: ("INT-BOTH-DOCS", "integration.both_sides_docs"),
    Dimension.COMPLIANCE: ("COM-REVIEWABLE", "compliance.reviewable"),
}

_ACCEPTED_QUOTE = "这是可在公开原件中精确定位的证据摘记，长度足够用于复核。"


def _make_document(document_id: str, run_id: str, *, publisher: str,
                   doc_type: DocType = DocType.PROCUREMENT_NOTICE,
                   publish_date: str = "2026-03-01",
                   event_date: str = "2026-03-01",
                   fiscal_year: str = "2026",
                   access: AccessLevel = AccessLevel.FULL_TEXT) -> DocumentVersion:
    return DocumentVersion(
        document_id=document_id,
        run_id=run_id,
        source_id="S10",
        url=f"https://example.gov.cn/notice/{document_id}.html",
        publisher=publisher,
        title=f"{publisher}公开记录",
        doc_type=doc_type,
        source_family=f"{publisher}:public",
        publish_date=publish_date,
        event_date=event_date,
        fiscal_year=fiscal_year,
        fetched_at="2026-11-25T06:00:00Z",
        content_fingerprint=f"fp-{document_id}",
        access_level=access,
        locator_kind="paragraph",
        text_chars=1600,
    )


def _make_claim(claim_id: str, opportunity: Opportunity, entity: Entity,
                dimension: Dimension, document_id: str, *,
                judgment_key: str | None = None,
                fact_class: str | None = None,
                device_row: str | None = None,
                device_version: str | None = None) -> Claim:
    default_key, default_class = _DIMENSION_KEYS[dimension]
    return Claim(
        claim_id=claim_id,
        run_id=opportunity.run_id,
        opportunity_id=opportunity.opportunity_id,
        entity_id=entity.entity_id,
        judgment_key=judgment_key or default_key,
        dimension=dimension,
        fact=f"{dimension.value_cn}：{claim_id} 的已核事实，用于报告交付物测试。",
        quote=_ACCEPTED_QUOTE,
        locator="p1 第2段",
        document_id=document_id,
        source_id="S10",
        support="support",
        claim_scope="unit",
        applicable_unit=entity.primary_unit or entity.canonical_name,
        fact_class=fact_class or default_class,
        status=ClaimStatus.ACCEPTED,
        reason_code="OK_ACCEPTED",
        validated_anchor=3,
        device_row=device_row,
        device_version=device_version,
        proposer="rule-reader",
        evidence_independence_key=f"family-{document_id}",
        created_at="2026-11-25T00:00:00",
        verified_at="2026-11-25T00:00:00",
    )


def _make_score(opportunity: Opportunity, claim_ids_by_dim: dict[str, tuple[str, ...]],
                config: _StubConfig, *, formal: bool, tier: Tier,
                rank: int | None, digest: str) -> OpportunityScore:
    weights = config.rubric.weights[opportunity.track.value]
    dimensions: dict[str, DimensionScore] = {}
    total = 0.0
    for dimension in DIMENSIONS:
        claim_ids = tuple(claim_ids_by_dim.get(dimension.value, ()))
        if not claim_ids and not formal:
            # an informal score may leave dimensions unscored (no formal total)
            continue
        dimensions[dimension.value] = DimensionScore(
            dimension=dimension,
            anchor=3,
            claim_ids=claim_ids,
            fact_classes=(_DIMENSION_KEYS[dimension][1],),
        )
        total += weights[dimension.value] * 3 / 5
    if formal:
        return OpportunityScore(
            score_id=f"SC-{opportunity.opportunity_id}",
            run_id=opportunity.run_id,
            opportunity_id=opportunity.opportunity_id,
            track=opportunity.track,
            dimensions=dimensions,
            s=total, l=total, u=total,
            coverage=1.0,
            complete=True,
            tier=tier, rank=rank,
            qualification={"status": "pass", "revenue": {}},
            window_status=opportunity.window_status.value,
            evidence_digest=digest,
            config_digest="cfg-digest-deliverable-tests",
            ordering={"total": total},
        )
    # informal score: no formal total, no rank (must stay at the end of the tier)
    return OpportunityScore(
        score_id=f"SC-{opportunity.opportunity_id}",
        run_id=opportunity.run_id,
        opportunity_id=opportunity.opportunity_id,
        track=opportunity.track,
        dimensions=dimensions,
        s=None, l=0.0, u=100.0,
        coverage=0.0,
        complete=False,
        tier=tier, rank=None,
        qualification={"status": "pending", "reasons": ("资格待核",)},
        window_status=opportunity.window_status.value,
        evidence_digest=digest,
        config_digest="cfg-digest-deliverable-tests",
        ordering={"total": None},
    )


def build_view(*, with_interface_layers: bool = True, with_device_row: bool = True) -> dict:
    """One frozen academic view with two opportunities of the same entity.

    ``O-ACA-00001-01`` is the formal (representative) opportunity; it carries the
    device-row claim, the interface layers and the procurement decision roles.
    ``O-ACA-00001-02`` is a non-formal second opportunity of the same entity used
    to prove that only one opportunity per entity is marked representative.
    """
    config = _StubConfig()
    run = Run(
        run_id="R-DELIV-0001",
        cutoff_date="2026-11-25",
        tracks=(TRACK,),
        material_scope=("电池正极与固态电解质",),
        roster_version="roster-deliv",
        config_digest="cfg-digest-deliverable-tests",
        created_at="2026-11-25T00:00:00",
        device_table_version=config.device_table.version,
    )
    receipt = {
        "run_id": run.run_id,
        "track": TRACK,
        "raw_rows": 21,
        "valid_entities": 2,
        "duplicate_rows": 19,
        "clarify_rows": 0,
        "unsupported_rows": 0,
        "not_sampled_rows": 0,
        "sampled_entities": 2,
        "opportunity_splits": 3,
        "closure_ok": True,
        "closure_equation": "原始行 21 = 有效对象 2 + 重复合并 19 + 待澄清 0 + 暂不支持 0",
        "tracks": [TRACK],
        "input_kind": "workbook",
        "input_path": "fixtures/demo_academic.csv",
        "sampling_note": "有效对象 2 ≤ 阈值 100，全部进入首查。",
        "sheets": [],
        "clarifications": [],
        "warnings": [],
    }
    entity = Entity(
        entity_id="E-ACA-00001", run_id=run.run_id, track=Track.ACADEMIC,
        canonical_name="张三", primary_unit="清华大学", raw_row_no=2,
        identity_status="verified", material_direction="电池正极与固态电解质",
        title_label="教授", created_at=run.created_at,
    )
    second_entity = Entity(
        entity_id="E-ACA-00002", run_id=run.run_id, track=Track.ACADEMIC,
        canonical_name="李四", primary_unit="北京大学", raw_row_no=3,
        identity_status="verified", material_direction="催化剂与多孔材料",
        title_label="研究员", created_at=run.created_at,
    )
    primary = Opportunity(
        opportunity_id="O-ACA-00001-01", run_id=run.run_id, entity_id=entity.entity_id,
        track=Track.ACADEMIC, execution_unit="清华大学分析测试中心",
        experiment_stage="表征", opportunity_type="research_task",
        buyer="清华大学", project_ref="校内-2026-117",
        title="张三：高通量 XRD 表征机会",
        stage="executing", site="清华大学分析测试中心",
        usage_department="材料学院课题组",
        instrument_manager="校级分析测试平台",
        budget_owner="学校采购与招标办公室",
        security_reviewer=None,
        research_status=ResearchStatus.FROZEN,
        window_status=WindowStatus.IN_RESEARCH,
        created_at=run.created_at, updated_at=run.created_at,
    )
    sibling = Opportunity(
        opportunity_id="O-ACA-00001-02", run_id=run.run_id, entity_id=entity.entity_id,
        track=Track.ACADEMIC, execution_unit="清华大学材料学院",
        experiment_stage="制样", opportunity_type="research_task",
        title="张三：样品制备改造机会",
        research_status=ResearchStatus.FROZEN,
        window_status=WindowStatus.INTENT,
        created_at=run.created_at, updated_at=run.created_at,
    )
    other = Opportunity(
        opportunity_id="O-ACA-00002-01", run_id=run.run_id, entity_id=second_entity.entity_id,
        track=Track.ACADEMIC, execution_unit="北京大学化学学院",
        experiment_stage="合成", opportunity_type="research_task",
        title="李四：多孔材料表征机会",
        research_status=ResearchStatus.FROZEN,
        window_status=WindowStatus.OPEN_SOLICITATION,
        created_at=run.created_at, updated_at=run.created_at,
    )
    primary_document = _make_document(
        "D-DELIV-0001", run.run_id, publisher="中国政府采购网",
        doc_type=DocType.PROCUREMENT_NOTICE, publish_date="2026-06-24",
        event_date="2026-06-24", fiscal_year="2026")
    other_document = _make_document(
        "D-DELIV-0002", run.run_id, publisher="巨潮资讯",
        doc_type=DocType.ANNUAL_REPORT, publish_date="2026-04-21",
        event_date="2025-12-31", fiscal_year="2025",
        access=AccessLevel.ARTICLE_TEXT)
    documents = [primary_document, other_document]
    device_version = config.device_table.version

    claims: list[Claim] = []
    primary_ids: dict[str, tuple[str, ...]] = {}
    integration_claim: Claim | None = None
    for index, dimension in enumerate(DIMENSIONS):
        claim = _make_claim(f"C-DELIV-{index + 1:04d}", primary, entity, dimension,
                            primary_document.document_id)
        claims.append(claim)
        primary_ids[dimension.value] = (claim.claim_id,)
        if dimension is Dimension.INTEGRATION:
            integration_claim = claim
    if with_device_row and integration_claim is not None:
        integration_claim.device_row = "25"          # integration claim -> XRD5000 series row
        integration_claim.device_version = device_version
    if with_interface_layers:
        layer_claims = (
            ("C-DELIV-L1000", "INT-L1-RESULT", "integration.layer1_result_file"),
            ("C-DELIV-L3000", "INT-L3-COMMAND", "integration.layer3_work_order"),
        )
        for claim_id, judgment_key, fact_class in layer_claims:
            claim = _make_claim(claim_id, primary, entity, Dimension.INTEGRATION,
                                primary_document.document_id,
                                judgment_key=judgment_key, fact_class=fact_class)
            claims.append(claim)
            primary_ids[Dimension.INTEGRATION.value] += (claim.claim_id,)
    other_ids: dict[str, tuple[str, ...]] = {}
    for index, dimension in enumerate(DIMENSIONS):
        claim = _make_claim(f"C-DELIV-B{index + 1:04d}", other, second_entity, dimension,
                            other_document.document_id)
        claims.append(claim)
        other_ids[dimension.value] = (claim.claim_id,)

    primary_score = _make_score(primary, primary_ids, config, formal=True,
                                tier=Tier.VERIFY, rank=1, digest="digest-primary")
    sibling_score = _make_score(sibling, {}, config, formal=False,
                                tier=Tier.VERIFY, rank=None, digest="digest-sibling")
    other_score = _make_score(other, other_ids, config, formal=True,
                              tier=Tier.VERIFY, rank=2, digest="digest-other")
    gaps = [
        Gap(gap_id="G-DELIV-0001", run_id=run.run_id,
            opportunity_id=primary.opportunity_id, reason_code="G_MISSING_DIMENSION",
            description="购买力缺证：缺执行单元级项目经费与预算归口",
            dimension=Dimension.PURCHASING_POWER, judgment_key="PUR-UNIT-FUND",
            suggested_cards=("Q08", "Q16"), priority=150.0),
        Gap(gap_id="G-DELIV-0002", run_id=run.run_id,
            opportunity_id=other.opportunity_id, reason_code="G_WINDOW_UNKNOWN",
            description="窗口未核：尚未确认采购/建设窗口状态与有效期限",
            suggested_cards=("Q15",), priority=90.0),
    ]
    tasks = [
        QueryTask(task_id="T-DELIV-0001", run_id=run.run_id,
                  opportunity_id=primary.opportunity_id, card_id="Q01",
                  target_gap="执行单元与实物证据", tool="search_records",
                  sources=("S01", "S10"), status="done",
                  idempotency_key="idem-deliv-1"),
    ]
    return {
        "config": config,
        "run": run,
        "receipt": receipt,
        "entities": [entity, second_entity],
        "opportunities": [primary, sibling, other],
        "claims": claims,
        "documents": documents,
        "scores": {
            primary.opportunity_id: primary_score,
            sibling.opportunity_id: sibling_score,
            other.opportunity_id: other_score,
        },
        "gaps": gaps,
        "conflicts": [],
        "observations": [],
        "tasks": tasks,
    }


def render(view: dict, track: str = TRACK) -> str:
    return render_track_report(
        run=view["run"], receipt=view["receipt"], entities=view["entities"],
        opportunities=view["opportunities"], claims=view["claims"],
        documents=view["documents"], scores=view["scores"], gaps=view["gaps"],
        conflicts=view["conflicts"], observations=view["observations"],
        tasks=view["tasks"], config=view["config"], track=track,
        generated_at="2026-11-25T12:00:00Z",
    )


def section(markdown: str, start: str, end: str | None = None) -> str:
    begin = markdown.index(start)
    if end is None:
        return markdown[begin:]
    return markdown[begin:markdown.index(end)]


def _claim_map(view: dict) -> dict[str, Claim]:
    return {claim.claim_id: claim for claim in view["claims"]}


def _workbook_kwargs(view: dict) -> dict:
    return dict(run=view["run"], receipt=view["receipt"], entities=view["entities"],
                opportunities=view["opportunities"], claims=view["claims"],
                documents=view["documents"], scores=view["scores"], gaps=view["gaps"],
                observations=view["observations"], tasks=view["tasks"],
                config=view["config"])


# --------------------------------------------------------------------------- #
# §2 target profile: procurement decision roles + stage/site/buyer/project_ref
# --------------------------------------------------------------------------- #
class ProfileRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.markdown = render(self.view)
        self.profile = section(self.markdown, "## 2.", "## 3.")

    def test_procurement_role_columns_and_values(self) -> None:
        for header in ("使用部门", "仪器管理方", "预算/采购归口", "信息与安全评审方",
                       "阶段", "场址", "采购主体", "项目/标包"):
            self.assertIn(header, self.profile)
        for value in ("材料学院课题组", "校级分析测试平台", "学校采购与招标办公室",
                      "清华大学分析测试中心", "校内-2026-117", "执行与读原件（executing）"):
            self.assertIn(value, self.profile)

    def test_missing_roles_and_fields_are_pending(self) -> None:
        # the sibling opportunity has no roles/site/buyer/project_ref -> 待核
        self.assertIn("待核", self.profile)
        for line in self.profile.splitlines():
            if "O-ACA-00001-02" in line:
                self.assertIn("待核", line)
                break
        else:  # pragma: no cover - fixture drift
            self.fail("sibling opportunity row missing from §2 role table")

    def test_role_table_is_per_opportunity(self) -> None:
        self.assertIn("### 2.1 采购决策角色", self.profile)
        for opp_id in ("O-ACA-00001-01", "O-ACA-00001-02", "O-ACA-00002-01"):
            self.assertIn(opp_id, self.profile)
        self.assertIn("不能反推真实审批链", self.profile)
        self.assertNotIn("{'", self.profile)


# --------------------------------------------------------------------------- #
# §3.3 / §3.4 document version + evidence ledger columns
# --------------------------------------------------------------------------- #
class ResearchColumnsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.markdown = render(self.view)

    def test_document_version_url_event_fiscal_fetched(self) -> None:
        research = section(self.markdown, "### 3.3 原件版本", "### 3.4 证据台账")
        for header in ("原始链接", "事件日", "财年", "抓取日"):
            self.assertIn(header, research)
        for value in ("https://example.gov.cn/notice/D-DELIV-0001.html",
                      "2026-06-24", "2025-12-31", "2026-11-25T06:00:00Z"):
            self.assertIn(value, research)

    def test_evidence_ledger_source_type_and_name(self) -> None:
        ledger = section(self.markdown, "### 3.4 证据台账", "## 4.")
        for header in ("来源类型", "来源名称"):
            self.assertIn(header, ledger)
        self.assertIn("采购文件", ledger)
        self.assertIn("年报/披露", ledger)
        self.assertIn("中国政府采购网", ledger)
        self.assertIn("巨潮资讯", ledger)
        # existing columns stay in front (order preserved)
        header_line = next(line for line in ledger.splitlines() if "证据 ID" in line)
        self.assertLess(header_line.index("理由码"), header_line.index("来源类型"))
        self.assertLess(header_line.index("来源类型"), header_line.index("来源名称"))


# --------------------------------------------------------------------------- #
# §5 candidate list: representative opportunity marker
# --------------------------------------------------------------------------- #
class RepresentativeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.markdown = render(build_view())
        self.tiers = section(self.markdown, "## 5.", "## 6.")

    def test_representative_column_and_sentence(self) -> None:
        self.assertIn("代表机会（是/否）", self.tiers)
        self.assertIn("同一对象仅一条代表机会，不合并不同机会各维最高分", self.tiers)

    def test_one_representative_per_entity(self) -> None:
        lines = {opp_id: [line for line in self.tiers.splitlines() if opp_id in line]
                 for opp_id in ("O-ACA-00001-01", "O-ACA-00001-02", "O-ACA-00002-01")}
        self.assertTrue(lines["O-ACA-00001-01"])
        self.assertTrue(lines["O-ACA-00001-02"])
        self.assertTrue(lines["O-ACA-00002-01"])
        self.assertTrue(lines["O-ACA-00001-01"][0].rstrip().endswith("| 是 |"))
        self.assertTrue(lines["O-ACA-00001-02"][0].rstrip().endswith("| 否 |"))
        self.assertTrue(lines["O-ACA-00002-01"][0].rstrip().endswith("| 是 |"))

    def test_informal_score_stays_at_tier_end_without_rank(self) -> None:
        self.assertIn("—（无正式分）", self.tiers)
        self.assertIn("无正式分者排在档末，不赋销售名次", self.tiers)
        self.assertIn("0–100", self.tiers)


# --------------------------------------------------------------------------- #
# §6 demand derivation: device mapping, interface layers, demand card
# --------------------------------------------------------------------------- #
class MatchingDeliverableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.markdown = render(self.view)
        self.matching = section(self.markdown, "## 6.", "## 7.")
        self.primary = section(self.matching, "### 6.1", "### 6.2")

    def test_device_mapping_full_fields(self) -> None:
        for header in ("产品线/型号", "样品形态", "载具", "接口能力", "软件/部署",
                       "文档依据页码", "最弱必需环节", "待核项"):
            self.assertIn(header, self.primary)
        for value in ("设备表逐行映射", "XRD5000 系列", "多晶粉末样品", "56-58",
                      "双方接口", "联合验证记录", "标准化 XRD 操作软件"):
            self.assertIn(value, self.primary)
        self.assertNotIn("{'", self.primary)

    def test_device_mapping_absent_uses_empty_marker(self) -> None:
        view = build_view(with_device_row=False)
        markdown = render(view)  # must still pass the traceability check
        matching = section(markdown, "## 6.", "## 7.")
        self.assertIn("设备表行：无／不适用", matching)

    def test_interface_four_layers_table(self) -> None:
        for layer in ("第一层 结果读取", "第二层 状态查询", "第三层 工作流下发",
                      "第四层 物理载具与联锁"):
            self.assertIn(layer, self.primary)
        for key in ("INT-L1-RESULT", "INT-L2-STATUS", "INT-L3-COMMAND", "INT-L4-PHYSICAL"):
            self.assertIn(key, self.primary)
        self.assertIn("已核（已接纳）", self.primary)
        self.assertIn("| 第二层 状态查询 | INT-L2-STATUS | 待核 | — |", self.primary)
        self.assertIn("| 第四层 物理载具与联锁 | INT-L4-PHYSICAL | 待核 | — |", self.primary)

    def test_interface_absent_keeps_pending_marker(self) -> None:
        view = build_view(with_interface_layers=False)
        markdown = render(view)
        matching = section(markdown, "## 6.", "## 7.")
        self.assertIn("接口核查：待核——公开材料未披露接口", matching)
        self.assertNotIn("接口四层核对", matching)

    def test_structured_demand_card(self) -> None:
        for field in ("需求卡（结构化", "谁（对象/执行单元）", "在哪里做实验",
                      "做什么任务/指标受影响", "依据证据 ID", "缺的基线",
                      "可讨论的一期动作", "负责人/待核"):
            self.assertIn(field, self.primary)
        self.assertIn("可评估条码、制样/进样、XRD 物相、性能数据关联，再考虑闭环选点",
                      self.primary)
        self.assertIn("场景 SC17", self.primary)
        self.assertIn("| 在哪里做实验 | 清华大学分析测试中心 |", self.primary)
        self.assertIn("C-DELIV-0002", self.primary)  # pain claim id in the demand card
        self.assertIn("待核", self.primary)

    def test_reservation_rule_stays_a_constraint_in_the_demand_card(self) -> None:
        view = build_view()
        primary = view["opportunities"][0]
        claim = next(claim for claim in view["claims"] if claim.claim_id == "C-DELIV-0002")
        claim.judgment_key = "PAIN-RULE-ONLY"
        claim.fact_class = "pain.claim_only"
        claim.fact = "XRD 送样至少提前三天预约"
        claim.validated_anchor = 1
        score = view["scores"][primary.opportunity_id]
        score.dimensions["pain"] = DimensionScore(
            Dimension.PAIN, 1, (claim.claim_id,), (claim.fact_class,),
        )
        score.s = score.l = score.u = 50.0
        matching = section(render(view), "### 6.1", "### 6.2")
        self.assertIn("流程约束或线索：XRD 送样至少提前三天预约", matching)
        self.assertIn("瓶颈判断：待核实际受阻环节", matching)
        self.assertIn("指标及影响量待核", matching)
        self.assertIn(claim.claim_id, matching)
        self.assertNotIn("原件记录的受阻环节为", matching)

    def test_report_lists_required_module_levels_and_the_plan_level(self) -> None:
        view = build_view()
        primary = view["opportunities"][0]
        version = view["config"].device_table.version
        primary.required_modules = (RequiredModule("表征", version, 25), RequiredModule("进样", version, 26))
        dimension = view["scores"][primary.opportunity_id].dimensions["integration"]
        dimension.required_module_levels = {"表征": 5, "进样": 3}
        matching = section(render(view), "### 6.1", "### 6.2")
        self.assertIn(f"| 进样 | {version} | 26 | 3 档 |", matching)
        self.assertIn("一期集成按必需模块 进样 的 3 档取值", matching)
        dimension.required_module_levels["进样"] = None
        pending = section(render(view), "### 6.1", "### 6.2")
        self.assertIn(f"| 进样 | {version} | 26 | 待核 |", pending)
        self.assertIn("一期集成档位待核", pending)


# --------------------------------------------------------------------------- #
# §8 next actions: role handoff, pilot card template, computed metric
# --------------------------------------------------------------------------- #
class NextActionDeliverableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.markdown = render(build_view())
        self.next_section = section(self.markdown, "## 8.")

    def test_role_handoff_deliverables_are_rendered(self) -> None:
        self.assertIn("### 8.1 触达前准备与角色交付物", self.next_section)
        for role in ("研究员（researcher）", "BD", "售前（应用工程师）",
                     "试点（客户与售前双方）"):
            self.assertIn(role, self.next_section)
        for deliverable in ("一页证据卡", "确认的基线", "接口清单", "独立样品数"):
            self.assertIn(deliverable, self.next_section)

    def test_pilot_card_template_never_fabricates_values(self) -> None:
        self.assertIn("### 8.2 试点卡模板", self.next_section)
        for baseline in ("基线：独立样品数", "基线：中位周转", "基线：P90 周转",
                         "基线：每批人工分钟", "基线：返测率", "基线：样品 ID-结果关联成功率"):
            self.assertIn(baseline, self.next_section)
        self.assertGreaterEqual(self.next_section.count("待采集（假设/待核）"), 7)
        for field in ("首个小试范围", "成功指标", "停止条件", "责任角色", "复核日"):
            self.assertIn(field, self.next_section)
        self.assertIn("周转改善率", self.next_section)
        self.assertNotIn("30%–50%", self.next_section)

    def test_computed_evidence_traceability_rate(self) -> None:
        self.assertIn("### 8.3 本批可自动计算的验收指标", self.next_section)
        self.assertIn("证据可追溯率（本批自动计算）", self.next_section)
        self.assertIn("16/16 = 100.0%", self.next_section)
        self.assertIn("已接纳证据", self.next_section)

    def test_signoff_bottleneck_drives_a_workflow_specific_plan(self) -> None:
        view = build_view()
        opportunity = view["opportunities"][0]
        pain = next(claim for claim in view["claims"] if claim.claim_id == "C-DELIV-0002")
        pain.applicable_unit = opportunity.execution_unit
        pain.quote = "测量完成后，报告签核积压两天并造成交付延期"
        report = render(view)
        demand = section(report, "### 6.1", "### 6.2")
        pilot = section(report, "#### 按机会核对试点边界", "### 8.3")
        for text in (demand, pilot):
            self.assertIn("桌面核查/人工流程", text)
            self.assertIn("脱敏结果文件验证元数据校验和人工签核", text)
            self.assertIn("测量完成到合格报告可用的中位/P90时长", text)
            self.assertIn(pain.claim_id, text)
        self.assertIn("现场另行授权", demand)
        self.assertNotIn("可评估条码", pilot)

    def test_operating_scope_advances_only_with_same_unit_module_and_control_evidence(self) -> None:
        view = build_view()
        opp = view["opportunities"][0]
        score = view["scores"][opp.opportunity_id]
        claims = [claim for claim in view["claims"] if claim.opportunity_id == opp.opportunity_id]
        for claim in claims:
            claim.applicable_unit = opp.execution_unit
        pain = next(claim for claim in claims if claim.dimension is Dimension.PAIN)
        pain.quote = "样品交接登记屡次错配，责任人手工复核形成积压"
        self.assertEqual(_pilot_plan(opp, claims, score).stage, "单机")
        competing = copy.copy(pain)
        competing.claim_id = "C-PILOT-SIGNOFF"
        competing.quote = "报告签核有大量积压，未能按计划向实验人员交付"
        score.dimensions["pain"].claim_ids += (competing.claim_id,)
        self.assertEqual(_pilot_plan(opp, [*claims, competing], score).process, "多个受阻工序待比较")
        score.dimensions["pain"].claim_ids = (pain.claim_id,)
        compliance = next(claim for claim in claims if claim.dimension is Dimension.COMPLIANCE)
        compliance.applicable_unit = "其他执行基地"
        self.assertEqual(_pilot_plan(opp, claims, score).stage, "桌面核查/人工流程")
        compliance.applicable_unit = opp.execution_unit
        opp.required_modules = (RequiredModule("表征", "V-2026.04", 25),
                                RequiredModule("进样", "V-2026.04", 26))
        integration = score.dimensions["integration"]
        integration.anchor = 4
        integration.required_module_levels = {"表征": 4, "进样": 4}
        for suffix, key, fact_class in (
            ("STATUS", "INT-L2-STATUS", "integration.layer2_status_query"),
            ("PHYSICAL", "INT-L4-PHYSICAL", "integration.layer4_physical"),
        ):
            detail = _make_claim(f"C-PILOT-{suffix}", opp, view["entities"][0], Dimension.INTEGRATION,
                                 "D-DELIV-0001", judgment_key=key, fact_class=fact_class)
            detail.applicable_unit = opp.execution_unit
            claims.append(detail)
        self.assertEqual(_pilot_plan(opp, claims, score).stage, "实验岛")
        self.assertEqual(_pilot_plan(opp, claims, score, intent_scope="单机或单环节").stage, "单机")
        integration.anchor = 5
        integration.required_module_levels = {"表征": 5, "进样": 5}
        score.dimensions["compliance"].anchor = 5
        compliance.judgment_key = "COM-CONTROLS"
        automation = next(claim for claim in claims if claim.dimension is Dimension.AUTOMATION)
        automation.judgment_key = "AUT-TRACEABLE"
        self.assertEqual(_pilot_plan(opp, claims, score).stage, "实验岛")
        automation.quote = "实验岛已稳定运行，配方与性能标签可追溯，人工批准后执行并保留停止规则"
        self.assertEqual(_pilot_plan(opp, claims, score).stage, "闭环只读验证")
        self.assertEqual(_pilot_plan(opp, claims, score, intent_scope="实验岛").stage, "实验岛")
        opp.window_status = WindowStatus.AWARDED
        self.assertEqual(_pilot_plan(opp, claims, score).process, "无开放试点范围")


# --------------------------------------------------------------------------- #
# workbook: appended columns, empty cells stay empty, formulas escaped
# --------------------------------------------------------------------------- #
class WorkbookDeliverableTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.specs = list(self.view["config"].report_map["workbook"]["sheets"])
        self.tmp = tempfile.TemporaryDirectory(prefix="mca_report_deliverables_")
        self.addCleanup(self.tmp.cleanup)

    def export(self, view: dict, name: str = "deliverables.xlsx") -> tuple[str, dict]:
        import openpyxl
        target = Path(self.tmp.name) / name
        export_workbook(target, **_workbook_kwargs(view))
        return str(target), openpyxl.load_workbook(str(target))

    def test_sheet_names_and_columns_match_report_map(self) -> None:
        result, workbook = self.export(self.view)
        try:
            self.assertEqual([spec["name"] for spec in self.specs], workbook.sheetnames)
            for spec in self.specs:
                header = [cell.value for cell in workbook[spec["name"]][1]]
                self.assertEqual(list(spec["columns"]), header)
        finally:
            workbook.close()

    def test_legacy_confidence_columns_do_not_shift_exported_values(self) -> None:
        view = copy.deepcopy(self.view)
        for spec in view["config"].report_map["workbook"]["sheets"]:
            if spec["source"] == "tiered":
                spec["columns"].insert(spec["columns"].index("窗口"), "置信")
            if spec["source"] == "claims_documents":
                spec["columns"].insert(spec["columns"].index("状态"), "置信度")
        _, workbook = self.export(view, "legacy.xlsx")
        _, current = self.export(self.view)
        try:
            for name in ("名单与排序", "证据台账"):
                self.assertEqual(list(current[name].values), list(workbook[name].values))
        finally:
            workbook.close()
            current.close()

    def test_tiered_sheet_appended_columns_and_values(self) -> None:
        import openpyxl  # noqa: F401  (local import: optional dependency)
        _, workbook = self.export(self.view)
        try:
            sheet = workbook["名单与排序"]
            header = [cell.value for cell in sheet[1]]
            self.assertEqual(OLD_TIERED_COLUMNS, header[:len(OLD_TIERED_COLUMNS)])
            for column in NEW_TIERED_COLUMNS:
                self.assertIn(column, header)
            index = {name: header.index(name) + 1 for name in header}
            rows = {}
            for row in range(2, sheet.max_row + 1):
                opp_id = sheet.cell(row=row, column=index["机会 ID"]).value
                rows[opp_id] = row
            primary = rows["O-ACA-00001-01"]
            sibling = rows["O-ACA-00001-02"]
            self.assertEqual("是", sheet.cell(row=primary, column=index["代表机会"]).value)
            self.assertEqual("否", sheet.cell(row=sibling, column=index["代表机会"]).value)
            self.assertEqual("清华大学", sheet.cell(row=primary, column=index["采购主体"]).value)
            self.assertEqual("痛点锚点 3", sheet.cell(row=primary, column=index["痛点"]).value)
            self.assertIn("桌面核查/人工流程", sheet.cell(row=primary, column=index["试点配置"]).value)
            self.assertIn("补证", sheet.cell(row=primary, column=index["下一步"]).value)
            self.assertEqual("售前（presales）", sheet.cell(row=primary, column=index["岗位"]).value)
            # empty values must stay empty, never a fabricated date/text
            self.assertIsNone(sheet.cell(row=primary, column=index["复核日"]).value)
            self.assertIsNone(sheet.cell(row=sibling, column=index["采购主体"]).value)
        finally:
            workbook.close()

    def test_evidence_ledger_source_columns_and_event_date(self) -> None:
        _, workbook = self.export(self.view)
        try:
            sheet = workbook["证据台账"]
            header = [cell.value for cell in sheet[1]]
            for column in NEW_LEDGER_COLUMNS:
                self.assertIn(column, header)
            self.assertEqual("适用单元", header[header.index("来源类型") - 1])
            index = {name: header.index(name) + 1 for name in header}
            claim_ids = {sheet.cell(row=row, column=index["证据 ID"]).value: row
                         for row in range(2, sheet.max_row + 1)}
            row = claim_ids["C-DELIV-0006"]  # integration claim bound to the device row
            self.assertEqual("采购文件", sheet.cell(row=row, column=index["来源类型"]).value)
            self.assertEqual("中国政府采购网",
                             sheet.cell(row=row, column=index["来源名称"]).value)
            self.assertEqual("2026-06-24", sheet.cell(row=row, column=index["事件日"]).value)
        finally:
            workbook.close()

    def test_formula_like_external_text_is_escaped(self) -> None:
        view = copy.deepcopy(self.view)
        claims = _claim_map(view)
        claims["C-DELIV-0001"].fact = "=1+1"
        claims["C-DELIV-0002"].quote = "=cmd|' /C calc'!A0"
        _, workbook = self.export(view, "formulas.xlsx")
        try:
            formula_cells = [cell.coordinate for sheet in workbook.worksheets
                             for row in sheet.iter_rows() for cell in row
                             if cell.data_type == "f"]
            self.assertEqual([], formula_cells)
            escaped = [cell.value for sheet in workbook.worksheets
                       for row in sheet.iter_rows() for cell in row
                       if isinstance(cell.value, str) and "cmd" in cell.value]
            self.assertTrue(escaped)
            self.assertTrue(all(value.startswith("'=") for value in escaped))
            ledger = workbook["证据台账"]
            header = [cell.value for cell in ledger[1]]
            fact_column = header.index("事实") + 1
            self.assertIn("'=1+1", [ledger.cell(row=row, column=fact_column).value
                                    for row in range(2, ledger.max_row + 1)])
        finally:
            workbook.close()


# --------------------------------------------------------------------------- #
# backwards compatibility with an older frozen report_map (no pilot_card etc.)
# --------------------------------------------------------------------------- #
class LegacyReportMapTests(unittest.TestCase):
    def test_legacy_report_map_still_renders_defaults(self) -> None:
        view = build_view()
        legacy = copy.deepcopy(view["config"].report_map)
        legacy.pop("pilot_card", None)
        for sheet in legacy.get("workbook", {}).get("sheets", []):
            if sheet.get("source") == "tiered":
                sheet["columns"] = list(OLD_TIERED_COLUMNS)
            if sheet.get("source") == "claims_documents":
                sheet["columns"] = [column for column in sheet["columns"]
                                    if column not in NEW_LEDGER_COLUMNS]
        view["config"].report_map = legacy
        markdown = render(view)
        self.assertIn("### 8.1 触达前准备与角色交付物", markdown)
        self.assertIn("### 8.2 试点卡模板", markdown)
        self.assertIn("待采集（假设/待核）", markdown)
        self.assertIn("证据可追溯率（本批自动计算）", markdown)
        summary = render_summary(run=view["run"], receipt=view["receipt"],
                                 scores=view["scores"], config=view["config"])
        self.assertIn("批次摘要", summary)


if __name__ == "__main__":
    unittest.main(verbosity=2)
