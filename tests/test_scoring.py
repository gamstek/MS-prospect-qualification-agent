"""Tests for mca_harness.decision.scoring (V2 §4 anchors, S/L/U, gate).

Includes the V2 §5 acceptance example:
85% of weight evidenced -> L=63, missing willingness 15% -> U=78,
willingness anchor 3 -> total 72, anchor 1 -> total 66.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_mod
from mca_harness import util
from mca_harness.config import Anchor, DeviceRow, DeviceTable
from mca_harness.decision import confidence as confidence_mod
from mca_harness.decision import device as device_mod
from mca_harness.decision import scoring
from mca_harness.domain import (
    DIMENSIONS,
    AccessLevel,
    Claim,
    ClaimStatus,
    Confidence,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    Opportunity,
    RequiredModule,
    Support,
    Track,
    WindowStatus,
)

CFG = config_mod.load_config(ROOT / "config")
RUN_ID = "R-SCORE"
CUTOFF = dt.date(2026, 11, 25)
NOW = "2026-11-25T08:00:00Z"
ENTITY_ID = "E-IND-00001"
OPP_ID = "O-IND-00001-01"
QUOTE = "计划在2026年完成高通量XRD表征平台建设"


def make_entity(**overrides) -> Entity:
    base = dict(
        entity_id=ENTITY_ID,
        run_id=RUN_ID,
        track=Track.INDUSTRY,
        canonical_name="测试材料集团",
        primary_unit="测试材料集团股份有限公司",
        group_name="测试材料集团",
        identity_status="verified",
        attrs={
            "revenue_cny_100m": 12.5,
            "revenue_currency": "CNY",
            "fiscal_year": "2025",
            "revenue_scope": "合并",
        },
    )
    base.update(overrides)
    return Entity(**base)


def make_opp(**overrides) -> Opportunity:
    base = dict(
        opportunity_id=OPP_ID,
        run_id=RUN_ID,
        entity_id=ENTITY_ID,
        track=Track.INDUSTRY,
        execution_unit="测试材料集团研发中心",
        experiment_stage="待定位",
        window_status=WindowStatus.OPEN_SOLICITATION,
    )
    base.update(overrides)
    return Opportunity(**base)


def make_doc(document_id: str = "D-1", **overrides) -> DocumentVersion:
    base = dict(
        document_id=document_id,
        run_id=RUN_ID,
        source_id="S17",
        url=f"https://example.org/{document_id}",
        publisher="测试材料集团",
        title=f"公开记录 {document_id}",
        doc_type=DocType.PROCUREMENT_NOTICE,
        source_family=f"test:{document_id}",
        publish_date="2025-06-01",
        access_level=AccessLevel.FULL_TEXT,
        locator_kind="paragraph",
        content_fingerprint=f"fp-{document_id}",
    )
    base.update(overrides)
    return DocumentVersion(**base)


def docs_for(*document_ids: str) -> dict[str, DocumentVersion]:
    return {doc_id: make_doc(doc_id) for doc_id in (document_ids or ("D-1",))}


def make_claim(
    claim_id: str,
    fact_class: str,
    anchor: int | None,
    *,
    judgment_key: str = "K-TEST",
    document_id: str = "D-1",
    support: Support = Support.SUPPORT,
    validated: bool = True,
    status: ClaimStatus = ClaimStatus.ACCEPTED,
    opportunity_id: str = OPP_ID,
    **overrides,
) -> Claim:
    info = CFG.rubric.fact_class(fact_class)
    assert info is not None, fact_class
    base = dict(
        claim_id=claim_id,
        run_id=RUN_ID,
        opportunity_id=opportunity_id,
        entity_id=ENTITY_ID,
        judgment_key=judgment_key,
        dimension=Dimension(info.dimension),
        fact=f"{fact_class} 事实",
        quote=QUOTE,
        locator="p1",
        document_id=document_id,
        source_id="S17",
        support=support,
        fact_class=fact_class,
        confidence=Confidence.MEDIUM,
        status=status,
        validated_anchor=anchor if validated else None,
    )
    base.update(overrides)
    return Claim(**base)


def make_table() -> DeviceTable:
    return DeviceTable(
        version="V-TEST.01",
        vendor="国仪量子技术（合肥）股份有限公司",
        source_document="产品全册 20260424",
        published_date="2026-04-24",
        documented_only=True,
        rows=(
            DeviceRow(
                row_no=7,
                product_line="X 射线衍射仪系列",
                model="XRD5000",
                product_name="多晶 X 射线衍射仪",
                sample_forms=("多晶粉末样品",),
                carriers=("标准样品架",),
                interfaces=("REST API（文档明示）",),
                software=("控制软件",),
                deployment=("本地部署",),
                capabilities=("自动化多晶 XRD（文档明示）",),
                page="56-58",
                source_ref="产品全册 p56-58",
                verified_links=("联合验证记录",),
                interface_verified=True,
            ),
        ),
    )


def make_bare_table() -> DeviceTable:
    """Documented row without interface / joint-validation evidence."""
    return DeviceTable(
        version="V-TEST.02",
        vendor="国仪量子技术（合肥）股份有限公司",
        source_document="产品全册 20260424",
        published_date="2026-04-24",
        documented_only=True,
        rows=(
            DeviceRow(
                row_no=8,
                product_line="X 射线衍射仪系列",
                model="XRD6000",
                product_name="多晶 X 射线衍射仪",
                capabilities=("自动化多晶 XRD（文档明示）",),
                page="60",
                source_ref="产品全册 p60",
            ),
        ),
    )


def make_no_joint_table() -> DeviceTable:
    """Documented interfaces + basis, but no joint-validation record yet."""
    return DeviceTable(
        version="V-TEST.03",
        vendor="国仪量子技术（合肥）股份有限公司",
        source_document="产品全册 20260424",
        published_date="2026-04-24",
        documented_only=True,
        rows=(
            DeviceRow(
                row_no=9,
                product_line="X 射线衍射仪系列",
                model="XRD7000",
                product_name="多晶 X 射线衍射仪",
                sample_forms=("多晶粉末样品",),
                carriers=("标准样品架",),
                interfaces=("REST API（文档明示）",),
                deployment=("本地部署",),
                capabilities=("自动化多晶 XRD（文档明示）",),
                page="62",
                source_ref="产品全册 p62",
                interface_verified=True,
            ),
        ),
    )


def example_claims_85pct() -> list[Claim]:
    """Six of seven industry dimensions proven; contributions sum to 63."""
    return [
        make_claim("C-DIR", "direction.material_method_task", 3, judgment_key="DIR-MATERIAL-TASK"),
        make_claim("C-PAIN", "pain.baseline_deadline_impact_owner", 5, judgment_key="PAIN-BASELINE"),
        make_claim("C-PUR", "purchase.unit_project_fund", 3, judgment_key="PUR-UNIT-FUND"),
        make_claim("C-AUT", "automation.in_use", 3, judgment_key="AUT-IN-USE"),
        make_claim("C-INT", "integration.partial", 2, judgment_key="INT-PARTIAL"),
        make_claim("C-COM", "compliance.controls_evidenced", 5, judgment_key="COM-CONTROLS"),
    ]


DOCUMENTS = docs_for("D-1")


class V2ExampleTest(unittest.TestCase):
    """V2 §5: 85% coverage L=63, U=78; willingness 3 -> 72, 1 -> 66."""

    def test_lower_upper_and_coverage(self):
        score = scoring.evaluate_opportunity(make_opp(), example_claims_85pct(), DOCUMENTS, CFG, now=NOW)
        self.assertFalse(score.complete)
        self.assertIsNone(score.s)
        self.assertEqual(score.l, 63.0)
        self.assertEqual(score.u, 78.0)
        self.assertAlmostEqual(score.coverage, 0.85)
        self.assertIn("MISSING:willingness", score.reasons)

    def test_missing_willingness_lists_dimension_none(self):
        score = scoring.evaluate_opportunity(make_opp(), example_claims_85pct(), DOCUMENTS, CFG, now=NOW)
        self.assertEqual(score.dimensions["willingness"].claim_ids, ())
        self.assertIsNone(score.dimensions["willingness"].anchor)

    def test_willingness_anchor_three_gives_72(self):
        claim = make_claim(
            "C-WIL", "willingness.owned_task", 3, judgment_key="WIL-TASK"
        )
        score = scoring.evaluate_opportunity(
            make_opp(), example_claims_85pct() + [claim], DOCUMENTS, CFG, now=NOW
        )
        self.assertTrue(score.complete)
        self.assertEqual(score.s, 72.0)
        self.assertEqual(score.coverage, 1.0)

    def test_willingness_anchor_one_gives_66(self):
        claim = make_claim(
            "C-WIL", "willingness.generic_news", 1, judgment_key="WIL-NEWS"
        )
        score = scoring.evaluate_opportunity(
            make_opp(), example_claims_85pct() + [claim], DOCUMENTS, CFG, now=NOW
        )
        self.assertTrue(score.complete)
        self.assertEqual(score.s, 66.0)

    def test_contribution_formula(self):
        claims = example_claims_85pct()
        score = scoring.evaluate_opportunity(make_opp(), claims, DOCUMENTS, CFG, now=NOW)
        weights = CFG.rubric.weights["industry"]
        expected_anchors = {
            "direction": 3,
            "pain": 5,
            "purchasing_power": 3,
            "automation": 3,
            "integration": 2,
            "compliance": 5,
        }
        manual = {
            dimension: weights[dimension] * anchor / 5
            for dimension, anchor in expected_anchors.items()
        }
        self.assertEqual(score.l, round(sum(manual.values()), 4))
        for dimension, anchor in expected_anchors.items():
            self.assertEqual(score.dimensions[dimension].anchor, anchor)

    def test_dimension_claim_ids_traceable(self):
        claims = example_claims_85pct()
        score = scoring.evaluate_opportunity(make_opp(), claims, DOCUMENTS, CFG, now=NOW)
        by_id = {claim.claim_id: claim for claim in claims}
        for dimension_score in score.dimensions.values():
            if dimension_score.anchor is None:
                continue
            self.assertTrue(dimension_score.claim_ids)
            for claim_id in dimension_score.claim_ids:
                self.assertIn(claim_id, by_id)
                self.assertEqual(by_id[claim_id].dimension, dimension_score.dimension)


class AnchorRuleTest(unittest.TestCase):
    def test_zero_anchor_needs_rebuttal(self):
        only_news = make_claim(
            "C-NEWS", "willingness.generic_news", 1, judgment_key="WIL-NEWS"
        )
        dim = scoring.aggregate_dimension(Dimension.WILLINGNESS, [only_news], CFG)
        self.assertEqual(dim.anchor, 1)
        empty = scoring.aggregate_dimension(Dimension.WILLINGNESS, [], CFG)
        self.assertIsNone(empty.anchor)
        rebuttal = make_claim(
            "C-CANCEL", "willingness.rebuttal_cancelled", 0,
            judgment_key="WIL-CANCELLED", support=Support.REBUTTAL,
        )
        dim0 = scoring.aggregate_dimension(Dimension.WILLINGNESS, [rebuttal], CFG)
        self.assertEqual(dim0.anchor, 0)
        self.assertIn("REBUTTAL_ANCHOR", dim0.notes)

    def test_all_fact_classes_required(self):
        # 4/5 hint claims alone do not satisfy anchor 3 which needs the 3-class
        claims = [
            make_claim("C-BATCH", "direction.batch_hint", 4, judgment_key="DIR-BATCH-HINT"),
        ]
        dim = scoring.aggregate_dimension(Dimension.DIRECTION, claims, CFG)
        self.assertIsNone(dim.anchor)

    def test_any_of_raises_anchor(self):
        base = make_claim(
            "C-MAT", "direction.material_method_task", 3, judgment_key="DIR-MATERIAL-TASK"
        )
        three = scoring.aggregate_dimension(Dimension.DIRECTION, [base], CFG)
        self.assertEqual(three.anchor, 3)
        hint = make_claim("C-BATCH", "direction.batch_hint", 4, judgment_key="DIR-BATCH-HINT")
        four = scoring.aggregate_dimension(Dimension.DIRECTION, [base, hint], CFG)
        self.assertEqual(four.anchor, 4)
        formal = make_claim(
            "C-INPERIOD", "direction.in_period_batch_task", 5, judgment_key="DIR-IN-PERIOD-BATCH"
        )
        five = scoring.aggregate_dimension(Dimension.DIRECTION, [base, hint, formal], CFG)
        self.assertEqual(five.anchor, 5)

    def test_min_claims_is_enforced(self):
        anchors = dict(CFG.rubric.anchors["direction"])
        anchors[3] = Anchor(score=3, fact_classes=("direction.material_method_task",), min_claims=2)
        rubric = dataclasses.replace(CFG.rubric, anchors={**CFG.rubric.anchors, "direction": anchors})
        config = dataclasses.replace(CFG, rubric=rubric)
        one = make_claim("C-1", "direction.material_method_task", 3)
        self.assertIsNone(scoring.aggregate_dimension(Dimension.DIRECTION, [one], config).anchor)
        two = make_claim("C-2", "direction.material_method_task", 3)
        self.assertEqual(
            scoring.aggregate_dimension(Dimension.DIRECTION, [one, two], config).anchor, 3
        )

    def test_unscored_fact_classes_never_score(self):
        group_revenue = make_claim(
            "C-REV", "purchase.group_revenue", None, judgment_key="PUR-GROUP-REVENUE",
            validated=False,
        )
        identity = make_claim(
            "C-ID", "direction.identity", None, judgment_key="DIR-IDENTITY", validated=False
        )
        self.assertIsNone(
            scoring.aggregate_dimension(Dimension.PURCHASING_POWER, [group_revenue], CFG).anchor
        )
        self.assertIsNone(
            scoring.aggregate_dimension(Dimension.DIRECTION, [identity], CFG).anchor
        )

    def test_background_claims_do_not_satisfy_anchor(self):
        background = make_claim(
            "C-BG", "willingness.owned_task", 3,
            judgment_key="WIL-TASK", support=Support.BACKGROUND,
        )
        dim = scoring.aggregate_dimension(Dimension.WILLINGNESS, [background], CFG)
        self.assertIsNone(dim.anchor)

    def test_rejected_claims_ignored(self):
        rejected = make_claim(
            "C-REJ", "willingness.owned_task", 3,
            judgment_key="WIL-TASK", status=ClaimStatus.REJECTED,
        )
        dim = scoring.aggregate_dimension(Dimension.WILLINGNESS, [rejected], CFG)
        self.assertIsNone(dim.anchor)

    def test_conflict_dimension_not_evaluable(self):
        conflict = make_claim(
            "C-CF", "willingness.owned_task", 3,
            judgment_key="WIL-TASK", status=ClaimStatus.CONFLICT,
        )
        dim = scoring.aggregate_dimension(Dimension.WILLINGNESS, [conflict], CFG)
        self.assertIsNone(dim.anchor)
        self.assertEqual(dim.confidence, Confidence.LOW)
        self.assertIn("R_CONFLICT", dim.notes)


class DeviceGateScoringTest(unittest.TestCase):
    def integration_claims(self) -> list[Claim]:
        return [
            make_claim(
                "C-I3", "integration.customer_side_evidence", 3,
                judgment_key="INT-CUSTOMER-EVIDENCE",
            ),
            make_claim(
                "C-I4", "integration.both_sides_docs", 4,
                judgment_key="INT-BOTH-DOCS", device_row="XRD5000", device_version="V-TEST.01",
            ),
        ]

    def test_anchor_four_needs_bound_device_table(self):
        config = dataclasses.replace(CFG, device_table=make_table())
        dim = scoring.aggregate_dimension(
            Dimension.INTEGRATION, self.integration_claims(), config,
            device_table=config.device_table,
        )
        self.assertEqual(dim.anchor, 4)

    def test_anchor_four_drops_to_three_without_table(self):
        config = dataclasses.replace(CFG, device_table=None)
        dim = scoring.aggregate_dimension(
            Dimension.INTEGRATION, self.integration_claims(), config, device_table=None
        )
        self.assertEqual(dim.anchor, 3)

    def test_anchor_four_drops_when_row_missing(self):
        config = dataclasses.replace(CFG, device_table=make_table())
        claims = self.integration_claims()
        claims[1].device_row = "UNKNOWN-MODEL"
        dim = scoring.aggregate_dimension(
            Dimension.INTEGRATION, claims, config, device_table=config.device_table
        )
        self.assertEqual(dim.anchor, 3)

    def test_level_four_cannot_combine_two_incomplete_device_rows(self):
        both_sides_row = make_bare_table().rows[0]
        other_row = dataclasses.replace(make_table().rows[0], page="", source_ref="", capabilities=())
        table = dataclasses.replace(make_table(), rows=(other_row, both_sides_row))
        config = dataclasses.replace(CFG, device_table=table)
        claims = self.integration_claims()
        claims[0].device_row = "7"
        claims[0].device_version = table.version
        claims[1].device_row = "8"
        dim = scoring.aggregate_dimension(Dimension.INTEGRATION, claims, config)
        self.assertEqual(dim.anchor, 3)
        self.assertEqual(dim.claim_ids, ("C-I3",))

    def test_verified_joint_record_supports_its_own_device_even_if_not_in_catalogue(self):
        table = make_no_joint_table()
        config = dataclasses.replace(CFG, device_table=table)
        claim = make_claim(
            "C-I5", "integration.joint_validation", 5,
            judgment_key="INT-JOINT", device_row="9", device_version=table.version,
        )
        dim = scoring.aggregate_dimension(Dimension.INTEGRATION, [claim], config)
        self.assertEqual(dim.anchor, 5)
        self.assertEqual(device_mod.mapping_from_claim(claim, config).weakest_level, 5)

    def test_device_gate_three_needs_no_table(self):
        config = dataclasses.replace(CFG, device_table=None)
        claims = [self.integration_claims()[0]]
        dim = scoring.aggregate_dimension(
            Dimension.INTEGRATION, claims, config, device_table=None
        )
        self.assertEqual(dim.anchor, 3)


class CompleteScoreTest(unittest.TestCase):
    def _academic_claims(self) -> list[Claim]:
        specs = [
            ("direction.material_method_task", "DIR-MATERIAL-TASK"),
            ("pain.bottleneck_located", "PAIN-BOTTLENECK"),
            ("purchase.unit_project_fund", "PUR-UNIT-FUND"),
            ("automation.in_use", "AUT-IN-USE"),
            ("willingness.owned_task", "WIL-TASK"),
            ("integration.partial", "INT-PARTIAL"),
            ("compliance.reviewable", "COM-REVIEWABLE"),
        ]
        return [
            make_claim(f"C-{i}", fact_class, CFG.rubric.fact_class(fact_class).level_hint,
                       judgment_key=key)
            for i, (fact_class, key) in enumerate(specs)
        ]

    def test_academic_complete_score_uses_academic_weights(self):
        entity = make_entity(
            track=Track.ACADEMIC, entity_id="E-ACA-00001",
            primary_unit="北京大学", group_name=None, identity_status="verified", attrs={},
        )
        opp = make_opp(opportunity_id="O-ACA-00001-01", entity_id=entity.entity_id,
                       track=Track.ACADEMIC, execution_unit="北京大学材料科学与工程学院")
        claims = self._academic_claims()
        for claim in claims:
            claim.entity_id = entity.entity_id
            claim.opportunity_id = opp.opportunity_id
        score = scoring.evaluate_opportunity(opp, claims, DOCUMENTS, CFG, now=NOW, entity=entity)
        self.assertTrue(score.complete)
        weights = CFG.rubric.weights["academic"]
        expected = round(
            sum(weights[d.value] * score.dimensions[d.value].anchor / 5 for d in DIMENSIONS), 4
        )
        self.assertEqual(score.s, expected)
        self.assertEqual(score.confidence, Confidence.MEDIUM)
        self.assertEqual(score.qualification["status"], "pass")

    def test_other_opportunity_claims_are_ignored(self):
        claims = example_claims_85pct()
        foreign = make_claim(
            "C-OUT", "willingness.owned_task", 3,
            judgment_key="WIL-TASK", opportunity_id="O-OTHER-01",
        )
        score = scoring.evaluate_opportunity(
            make_opp(), claims + [foreign], DOCUMENTS, CFG, now=NOW
        )
        self.assertIsNone(score.s)
        self.assertIsNone(score.dimensions["willingness"].anchor)

    def test_claims_without_opportunity_id_are_accepted_when_none_match(self):
        claims = [make_claim("C-X", "direction.material_method_task", 3)]
        for claim in claims:
            claim.opportunity_id = ""
        score = scoring.evaluate_opportunity(make_opp(), claims, DOCUMENTS, CFG, now=NOW)
        self.assertEqual(score.dimensions["direction"].anchor, 3)


class QualificationGateTest(unittest.TestCase):
    def test_gate_returns_contract_keys(self):
        entity = make_entity()
        result = scoring.qualification_gate(make_opp(), entity, [], CFG)
        self.assertEqual(set(result), {"status", "reasons", "revenue"})
        self.assertEqual(result["status"], "pass")

    def test_industry_low_revenue_fails(self):
        entity = make_entity(
            attrs={"revenue_cny_100m": 1.0, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "单体"}
        )
        self.assertEqual(scoring.qualification_gate(make_opp(), entity, [], CFG)["status"], "fail")

    def test_missing_entity_is_pending(self):
        self.assertEqual(scoring.qualification_gate(make_opp(), None, [], CFG)["status"], "pending")

    def test_evaluate_opportunity_accepts_entity_keyword(self):
        score = scoring.evaluate_opportunity(
            make_opp(), example_claims_85pct(), DOCUMENTS, CFG, now=NOW, entity=make_entity()
        )
        self.assertEqual(score.qualification["status"], "pass")
        score_no_entity = scoring.evaluate_opportunity(
            make_opp(), example_claims_85pct(), DOCUMENTS, CFG, now=NOW
        )
        self.assertEqual(score_no_entity.qualification["status"], "pending")

    def test_stale_fiscal_year_is_pending(self):
        entity = make_entity(
            attrs={"revenue_cny_100m": 12.5, "revenue_currency": "CNY",
                   "fiscal_year": "2023", "revenue_scope": "合并"}
        )
        result = scoring.qualification_gate(make_opp(), entity, [], CFG)
        self.assertEqual(result["status"], "pending")
        self.assertIn("FISCAL_YEAR_STALE", result["reasons"])

    def test_foreign_currency_is_pending(self):
        entity = make_entity(
            attrs={"revenue_cny_100m": 12.5, "revenue_currency": "USD",
                   "fiscal_year": "2025", "revenue_scope": "合并"}
        )
        result = scoring.qualification_gate(make_opp(), entity, [], CFG)
        self.assertEqual(result["status"], "pending")
        self.assertIn("CURRENCY_NOT_CNY", result["reasons"])

    def test_revenue_claim_with_thousands_separator_parses(self):
        claim = make_claim(
            "C-REV", "purchase.group_revenue", None,
            judgment_key="PUR-GROUP-REVENUE", validated=False,
            fact="万华化学 2025 年合并口径销售收入 2,032.35 亿元（人民币，集团口径，财年 2025）",
            quote="2025 年公司实现销售收入 2,032.35 亿元",
        )
        result = scoring.qualification_gate(make_opp(), None, [claim], CFG)
        self.assertEqual(result["status"], "pass")
        self.assertAlmostEqual(result["revenue"]["cny_100m"], 2032.35)


class DeviceModuleTest(unittest.TestCase):
    """Device mapping record and integration 3/4/5 gates (thresholds §device_table)."""

    def test_mapping_record_contains_version_row_sample_carrier_interface_deployment(self):
        config = dataclasses.replace(CFG, device_table=make_table())
        mapping = device_mod.device_mapping("XRD5000", config, device_version="V-TEST.01")
        self.assertEqual(mapping.device_version, "V-TEST.01")
        self.assertEqual(mapping.row_no, 7)
        self.assertEqual(mapping.model, "XRD5000")
        self.assertEqual(mapping.sample_forms, ("多晶粉末样品",))
        self.assertEqual(mapping.carriers, ("标准样品架",))
        self.assertEqual(mapping.interfaces, ("REST API（文档明示）",))
        self.assertEqual(mapping.deployment, ("本地部署",))
        self.assertTrue(mapping.documented)
        self.assertEqual(mapping.weakest_level, 5)
        self.assertEqual(mapping.weakest_link, "")

    def test_mapping_flags_undocumented_interface_as_weakest_link(self):
        config = dataclasses.replace(CFG, device_table=make_bare_table())
        mapping = device_mod.device_mapping("XRD6000", config, device_version="V-TEST.02")
        self.assertTrue(mapping.documented)  # page + capabilities are documented
        self.assertFalse(mapping.interface_verified)
        self.assertEqual(mapping.weakest_level, 3)
        self.assertEqual(mapping.weakest_link, "both_interfaces")
        self.assertIn("both_interfaces", mapping.missing)
        self.assertTrue(any("接口" in note for note in mapping.notes))

    def test_mapping_missing_row(self):
        config = dataclasses.replace(CFG, device_table=make_table())
        mapping = device_mod.device_mapping("NO-SUCH-MODEL", config, device_version="V-TEST.01")
        self.assertIsNone(mapping.row_no)
        self.assertEqual(mapping.weakest_level, 0)
        self.assertIn("row_no", mapping.missing)

    def test_mapping_does_not_reuse_current_row_for_an_old_table_version(self):
        config = dataclasses.replace(CFG, device_table=make_table())
        mapping = device_mod.device_mapping("7", config, device_version="V-OLD")
        self.assertFalse(mapping.version_matches)
        self.assertFalse(mapping.documented)
        self.assertIsNone(mapping.row_no)
        self.assertEqual(mapping.weakest_level, 0)
        self.assertIn("device_table_version", mapping.missing)

    def test_level_three_allowed_without_table(self):
        config = dataclasses.replace(CFG, device_table=None)
        self.assertTrue(device_mod.check_level(3, config).ok)

    def test_level_four_requires_table(self):
        config = dataclasses.replace(CFG, device_table=None)
        result = device_mod.check_level(4, config, device_version="V-TEST.01", model="XRD5000")
        self.assertFalse(result.ok)
        self.assertEqual(result.reason_code, "R_DEVICE_TABLE_REQUIRED")

    def test_level_four_contract_mode_only_needs_version_and_row(self):
        config = dataclasses.replace(CFG, device_table=make_bare_table())
        result = device_mod.check_level(
            4, config, device_version="V-TEST.02", model="XRD6000", strict=False
        )
        self.assertTrue(result.ok)

    def test_level_four_strict_needs_interfaces_and_documented_basis(self):
        config = dataclasses.replace(CFG, device_table=make_bare_table())
        result = device_mod.check_level(
            4, config, device_version="V-TEST.02", model="XRD6000", strict=True
        )
        self.assertFalse(result.ok)
        self.assertIn("both_interfaces", result.missing)

    def test_level_five_needs_joint_validation(self):
        config = dataclasses.replace(CFG, device_table=make_no_joint_table())
        four = device_mod.check_level(
            4, config, device_version="V-TEST.03", model="XRD7000", strict=True
        )
        self.assertTrue(four.ok)
        five = device_mod.check_level(
            5, config, device_version="V-TEST.03", model="XRD7000", strict=True
        )
        self.assertFalse(five.ok)
        self.assertEqual(five.reason_code, "R_JOINT_VALIDATION_REQUIRED")
        good_config = dataclasses.replace(CFG, device_table=make_table())
        good_five = device_mod.check_level(
            5, good_config, device_version="V-TEST.01", model="XRD5000",
            joint_validation=True, strict=True,
        )
        self.assertTrue(good_five.ok)

    def test_integration_level_reports_highest_documented(self):
        config = dataclasses.replace(CFG, device_table=make_no_joint_table())
        self.assertEqual(
            device_mod.integration_level(
                config, device_version="V-TEST.03", model="XRD7000"
            ),
            4,
        )
        self.assertEqual(
            device_mod.integration_level(
                config, device_version="V-TEST.03", model="XRD7000", joint_validation=True
            ),
            5,
        )

    def test_weakest_required_module_decides_maturity(self):
        self.assertEqual(
            device_mod.weakest_required({"sample": 5, "carrier": 3, "interface": 4}),
            ("carrier", 3),
        )
        self.assertEqual(device_mod.weakest_required({}), ("", 3))

    def test_requirement_binding_caps_integration_and_preserves_missing_modules(self):
        table = dataclasses.replace(make_table(), rows=make_table().rows + make_bare_table().rows)
        config = dataclasses.replace(CFG, device_table=table)
        opportunity = make_opp(required_modules=(
            RequiredModule("表征", table.version, 7), RequiredModule("进样", table.version, 8),
        ))
        joint = make_claim(
            "C-I5", "integration.joint_validation", 5, judgment_key="INT-JOINT",
            device_row="7", device_version=table.version,
        )
        feed = make_claim(
            "C-I3", "integration.customer_side_evidence", 3, judgment_key="INT-CUSTOMER-EVIDENCE",
            device_row="8", device_version=table.version,
        )
        scored = scoring.evaluate_opportunity(opportunity, [joint, feed], DOCUMENTS, config).dimensions["integration"]
        self.assertEqual(scored.anchor, 3)
        self.assertEqual(scored.required_module_levels, {"表征": 5, "进样": 3})
        self.assertEqual(scored.claim_ids, ("C-I3", "C-I5"))
        partial = scoring.evaluate_opportunity(opportunity, [joint], DOCUMENTS, config).dimensions["integration"]
        self.assertIsNone(partial.anchor)
        self.assertEqual(partial.required_module_levels, {"表征": 5, "进样": None})


class ConflictConfidenceTest(unittest.TestCase):
    def test_direction_mentions_do_not_upgrade_a_material_task_anchor(self):
        claims = [
            make_claim("C-TASK", "direction.material_method_task", 3, document_id="D-1"),
            make_claim("C-MENTION", "direction.mention", 1, document_id="D-2"),
        ]
        documents = {
            "D-1": make_doc("D-1", access_level=AccessLevel.ABSTRACT),
            "D-2": make_doc("D-2"),
        }
        score = scoring.evaluate_opportunity(make_opp(), claims, documents, CFG, cutoff=CUTOFF)
        direction = score.dimensions["direction"]
        self.assertEqual(direction.anchor, 3)
        self.assertEqual(direction.claim_ids, ("C-TASK",))
        self.assertIs(direction.confidence, Confidence.LOW)

    def test_composite_anchor_uses_least_supported_required_judgment(self):
        claims = [
            make_claim("C-PIPE", "automation.in_use", 3, document_id="D-1"),
            make_claim("C-TRACE", "automation.trace_hint", 4, document_id="D-2"),
        ]
        score = scoring.evaluate_opportunity(make_opp(), claims, docs_for("D-1", "D-2"),
                                             CFG, cutoff=CUTOFF)
        automation = score.dimensions["automation"]
        self.assertEqual(automation.anchor, 4)
        self.assertIs(automation.confidence, Confidence.MEDIUM)

    def test_evaluate_opportunity_lowers_confidence_on_conflict(self):
        claims = example_claims_85pct()
        conflicted = make_claim(
            "C-CF", "pain.partial_metric", 2, judgment_key="PAIN-PARTIAL-METRIC",
            status=ClaimStatus.CONFLICT,
        )
        score = scoring.evaluate_opportunity(
            make_opp(), claims + [conflicted], DOCUMENTS, CFG, now=NOW
        )
        self.assertIsNone(score.dimensions["pain"].anchor)
        self.assertEqual(score.dimensions["pain"].confidence, Confidence.LOW)
        self.assertEqual(score.confidence, Confidence.LOW)
        self.assertIn("CONFLICT:pain", score.reasons)


class DigestAndOrderingTest(unittest.TestCase):
    def test_score_id_and_evidence_digest_are_deterministic(self):
        claims = example_claims_85pct()
        first = scoring.evaluate_opportunity(make_opp(), claims, DOCUMENTS, CFG, now=NOW)
        second = scoring.evaluate_opportunity(make_opp(), claims, DOCUMENTS, CFG, now=NOW)
        self.assertEqual(first.score_id, second.score_id)
        self.assertEqual(first.evidence_digest, second.evidence_digest)
        self.assertEqual(
            first.score_id, util.make_id("SC", RUN_ID, OPP_ID, first.evidence_digest)
        )
        changed = example_claims_85pct()
        changed[0].quote = "另一段引文"
        third = scoring.evaluate_opportunity(make_opp(), changed, DOCUMENTS, CFG, now=NOW)
        self.assertNotEqual(first.evidence_digest, third.evidence_digest)

    def test_ordering_fields(self):
        claims = example_claims_85pct()
        documents = {
            "D-1": make_doc("D-1", publish_date="2024-01-01"),
            "D-2": make_doc("D-2", publish_date="2025-09-01"),
        }
        claims[1].document_id = "D-2"
        score = scoring.evaluate_opportunity(make_opp(), claims, documents, CFG, now=NOW)
        self.assertEqual(score.ordering["latest_evidence_date"], "2025-09-01")
        self.assertEqual(score.ordering["pain"], 5)
        self.assertEqual(score.ordering["opportunity_id"], OPP_ID)
        self.assertFalse(score.ordering["formal"])
        self.assertGreater(score.ordering["compliance_risk"], 0)  # qualification pending

    def test_evaluate_run_returns_mapping(self):
        opp_a = make_opp()
        entity_b = make_entity(entity_id="E-IND-00002")
        opp_b = make_opp(opportunity_id="O-IND-00002-01", entity_id=entity_b.entity_id)
        claims_by_opp = {OPP_ID: example_claims_85pct()}
        result = scoring.evaluate_run(
            [opp_a, opp_b], claims_by_opp, DOCUMENTS, CFG, now=NOW
        )
        self.assertEqual(set(result), {OPP_ID, opp_b.opportunity_id})
        self.assertIsNone(result[opp_b.opportunity_id].s)


if __name__ == "__main__":
    unittest.main()
