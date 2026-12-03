"""Unit tests for the objective analysis report (``reporting/analysis.py``).

Offline and deterministic: the frozen view is constructed by hand (mirroring the
construction style of ``tests/test_reporting.py``) and the versioned configuration
is read directly from ``config/*.json`` — no ledger, no network, no wall clock.

The suite covers, at minimum:
* a formal score with accepted evidence -> ``supported`` conclusions whose
  ``evidence_ids`` resolve to accepted claims;
* no formal score -> ``no_formal_score`` / ``insufficient_evidence`` wording that
  never fabricates a conclusion;
* a forged evidence id -> ``validate_analysis(...).ok is False``;
* counts and ``opportunities`` consistency;
* Markdown with no ``None``/``TODO`` placeholders;
* determinism (two builds produce the same JSON).
"""

from __future__ import annotations

import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import util  # noqa: E402
from mca_harness.config import Policy, Thresholds  # noqa: E402
from mca_harness.domain import (  # noqa: E402
    DIMENSIONS,
    AccessLevel,
    Claim,
    ClaimStatus,
    Confidence,
    Conflict,
    Dimension,
    DimensionScore,
    DocType,
    DocumentVersion,
    Entity,
    Gap,
    Opportunity,
    OpportunityScore,
    ResearchStatus,
    Run,
    Tier,
    Track,
    WindowStatus,
)
from mca_harness.reporting.analysis import (  # noqa: E402
    ANALYSIS_VERSION,
    build_analysis,
    render_analysis_markdown,
    validate_analysis,
)


# --------------------------------------------------------------------------- #
# configuration stub (reads versioned JSON, avoids the full config loader)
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


class _StubConfig:
    def __init__(self) -> None:
        self.report_map = _read_config_json("report_map.v1.json")
        thresholds_raw = _read_config_json("thresholds.v1.json")
        self.thresholds = Thresholds(version=str(thresholds_raw.get("version", "1.0.0")),
                                     raw=thresholds_raw)
        policy_raw = _read_config_json("policy.v1.json")
        self.policy = Policy(version=str(policy_raw.get("version", "1.0.0")), raw=policy_raw)
        self.rubric = _StubRubric()
        self.playbooks = {}
        self.device_table = None
        self.digest = "cfg-digest-analysis-tests"
        self.versions = {"rubric": "1.0.0", "thresholds": "1.0.0"}


# --------------------------------------------------------------------------- #
# frozen-view fixture
# --------------------------------------------------------------------------- #
_NOW = "2026-11-25T12:00:00"

_DIM_KEYS: dict[Dimension, str] = {
    Dimension.DIRECTION: "DIR-TEST",
    Dimension.PAIN: "PAIN-TEST",
    Dimension.PURCHASING_POWER: "PUR-TEST",
    Dimension.AUTOMATION: "AUTO-TEST",
    Dimension.WILLINGNESS: "WIL-TEST",
    Dimension.INTEGRATION: "INT-TEST",
    Dimension.COMPLIANCE: "COMP-TEST",
}


def _make_document(document_id: str, run_id: str, publisher: str,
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
                status: ClaimStatus = ClaimStatus.ACCEPTED) -> Claim:
    accepted = status is ClaimStatus.ACCEPTED
    return Claim(
        claim_id=claim_id,
        run_id=opportunity.run_id,
        opportunity_id=opportunity.opportunity_id,
        entity_id=entity.entity_id,
        judgment_key=_DIM_KEYS[dimension],
        dimension=dimension,
        fact=f"{dimension.value_cn}：公开记录中的第 {index} 条事实。",
        quote=f"这是第 {index} 条可在公开原件中精确定位的证据摘记，长度足够。",
        locator="p1 第2段",
        document_id=document_id,
        source_id="S01",
        support="support",
        claim_scope="unit",
        applicable_unit=entity.primary_unit or entity.canonical_name,
        fact_class=f"{dimension.value}.test_fact",
        confidence=Confidence.MEDIUM,
        status=status,
        reason_code="OK_ACCEPTED" if accepted else "R_QUOTE_NOT_FOUND",
        validated_anchor=3 if accepted else None,
        proposer="rule-reader",
        evidence_independence_key=f"family-{document_id}",
        created_at="2026-11-25T00:00:00",
        verified_at="2026-11-25T00:00:00",
    )


def _fixture_evidence_digest(claims: list[Claim]) -> str:
    """Independently rebuild the frozen per-opportunity evidence digest.

    Mirrors ``decision/scoring.py`` (content hash of the accepted claims of the
    opportunity) so the validator's best-effort digest check is exercised with a
    real content hash, not a synthetic marker.
    """
    accepted = [claim for claim in claims if claim.status is ClaimStatus.ACCEPTED]
    payload = [
        {
            "claim_id": claim.claim_id,
            "document_id": claim.document_id,
            "judgment_key": claim.judgment_key,
            "fact_class": claim.fact_class,
            "quote": util.norm_text(claim.quote),
            "validated_anchor": claim.validated_anchor,
        }
        for claim in sorted(accepted, key=lambda item: item.claim_id)
    ]
    return util.digest_obj(payload)


def _make_score(opportunity: Opportunity, claim_ids_by_dimension: dict[str, tuple[str, ...]],
                *, tier: Tier, rank: int, confidence: Confidence,
                evidence_digest: str, config: _StubConfig, anchor: int = 3,
                qualification: dict | None = None) -> OpportunityScore:
    weights = config.rubric.weights[opportunity.track.value]
    dimensions: dict[str, DimensionScore] = {}
    total = 0.0
    for dimension in DIMENSIONS:
        dimensions[dimension.value] = DimensionScore(
            dimension=dimension,
            anchor=anchor,
            claim_ids=tuple(claim_ids_by_dimension[dimension.value]),
            fact_classes=(f"{dimension.value}.test_fact",),
            confidence=confidence,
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
        confidence=confidence,
        complete=True,
        tier=tier,
        rank=rank,
        reasons=(),
        risk=(),
        qualification=qualification or {"status": "pass"},
        window_status=opportunity.window_status.value,
        evidence_digest=evidence_digest,
        config_digest=config.digest,
        ordering={"total": total, "confidence_rank": confidence.rank},
        computed_at="2026-11-25T00:00:00",
    )


def build_view() -> dict:
    """Two scored opportunities (7 accepted claims each) plus one rejected claim each."""
    config = _StubConfig()
    run = Run(
        run_id="R-ANA-0001",
        cutoff_date="2026-11-25",
        tracks=("academic", "industry"),
        material_scope=("电池正极与固态电解质",),
        roster_version="roster-v1",
        config_digest=config.digest,
        created_at="2026-11-25T00:00:00",
        device_table_version=None,
    )
    receipt = {
        "run_id": run.run_id,
        "tracks": ["academic", "industry"],
        "raw_rows": 4,
        "valid_entities": 2,
        "duplicate_rows": 0,
        "clarify_rows": 0,
        "unsupported_rows": 0,
        "not_sampled_rows": 0,
        "sampled_entities": 2,
        "opportunity_splits": 2,
        "closure_ok": True,
        "closure_equation": "原始行 4 = 有效对象 2 + 重复合并 0 + 待澄清 0 + 暂不支持 0",
        "warnings": [],
    }
    academic_entity = Entity(
        entity_id="E-ACA-00001", run_id=run.run_id, track=Track.ACADEMIC,
        canonical_name="张三", primary_unit="清华大学", raw_row_no=1,
        identity_status="pending", material_direction="高分子材料",
        title_label="教授", created_at=run.created_at,
    )
    industry_entity = Entity(
        entity_id="E-IND-00001", run_id=run.run_id, track=Track.INDUSTRY,
        canonical_name="示例新材料股份有限公司", primary_unit="示例新材料股份有限公司",
        raw_row_no=2, identity_status="verified", material_direction="电池正极与前驱体",
        attrs={"revenue_cny_100m": 120.5, "revenue_currency": "CNY",
               "revenue_scope": "group"},
        created_at=run.created_at,
    )
    academic_opp = Opportunity(
        opportunity_id="O-ACA-00001-01", run_id=run.run_id,
        entity_id=academic_entity.entity_id, track=Track.ACADEMIC,
        execution_unit="清华大学", experiment_stage="待定位",
        opportunity_type="research_task", title="张三：首轮研究机会",
        research_status=ResearchStatus.FROZEN, window_status=WindowStatus.IN_RESEARCH,
        created_at=run.created_at, updated_at=run.created_at,
    )
    industry_opp = Opportunity(
        opportunity_id="O-IND-00001-01", run_id=run.run_id,
        entity_id=industry_entity.entity_id, track=Track.INDUSTRY,
        execution_unit="示例新材料股份有限公司", experiment_stage="待定位",
        opportunity_type="research_task", buyer="示例新材料股份有限公司",
        title="示例新材料：首轮研究机会", research_status=ResearchStatus.FROZEN,
        window_status=WindowStatus.OPEN_SOLICITATION,
        created_at=run.created_at, updated_at=run.created_at,
    )
    documents = [
        _make_document("D-ACA-0001", run.run_id, "清华大学"),
        _make_document("D-IND-0001", run.run_id, "示例新材料股份有限公司",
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
    # rejected claims must never appear in the analysis evidence list
    claims.append(_make_claim("C-ACA-0099", academic_opp, academic_entity,
                              Dimension.DIRECTION, "D-ACA-0001", index=99,
                              status=ClaimStatus.REJECTED))
    claims.append(_make_claim("C-IND-0099", industry_opp, industry_entity,
                              Dimension.DIRECTION, "D-IND-0001", index=99,
                              status=ClaimStatus.REJECTED))
    academic_digest = _fixture_evidence_digest(
        [claim for claim in claims if claim.opportunity_id == academic_opp.opportunity_id])
    industry_digest = _fixture_evidence_digest(
        [claim for claim in claims if claim.opportunity_id == industry_opp.opportunity_id])
    academic_score = _make_score(
        academic_opp, academic_claim_ids, tier=Tier.VERIFY, rank=2,
        confidence=Confidence.MEDIUM, evidence_digest=academic_digest, config=config,
        qualification={"status": "pending", "reasons": ["营收/项目经费待核"]})
    industry_score = _make_score(
        industry_opp, industry_claim_ids, tier=Tier.PRIORITY, rank=1,
        confidence=Confidence.HIGH, evidence_digest=industry_digest, config=config)
    gaps = [
        Gap(gap_id="G-ACA-0001", run_id=run.run_id,
            opportunity_id=academic_opp.opportunity_id,
            reason_code="R_DATE_MISSING",
            description="购买力缺证：缺可对应的执行单元项目经费",
            dimension=Dimension.PURCHASING_POWER, judgment_key="PUR-TEST",
            suggested_cards=("Q08", "Q16"), priority=150.0),
        Gap(gap_id="G-IND-0001", run_id=run.run_id,
            opportunity_id=industry_opp.opportunity_id,
            reason_code="R_DEVICE_TABLE_REQUIRED",
            description="集成维度 4 分需公司设备表版本",
            dimension=Dimension.INTEGRATION, judgment_key="INT-TEST",
            suggested_cards=("Q20",), priority=100.0),
    ]
    conflicts = [
        Conflict(conflict_id="CF-ACA-0001", run_id=run.run_id,
                 opportunity_id=academic_opp.opportunity_id, judgment_key="PAIN-TEST",
                 claim_ids=(academic_claim_ids[Dimension.PAIN.value][0],
                            academic_claim_ids[Dimension.WILLINGNESS.value][0]),
                 status="open"),
    ]
    return {
        "config": config,
        "run": run,
        "receipt": receipt,
        "entities": [academic_entity, industry_entity],
        "opportunities": [academic_opp, industry_opp],
        "claims": claims,
        "documents": documents,
        "scores": {academic_opp.opportunity_id: academic_score,
                   industry_opp.opportunity_id: industry_score},
        "gaps": gaps,
        "conflicts": conflicts,
    }


def _build(view: dict, *, generated_at: str = _NOW) -> dict:
    return build_analysis(
        run=view["run"], receipt=view["receipt"], entities=view["entities"],
        opportunities=view["opportunities"], claims=view["claims"],
        documents=view["documents"], scores=view["scores"], gaps=view["gaps"],
        conflicts=view["conflicts"], config=view["config"],
        generated_at=generated_at,
    )


def _validate(analysis: dict, view: dict) -> dict:
    return validate_analysis(
        analysis, claims=view["claims"], documents=view["documents"],
        scores=view["scores"], config=view["config"])


def _claim_map(view: dict) -> dict[str, Claim]:
    return {claim.claim_id: claim for claim in view["claims"]}


def _accepted_ids(view: dict) -> set[str]:
    return {
        claim.claim_id for claim in view["claims"]
        if claim.status is ClaimStatus.ACCEPTED
    }


# --------------------------------------------------------------------------- #
# build_analysis: supported conclusions
# --------------------------------------------------------------------------- #
class BuildAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.analysis = _build(self.view)

    def test_supported_conclusions_trace_to_accepted_claims(self) -> None:
        conclusions = self.analysis["conclusions"]
        self.assertEqual(2, len(conclusions))
        self.assertTrue(all(conclusion["status"] == "supported" for conclusion in conclusions))
        accepted = _accepted_ids(self.view)
        for conclusion in conclusions:
            self.assertTrue(conclusion["evidence_ids"], conclusion)
            self.assertTrue(set(conclusion["evidence_ids"]).issubset(accepted))
            self.assertNotIn("C-ACA-0099", conclusion["evidence_ids"])
            self.assertNotIn("C-IND-0099", conclusion["evidence_ids"])
            self.assertNotIn("证据不足，未形成正式分", conclusion["text"])
            self.assertIn("已形成正式总分", conclusion["text"])
        validation = _validate(self.analysis, self.view)
        self.assertTrue(validation["ok"], validation["errors"])
        self.assertEqual([], validation["errors"])

    def test_evidence_list_contains_only_accepted_claims(self) -> None:
        evidence = self.analysis["evidence"]
        self.assertEqual(14, len(evidence))
        claim_ids = {record["claim_id"] for record in evidence}
        self.assertEqual(_accepted_ids(self.view), claim_ids)
        self.assertNotIn("C-ACA-0099", claim_ids)
        self.assertNotIn("C-IND-0099", claim_ids)
        for record in evidence:
            self.assertEqual("accepted", record["status"])
            self.assertEqual(12, len(record))

    def test_no_formal_score_uses_required_insufficient_wording(self) -> None:
        view = copy.deepcopy(self.view)
        score = view["scores"]["O-ACA-00001-01"]
        score.s = None
        score.complete = False
        score.coverage = 0.65
        score.l = 21.0
        score.u = 56.0
        score.tier = Tier.VERIFY
        score.rank = None
        analysis = _build(view)
        academic = [conclusion for conclusion in analysis["conclusions"]
                    if conclusion["opportunity_id"] == "O-ACA-00001-01"][0]
        self.assertEqual("no_formal_score", academic["status"])
        self.assertIn("证据不足，未形成正式分", academic["text"])
        self.assertNotIn("已形成正式总分", academic["text"])
        self.assertIn("不赋名次", academic["text"])
        self.assertIn("不作负面业务判断", academic["text"])
        validation = _validate(analysis, view)
        self.assertTrue(validation["ok"], validation["errors"])

    def test_unscored_opportunity_gets_insufficient_evidence_conclusion(self) -> None:
        view = copy.deepcopy(self.view)
        entity = Entity(
            entity_id="E-ACA-00002", run_id=view["run"].run_id, track=Track.ACADEMIC,
            canonical_name="未评分学者", primary_unit="北京大学",
            identity_status="pending")
        opportunity = Opportunity(
            opportunity_id="O-ACA-00002-01", run_id=view["run"].run_id,
            entity_id=entity.entity_id, track=Track.ACADEMIC,
            execution_unit="北京大学", experiment_stage="待定位",
            research_status=ResearchStatus.QUEUED,
            window_status=WindowStatus.UNKNOWN)
        view["entities"].append(entity)
        view["opportunities"].append(opportunity)
        analysis = _build(view)
        record = [conclusion for conclusion in analysis["conclusions"]
                  if conclusion["opportunity_id"] == opportunity.opportunity_id][0]
        self.assertEqual("insufficient_evidence", record["status"])
        self.assertIn("证据不足，未形成正式分", record["text"])
        self.assertEqual([], record["evidence_ids"])
        self.assertEqual(2, analysis["meta"]["counts"]["scores"])
        self.assertEqual(3, analysis["meta"]["counts"]["opportunities"])
        validation = _validate(analysis, view)
        self.assertTrue(validation["ok"], validation["errors"])

    def test_meta_counts_and_opportunities_are_consistent(self) -> None:
        meta = self.analysis["meta"]
        counts = meta["counts"]
        self.assertEqual(ANALYSIS_VERSION, meta["analysis_version"])
        self.assertEqual(2, counts["entities"])
        self.assertEqual(2, counts["opportunities"])
        self.assertEqual(2, counts["documents"])
        self.assertEqual(16, counts["claims"])
        self.assertEqual(14, counts["accepted_claims"])
        self.assertEqual(2, counts["scores"])
        self.assertEqual(2, counts["gaps"])
        self.assertEqual(1, counts["conflicts"])
        self.assertEqual(counts["scores"], len(self.analysis["opportunities"]))
        self.assertEqual(counts["accepted_claims"], len(self.analysis["evidence"]))
        self.assertEqual(counts["gaps"], len(self.analysis["gaps"]))
        self.assertEqual(
            set(self.view["scores"]),
            {record["opportunity_id"] for record in self.analysis["opportunities"]})
        self.assertEqual(["academic", "industry"], meta["tracks"])

    def test_opportunity_records_match_scores(self) -> None:
        for record in self.analysis["opportunities"]:
            score = self.view["scores"][record["opportunity_id"]]
            self.assertAlmostEqual(score.s, record["s"])
            self.assertAlmostEqual(score.l, record["l"])
            self.assertAlmostEqual(score.u, record["u"])
            self.assertAlmostEqual(score.coverage, record["coverage"])
            self.assertEqual(score.confidence.value, record["confidence"])
            self.assertEqual(score.tier.value, record["tier"])
            self.assertEqual(score.complete, record["complete"])
            accepted = _accepted_ids(self.view)
            self.assertTrue(set(record["evidence_ids"]).issubset(accepted))

    def test_conclusion_gap_reason_codes_come_from_gaps(self) -> None:
        conclusions = {conclusion["opportunity_id"]: conclusion
                       for conclusion in self.analysis["conclusions"]}
        self.assertEqual(["R_DATE_MISSING"],
                         conclusions["O-ACA-00001-01"]["gaps"])
        self.assertEqual(["R_DEVICE_TABLE_REQUIRED"],
                         conclusions["O-IND-00001-01"]["gaps"])
        gap_reason_codes = {record["reason_code"] for record in self.analysis["gaps"]}
        self.assertEqual({"R_DATE_MISSING", "R_DEVICE_TABLE_REQUIRED"},
                         gap_reason_codes)
        for record in self.analysis["gaps"]:
            for key in ("reason_code", "priority", "dimension",
                        "description", "suggested_cards"):
                self.assertIn(key, record)

    def test_limitations_state_evidence_and_unassessable_rules(self) -> None:
        limitations = self.analysis["meta"]["limitations"]
        joined = "".join(limitations)
        self.assertIn("证据不足", joined)
        self.assertIn("待核", joined)
        self.assertIn("不可评", joined)
        self.assertIn("业务效果", joined)
        self.assertIn("设备表", joined)
        self.assertEqual(limitations, self.analysis["limitations"])
        # the whole record (including metadata) must stay JSON-serialisable
        payload = json.dumps(self.analysis, ensure_ascii=False)
        self.assertIn("客观", render_analysis_markdown(self.analysis)[:40])
        self.assertNotIn("None", payload)
        self.assertTrue(payload.startswith('{"'))

    def test_build_is_deterministic(self) -> None:
        again = _build(self.view)
        self.assertEqual(json.dumps(self.analysis, ensure_ascii=False, sort_keys=True),
                         json.dumps(again, ensure_ascii=False, sort_keys=True))
        self.assertEqual(render_analysis_markdown(self.analysis),
                         render_analysis_markdown(again))

    def test_view_normalisation_accepts_mappings(self) -> None:
        mapping_view = {
            "run": self.view["run"],
            "receipt": self.view["receipt"],
            "entities": {entity.entity_id: entity for entity in self.view["entities"]},
            "opportunities": {opp.opportunity_id: opp for opp in self.view["opportunities"]},
            "claims": {claim.claim_id: claim for claim in self.view["claims"]},
            "documents": {doc.document_id: doc for doc in self.view["documents"]},
            "scores": dict(self.view["scores"]),
            "gaps": list(self.view["gaps"]),
            "conflicts": list(self.view["conflicts"]),
            "config": self.view["config"],
        }
        analysis = _build(mapping_view)
        self.assertEqual(2, len(analysis["conclusions"]))
        self.assertEqual(14, len(analysis["evidence"]))
        self.assertEqual(2, len(analysis["opportunities"]))

    def test_empty_view_is_valid_and_marked_not_applicable(self) -> None:
        view = copy.deepcopy(self.view)
        view.update({"entities": [], "opportunities": [], "claims": [],
                     "documents": [], "scores": {}, "gaps": [], "conflicts": []})
        analysis = _build(view)
        self.assertEqual([], analysis["conclusions"])
        self.assertEqual([], analysis["opportunities"])
        self.assertEqual([], analysis["evidence"])
        self.assertEqual([], analysis["gaps"])
        validation = _validate(analysis, view)
        self.assertTrue(validation["ok"], validation["errors"])
        markdown = render_analysis_markdown(analysis)
        self.assertIn("无／不适用", markdown)
        self.assertNotIn("None", markdown)
        self.assertNotIn("TODO", markdown)


# --------------------------------------------------------------------------- #
# validate_analysis: publication gate
# --------------------------------------------------------------------------- #
class ValidateAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.analysis = _build(self.view)

    def test_valid_analysis_passes(self) -> None:
        result = _validate(self.analysis, self.view)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual([], result["errors"])
        self.assertEqual([], result["warnings"])
        stats = result["stats"]
        self.assertEqual(2, stats["conclusions"])
        self.assertEqual(2, stats["supported"])
        self.assertEqual(0, stats["no_formal_score"])
        self.assertEqual(0, stats["insufficient_evidence"])
        self.assertEqual(2, stats["opportunities"])
        self.assertEqual(14, stats["evidence"])
        self.assertEqual(2, stats["scores_checked"])

    def test_forged_evidence_id_fails_validation(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["conclusions"][0]["evidence_ids"].append("C-FORGED-9999")
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("C-FORGED-9999" in error for error in result["errors"]),
                        result["errors"])

    def test_forged_evidence_record_fails_validation(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        forged = copy.deepcopy(tampered["evidence"][0])
        forged["claim_id"] = "C-FORGED-0001"
        tampered["evidence"].append(forged)
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("C-FORGED-0001" in error for error in result["errors"]),
                        result["errors"])

    def test_non_accepted_claim_cannot_be_evidence(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["conclusions"][0]["evidence_ids"] = ["C-ACA-0099"]
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("C-ACA-0099" in error for error in result["errors"]),
                        result["errors"])

    def test_supported_conclusion_without_evidence_fails(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["conclusions"][0]["evidence_ids"] = []
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("supported" in error and "证据" in error
                            for error in result["errors"]), result["errors"])

    def test_required_insufficient_wording_is_enforced(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["conclusions"][0]["status"] = "no_formal_score"
        tampered["conclusions"][0]["text"] = "未形成正式分。"
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("证据不足，未形成正式分" in error
                            for error in result["errors"]), result["errors"])

    def test_counts_tamper_fails_validation(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["meta"]["counts"]["scores"] = 99
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("counts.scores" in error for error in result["errors"]),
                        result["errors"])

    def test_rejected_bound_claim_fails_validation(self) -> None:
        claims = copy.deepcopy(self.view["claims"])
        for claim in claims:
            if claim.claim_id == "C-ACA-0001":
                claim.status = ClaimStatus.REJECTED
        result = validate_analysis(
            self.analysis, claims=claims, documents=self.view["documents"],
            scores=self.view["scores"], config=self.view["config"])
        self.assertFalse(result["ok"])
        self.assertTrue(any("C-ACA-0001" in error for error in result["errors"]),
                        result["errors"])

    def test_missing_score_claim_is_warning_not_error(self) -> None:
        """“查不到不误报”: a claim absent from the view does not block publish."""
        view = copy.deepcopy(self.view)
        score = view["scores"]["O-ACA-00001-01"]
        score.dimensions["pain"].claim_ids = ("C-NOT-IN-VIEW",)
        analysis = _build(view)
        result = _validate(analysis, view)
        self.assertTrue(result["ok"], result["errors"])
        self.assertTrue(any("C-NOT-IN-VIEW" in warning for warning in result["warnings"]),
                        result["warnings"])

    def test_content_digest_mismatch_fails_validation(self) -> None:
        scores = copy.deepcopy(self.view["scores"])
        scores["O-ACA-00001-01"].evidence_digest = "0" * 64
        result = validate_analysis(
            self.analysis, claims=self.view["claims"], documents=self.view["documents"],
            scores=scores, config=self.view["config"])
        self.assertFalse(result["ok"])
        self.assertTrue(any("evidence_digest" in error for error in result["errors"]),
                        result["errors"])

    def test_missing_opportunity_record_for_score_fails_validation(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["opportunities"] = tampered["opportunities"][:-1]
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("缺少对应的 opportunities 记录" in error
                            for error in result["errors"]), result["errors"])

    def test_analysis_must_be_json_serialisable(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        tampered["conclusions"][0]["coverage"] = object()
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("JSON" in error for error in result["errors"]),
                        result["errors"])

    def test_metadata_key_completeness_is_enforced(self) -> None:
        tampered = copy.deepcopy(self.analysis)
        del tampered["meta"]["config_digest"]
        result = _validate(tampered, self.view)
        self.assertFalse(result["ok"])
        self.assertTrue(any("config_digest" in error for error in result["errors"]),
                        result["errors"])


# --------------------------------------------------------------------------- #
# render_analysis_markdown
# --------------------------------------------------------------------------- #
class RenderAnalysisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.analysis = _build(self.view)
        self.markdown = render_analysis_markdown(self.analysis)

    def test_required_sections_and_evidence_ids_are_rendered(self) -> None:
        for heading in ("# 客观分析摘要", "## 1. 批次元信息", "## 2. 限制与不可评项",
                        "## 3. 按轨结论", "## 4. 机会评分表", "## 5. 缺口摘要",
                        "## 6. 校验状态"):
            self.assertIn(heading, self.markdown)
        self.assertIn("学术客户（academic）", self.markdown)
        self.assertIn("产业客户（industry）", self.markdown)
        self.assertIn("C-ACA-0001", self.markdown)
        self.assertIn("C-IND-0007", self.markdown)
        self.assertIn("R_DATE_MISSING", self.markdown)
        self.assertIn("R_DEVICE_TABLE_REQUIRED", self.markdown)

    def test_no_none_todo_or_placeholder_tokens(self) -> None:
        for token in ("None", "TODO", "TBD", "'{", "}", "{{", "}}"):
            self.assertNotIn(token, self.markdown, token)
        self.assertIn("无／不适用", self.markdown)
        self.assertIn("待核", self.markdown)
        self.assertIn("不可评", self.markdown)

    def test_validation_status_is_rendered(self) -> None:
        self.assertIn("校验结果：通过", self.markdown)
        self.assertIn("错误：0 条", self.markdown)
        self.assertIn("证据 14 条", self.markdown)

    def test_markdown_without_embedded_validation_marks_not_available(self) -> None:
        analysis = copy.deepcopy(self.analysis)
        del analysis["validation"]
        markdown = render_analysis_markdown(analysis)
        self.assertIn("未内置校验结果", markdown)
        self.assertIn("无／不适用", markdown)
        self.assertNotIn("None", markdown)
        self.assertNotIn("TODO", markdown)

    def test_partial_or_empty_analysis_renders_safely(self) -> None:
        markdown = render_analysis_markdown({})
        self.assertIn("# 客观分析摘要", markdown)
        self.assertIn("无／不适用", markdown)
        for token in ("None", "TODO", "TBD"):
            self.assertNotIn(token, markdown)
        render_analysis_markdown(None)  # defensive: non-dict input must not crash

    def test_markdown_is_deterministic_and_not_none(self) -> None:
        self.assertEqual(self.markdown, render_analysis_markdown(self.analysis))
        self.assertIsInstance(self.markdown, str)
        self.assertTrue(self.markdown.endswith("\n"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
