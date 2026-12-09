"""Acceptance tests mapped to the technical design §8.3 table.

Each test class covers one acceptance row and is fully offline and
deterministic.  The tests use the real captured public records in
``fixtures/public_events`` wherever possible; synthetic documents are clearly
constructed for edge cases (access levels, bans, budgets, boundaries) and never
enter the demo batch.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from mca_harness import app, domain, store, util
from mca_harness import config as config_mod
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.decision.tiers import ordering_keys, rank_scores, tier_for
from mca_harness.evidence import independence
from mca_harness.evidence.gap import build_gaps
from mca_harness.evidence.verifier import (
    VerifyContext, detect_conflicts, qualification, verify_batch,
)
from mca_harness.runtime.policy import PolicyEnforcer
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools import build_registry
from mca_harness.tools.base import (
    ConnectorContext, SearchRequest, SourceStatus, TOOL_SEARCH_PAPERS, ToolResult,
)
from mca_harness.tools.connectors.base import BaseConnector

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "fixtures" / "public_events"
CUTOFF = _dt.date(2026, 11, 25)
NOW = "2026-11-25T00:00:00Z"


def legacy_q_config(config: config_mod.Config) -> config_mod.Config:
    """Use the optional pre-sweep route for regressions targeting one specific action."""
    raw = {**config.thresholds.raw, "budgets": {
        **config.thresholds.budgets, "complete_q_coverage": False,
    }}
    return replace(config, thresholds=replace(config.thresholds, raw=raw))


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def load_fixture(event_id: str) -> tuple[dict, str, list[dict]]:
    directory = FIXTURES / event_id
    meta = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    text = (directory / "text.txt").read_text(encoding="utf-8")
    claims_path = directory / (meta.get("claims_file") or "claims.json")
    claims = json.loads(claims_path.read_text(encoding="utf-8"))["claims"]
    return meta, text, claims


def make_document(meta: dict, text: str, run_id: str, *, source_id: str | None = None,
                  access_level: str | None = None, url: str | None = None,
                  publish_date: str | None = None, family: str | None = None) -> domain.DocumentVersion:
    fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
    url = url or meta.get("url", "")
    return domain.DocumentVersion(
        document_id=store.document_id_for(run_id, fingerprint, url),
        run_id=run_id,
        source_id=source_id or meta.get("source_id", ""),
        url=url,
        publisher=meta.get("publisher", ""),
        title=meta.get("title", ""),
        doc_type=domain.DocType(meta.get("doc_type", "other")),
        source_family=family if family is not None else meta.get("source_family", ""),
        publish_date=publish_date if publish_date is not None else meta.get("publish_date"),
        event_date=meta.get("event_date"),
        fiscal_year=meta.get("fiscal_year"),
        fetched_at=meta.get("fetched_at", NOW),
        content_fingerprint=fingerprint,
        access_level=domain.AccessLevel(access_level or meta.get("access_level", "full_text")),
        locator_kind=meta.get("locator_kind", "paragraph"),
    )


def proposal(document: domain.DocumentVersion, raw: dict,
             opportunity: domain.Opportunity) -> domain.ClaimProposal:
    return domain.ClaimProposal(
        judgment_key=raw["judgment_key"],
        dimension=domain.Dimension(raw["dimension"]),
        fact=raw["fact"],
        quote=raw["quote"],
        locator=raw.get("locator", "p1"),
        document_id=document.document_id,
        source_id=document.source_id,
        support=domain.Support(raw.get("support", "support")),
        proposed_anchor=raw.get("proposed_anchor"),
        applicable_unit=raw.get("applicable_unit") or opportunity.execution_unit,
        claim_scope=raw.get("claim_scope", "unit"),
        fact_class=raw.get("fact_class", ""),
        device_row=raw.get("device_row"),
        device_version=raw.get("device_version"),
        candidate_opportunity_id=opportunity.opportunity_id,
    )


class AcceptanceBase(unittest.TestCase):
    """Common offline ledger setup."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.config = config_mod.load_config(ROOT / "config")
        self.runs = self.base / "runs"
        self.ledger = store.open_store(self.base / "ledger.sqlite")
        self.run = domain.Run(
            run_id="R-ACC", cutoff_date="2026-11-25", config_digest=self.config.digest,
            device_table_version=(self.config.device_table.version
                                  if self.config.device_table else None),
            created_at=NOW, tracks=("academic", "industry"))
        self.ledger.create_run(self.run)

    def tearDown(self) -> None:
        self.ledger.close()
        self.tmp.cleanup()

    # -- builders -------------------------------------------------------- #
    def add_entity(self, *, track=domain.Track.ACADEMIC, name="测试对象",
                   unit="测试大学", stage="XRD 表征", opp_type="research_task",
                   project_ref=None, attrs=None, identity="verified") -> tuple[domain.Entity, domain.Opportunity]:
        counter = getattr(self, "_entity_counter", 0) + 1
        self._entity_counter = counter
        entity = domain.Entity(
            entity_id=f"E-{track.value[:3].upper()}-{counter:05d}", run_id=self.run.run_id,
            track=track, canonical_name=name, primary_unit=unit, identity_status=identity,
            material_direction=(attrs or {}).get("main_direction", ""), attrs=attrs or {})
        self.ledger.add_entity(entity)
        suffix = entity.entity_id.split("-", 1)[1]
        opportunity = domain.Opportunity(
            opportunity_id=f"O-{suffix}-01", run_id=self.run.run_id,
            entity_id=entity.entity_id, track=track, execution_unit=unit,
            experiment_stage=stage, opportunity_type=opp_type, project_ref=project_ref)
        self.ledger.add_opportunity(opportunity)
        return entity, opportunity

    def add_fixture(self, event_id: str, *, source_id=None, access_level=None,
                    url=None, publish_date=None, family=None):
        meta, text, claims = load_fixture(event_id)
        document = make_document(meta, text, self.run.run_id, source_id=source_id,
                                 access_level=access_level, url=url,
                                 publish_date=publish_date, family=family)
        self.ledger.upsert_document(document, text)
        return document, text, claims

    def add_document(self, *, text: str, title="测试原件", publisher="测试发布方",
                     doc_type=domain.DocType.PAPER, publish_date="2025-01-01",
                     access_level=domain.AccessLevel.FULL_TEXT, source_id="S03",
                     family="test:family", url="https://example.com/doc") -> domain.DocumentVersion:
        fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
        document = domain.DocumentVersion(
            document_id=store.document_id_for(self.run.run_id, fingerprint, url),
            run_id=self.run.run_id, source_id=source_id, url=url, publisher=publisher,
            title=title, doc_type=doc_type, source_family=family,
            publish_date=publish_date, fetched_at=NOW, content_fingerprint=fingerprint,
            access_level=access_level)
        self.ledger.upsert_document(document, text)
        return document

    def verify(self, entity, opportunity, proposals, documents, texts):
        context = VerifyContext(
            run_id=self.run.run_id, cutoff=CUTOFF, config=self.config,
            store=self.ledger, opportunity=opportunity, entity=entity,
            documents=documents, texts=texts)
        decisions = verify_batch(proposals, context, now=NOW)
        for decision in decisions:
            if decision.claim is not None:
                self.ledger.add_claim(decision.claim)
        return decisions

    def evaluate(self, entity, opportunity):
        claims = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id)
        documents = {d.document_id: d for d in self.ledger.list_documents(self.run.run_id)}
        return evaluate_opportunity(opportunity, claims, documents, self.config,
                                    now=NOW, entity=entity), claims, documents

    # -- offline E2E ------------------------------------------------------ #
    def run_offline(self, opportunity_id: str, *, resume=False):
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=True)
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=registry)
        return runner.run_opportunity(opportunity_id, resume=resume)


# --------------------------------------------------------------------------- #
# §8.3 row 1: same DOI in two indexes / mirrored notice
# --------------------------------------------------------------------------- #
class SameOriginalEventTests(AcceptanceBase):
    def test_two_indexes_of_same_doi_are_one_original_event(self):
        entity, opportunity = self.add_entity(
            name="University of Liverpool", unit="University of Liverpool",
            stage="自主实验平台")
        docs, texts = {}, {}
        decisions = []
        for event_id in ("PE-INDEX-OPENALEX-08173", "PE-INDEX-CROSSREF-08173"):
            document, text, claims = self.add_fixture(event_id)
            docs[document.document_id] = document
            texts[document.document_id] = text
            proposals = [proposal(document, raw, opportunity) for raw in claims]
            decisions.extend(self.verify(entity, opportunity, proposals, docs, texts))
        accepted = [d for d in decisions if d.accepted]
        self.assertEqual(len(accepted), 2)
        claims = [d.claim for d in accepted]
        self.assertEqual(independence.independent_source_count(claims, docs), 1)
        self.assertEqual(len({c.evidence_independence_key for c in claims}), 1)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertTrue(all(claim.support is domain.Support.BACKGROUND for claim in claims))
        self.assertIsNone(score.dimensions["direction"].anchor)

    def test_paper_and_university_news_do_not_add_independence(self):
        entity, opportunity = self.add_entity(
            name="University of Liverpool", unit="University of Liverpool")
        docs, texts = {}, {}
        for event_id in ("PE-NATURE-2024-11-06", "PE-LIVERPOOL-2024-11-06"):
            document, text, claims = self.add_fixture(event_id)
            docs[document.document_id] = document
            texts[document.document_id] = text
            self.verify(entity, opportunity,
                        [proposal(document, raw, opportunity) for raw in claims],
                        docs, texts)
        claims = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id,
                                         status="accepted")
        self.assertGreaterEqual(len(claims), 2)
        self.assertEqual(independence.independent_source_count(claims, docs), 1)
        self.assertEqual(independence.distinct_source_families(claims, docs), 1)


# --------------------------------------------------------------------------- #
# §8.3 row 2: computational-only paper never produces a physical pain score
# --------------------------------------------------------------------------- #
class ComputationalOnlyTests(AcceptanceBase):
    def test_computational_claim_does_not_score_pain(self):
        entity, opportunity = self.add_entity()
        text = ("摘要：本文采用密度泛函理论对候选钙钛矿材料进行能带筛选，"
                "未开展实物合成与表征实验，也未披露独立样品数量。\n"
                "方法：使用 VASP 计算 120 个结构。")
        document = self.add_document(text=text, access_level=domain.AccessLevel.ABSTRACT)
        good = domain.ClaimProposal(
            judgment_key="DIR-MENTION", dimension=domain.Dimension.DIRECTION,
            fact="论文以计算筛选候选材料，方向可定位但无实物实验。",
            quote="本文采用密度泛函理论对候选钙钛矿材料进行能带筛选",
            locator="p1", document_id=document.document_id, source_id="S03",
            proposed_anchor=1, applicable_unit=opportunity.execution_unit,
            claim_scope="unit", fact_class="direction.mention")
        bad = domain.ClaimProposal(
            judgment_key="PAIN-BOTTLENECK", dimension=domain.Dimension.PAIN,
            fact="存在排队积压。", quote="实验样品排队积压超过三周",
            locator="p1", document_id=document.document_id, source_id="S03",
            proposed_anchor=3, applicable_unit=opportunity.execution_unit,
            claim_scope="unit", fact_class="pain.bottleneck_located")
        decisions = self.verify(entity, opportunity, [good, bad],
                                {document.document_id: document},
                                {document.document_id: text})
        by_key = {d.claim.judgment_key: d for d in decisions if d.claim}
        self.assertTrue(by_key["DIR-MENTION"].accepted)
        self.assertFalse(by_key["PAIN-BOTTLENECK"].accepted)
        self.assertEqual(by_key["PAIN-BOTTLENECK"].reason_code, domain.RC.R_QUOTE_NOT_FOUND)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertIsNone(score.dimensions["pain"].anchor)
        self.assertIsNone(score.s)

    def test_abstract_cannot_support_high_anchor(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="测试企业", unit="测试企业集团")
        text = "公告摘要：本项目建设一条中试线，计划 2026 年投产。"
        document = self.add_document(text=text, access_level=domain.AccessLevel.ABSTRACT)
        proposal_high = domain.ClaimProposal(
            judgment_key="WIL-FORMAL", dimension=domain.Dimension.WILLINGNESS,
            fact="正式建设文件。", quote="本项目建设一条中试线",
            locator="p1", document_id=document.document_id,
            proposed_anchor=5, applicable_unit=opportunity.execution_unit,
            fact_class="willingness.formal_active")
        background = replace(proposal_high, support=domain.Support.BACKGROUND, proposed_anchor=None,
                             fact="摘要提到中试线建设。")
        decisions = self.verify(entity, opportunity, [proposal_high, background],
                                {document.document_id: document},
                                {document.document_id: text})
        self.assertFalse(decisions[0].accepted)
        self.assertEqual(decisions[0].reason_code, domain.RC.R_ACCESS_LEVEL_INSUFFICIENT)
        self.assertTrue(decisions[1].accepted)
        self.assertIsNone(decisions[1].claim.validated_anchor)


# --------------------------------------------------------------------------- #
# §8.3 row 3: group platform facts do not become site purchase power
# --------------------------------------------------------------------------- #
class GroupScopeTests(AcceptanceBase):
    def test_annual_report_group_facts_are_qualification_only(self):
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="万华化学集团股份有限公司",
            unit="万华化学集团股份有限公司", stage="研发平台",
            attrs={"revenue_cny_100m": 2032.35, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "group"})
        document, text, claims = self.add_fixture("PE-CNINFO-2026-04-21-WANHUA")
        decisions = self.verify(entity, opportunity,
                                [proposal(document, raw, opportunity) for raw in claims],
                                {document.document_id: document},
                                {document.document_id: text})
        by_key = {d.claim.judgment_key: d for d in decisions if d.claim}
        self.assertTrue(by_key["PUR-GROUP-REVENUE"].accepted)
        score, _, _ = self.evaluate(entity, opportunity)
        # group-level facts may pass the eligibility gate but never score the
        # execution unit's purchase power / pain / willingness
        self.assertIsNone(score.dimensions["purchasing_power"].anchor)
        self.assertIsNone(score.dimensions["willingness"].anchor)
        self.assertIsNone(score.dimensions["automation"].anchor)
        self.assertIsNone(score.s)
        self.assertEqual(qualification(opportunity, entity, self.ledger.list_claims(
            opportunity.opportunity_id, self.run.run_id), self.config)["status"], "pass")
        gaps = build_gaps(opportunity, score, self.ledger.list_claims(
            opportunity.opportunity_id, self.run.run_id), self.config,
            run_id=self.run.run_id)
        dimensions = {g.dimension.value for g in gaps if g.dimension is not None}
        self.assertIn("purchasing_power", dimensions)
        self.assertTrue(all(g.suggested_cards for g in gaps if g.dimension is not None))

    def test_group_purchase_claim_rejected_for_unit_scope(self):
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="测试集团", unit="测试集团某基地")
        text = "集团 2025 年实现营业收入 500 亿元，研发投入 20 亿元。"
        document = self.add_document(text=text, doc_type=domain.DocType.ANNUAL_REPORT)
        proposal_claim = domain.ClaimProposal(
            judgment_key="PUR-GROUP-REVENUE", dimension=domain.Dimension.PURCHASING_POWER,
            fact="集团营收规模。", quote="集团 2025 年实现营业收入 500 亿元",
            locator="p1", document_id=document.document_id, proposed_anchor=None,
            applicable_unit="测试集团", claim_scope="group",
            fact_class="purchase.group_revenue")
        decisions = self.verify(entity, opportunity, [proposal_claim],
                                {document.document_id: document},
                                {document.document_id: text})
        self.assertTrue(decisions[0].accepted)  # qualification evidence is kept
        self.assertIsNone(decisions[0].claim.validated_anchor)


# --------------------------------------------------------------------------- #
# §8.3 row 4: a closed lot closes only itself; new independent task -> new opp
# --------------------------------------------------------------------------- #
class ClosedLotTests(AcceptanceBase):
    def test_awarded_lot_closes_its_opportunity_only(self):
        entity, awarded_opp = self.add_entity(
            name="中国科学院物理研究所", unit="中国科学院物理研究所",
            opp_type="procurement", project_ref="OITC-G260571611")
        _, other_opp = self.add_entity(
            name="另一位研究员", unit="中国科学院物理研究所",
            opp_type="research_task",
            project_ref="OITC-OTHER-9999")

        self.run_offline(awarded_opp.opportunity_id)
        self.run_offline(other_opp.opportunity_id)

        awarded = self.ledger.get_opportunity(awarded_opp.opportunity_id, self.run.run_id)
        other = self.ledger.get_opportunity(other_opp.opportunity_id, self.run.run_id)
        self.assertEqual(awarded.window_status, domain.WindowStatus.AWARDED)
        self.assertEqual(other.window_status, domain.WindowStatus.UNKNOWN)

        awarded_claims = self.ledger.list_claims(awarded.opportunity_id, self.run.run_id)
        self.assertTrue(any(c.judgment_key == "WIL-PROC-AWARDED"
                            and c.status is domain.ClaimStatus.ACCEPTED
                            for c in awarded_claims))
        score, _, _ = self.evaluate(entity, awarded)
        self.assertEqual(tier_for(score, awarded, awarded_claims, self.config),
                         domain.Tier.EXCLUDED)

    def test_new_independent_task_stays_researchable(self):
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="万华化学集团股份有限公司",
            unit="万华化学集团股份有限公司", stage="研发平台",
            attrs={"revenue_cny_100m": 2032.35, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "group"})
        self.run_offline(opportunity.opportunity_id)
        refreshed = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertNotEqual(refreshed.window_status, domain.WindowStatus.AWARDED)
        gaps = self.ledger.list_gaps(opportunity.opportunity_id, status="open")
        self.assertTrue(gaps)


# --------------------------------------------------------------------------- #
# §8.3 row 5: mixed tool statuses, budget exhaustion still yields a report
# --------------------------------------------------------------------------- #
class _StubConnector(BaseConnector):
    def __init__(self, *, name=TOOL_SEARCH_PAPERS, connector_type="stub", source_ids,
                 status, items=None, calls=None):
        super().__init__(name=name, source_ids=source_ids)
        self.connector_type = connector_type
        self._status = status
        self._items = items or []
        self.calls = calls if calls is not None else []

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        self.calls.append(request.query)
        per_source = {sid: SourceStatus(source_id=sid, status=self._status.value,
                                        count=len(self._items)) for sid in self.source_ids}
        return ToolResult(tool=TOOL(), status=self._status, items=list(self._items),
                          per_source=per_source, request={"query": request.query},
                          request_count=1)

    def read(self, request, ctx):  # pragma: no cover - not used in these tests
        return ToolResult(tool=TOOL(), status=domain.ObsStatus.BLOCKED)


def TOOL() -> str:
    return "search_papers"


class ToolStatusTests(AcceptanceBase):
    def _registry(self, connectors):
        from mca_harness.tools.registry import ToolRegistry
        return ToolRegistry(self.config, self.config.policy, self.ledger, connectors,
                            offline_only=False)

    def _task(self, opportunity, sources, tool="search_papers", tag=""):
        return domain.QueryTask(
            task_id=util.make_id("QT", "acc", tag, opportunity.opportunity_id,
                                 util.digest_obj(sources)),
            run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
            card_id="Q02", target_gap="方向", tool=tool, sources=tuple(sources),
            params={"query": "测试查询", "sources": list(sources)},
            idempotency_key=util.digest_obj(["acc", tag, opportunity.opportunity_id, sources]),
            created_at=NOW, updated_at=NOW)

    def test_empty_unknown_empty_blocked_and_partial_are_distinct(self):
        entity, opportunity = self.add_entity()
        from mca_harness.domain import ObservationItem, ObsStatus
        item = ObservationItem(item_id="i1", title="命中", url="https://example.com/1",
                               source_id="S03")
        ok = _StubConnector(connector_type="openalex", source_ids=("S03",),
                            status=ObsStatus.OK, items=[item])
        empty = _StubConnector(connector_type="crossref", source_ids=("S04",),
                               status=ObsStatus.EMPTY)
        registry = self._registry({"openalex": ok, "crossref": empty})
        result = registry.execute(self._task(opportunity, ("S03", "S04")), opportunity, entity,
                                  now=NOW)
        self.assertEqual(result.observation.status, ObsStatus.OK)
        self.assertIn("S03", result.observation.per_source)
        self.assertIn("S04", result.observation.per_source)

        blocked = _StubConnector(connector_type="crossref", source_ids=("S04",),
                                 status=ObsStatus.BLOCKED)
        registry = self._registry({"openalex": ok, "crossref": blocked})
        result = registry.execute(self._task(opportunity, ("S03", "S04"), tag="partial"),
                                  opportunity, entity, now=NOW)
        self.assertEqual(result.observation.status, ObsStatus.PARTIAL)
        self.assertEqual(result.observation.per_source["S04"]["status"], "blocked")

        blocked_only = self._registry({"openalex": blocked, "crossref": blocked})
        result = blocked_only.execute(self._task(opportunity, ("S03", "S04"), tag="blocked"),
                                      opportunity, entity, now=NOW)
        self.assertEqual(result.observation.status, ObsStatus.BLOCKED)

    def test_budget_exhaustion_does_not_execute_more_requests(self):
        entity, opportunity = self.add_entity()
        from mca_harness.domain import ObsStatus
        calls: list[str] = []
        ok = _StubConnector(connector_type="openalex", source_ids=("S03",),
                            status=ObsStatus.OK, calls=calls)
        registry = self._registry({"openalex": ok})
        limit = int(self.config.thresholds.budgets.get("requests_per_opportunity", 12))
        self.ledger.add_budget(self.run.run_id, opportunity.opportunity_id, "requests", limit)
        task = self._task(opportunity, ("S03",))
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertEqual(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, domain.RC.P_BUDGET_EXHAUSTED)
        self.assertEqual(calls, [])

    def test_duplicate_task_is_deduped(self):
        entity, opportunity = self.add_entity()
        from mca_harness.domain import ObsStatus
        calls: list[str] = []
        item = domain.ObservationItem(item_id="i1", title="命中",
                                      url="https://example.com/1", source_id="S03")
        ok = _StubConnector(connector_type="openalex", source_ids=("S03",),
                            status=ObsStatus.OK, items=[item], calls=calls)
        registry = self._registry({"openalex": ok})
        task = self._task(opportunity, ("S03",), tag="dedupe")
        self.ledger.add_task(task)
        first = registry.execute(task, opportunity, entity, now=NOW)
        second = registry.execute(task, opportunity, entity, now=NOW)
        self.assertEqual(first.observation.status, ObsStatus.OK)
        self.assertEqual(second.observation.status, domain.ObsStatus.EMPTY)
        self.assertEqual(second.observation.stop_reason, domain.RC.P_DUPLICATE_TASK)


# --------------------------------------------------------------------------- #
# §8.3 row 6: duplicate delivery / interrupted publish is idempotent
# --------------------------------------------------------------------------- #
class IdempotencyAndResumeTests(AcceptanceBase):
    def test_rerun_deduplicates_evidence_and_keeps_score_identity(self):
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="万华化学集团股份有限公司",
            unit="万华化学集团股份有限公司", stage="研发平台",
            attrs={"revenue_cny_100m": 2032.35, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "group"})
        first = self.run_offline(opportunity.opportunity_id)
        counts_first = self.ledger.counts(self.run.run_id)
        digest_first = self.ledger.evidence_digest(self.run.run_id)
        second = self.run_offline(opportunity.opportunity_id, resume=False)
        counts_second = self.ledger.counts(self.run.run_id)
        digest_second = self.ledger.evidence_digest(self.run.run_id)
        self.assertEqual(counts_first["accepted_claims"], counts_second["accepted_claims"])
        self.assertEqual(digest_first, digest_second)
        self.assertIsNotNone(first.score)
        self.assertIsNotNone(second.score)
        self.assertEqual(first.score.score_id, second.score.score_id)
        self.assertEqual(first.score.s, second.score.s)
        self.assertEqual(first.score.l, second.score.l)

    def test_resume_skips_frozen_opportunities(self):
        entity, opportunity = self.add_entity()
        self.run_offline(opportunity.opportunity_id)
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=True)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        self.run.status = domain.RunStatus.FROZEN
        self.ledger.update_run(self.run)
        before = self.ledger.counts(self.run.run_id)
        result = runner.run_batch(self.run.run_id, resume=True)
        after = self.ledger.counts(self.run.run_id)
        self.assertGreaterEqual(len(result.opportunities), 1)
        self.assertEqual(before["accepted_claims"], after["accepted_claims"])
        self.assertEqual(before["observations"], after["observations"])


# --------------------------------------------------------------------------- #
# §8.3 row 7: missing dimension, device table and 39/40/69/70 boundaries
# --------------------------------------------------------------------------- #
class BoundaryTests(AcceptanceBase):
    def _score(self, **kwargs) -> domain.OpportunityScore:
        base = dict(score_id="SC-T", run_id=self.run.run_id, opportunity_id="O-T",
                    track=domain.Track.INDUSTRY, complete=True,
                    window_status="open_solicitation",
                    computed_at=NOW)
        base.update(kwargs)
        return domain.OpportunityScore(**base)

    def test_tier_boundaries(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="企业", unit="企业")
        # qualification gate needs revenue; use a passing entity
        entity.attrs = {"revenue_cny_100m": 100.0, "revenue_currency": "CNY",
                        "fiscal_year": "2025", "revenue_scope": "group"}
        opportunity.window_status = domain.WindowStatus.OPEN_SOLICITATION
        for total, expected in ((69.9, domain.Tier.VERIFY), (70.0, domain.Tier.PRIORITY),
                                (40.0, domain.Tier.VERIFY), (39.9, domain.Tier.EXCLUDED)):
            score = self._score(s=total, l=None, u=None, coverage=1.0)
            score.qualification = {"status": "pass"}
            self.assertEqual(tier_for(score, opportunity, [], self.config), expected, total)

    def test_missing_dimension_keeps_interval_and_blank_total(self):
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY, name="企业", unit="企业")
        text = "公开资料显示该单位开展材料研发。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        raw = {"judgment_key": "DIR-MENTION", "dimension": "direction",
               "fact": "方向提及。", "quote": "该单位开展材料研发", "locator": "p1",
               "proposed_anchor": 1, "applicable_unit": opportunity.execution_unit,
               "claim_scope": "unit", "fact_class": "direction.mention"}
        self.verify(entity, opportunity, [proposal(document, raw, opportunity)],
                    {document.document_id: document}, {document.document_id: text})
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertIsNone(score.s)
        self.assertFalse(score.complete)
        self.assertAlmostEqual(score.l, 15 * 1 / 5, places=4)
        self.assertAlmostEqual(score.u, 88.0, places=4)
        self.assertAlmostEqual(score.coverage, 0.15, places=4)
        self.assertEqual(score.dimensions["direction"].anchor, 1)
        for dimension in ("pain", "purchasing_power", "automation", "willingness",
                          "integration", "compliance"):
            self.assertIsNone(score.dimensions[dimension].anchor)

    def test_zero_anchor_requires_rebuttal(self):
        entity, opportunity = self.add_entity()
        text = "该环节当前无排队，设备利用率约 40%，且无相关困难。"
        document = self.add_document(text=text, doc_type=domain.DocType.FACILITY_NOTICE)
        positive = domain.ClaimProposal(
            judgment_key="PAIN-PARTIAL-METRIC", dimension=domain.Dimension.PAIN,
            fact="单点统计。", quote="设备利用率约 40%", locator="p1",
            document_id=document.document_id, proposed_anchor=2,
            applicable_unit=opportunity.execution_unit, fact_class="pain.partial_metric")
        self.verify(entity, opportunity, [positive],
                    {document.document_id: document}, {document.document_id: text})
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.dimensions["pain"].anchor, 2)
        # a positive claim cannot produce a 0 anchor, even if it looks harmless
        self.assertNotEqual(score.dimensions["pain"].anchor, 0)

    def test_device_table_gate_blocks_integration_four_without_table(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="企业", unit="企业")
        text = ("客户提供样品清单与载具规格，并确认数据导出需求；"
                "双方设备表版本与接口文档尚未交换。")
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        claim = domain.ClaimProposal(
            judgment_key="INT-CUSTOMER-EVIDENCE", dimension=domain.Dimension.INTEGRATION,
            fact="客户侧证据可界定单步试点。", quote="客户提供样品清单与载具规格",
            locator="p1", document_id=document.document_id, proposed_anchor=3,
            applicable_unit=opportunity.execution_unit,
            fact_class="integration.customer_side_evidence")
        four = domain.ClaimProposal(
            judgment_key="INT-BOTH-DOCS", dimension=domain.Dimension.INTEGRATION,
            fact="双方文档齐备。", quote="双方设备表版本与接口文档尚未交换",
            locator="p1", document_id=document.document_id, proposed_anchor=4,
            applicable_unit=opportunity.execution_unit,
            fact_class="integration.both_sides_docs",
            device_row="1", device_version="NOT-A-REAL-VERSION")
        decisions = self.verify(entity, opportunity, [claim, four],
                                {document.document_id: document},
                                {document.document_id: text})
        by_key = {d.claim.judgment_key: d for d in decisions if d.claim}
        self.assertTrue(by_key["INT-CUSTOMER-EVIDENCE"].accepted)
        self.assertFalse(by_key["INT-BOTH-DOCS"].accepted)
        self.assertIn(by_key["INT-BOTH-DOCS"].reason_code,
                      (domain.RC.R_DEVICE_TABLE_REQUIRED, domain.RC.R_DEVICE_ROW_MISSING))
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertLessEqual(score.dimensions["integration"].anchor or 0, 3)


# --------------------------------------------------------------------------- #
# §8.3 row 8: mixed input, unsupported list, ban
# --------------------------------------------------------------------------- #
class MixedInputAndBanTests(AcceptanceBase):
    def test_unsupported_supplier_list_is_separated(self):
        try:
            import openpyxl
        except ImportError:  # pragma: no cover
            self.skipTest("openpyxl not available")
        path = self.base / "mixed.xlsx"
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "供应商合作客户"
        sheet.append(["供应商名称", "合作客户"])
        sheet.append(["某自动化厂商", "某材料企业"])
        second = workbook.create_sheet("企业名录")
        second.append(["企业全称", "主材料方向", "2025合并营收（亿元）", "规模口径"])
        second.append(["测试材料股份有限公司", "高分子", 12.5, "合并报表"])
        workbook.save(path)
        result = app.create_run(inputs=[path], track="auto", cutoff="2026-11-25",
                                run_id="R-ACC-MIX", out_dir=self.runs)
        receipt = result["receipt"]
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(receipt["unsupported_rows"], 1)
        self.assertGreaterEqual(receipt["valid_entities"], 1)
        self.assertEqual(receipt["tracks"], ["industry"])

    def test_ban_claim_hard_stops_the_opportunity(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="企业", unit="企业")
        text = "本单位已明确禁止该供应商参与本项目，存在不可化解的准入冲突。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        ban = domain.ClaimProposal(
            judgment_key="COM-BLOCKED", dimension=domain.Dimension.COMPLIANCE,
            fact="存在已核实的禁联。", quote="已明确禁止该供应商参与本项目",
            locator="p1", document_id=document.document_id,
            support=domain.Support.REBUTTAL, proposed_anchor=0,
            applicable_unit=opportunity.execution_unit,
            fact_class="compliance.rebuttal_blocked")
        decisions = self.verify(entity, opportunity, [ban],
                                {document.document_id: document},
                                {document.document_id: text})
        self.assertTrue(decisions[0].accepted)
        self.assertEqual(decisions[0].claim.validated_anchor, 0)
        score, claims, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.dimensions["compliance"].anchor, 0)
        self.assertEqual(tier_for(score, opportunity, claims, self.config),
                         domain.Tier.EXCLUDED)

    def test_policy_denies_unlisted_tool_and_domain(self):
        enforcer = PolicyEnforcer(self.config, self.ledger)
        entity, opportunity = self.add_entity()
        proposal_bad = domain.ActionProposal(
            action=domain.ActionName.SEARCH, card_id="Q02", target_gap="方向",
            tool="search_everything", params={"query": "x", "sources": ["S03"]})
        errors = enforcer.check_action(proposal_bad, stage="planning",
                                       opportunity=opportunity, run_id=self.run.run_id)
        self.assertTrue(any("tool not registered" in e or "P_TOOL_NOT_ALLOWED" in e
                            for e in errors))
        proposal_url = domain.ActionProposal(
            action=domain.ActionName.READ, target_gap="原件",
            tool="read_document", params={"url": "https://evil.example.com/x"})
        errors = enforcer.check_action(proposal_url, stage="executing",
                                       opportunity=opportunity, run_id=self.run.run_id)
        self.assertTrue(any("P_POLICY_DENIED" in e for e in errors))


# --------------------------------------------------------------------------- #
# end-to-end: frozen snapshot -> reports -> workbook, deterministically
# --------------------------------------------------------------------------- #
class EndToEndFixtureBatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.runs = Path(cls.tmp.name) / "runs"
        cls.run_info = app.create_run(
            inputs=[ROOT / "fixtures" / "demo_academic.csv",
                    ROOT / "fixtures" / "demo_industry.csv"],
            track="auto", cutoff="2026-11-25", run_id="R-ACC-E2E", out_dir=cls.runs)
        cls.run_dir = Path(cls.run_info["run_dir"])
        cls.batch = app.run_batch(cls.run_dir, offline=True)
        from tests.report_stub import offline_report_writer

        with offline_report_writer():
            cls.reports = app.generate_reports(cls.run_dir, strict=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_receipt_closure_and_opportunity_split(self):
        receipt = self.run_info["receipt"]
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(receipt["valid_entities"], 4)
        self.assertEqual(receipt["opportunity_splits"], 4)
        self.assertEqual(sorted(receipt["tracks"]), ["academic", "industry"])

    def test_frozen_snapshot_and_evidence(self):
        self.assertIn(self.batch["status"], ("frozen", "partial"))
        self.assertTrue(self.batch["snapshot_id"].startswith("SN-"))
        self.assertGreaterEqual(self.batch["counts"]["accepted_claims"], 4)
        self.assertGreaterEqual(self.batch["counts"]["documents"], 2)
        self.assertEqual(len(self.batch["scores"]), 4)

    def test_reader_reports_group_sources_by_topic_without_ledger_keys(self):
        output = Path(self.reports["reports_dir"])
        self.assertEqual({path.name for path in output.glob("*.md")}, {"summary.md", "report.md"})
        detailed = (output / "report.md").read_text(encoding="utf-8")
        summary = (output / "summary.md").read_text(encoding="utf-8")
        for section in ("## 评估结论", "## 评估范围与依据", "## 评估对象与执行单位", "## 实验室建设意愿与采购条件",
                        "## 自主实验室需求与试点可行性", "## 后续核实与推进条件", "## 证据回查"):
            self.assertIn(section, detailed)
        self.assertIn("**企业主体及业务基础**", detailed)
        self.assertIn("陈小龙 · 中国科学院物理研究所", detailed)
        self.assertIn("[完整证据、原文定位与评分记录](analysis.json)", detailed)
        self.assertIn("[查看详细版](report.md)", summary)
        self.assertIn("## 主要依据及业务含义", summary)
        self.assertGreater(len(detailed), len(summary))
        for text in (summary, detailed):
            self.assertIn("https://", text)
            self.assertNotRegex(text, r"(?:QT-|C-O-|O-(?:ACA|IND)-|config_digest|\bpending\b|[a-f0-9]{64})")
            for filler in ("本批名单共", "本轮研究只完成了部分工作", "原文摘录", "（原文见", "先看结论", "回查记录 `"):
                self.assertNotIn(filler, text)
        manifest = json.loads(Path(self.reports["files"]["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["traceability_issues"], [])
        self.assertEqual(manifest["snapshot_id"], self.batch["snapshot_id"])

    def test_workbook_exported(self):
        workbook = Path(self.reports["files"]["workbook"])
        self.assertTrue(workbook.exists())
        if workbook.suffix == ".xlsx":
            try:
                import openpyxl
            except ImportError:  # pragma: no cover
                self.skipTest("openpyxl not available")
            book = openpyxl.load_workbook(workbook, read_only=True)
            self.assertGreaterEqual(len(book.sheetnames), 7)
            book.close()

    def test_resume_is_idempotent(self):
        before = self.batch["counts"]
        again = app.run_batch(self.run_dir, offline=True, resume=True)
        after = again["counts"]
        self.assertEqual(before["accepted_claims"], after["accepted_claims"])
        self.assertEqual(before["documents"], after["documents"])


if __name__ == "__main__":
    unittest.main()
