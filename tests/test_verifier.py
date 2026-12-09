"""Tests for mca_harness.evidence.verifier (four-step verification + conflicts)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_mod, util
from mca_harness.academic_papers import joint_paper_evidence
from mca_harness.config import DeviceRow, DeviceTable
from mca_harness.domain import (
    AccessLevel,
    Claim,
    ClaimProposal,
    ClaimStatus,
    CitationExcerpt,
    Dimension,
    DocType,
    DocumentVersion,
    Entity,
    ObservationItem,
    Opportunity,
    RC,
    Support,
    ToolObservation,
    Track,
    WindowStatus,
)
from mca_harness.evidence import verifier
from mca_harness.evidence.verifier import VerifyContext
from mca_harness.tools.academic_funding import INDEX_FUNDING_RECORDS, index_funding_line

CFG = config_mod.load_config(ROOT / "config")
RUN_ID = "R-VERIFY"
CUTOFF = dt.date(2026, 11, 25)
NOW = "2026-11-25T08:00:00Z"
PROJECT_REF = "示例(招)字2026119号"
PROJECT_HEADER = f"项目编号：{PROJECT_REF}。"
TEXT = (
    PROJECT_HEADER +
    "测试材料集团研发中心发布建设与采购意向公告，"
    "计划在2026年完成高通量XRD表征平台建设，预算1200万元。"
    "该中心为集团直属研发单元。"
)
QUOTE = "计划在2026年完成高通量XRD表征平台建设"


class FakeStore:
    """Duck-typed ledger double: only the verifier methods used here."""

    def __init__(self) -> None:
        self._seq: dict[tuple[str, str, str], int] = {}

    def next_seq(self, run_id: str, kind: str, scope: str) -> int:
        key = (run_id, kind, scope)
        self._seq[key] = self._seq.get(key, 0) + 1
        return self._seq[key]

    def find_document(self, document_id: str):
        return None

    def get_document_text(self, document_id: str):
        return None

    def list_observations(self, run_id: str, opportunity_id: str):
        return []


def make_entity(**overrides) -> Entity:
    base = dict(
        entity_id="E-IND-00001",
        run_id=RUN_ID,
        track=Track.INDUSTRY,
        canonical_name="测试材料集团",
        primary_unit="测试材料集团股份有限公司",
        group_name="测试材料集团",
        identity_status="verified",
    )
    base.update(overrides)
    return Entity(**base)


def make_opp(entity: Entity, **overrides) -> Opportunity:
    base = dict(
        opportunity_id="O-IND-00001-01",
        run_id=RUN_ID,
        entity_id=entity.entity_id,
        track=entity.track,
        execution_unit="测试材料集团研发中心",
        experiment_stage="待定位",
        project_ref=PROJECT_REF,
        window_status=WindowStatus.UNKNOWN,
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
        title="研发中心建设与采购意向公告",
        doc_type=DocType.PROCUREMENT_NOTICE,
        source_family=f"test:{document_id}",
        publish_date="2025-06-01",
        event_date=None,
        access_level=AccessLevel.FULL_TEXT,
        locator_kind="paragraph",
        content_fingerprint=f"fp-{document_id}",
    )
    base.update(overrides)
    return DocumentVersion(**base)


def make_proposal(**overrides) -> ClaimProposal:
    base = dict(
        judgment_key="WIL-TASK",
        dimension=Dimension.WILLINGNESS,
        fact="研发中心有归属清楚的建设项目",
        quote=QUOTE,
        locator="p1",
        document_id="D-1",
        source_id="S17",
        support=Support.SUPPORT,
        proposed_anchor=3,
        applicable_unit="测试材料集团研发中心",
        claim_scope="unit",
        fact_class="willingness.owned_task",
    )
    base.update(overrides)
    return ClaimProposal(**base)


def make_ctx(
    *,
    store=None,
    entity: Entity | None = None,
    opportunity: Opportunity | None = None,
    config=None,
    documents=None,
    texts=None,
) -> VerifyContext:
    entity = entity or make_entity()
    opportunity = opportunity or make_opp(entity)
    docs = {"D-1": make_doc()} if documents is None else documents
    body = {"D-1": TEXT} if texts is None else texts
    return VerifyContext(
        run_id=RUN_ID,
        cutoff=CUTOFF,
        config=config or CFG,
        store=store or FakeStore(),
        opportunity=opportunity,
        entity=entity,
        documents=docs,
        texts=body,
    )


def make_table() -> DeviceTable:
    return DeviceTable(
        version="V-TEST.01",
        vendor="国仪量子技术（合肥）股份有限公司",
        source_document="「国仪量子」产品全册20260424.pdf",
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


def config_with_table(table):
    return dataclasses.replace(CFG, device_table=table)


class VerifierAcceptTest(unittest.TestCase):
    def test_happy_path_accepts_and_fills_claim(self):
        store = FakeStore()
        ctx = make_ctx(store=store)
        decision = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        self.assertEqual(decision.reason_code, "OK_ACCEPTED")
        self.assertTrue(decision.accepted)
        claim = decision.claim
        self.assertIsNotNone(claim)
        assert claim is not None
        self.assertTrue(claim.claim_id.startswith("C-O-IND-00001-01-"))
        self.assertEqual(claim.validated_anchor, 3)
        self.assertEqual(claim.proposed_anchor, 3)
        self.assertEqual(claim.status, ClaimStatus.ACCEPTED)
        self.assertEqual(claim.proposer, "verifier")
        self.assertEqual(claim.created_at, NOW)
        self.assertEqual(claim.verified_at, NOW)
        self.assertNotIn("confidence", claim.to_dict())
        self.assertTrue(claim.evidence_independence_key)
        self.assertEqual(claim.applicable_unit, "测试材料集团研发中心")

    def test_quote_matches_after_whitespace_normalisation(self):
        ctx = make_ctx()
        spaced = "计划在2026年完成\n高通量 XRD  表征平台建设"
        decision = verifier.verify_claim(make_proposal(quote=spaced), ctx, now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)

    def test_claim_ids_are_allocated_per_opportunity(self):
        store = FakeStore()
        ctx = make_ctx(store=store)
        first = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        second = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        assert first.claim and second.claim
        self.assertEqual(first.claim.claim_id, "C-O-IND-00001-01-0001")
        self.assertEqual(second.claim.claim_id, "C-O-IND-00001-01-0002")
        other_entity = make_entity(entity_id="E-IND-00002")
        other_opp = make_opp(other_entity, opportunity_id="O-IND-00002-01")
        other_ctx = make_ctx(store=store, entity=other_entity, opportunity=other_opp)
        third = verifier.verify_claim(make_proposal(), other_ctx, now=NOW)
        assert third.claim
        self.assertEqual(third.claim.claim_id, "C-O-IND-00002-01-0001")

    def test_rejected_decisions_still_get_a_claim_row(self):
        decision = verifier.verify_claim(make_proposal(quote=""), make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.REJECTED)
        self.assertIsNotNone(decision.claim)
        assert decision.claim is not None
        self.assertEqual(decision.claim.status, ClaimStatus.REJECTED)
        self.assertIsNone(decision.claim.validated_anchor)

    def test_claim_masks_contact_strings_even_when_the_model_repeats_them(self):
        email = "researcher@example.edu.cn"
        raw_quote = f"{QUOTE}，联系人邮箱{email}。"
        proposal = make_proposal(quote=raw_quote, fact=f"研发中心有建设项目，联系人邮箱{email}。")
        ctx = make_ctx(texts={"D-1": PROJECT_HEADER + util.redact_pii(raw_quote)})
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIsNotNone(decision.claim)
        self.assertNotIn(email, decision.claim.fact + decision.claim.quote)
        rejected = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertIs(rejected.status, ClaimStatus.REJECTED)
        self.assertNotIn(email, rejected.claim.fact + rejected.claim.quote)

    def test_anchor_clamped_reason_is_recorded_not_rejected(self):
        decision = verifier.verify_claim(make_proposal(proposed_anchor=5), make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertEqual(decision.claim.validated_anchor, 3)
        self.assertIn("N_ANCHOR_CLAMPED", decision.claim.reasons)


class VerifierTextStepTest(unittest.TestCase):
    def test_scope_detail_in_another_paragraph_requires_its_own_citation(self):
        meeting = f"{PROJECT_HEADER} 项目建设协调会于2024年12月12日召开。"
        mandate = "研发中心需担起项目建设主体责任，认真组织开展项目施工图设计。"
        text = f"{meeting}\n其他单位先行汇报研究进展。\n{mandate}"
        ctx = make_ctx(texts={"D-1": text})
        proposal = make_proposal(fact="召开了项目协调会，研发中心承担建设主体责任并开展施工图设计。",
                                 quote=meeting)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        merged = dataclasses.replace(proposal, quote=f"{meeting} {mandate}")
        self.assertEqual(verifier.verify_claim(merged, ctx, now=NOW).reason_code, "R_QUOTE_NOT_FOUND")
        proposal.additional_citations = (CitationExcerpt(mandate, "p3"),)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted, decision.reasons)
        self.assertEqual(Claim.from_dict(decision.claim.to_dict()).citations, proposal.citations)
        self.assertEqual(ClaimProposal.from_dict(proposal.to_dict()).citations, proposal.citations)

    def test_supplement_must_match_its_own_pdf_page_in_verification_and_publication(self):
        from mca_harness.reporting.publish import check_original_evidence

        addendum = "经批复同一研发中心办理项目施工图设计。"
        first = TEXT + "\n"
        text = first + addendum
        doc = make_doc(locator_kind="page", identifiers={"pdf_page_ranges": ((0, len(first)), (len(first), len(text)))})
        ctx = make_ctx(documents={"D-1": doc}, texts={"D-1": text})
        proposal = make_proposal(locator="PDF 第1页", additional_citations=(CitationExcerpt(addendum, "PDF 第1页"),))
        self.assertIs(verifier.verify_claim(proposal, ctx, now=NOW).status, ClaimStatus.GAP)
        proposal.additional_citations = (CitationExcerpt(addendum, "PDF 第2页"),)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        issues, traced = check_original_evidence([decision.claim], {"D-1": doc}, read_text=lambda _: first, min_quote=8)
        self.assertIn("第 2 处引文", issues[0])
        self.assertEqual(traced, set())

    def test_bilingual_measurement_and_preparation_details_are_checked_individually(self):
        filler = "The bismuth oxide/clay functional filler was prepared in the laboratory."
        diameter = "The functional filler had D10, D50, and D90 values of 1.48 μm, 5.77 μm, and 20.90 μm, respectively."
        mixer = "The fresh mixture was prepared using a mortar mixer."
        text = "\n".join((filler, diameter, mixer))
        fact = "填料在实验室制备，D50 为 5.77 μm，混合料使用砂浆搅拌机。"
        doc = make_doc(doc_type=DocType.PAPER)
        ctx = make_ctx(documents={"D-1": doc}, texts={"D-1": text})
        proposal = make_proposal(judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
                                 fact_class="", fact=fact, quote=filler)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        proposal.additional_citations = (CitationExcerpt(mixer, "方法段"),)
        self.assertIn("技术量值", " ".join(verifier.verify_claim(proposal, ctx, now=NOW).reasons))
        proposal.additional_citations += (CitationExcerpt(diameter, "粒径段"),)
        self.assertTrue(verifier.verify_claim(proposal, ctx, now=NOW).accepted)

    def test_experiment_location_identifier_must_be_cited_even_with_valid_result(self):
        location = "研究团队选定西曲煤矿14307工作面作为试验点。"
        result = "西曲煤矿在工业性试验期间多回收遗煤资源。"
        doc = make_doc(doc_type=DocType.NEWS)
        ctx = make_ctx(documents={"D-1": doc}, texts={"D-1": f"{location}\n{result}"})
        claim = make_proposal(judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
                              fact_class="", fact="西曲煤矿14307工作面完成工业性试验。", quote=result)
        self.assertEqual(verifier.verify_claim(claim, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        claim.additional_citations = (CitationExcerpt(location, "试验地点"),)
        self.assertTrue(verifier.verify_claim(claim, ctx, now=NOW).accepted)

    def test_missing_document(self):
        decision = verifier.verify_claim(make_proposal(), make_ctx(documents={}), now=NOW)
        self.assertEqual(decision.reason_code, "R_DOC_MISSING")
        self.assertIs(decision.status, ClaimStatus.REJECTED)

    def test_missing_document_text(self):
        decision = verifier.verify_claim(make_proposal(), make_ctx(texts={}), now=NOW)
        self.assertEqual(decision.reason_code, "R_DOC_TEXT_MISSING")

    def test_quote_too_short(self):
        decision = verifier.verify_claim(make_proposal(quote="短引文"), make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_QUOTE_TOO_SHORT")

    def test_quote_not_found(self):
        decision = verifier.verify_claim(
            make_proposal(quote="原文中完全不存在的一句话内容"), make_ctx(), now=NOW
        )
        self.assertEqual(decision.reason_code, "R_QUOTE_NOT_FOUND")

    def test_locator_missing(self):
        decision = verifier.verify_claim(make_proposal(locator=""), make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_LOCATOR_MISSING")

    def test_pdf_locator_is_checked_against_extracted_physical_pages(self):
        from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest
        from mca_harness.tools.reader import DocumentReader

        reader = DocumentReader(CFG.policy, transport=lambda request: HttpResponse(
            200, b"%PDF-1.4", {"Content-Type": "application/pdf"}, request.url))
        request = ReadRequest(url="https://example.edu.cn/document.pdf", source_id="S29")
        source_context = ConnectorContext(config=CFG, run_id=RUN_ID, now=NOW)
        first_page = "发布日期：2025-06-01\n采购总体说明在本页"
        third_page = f"研发中心公告\n{QUOTE}"
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=[first_page, "", third_page]):
            tool_document = reader.read(request, source_context).documents[0]
        doc, text = tool_document.document, tool_document.text
        self.assertEqual(len(doc.identifiers["pdf_page_ranges"]), 3)
        start, end = doc.identifiers["pdf_page_ranges"][2]
        self.assertIn(QUOTE, text[start:end])
        ctx = make_ctx(documents={doc.document_id: doc}, texts={doc.document_id: text})
        for locator in ("PDF 第3页", "pp. 2–3", "正文规范化字符 50"):
            with self.subTest(locator=locator):
                claim = make_proposal(document_id=doc.document_id, locator=locator)
                self.assertTrue(verifier.verify_claim(claim, ctx, now=NOW).accepted)
        for locator in ("PDF 第1页", "第2页", "p9"):
            with self.subTest(locator=locator):
                claim = make_proposal(document_id=doc.document_id, locator=locator)
                self.assertIs(verifier.verify_claim(claim, ctx, now=NOW).status, ClaimStatus.GAP)

        # Flat text from a pre-existing snapshot can still substantiate the quote.
        ctx.documents = {doc.document_id: dataclasses.replace(doc, identifiers={})}
        legacy = make_proposal(document_id=doc.document_id, locator="p1")
        self.assertTrue(verifier.verify_claim(legacy, ctx, now=NOW).accepted)

        # Identical flattened text with different page boundaries is a new version.
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=[first_page + "\n" + third_page]):
            new_version = reader.read(request, source_context).documents[0]
        self.assertEqual(new_version.text, text)
        self.assertNotEqual(new_version.document.document_id, doc.document_id)

    def test_metadata_retains_low_level_facts_as_background(self):
        doc = make_doc(access_level=AccessLevel.METADATA)
        ctx = make_ctx(documents={"D-1": doc})
        two = verifier.verify_claim(
            make_proposal(
                judgment_key="WIL-PARTIAL",
                fact_class="willingness.partial_intent",
                proposed_anchor=2,
            ),
            ctx,
            now=NOW,
        )
        self.assertIs(two.status, ClaimStatus.ACCEPTED)
        self.assertIs(two.claim.support, Support.BACKGROUND)
        self.assertIsNone(two.claim.validated_anchor)
        three = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        self.assertEqual(three.reason_code, "R_ACCESS_LEVEL_INSUFFICIENT")

    def test_index_caps_anchors_at_two(self):
        doc = make_doc(access_level=AccessLevel.INDEX)
        ctx = make_ctx(documents={"D-1": doc})
        decision = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        self.assertEqual(decision.reason_code, "R_ACCESS_LEVEL_INSUFFICIENT")

    def test_abstract_caps_anchors_at_three(self):
        doc = make_doc(access_level=AccessLevel.ABSTRACT)
        ctx = make_ctx(documents={"D-1": doc})
        three = verifier.verify_claim(make_proposal(), ctx, now=NOW)
        self.assertIs(three.status, ClaimStatus.ACCEPTED)
        four = verifier.verify_claim(
            make_proposal(
                judgment_key="WIL-TIMELINE",
                fact_class="willingness.timeline_hint",
                proposed_anchor=4,
            ),
            ctx,
            now=NOW,
        )
        self.assertEqual(four.reason_code, "R_ACCESS_LEVEL_INSUFFICIENT")

    def test_manual_transcription_caps_anchor_at_four(self):
        doc = make_doc(access_level=AccessLevel.MANUAL_TRANSCRIPTION)
        ctx = make_ctx(documents={"D-1": doc})
        four = verifier.verify_claim(
            make_proposal(
                judgment_key="WIL-TIMELINE",
                fact_class="willingness.timeline_hint",
                proposed_anchor=4,
            ),
            ctx,
            now=NOW,
        )
        self.assertIs(four.status, ClaimStatus.ACCEPTED)
        assert four.claim is not None
        five = verifier.verify_claim(
            make_proposal(
                judgment_key="WIL-FORMAL",
                fact_class="willingness.formal_active",
                proposed_anchor=5,
            ),
            ctx,
            now=NOW,
        )
        self.assertEqual(five.reason_code, "R_ACCESS_LEVEL_INSUFFICIENT")


class VerifierAnchorGroundingTest(unittest.TestCase):
    def test_purchasing_power_weak_anchor_requires_an_economic_or_scale_fact(self):
        doc = make_doc(doc_type=DocType.NEWS, title="测试材料集团公开介绍")
        examples = (
            ("公司连续12年位列行业专用化学品主要企业榜单第1位，获多项国家级荣誉。", False),
            ("公司营业收入连续12年位列行业榜单第1位。", False),
            ("测试材料集团完成B轮融资，资金用于表征平台建设。", True),
            ("研发中心注册资本5000万元。", True),
            ("公司现有在职员工1200人。", True),
        )
        for quote, expected in examples:
            with self.subTest(quote=quote):
                context = make_ctx(documents={"D-1": doc}, texts={"D-1": quote})
                proposal = make_proposal(judgment_key="PUR-WEAK", dimension=Dimension.PURCHASING_POWER,
                                         fact_class="purchase.weak_signal", proposed_anchor=1,
                                         fact=quote, quote=quote)
                result = verifier.verify_claim(proposal, context, now=NOW)
                self.assertEqual(result.accepted, expected)
                if not expected:
                    self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")
                    background = verifier.verify_claim(
                        dataclasses.replace(proposal, support=Support.BACKGROUND), context, now=NOW)
                    self.assertTrue(background.accepted)
                    self.assertIsNone(background.claim.validated_anchor)

    def test_planning_verification_and_building_size_cannot_score_as_current_intent(self):
        doc = make_doc(doc_type=DocType.NEWS, title="项目F2丁类厂房《建设工程项目规划核实证明书》",
                       publish_date="2023-12-22")
        quotes = {
            "WIL-FORMAL": "发证机关为市自然资源局，2023年12月19日向测试材料集团研发中心核发该规划核实证明书。",
            "WIL-TASK": "建设规模为1栋3层F2丁类厂房，总建筑面积为14239.25平方米。",
        }
        context = make_ctx(documents={"D-1": doc}, texts={"D-1": " ".join(quotes.values())})
        for key, quote in quotes.items():
            with self.subTest(key=key):
                proposal = make_proposal(judgment_key=key, fact_class="", proposed_anchor=None,
                                         fact=quote, quote=quote)
                self.assertEqual(verifier.verify_claim(proposal, context, now=NOW).reason_code,
                                 "R_ANCHOR_UNSUPPORTED")
                background = verifier.verify_claim(
                    dataclasses.replace(proposal, support=Support.BACKGROUND), context, now=NOW)
                self.assertTrue(background.accepted)
                self.assertIsNone(background.claim.validated_anchor)

    def test_actual_new_construction_notice_can_still_support_willingness(self):
        doc = make_doc(doc_type=DocType.NEWS, title="研发中心建设实施公告", publish_date="2026-11-18")
        quote = "测试材料集团研发中心发布中试平台建设实施通知，现公开征集自动制样系统方案，截止日期2026年12月15日。"
        context = make_ctx(documents={"D-1": doc}, texts={"D-1": quote})
        result = verifier.verify_claim(make_proposal(judgment_key="WIL-FORMAL", fact_class="",
                                                     fact=quote, quote=quote), context, now=NOW)
        self.assertTrue(result.accepted)
        self.assertEqual(result.claim.validated_anchor, 5)

    def test_past_research_adoption_does_not_show_current_purchase_intent(self):
        quote = "截至目前，相关技术成果已规模化应用于我国93座煤矿。"
        doc = make_doc(doc_type=DocType.NEWS)
        ctx = make_ctx(documents={"D-1": doc}, texts={"D-1": quote})
        proposal = make_proposal(judgment_key="WIL-NEWS", fact_class="", proposed_anchor=1,
                                 fact="实验技术已规模化应用于93座煤矿。", quote=quote)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        proposal.support = Support.BACKGROUND
        result = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(result.accepted)
        self.assertIsNone(result.claim.validated_anchor)

    def test_dated_official_history_is_background_without_an_anchor(self):
        quote = "样本学者于2015年任样本大学材料学院教授，研究方向为薄膜制备。"
        entity = make_entity(track=Track.ACADEMIC, canonical_name="样本学者", primary_unit="样本大学")
        opp = make_opp(entity, execution_unit="样本大学", project_ref=None)
        doc = make_doc(source_id="S33", url="https://sample.edu.cn/faculty",
                       title="材料学院历任教师", doc_type=DocType.NEWS, publish_date="2015-08-10")
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc}, texts={"D-1": quote})
        proposal = make_proposal(judgment_key="DIR-IDENTITY", dimension=Dimension.DIRECTION,
                                 fact_class="direction.identity", source_id="S33", quote=quote,
                                 fact="2015年曾任样本大学材料学院教授", applicable_unit="样本大学",
                                 claim_scope="institution", support=Support.BACKGROUND, proposed_anchor=None)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIsNone(decision.claim.validated_anchor)
        self.assertIn("HISTORICAL_BACKGROUND", decision.claim.reasons)
        current = dataclasses.replace(proposal, support=Support.SUPPORT)
        self.assertEqual(verifier.verify_claim(current, ctx, now=NOW).reason_code, "R_DATE_OUT_OF_WINDOW")
        scores_as_budget = dataclasses.replace(proposal, judgment_key="PUR-PROJECT-FUND",
            dimension=Dimension.PURCHASING_POWER, fact_class="purchase.project_fund_general", claim_scope="unit")
        self.assertEqual(verifier.verify_claim(scores_as_budget, ctx, now=NOW).reason_code, "R_DATE_OUT_OF_WINDOW")

    def test_old_academic_event_date_in_original_is_background(self):
        quote = "样本学者，样本大学材料学院教授，主要研究薄膜制备与表征。"
        entity = make_entity(track=Track.ACADEMIC, canonical_name="样本学者", primary_unit="样本大学")
        opp = make_opp(entity, execution_unit="样本大学", project_ref=None)
        doc = make_doc(source_id="S29", url="https://events.sample.edu.cn/lectures/32.htm",
                       publisher="样本大学", title="材料学院学术讲座", doc_type=DocType.NEWS, publish_date=None)
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc},
                       texts={"D-1": f"学术讲座\n报告时间:2021年4月13日上午9点\n{quote}"})
        proposal = make_proposal(judgment_key="DIR-IDENTITY", dimension=Dimension.DIRECTION,
                                 fact_class="direction.identity", source_id="S29", quote=quote,
                                 fact=quote, applicable_unit="样本大学", claim_scope="institution", proposed_anchor=None)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIs(decision.claim.support, Support.BACKGROUND)
        self.assertEqual(verifier.original_date_note(decision.claim), "活动日 2021-04-13")
        self.assertIsNone(decision.claim.validated_anchor)

    def test_annual_report_disclosure_date_cannot_supply_willingness(self):
        cover = "深圳市中金岭南有色金属股份有限公司 2025 年年度报告 2026 年 4 月 22 日"
        actual_news = "2025年年度报告披露，研发中心计划启动高通量样品制备平台的自动化改造。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.ANNUAL_REPORT)},
                       texts={"D-1": cover + "\n" + actual_news})
        proposal = make_proposal(judgment_key="WIL-NEWS", dimension=Dimension.WILLINGNESS,
                                 proposed_anchor=1, fact_class="willingness.generic_news", quote=cover,
                                 fact="公司2025年年度报告于2026年4月22日披露")
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        legitimate = dataclasses.replace(proposal, quote=actual_news, fact="计划启动样品制备平台自动化改造")
        self.assertTrue(verifier.verify_claim(legitimate, ctx, now=NOW).accepted)

    def test_dividend_cannot_supply_project_funding_evidence(self):
        dividend = ("以公司2025年12月31日总股本4,441,172,458股为基数，"
                    "向全体股东每10股派发现金红利0.55元（含税），送红股0股，不以公积金转增股本。")
        funding = "该研发中心购置仪器设备的专项预算为120万元，使用单位为测试材料集团研发中心。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.ANNUAL_REPORT)},
                       texts={"D-1": dividend + "\n" + funding})
        proposal = make_proposal(judgment_key="PUR-AMOUNT-OWNER", dimension=Dimension.PURCHASING_POWER,
                                 proposed_anchor=4, fact_class="purchase.amount_or_owner",
                                 quote=dividend, fact="2025年度利润分配预案，每10股派发现金红利0.55元")
        result = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")
        real_funding = dataclasses.replace(proposal, quote=funding,
                                           fact="研发中心仪器设备采购专项预算120万元")
        self.assertTrue(verifier.verify_claim(real_funding, ctx, now=NOW).accepted)

    def test_grant_program_rate_cannot_supply_project_budget(self):
        rate = "择优遴选不超过20%的优秀项目给予第二个五年滚动支持，资助强度加倍达到800万元。"
        funding = "该研发中心购置仪器设备的专项预算为120万元，使用单位为测试材料集团研发中心。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.NEWS)},
                       texts={"D-1": rate + "\n" + funding})
        proposal = make_proposal(judgment_key="PUR-SPECIAL", dimension=Dimension.PURCHASING_POWER,
                                 proposed_anchor=5, fact_class="purchase.special_purpose_amount_owner_window",
                                 quote=rate, fact="第二个五年滚动支持资助强度为800万元")
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        actual = dataclasses.replace(proposal, quote=funding, fact="仪器设备采购专项预算120万元")
        self.assertTrue(verifier.verify_claim(actual, ctx, now=NOW).accepted)

    def test_amount_must_be_in_the_cited_passage(self):
        quote = "获批延续资助，开展中试检测装置的改进研究。"
        standard = "资助强度按统一规定为800万元。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.NEWS)},
                       texts={"D-1": quote + "\n" + standard})
        proposal = make_proposal(judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
                                 fact_class="direction.mention", quote=quote,
                                 fact="获批延续资助，资助规模800万元", proposed_anchor=1)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        corrected = dataclasses.replace(proposal, fact="获得延续资助并研究中试检测装置改进")
        self.assertTrue(verifier.verify_claim(corrected, ctx, now=NOW).accepted)
        contextual = dataclasses.replace(proposal, support=Support.BACKGROUND, quote=standard,
                                         fact="计划的统一资助强度为人民币8,000,000元")
        self.assertTrue(verifier.verify_claim(contextual, ctx, now=NOW).accepted)

    def test_award_total_with_unit_in_table_label_is_traceable(self):
        quote = "中标总价（元）：4168223"
        ctx = make_ctx(texts={"D-1": PROJECT_HEADER + "\n" + quote})
        proposal = make_proposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
            fact_class="purchase.project_fund_general", support=Support.BACKGROUND,
            quote=quote, fact="已公开的中标总价为416.8223万元。")
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIsNone(decision.claim.validated_anchor)

    def test_honor_list_requires_a_research_topic_to_support_direction(self):
        awards = ("荣誉与奖励：全国百篇优秀博士论文(2009)；"
                  "2007年度高等学校科学技术奖(技术发明奖)一等奖(排名第三)")
        thesis = "以《磁性材料的高通量制备及电磁表征》获全国优秀博士论文奖。"
        direction = "研究方向：智能材料与结构的多场耦合力学；电磁材料设计与表征。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.NEWS)},
                       texts={"D-1": "\n".join((awards, thesis, direction))})
        proposal = make_proposal(judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
                                 proposed_anchor=1, fact_class="direction.mention", quote=awards,
                                 fact="曾获全国优秀博士论文奖与高等学校科学技术奖")
        result = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")
        for quote in (thesis, direction):
            with self.subTest(quote=quote):
                real_direction = dataclasses.replace(proposal, quote=quote, fact="研究涉及电磁材料表征")
                self.assertTrue(verifier.verify_claim(real_direction, ctx, now=NOW).accepted)

    def test_genuine_simulation_quote_cannot_support_physical_experiment_or_pain(self):
        quote = "本文通过密度泛函计算筛选了120个结构，未提供实测结果"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.PAPER)},
                       texts={"D-1": quote})
        for key, dimension, fact_class in (
            ("DIR-MATERIAL-TASK", Dimension.DIRECTION, "direction.material_method_task"),
            ("PAIN-BOTTLENECK", Dimension.PAIN, "pain.bottleneck_located"),
        ):
            with self.subTest(key=key):
                proposal = make_proposal(judgment_key=key, dimension=dimension,
                                         quote=quote, fact_class=fact_class)
                result = verifier.verify_claim(proposal, ctx, now=NOW)
                self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_abstract_funding_index_needs_independent_direction_content(self) -> None:
        record = {"funder": "Example Materials Foundation", "identifier": "2024MAT1063"}
        funding = index_funding_line(record)
        byline = "署名：A. Lin | 作者单位：东川大学"
        title = "Electrical properties of piezoelectric ceramics"
        measured = "Specimens were measured using an impedance analyzer."
        document = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ABSTRACT, title=title,
                            raw={"authorships": [{"name": "A. Lin", "institutions": ["东川大学"]}]},
                            identifiers={INDEX_FUNDING_RECORDS: [record]})
        ctx = make_ctx(documents={"D-1": document},
                       texts={"D-1": "\n".join((f"标题：{title}", byline, funding, measured))})
        proposal = make_proposal(judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
                                 fact_class="direction.partial", quote=funding, locator="论文资助索引",
                                 fact="论文索引列出资助编号 2024MAT1063，可用于追查立项原件。")
        for quote in (funding, record["funder"], f"{byline}\n{funding}"):
            with self.subTest(quote=quote):
                result = verifier.verify_claim(
                    dataclasses.replace(proposal, quote=quote), ctx, now=NOW,
                )
                self.assertEqual(result.reason_code, RC.R_ANCHOR_UNSUPPORTED)
                self.assertEqual(result.claim.quote, quote)
                self.assertIsNone(result.claim.validated_anchor)
                historical = dataclasses.replace(result.claim, status=ClaimStatus.ACCEPTED,
                                                 validated_anchor=2)
                self.assertIn("资助", verifier.scoring_source_issue(historical, document, CUTOFF))
        for extra_quote in (title, byline.removeprefix("署名：")):
            with self.subTest(extra_quote=extra_quote):
                metadata = dataclasses.replace(
                    proposal, additional_citations=(CitationExcerpt(extra_quote, "书目信息"),),
                )
                decision = verifier.verify_claim(metadata, ctx, now=NOW)
                self.assertEqual(decision.reason_code, RC.R_ANCHOR_UNSUPPORTED)
        real_task = dataclasses.replace(
            proposal, quote=f"{funding}\n{measured}", locator="摘要",
            fact="论文报告使用阻抗分析仪测量试样。",
        )
        self.assertEqual(verifier.verify_claim(real_task, ctx, now=NOW).claim.validated_anchor, 2)

    def test_direction_two_checks_the_cited_passage_in_mixed_methods_paper(self) -> None:
        theory = "The activation barriers were determined using CI-\nNEB calculations."
        functional = "A generalized gradient approximation functional was adopted."
        measured = "Ceramics were fabricated by hot pressing and their conductivity was measured."
        document = make_doc(doc_type=DocType.PAPER)
        ctx = make_ctx(documents={"D-1": document},
                       texts={"D-1": "\n".join((theory, functional, measured))})
        proposal = make_proposal(
            judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
            fact_class="direction.partial", quote=theory, locator="理论部分",
            fact="论文计算了反应能垒。",
            additional_citations=(CitationExcerpt(functional, "理论部分"),),
        )
        review = verifier.ExperimentReview(proposal, proposal.citations[0], "模型误标实物证据")
        decision = verifier.verify_claim(
            proposal, dataclasses.replace(ctx, experiment_reviews=(review,)), now=NOW,
        )
        self.assertEqual(decision.reason_code, RC.R_ANCHOR_UNSUPPORTED)
        self.assertIsNone(decision.claim.validated_anchor)
        historical = dataclasses.replace(decision.claim, status=ClaimStatus.ACCEPTED,
                                         validated_anchor=2)
        self.assertIn("理论", verifier.scoring_source_issue(historical, document, CUTOFF))
        mention = dataclasses.replace(proposal, fact="研究反应能垒。", proposed_anchor=1,
                                      judgment_key="DIR-MENTION", fact_class="direction.mention")
        self.assertEqual(verifier.verify_claim(mention, ctx, now=NOW).claim.validated_anchor, 1)
        actual = dataclasses.replace(proposal, fact="制备了陶瓷并实测电导率。", quote=measured,
                                     locator="实验部分")
        self.assertEqual(verifier.verify_claim(actual, ctx, now=NOW).claim.validated_anchor, 2)

    def test_performance_metrics_do_not_substitute_for_observed_workload(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opp = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39", access_level=AccessLevel.ABSTRACT)
        performance = ("The films were characterized by optical spectroscopy with a measured spectral "
                       "resolution of 2.2 nm and a root mean squared error of 0.054.")
        workload = "The tests recorded a median turnaround time of four days for the preparation stage."
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": document},
                       texts={"D-1": f"{performance}\n{workload}"})
        pain = make_proposal(
            judgment_key="PAIN-PARTIAL-METRIC", dimension=Dimension.PAIN, fact_class="pain.partial_metric",
            quote=performance, fact="该论文报告光谱实测分辨率为2.2 nm。", applicable_unit=opp.execution_unit,
        )
        bad = verifier.verify_claim(pain, ctx, now=NOW)
        self.assertEqual(bad.reason_code, RC.R_ANCHOR_UNSUPPORTED)
        self.assertTrue(verifier.verify_claim(
            dataclasses.replace(pain, quote=workload, fact="该论文实验记录的制备周转中位数是四天。"),
            ctx, now=NOW).accepted)
        direction = dataclasses.replace(
            pain, judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION, fact_class="direction.partial",
            fact="该论文报告了薄膜光谱表征的方法和分辨率。",
        )
        self.assertEqual(verifier.verify_claim(direction, ctx, now=NOW).claim.validated_anchor, 2)

    def test_hybrid_paper_quote_can_support_experimental_task(self):
        quote = "经有限元模拟选型后完成了实物表征，实验测得试样的应力分布"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.PAPER)},
                       texts={"D-1": quote})
        proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                 fact_class="direction.material_method_task", quote=quote)
        self.assertTrue(verifier.verify_claim(proposal, ctx, now=NOW).accepted)

    def test_abstract_fabrication_can_name_the_material_instead_of_a_specimen(self):
        reported = "Porous membranes were fabricated by hot pressing at 160°C and their permeability was tested."
        no_defects = "No cracks appeared when porous membranes were fabricated by hot pressing at 160°C."
        simulated = "Porous membranes were fabricated using finite-element simulations at 160°C."
        planned = "Porous membranes could be fabricated by hot pressing at 160°C."
        document = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ABSTRACT)
        ctx = make_ctx(documents={"D-1": document}, texts={"D-1": "\n".join((reported, no_defects, simulated, planned))})
        proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                 fact_class="direction.material_method_task", quote=reported,
                                 fact="该论文报告了多孔膜热压制备。")
        for quote in (reported, no_defects):
            with self.subTest(quote=quote):
                result = verifier.verify_claim(dataclasses.replace(proposal, quote=quote), ctx, now=NOW)
                self.assertEqual(result.claim.validated_anchor, 3)
        for quote in (simulated, planned):
            with self.subTest(quote=quote):
                result = verifier.verify_claim(dataclasses.replace(proposal, quote=quote), ctx, now=NOW)
                self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_explicit_denial_overrides_both_fabrication_pattern_and_semantic_support(self):
        document = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ABSTRACT)
        for quote in (
            "No porous membranes were fabricated by hot pressing at 160°C.",
            "No physical experiments were performed; we used density functional theory.",
            "Porous membranes were fabricated using finite-element simulations at 160°C.",
            "本研究没有进行实物实验，相关制备过程仅用数值模拟分析。",
        ):
            ctx = make_ctx(documents={"D-1": document}, texts={"D-1": quote})
            proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                     fact_class="direction.material_method_task", quote=quote,
                                     fact="该论文报告了多孔膜的实际制备。")
            review = verifier.ExperimentReview(proposal, proposal.citations[0], "模型标为支持")
            for reviews in ((), (review,)):
                with self.subTest(quote=quote, semantic_review=bool(reviews)):
                    result = verifier.verify_claim(proposal, dataclasses.replace(ctx, experiment_reviews=reviews), now=NOW)
                    self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_paper_rule_distinguishes_current_experiment_from_prior_protocol_and_simulation(self):
        cases = {
            "The alloy was synthesized following a previously reported protocol.": True,
            "The alloy was synthesized according to the manufacturer's protocol.": True,
            "Composite laminates were fabricated via vacuum infusion.": True,
            "The polymer was carboxylated by reacting the precursor with an anhydride.": True,
            "Optical microscopy was used to image the laminates.": True,
            "The alloy was synthesized in previous work.": False,
            "According to Li et al. the alloy was synthesized by arc melting.": False,
            "The alloy was not synthesized in this study.": False,
            "Composite laminates were fabricated using numerical simulations.": False,
            "Laminates could be fabricated via vacuum infusion.": False,
        }
        for quote, expected in cases.items():
            with self.subTest(quote=quote):
                self.assertEqual(verifier._has_observed_experiment(quote), expected)

    def test_cooperative_paper_direction_requires_one_authorship_row_and_both_actions(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opportunity = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39")
        prepare = "The polymer was carboxylated by reacting a precursor with a cross-linker."
        characterize = "The polymer structure was characterized by infrared spectroscopy."
        author = "署名机构：林华 | 东川大学材料学院"
        wrong_unit = "署名机构：林华 | 西岭大学材料学院"
        wrong_author = "署名机构：李林华 | 东川大学材料学院"
        text = "\n".join((prepare, characterize, author, wrong_unit, wrong_author))
        context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document},
                           texts={"D-1": text})
        proposal = make_proposal(
            judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
            fact_class="direction.material_method_task", applicable_unit=opportunity.execution_unit,
            quote=prepare, locator="Preparation", source_id="S39",
            fact="该团队以林华所在东川大学单位署名的合作研究实际制备了聚合物并做了红外表征。",
        )
        measurement = CitationExcerpt(characterize, "Characterization")
        for extra, expected in (
            ((measurement, CitationExcerpt(author, "Author row")), 3),
            ((CitationExcerpt(author, "Author row"),), None),
            ((measurement,), None),
            ((measurement, CitationExcerpt(wrong_unit, "Author row"),
              CitationExcerpt(wrong_author, "Author row")), None),
        ):
            with self.subTest(extra=extra):
                candidate = dataclasses.replace(proposal, additional_citations=extra)
                decision = verifier.verify_claim(candidate, context, now=NOW)
                self.assertEqual(decision.claim.validated_anchor, expected)
                if expected:
                    self.assertIn("PAPER_COOPERATIVE_TASK", decision.claim.reasons)
                else:
                    self.assertEqual(decision.reason_code, RC.R_REVIEW_REQUIRED)
        scoped = dataclasses.replace(proposal, quote=f"{prepare}\n{characterize}",
                                     additional_citations=(CitationExcerpt(author, "Author row"),))
        self.assertEqual(verifier.verify_claim(scoped, context, now=NOW).claim.validated_anchor, 3)
        for fact in ("该合作研究在东川大学实验室完成聚合物制备和红外表征。",
                     "林华课题组独立制备了该合作研究中的聚合物并做了红外表征。"):
            with self.subTest(fact=fact):
                claimed_owner = dataclasses.replace(scoped, fact=fact)
                decision = verifier.verify_claim(claimed_owner, context, now=NOW)
                self.assertEqual(decision.reason_code, RC.R_REVIEW_REQUIRED)

        paper_only = dataclasses.replace(proposal, fact="同一研究实际制备了用于表征的聚合物。")
        decision = verifier.verify_claim(paper_only, context, now=NOW)
        self.assertEqual(decision.reason_code, RC.R_REVIEW_REQUIRED)
        self.assertIsNone(decision.claim.validated_anchor)

    def test_paper_batch_anchor_distinguishes_preparation_subsamples_and_independent_batches(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opportunity = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39")
        examples = (
            ("The laminates were fabricated via vacuum infusion.", None),
            ("Optical microscopy was used to image laminates; thirty laminates were randomly "
             "selected for statistical evaluation.", None),
            ("Three independently prepared batches of laminates were characterized by microscopy.", 4),
            ("A high-throughput characterization platform was used to measure the samples.", 4),
        )
        for quote, expected in examples:
            with self.subTest(quote=quote):
                context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document},
                                   texts={"D-1": quote})
                proposal = make_proposal(
                    judgment_key="DIR-BATCH-HINT", dimension=Dimension.DIRECTION,
                    fact_class="direction.batch_hint", applicable_unit=opportunity.execution_unit,
                    quote=quote, fact="该研究记录了聚合物的实际实验。", source_id="S39",
                )
                decision = verifier.verify_claim(proposal, context, now=NOW)
                self.assertTrue(decision.accepted)
                self.assertEqual(decision.claim.validated_anchor, expected)
                if expected is None:
                    self.assertEqual(decision.claim.support, Support.BACKGROUND)
                    self.assertIn("PAPER_BATCH_CONTEXT_ONLY", decision.claim.reasons)

        self.assertFalse(verifier._reported_paper_batches(("We planned to test three batches.",)))
        self.assertFalse(verifier._reported_paper_batches(("Three virtual batches were processed.",)))

    def test_paper_controls_and_manual_workload_support_only_the_study(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opp = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39")
        author = "署名机构：林华 | 东川大学"
        automatic = "A thermal detector was used to conduct temperature-programmed desorption."
        manual = "Each sample was processed individually by hand, which was labor-intensive."
        theoretical = "Each virtual sample was processed manually in the simulation."
        original = "\n".join((author, automatic, manual, theoretical))
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": document},
                       texts={"D-1": original})
        for key, dimension, fact_class, quote in (
            ("AUT-MENTION", Dimension.AUTOMATION, "automation.mention", automatic),
            ("PAIN-RULE-ONLY", Dimension.PAIN, "pain.claim_only", manual),
        ):
            proposal = make_proposal(
                judgment_key=key, dimension=dimension, fact_class=fact_class,
                quote=quote, fact="该论文报告了实验工作环节。", applicable_unit=opp.execution_unit,
                additional_citations=(CitationExcerpt(author, "署名机构"),),
            )
            with self.subTest(key=key):
                decision = verifier.verify_claim(proposal, ctx, now=NOW)
                self.assertEqual(decision.claim.validated_anchor, 1)
                unrelated = dataclasses.replace(proposal, additional_citations=())
                self.assertIsNone(verifier.verify_claim(unrelated, ctx, now=NOW).claim.validated_anchor)
                simulated = dataclasses.replace(proposal, quote=theoretical)
                self.assertIsNone(verifier.verify_claim(simulated, ctx, now=NOW).claim.validated_anchor)

    def test_named_lab_workload_does_not_require_an_individual_operator(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学",
                             group_name="低维材料实验室")
        opp = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        doc = make_doc(doc_type=DocType.FACILITY_NOTICE, source_id="S40")
        quote = "低维材料实验室已完成实测，样品由工作人员逐件手工处理。"
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc}, texts={"D-1": quote})
        proposal = make_proposal(
            judgment_key="PAIN-RULE-ONLY", dimension=Dimension.PAIN, fact_class="pain.claim_only",
            applicable_unit=entity.group_name, quote=quote, fact="该实验室的记录明确样品逐件手工处理。",
        )
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).claim.validated_anchor, 1)
        other = quote.replace("低维材料实验室", "无关实验室")
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc}, texts={"D-1": other})
        decision = verifier.verify_claim(dataclasses.replace(proposal, quote=other), ctx, now=NOW)
        self.assertIsNone(decision.claim.validated_anchor)

    def test_paper_automation_needs_an_applied_step_even_after_positive_semantic_review(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opp = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        paper = make_doc(doc_type=DocType.PAPER, source_id="S39")
        author = "署名机构：林华 | 东川大学"
        examples = (
            ("The input intensity was recorded by a camera. "
             "The original spectrum was reconstructed from the recordings with an algorithm.", 1),
            ("The electrolyte was circulated at a flow rate controlled by a peristaltic pump.", 1),
            ("Photoelectron spectroscopy was performed at the national synchrotron laboratory.", None),
            ("The concentrations were modeled in a finite-element simulation using software.", None),
            ("The spectrum was reconstructed with an algorithm.", None),
        )
        for quote, anchor in examples:
            with self.subTest(quote=quote):
                proposal = make_proposal(
                    judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION,
                    fact_class="automation.mention", quote=quote, fact="该论文记录了程序控制或算法处理。",
                    applicable_unit=opp.execution_unit,
                    additional_citations=(CitationExcerpt(author, "署名机构"),),
                )
                ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": paper},
                               texts={"D-1": f"{author}\n{quote}"})
                ctx = dataclasses.replace(ctx, scoring_reviews=(proposal,))
                self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).claim.validated_anchor, anchor)

    def test_abstract_batch_signal_retains_lower_anchor_with_study_link(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opp = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39", access_level=AccessLevel.ABSTRACT)
        author = "署名机构：林华 | 东川大学"
        quote = "Three independently prepared batches of laminates were characterized by microscopy."
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": document},
                       texts={"D-1": f"{author}\n摘要\n{quote}"})
        proposal = make_proposal(
            judgment_key="DIR-BATCH-HINT", dimension=Dimension.DIRECTION,
            fact_class="direction.batch_hint", applicable_unit=opp.execution_unit, quote=quote,
            fact="该论文报告了多批实体材料的测量。",
            additional_citations=(CitationExcerpt(author, "署名机构"),),
        )
        verdict = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertEqual((verdict.claim.judgment_key, verdict.claim.validated_anchor), ("DIR-PARTIAL", 2))
        unrelated = dataclasses.replace(proposal, additional_citations=())
        self.assertFalse(verifier.verify_claim(unrelated, ctx, now=NOW).accepted)

    def test_paper_approval_is_context_and_does_not_assign_the_execution_site(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opportunity = make_opp(entity, execution_unit="东川大学", opportunity_type="research_task")
        document = make_doc(doc_type=DocType.PAPER, source_id="S39")
        approval = "All animal experiments were approved by the Ethics Committee of the East Institute."
        actual_site = "The animal experiments were performed at West Research Centre."
        context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document},
                           texts={"D-1": f"{approval}\n{actual_site}"})
        proposal = make_proposal(
            judgment_key="DIR-PARTIAL", dimension=Dimension.DIRECTION,
            fact_class="direction.partial", applicable_unit=opportunity.execution_unit,
            quote=approval, source_id="S39", fact="动物实验经东部研究院伦理委员会批准。",
        )
        decision = verifier.verify_claim(proposal, context, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.claim.support, Support.BACKGROUND)
        self.assertIsNone(decision.claim.validated_anchor)
        extrapolation = dataclasses.replace(
            proposal, fact="动物实验经东部研究院伦理委员会批准，提示在体实验依托该院执行。",
        )
        for extra in ((), (CitationExcerpt(actual_site, "Methods"),)):
            attempted = dataclasses.replace(extrapolation, additional_citations=extra)
            decision = verifier.verify_claim(attempted, context, now=NOW)
            self.assertEqual(decision.reason_code, RC.R_REVIEW_REQUIRED)
            self.assertIsNone(decision.claim.validated_anchor)

    def test_semantic_experiment_support_is_scoped_to_the_selected_citation(self):
        observation = ("A spinning copper wheel quenched the molten alloy into thin ribbons. "
                       "The comparison used virtual specimens.")
        denial = "No physical experiments were performed for the computational comparison."
        document = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ABSTRACT)
        ctx = make_ctx(documents={"D-1": document}, texts={"D-1": f"{observation}\n{denial}"})
        proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                 fact_class="direction.material_method_task", quote=observation,
                                 fact="该论文报告了用铜轮甩带制备合金。",
                                 additional_citations=(CitationExcerpt(denial, "摘要第二段"),))
        for citation, expected in zip(proposal.citations, ("OK_ACCEPTED", "R_ANCHOR_UNSUPPORTED")):
            with self.subTest(citation=citation):
                review = verifier.ExperimentReview(proposal, citation, "模型标为支持")
                result = verifier.verify_claim(proposal, dataclasses.replace(ctx, experiment_reviews=(review,)), now=NOW)
                self.assertEqual(result.reason_code, expected)

    def test_undated_official_context_cannot_book_a_rejected_experiment(self):
        identity = "姓名：林华"
        direction = "林华的团队研究多孔薄膜。"
        denial = "本研究没有进行实物实验，相关制备过程仅用数值模拟分析。"
        entity = make_entity(track=Track.ACADEMIC, canonical_name="林华", primary_unit="东川大学")
        opportunity = make_opp(entity, execution_unit="东川大学", project_ref=None, opportunity_type="research_task")
        document = make_doc(source_id="S29", url="https://people.sample.edu.cn/lin", publisher="东川大学",
                            title="林华 · 东川大学材料学院", doc_type=DocType.NEWS, publish_date=None)
        ctx = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document},
                       texts={"D-1": f"{identity}\n{direction}\n{denial}"})
        proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                 fact_class="direction.material_method_task", quote=denial,
                                 fact="林华课题组完成了试样的实际制备。", applicable_unit="东川大学")
        profile = dataclasses.replace(proposal, judgment_key="DIR-MENTION", fact_class="direction.mention",
                                      quote=direction, fact=direction)
        proved = verifier.verify_claim(profile, ctx, now=NOW)
        self.assertTrue(proved.accepted)
        self.assertIs(proved.claim.support, Support.BACKGROUND)
        for reviews in ((), (verifier.ExperimentReview(proposal, None, "原文明确否定"),)):
            with self.subTest(semantic_review=bool(reviews)):
                decision = verifier.verify_claim(proposal, dataclasses.replace(ctx, experiment_reviews=reviews), now=NOW)
                self.assertEqual(decision.reason_code, "R_ANCHOR_UNSUPPORTED")
                self.assertIs(decision.status, ClaimStatus.REJECTED)

    def test_affiliation_does_not_support_physical_experiment(self):
        affiliation = "署名：Guorui Feng | 作者单位：Taiyuan University of Technology"
        actual_test = (
            "uniaxial compression tests were conducted on sandstone specimens "
            "subjected to low-frequency disturbance loading under different static prestress levels."
        )
        virtual_test = "Simulated uniaxial compression tests were conducted on virtual specimens."
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.PAPER)},
                       texts={"D-1": "\n".join((affiliation, actual_test, virtual_test))})
        proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                 fact_class="direction.material_method_task",
                                 fact="论文含实际制样与实测（单轴压缩）。", quote=affiliation)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        self.assertEqual(verifier.verify_claim(dataclasses.replace(proposal, quote=virtual_test),
                                              ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        measured = dataclasses.replace(proposal, quote=actual_test, fact="开展了砂岩试样的单轴压缩试验。")
        self.assertTrue(verifier.verify_claim(measured, ctx, now=NOW).accepted)
        mislabeled = dataclasses.replace(proposal, judgment_key="DIR-MENTION", fact_class="direction.mention")
        self.assertEqual(verifier.verify_claim(mislabeled, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_awarded_project_requires_separate_action_for_willingness(self):
        award = "由冯国瑞牵头完成的《绿色智能检测平台改造项目》，荣获国家科学技术进步奖二等奖。"
        action = "研发中心计划启动新平台的仪器设备采购。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.NEWS)},
                       texts={"D-1": award + action})
        proposal = make_proposal(judgment_key="WIL-NEWS", dimension=Dimension.WILLINGNESS,
                                 fact_class="willingness.generic_news", proposed_anchor=1,
                                 quote=award, fact="绿色智能检测平台改造项目获得国家科学技术进步奖二等奖。")
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        historical = dataclasses.replace(proposal, support=Support.BACKGROUND)
        self.assertIsNone(verifier.verify_claim(historical, ctx, now=NOW).claim.validated_anchor)
        new_project = dataclasses.replace(proposal, quote=award + action, fact="研发中心计划采购新平台的设备。")
        self.assertTrue(verifier.verify_claim(new_project, ctx, now=NOW).accepted)

    def test_appointment_instruction_cannot_be_used_as_an_observed_wait(self):
        rule = "送样请至少提前3天预约，并说明测试条件及内容"
        observation = "排队记录显示，10月送检样本实际等待时间中位数为4.1天"
        ctx = make_ctx(texts={"D-1": rule + "。" + observation})
        baseline = make_proposal(judgment_key="PAIN-PARTIAL-METRIC", dimension=Dimension.PAIN,
                                 proposed_anchor=2, fact_class="pain.partial_metric", quote=rule)
        result = verifier.verify_claim(baseline, ctx, now=NOW)
        self.assertEqual(result.reason_code, "R_ANCHOR_UNSUPPORTED")
        self.assertTrue(verifier.verify_claim(dataclasses.replace(baseline, quote=observation),
                                              ctx, now=NOW).accepted)
        rule_only = dataclasses.replace(baseline, judgment_key="PAIN-RULE-ONLY", proposed_anchor=1,
                                        fact_class="pain.claim_only")
        self.assertTrue(verifier.verify_claim(rule_only, ctx, now=NOW).accepted)

    def test_equipment_inventory_needs_an_operational_rule_to_support_weak_pain(self):
        inventory = "实验平台建有显微表征设备和材料切割设备，可供课题组使用。"
        rule = "本平台送样请至少提前两天预约，并提交制样工单。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.OTHER)},
                       texts={"D-1": f"{inventory}\n{rule}"})
        proposal = make_proposal(judgment_key="PAIN-RULE-ONLY", dimension=Dimension.PAIN,
                                 proposed_anchor=1, fact_class="pain.claim_only", quote=inventory,
                                 fact="实验平台列有显微表征设备及切割设备。")
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code,
                         "R_ANCHOR_UNSUPPORTED")
        result = verifier.verify_claim(dataclasses.replace(proposal, quote=rule, fact="送样需提前预约。"),
                                       ctx, now=NOW)
        self.assertEqual(result.claim.validated_anchor, 1)

    def test_project_table_requires_the_target_owner_and_quote_on_the_same_row(self):
        from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest
        from mca_harness.tools.reader import DocumentReader

        html = """<html><head><meta name="PubDate" content="2025-06-01"></head><body>
            <table><tr><th>编号</th><th>课题名称</th><th>负责人</th><th>开始时间</th></tr>
            <tr><td>123456</td><td><p>批量材料表征</p><p>与样品制备</p></td><td>测试学者</td><td></td></tr>
            <tr><td>1234567</td><td>高温结构设计与力学测试</td><td>同校他人</td><td>2025-06</td></tr>
            </table></body></html>"""
        source = DocumentReader(CFG.policy, transport=lambda request: HttpResponse(
            200, html.encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"}, request.url))
        result = source.read(ReadRequest(url="https://example.edu.cn/projects", source_id="S29"),
                             ConnectorContext(config=CFG, run_id=RUN_ID, now=NOW))
        record = result.documents[0]
        entity = make_entity(track=Track.ACADEMIC, canonical_name="测试学者", primary_unit="测试大学")
        opportunity = make_opp(entity, execution_unit="测试大学")
        ctx = make_ctx(entity=entity, opportunity=opportunity,
                       documents={record.document.document_id: record.document},
                       texts={record.document.document_id: record.text})
        self.assertEqual(record.document.publish_date, "2025-06-01")
        self.assertEqual([row["leader"] for row in record.document.identifiers["project_rows"]],
                         ["测试学者", "同校他人"])
        proposal = make_proposal(document_id=record.document.document_id, applicable_unit="测试大学",
                                 fact="测试学者主持 123456 项目", quote="123456 批量材料表征 与样品制备")
        self.assertTrue(verifier.verify_claim(proposal, ctx, now=NOW).accepted)
        other = dataclasses.replace(proposal, fact="测试学者主持 1234567 项目",
                                    quote="1234567 高温结构设计与力学测试")
        other_result = verifier.verify_claim(other, ctx, now=NOW)
        self.assertIs(other_result.status, ClaimStatus.GAP)
        self.assertIn("项目所属行未列研究对象为负责人", other_result.reasons)
        cross_row = dataclasses.replace(proposal, fact=other.fact)
        self.assertIs(verifier.verify_claim(cross_row, ctx, now=NOW).status, ClaimStatus.GAP)


class VerifierScopeStepTest(unittest.TestCase):
    def test_paper_byline_can_use_same_round_index_affiliation(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="赵明远", primary_unit="东川大学")
        opportunity = make_opp(entity, execution_unit="东川大学", project_ref=None)
        doi = "10.1234/polymer.1"
        url = f"https://doi.org/{doi}"
        quote = "署名：Ming-Yuan Zhao | 作者单位：East River University"
        document = make_doc(source_id="S03", url=url, title="Polymer properties", doc_type=DocType.PAPER,
                            access_level=AccessLevel.ABSTRACT, identifiers={"doi": doi})
        context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document},
                           texts={"D-1": quote})
        proposal = make_proposal(judgment_key="DIR-IDENTITY", dimension=Dimension.DIRECTION,
                                 fact_class="direction.identity", source_id="S03", quote=quote,
                                 fact="赵明远在这篇论文的署名单位为东川大学。", applicable_unit="东川大学",
                                 claim_scope="institution", proposed_anchor=None)
        item = ObservationItem("I-1", document.title, url=url, source_id="S03", doc_type=DocType.PAPER,
                               identifiers={"doi": doi, "author_affiliation_status": "matched",
                                            "matched_author_name": "Mingyuan Zhao", "matched_institution": "东川大学",
                                            "matched_institution_names": ["East River University"]})
        observation = ToolObservation("OBS-1", RUN_ID, opportunity.opportunity_id, "QT-1", "search_papers",
                                      items=(item,))
        self.assertEqual(verifier.verify_claim(proposal, context, now=NOW).reason_code, "R_UNIT_MISMATCH")
        matching = dataclasses.replace(context, current_observations=(observation,))
        decision = verifier.verify_claim(proposal, matching, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIsNone(decision.claim.validated_anchor)
        different_doi = dataclasses.replace(item, identifiers={**item.identifiers, "doi": "10.1234/polymer.2"})
        mismatch = dataclasses.replace(matching, current_observations=(
            dataclasses.replace(observation, items=(different_doi,)),))
        self.assertEqual(verifier.verify_claim(proposal, mismatch, now=NOW).reason_code, "R_UNIT_MISMATCH")

    def test_unit_mismatch(self):
        decision = verifier.verify_claim(
            make_proposal(applicable_unit="另一家无关公司"), make_ctx(), now=NOW
        )
        self.assertEqual(decision.reason_code, "R_UNIT_MISMATCH")

    def test_group_scope_blocked_for_non_qualification_fact(self):
        decision = verifier.verify_claim(
            make_proposal(claim_scope="group", applicable_unit="测试材料集团"), make_ctx(), now=NOW
        )
        self.assertEqual(decision.reason_code, "R_GROUP_SCOPE_NOT_ALLOWED")

    def test_group_scope_allowed_for_group_revenue_qualification(self):
        proposal = make_proposal(
            judgment_key="PUR-GROUP-REVENUE",
            dimension=Dimension.PURCHASING_POWER,
            fact_class="purchase.group_revenue",
            proposed_anchor=None,
            claim_scope="group",
            applicable_unit="测试材料集团",
        )
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertIsNone(decision.claim.validated_anchor)  # qualification only, not scored
        self.assertNotIn("R_GROUP_SCOPE_NOT_ALLOWED", decision.claim.reasons)

    def test_group_background_fact_registered_unscored(self):
        proposal = make_proposal(
            judgment_key="PUR-WEAK",
            dimension=Dimension.PURCHASING_POWER,
            fact_class="purchase.weak_signal",
            support=Support.BACKGROUND,
            proposed_anchor=None,
            claim_scope="group",
            applicable_unit="测试材料集团",
        )
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertIsNone(decision.claim.validated_anchor)
        self.assertIn("GROUP_BACKGROUND_UNSCORED", decision.claim.reasons)

    def test_unclear_scope_becomes_gap_not_score_evidence(self):
        decision = verifier.verify_claim(make_proposal(claim_scope="unknown"), make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.GAP)
        self.assertEqual(decision.reason_code, "R_REVIEW_REQUIRED")
        self.assertTrue(decision.needs_review)
        assert decision.claim is not None
        self.assertEqual(decision.claim.status, ClaimStatus.GAP)

    def test_candidate_opportunity_mismatch_is_parked_for_review(self):
        decision = verifier.verify_claim(
            make_proposal(candidate_opportunity_id="O-OTHER-0001"), make_ctx(), now=NOW
        )
        self.assertIs(decision.status, ClaimStatus.GAP)
        self.assertIn("CANDIDATE_OPPORTUNITY_MISMATCH", decision.reasons)


class VerifierTimeStepTest(unittest.TestCase):
    def test_undated_procurement_event_stays_as_background(self):
        doc = make_doc(publish_date=None)
        proposal = make_proposal(judgment_key="WIL-PROC-INTENT", fact_class="willingness.procurement_event",
                                 proposed_anchor=None)
        decision = verifier.verify_claim(proposal, make_ctx(documents={"D-1": doc}), now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIs(decision.claim.support, Support.BACKGROUND)
        self.assertIsNone(decision.claim.validated_anchor)
        self.assertIn(verifier.UNDATED_EVIDENCE, decision.claim.reasons)

    def test_undated_original_can_support_direction_and_trace_back_to_quote(self):
        from mca_harness.reporting.publish import check_original_evidence

        doc = make_doc(publish_date=None)
        ctx = make_ctx(documents={doc.document_id: doc})
        proposal = make_proposal(judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
                                 fact_class="direction.mention", proposed_anchor=1)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.claim.validated_anchor, 1)
        self.assertEqual(verifier.scoring_source_issue(decision.claim, doc, ctx.cutoff), "")
        issues, ids = check_original_evidence([decision.claim], ctx.documents, read_text=ctx.texts.__getitem__,
                                              min_quote=8, cutoff=ctx.cutoff)
        self.assertEqual(issues, [])
        self.assertEqual(ids, {decision.claim.claim_id})
        wrong_unit = dataclasses.replace(proposal, applicable_unit="另外一家公司")
        self.assertEqual(verifier.verify_claim(wrong_unit, ctx, now=NOW).reason_code, RC.R_UNIT_MISMATCH)

    def test_undated_gate_can_be_disabled_for_legacy_replay(self):
        raw = {**CFG.thresholds.raw, "time_windows": {**CFG.thresholds.raw["time_windows"],
                                                     "allow_undated_evidence": False}}
        config = dataclasses.replace(CFG, thresholds=dataclasses.replace(CFG.thresholds, raw=raw))
        ctx = make_ctx(documents={"D-1": make_doc(publish_date=None)}, config=config)
        self.assertEqual(verifier.verify_claim(make_proposal(), ctx, now=NOW).reason_code, RC.R_DATE_MISSING)

    def test_future_publish_date_after_cutoff(self):
        doc = make_doc(publish_date="2027-01-01")
        decision = verifier.verify_claim(make_proposal(), make_ctx(documents={"D-1": doc}), now=NOW)
        self.assertEqual(decision.reason_code, "R_DATE_AFTER_CUTOFF")

    def test_cutoff_day_is_inclusive(self):
        doc = make_doc(publish_date="2026-11-25")
        decision = verifier.verify_claim(make_proposal(), make_ctx(documents={"D-1": doc}), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)

    def test_36_month_window_boundary(self):
        ctx_ok = make_ctx(documents={"D-1": make_doc(publish_date="2023-11-25")})
        ctx_bad = make_ctx(documents={"D-1": make_doc(publish_date="2023-11-24")})
        proposal = make_proposal(
            judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
            fact_class="direction.mention", proposed_anchor=1,
        )
        self.assertIs(verifier.verify_claim(proposal, ctx_ok, now=NOW).status, ClaimStatus.ACCEPTED)
        self.assertEqual(
            verifier.verify_claim(proposal, ctx_bad, now=NOW).reason_code, "R_DATE_OUT_OF_WINDOW"
        )

    def test_project_fact_class_uses_60_month_window(self):
        proposal = make_proposal()  # willingness.owned_task is a project-type fact
        old_doc = make_doc(publish_date="2022-01-01")
        decision = verifier.verify_claim(proposal, make_ctx(documents={"D-1": old_doc}), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)

    def test_non_project_fact_class_rejects_40_month_old_evidence(self):
        proposal = make_proposal(
            judgment_key="DIR-MENTION",
            dimension=Dimension.DIRECTION,
            fact_class="direction.mention",
            proposed_anchor=1,
        )
        doc = make_doc(publish_date="2022-01-01")  # ~59 months before cutoff
        decision = verifier.verify_claim(proposal, make_ctx(documents={"D-1": doc}), now=NOW)
        self.assertEqual(decision.reason_code, "R_DATE_OUT_OF_WINDOW")

    def test_window_months_helper(self):
        self.assertEqual(verifier.window_months_for("willingness.owned_task", CFG), 60)
        self.assertEqual(verifier.window_months_for("direction.mention", CFG), 36)
        self.assertEqual(
            verifier.window_months_for("direction.mention", CFG, support=Support.BACKGROUND), 60
        )


class VerifierDeviceGateTest(unittest.TestCase):
    def integration_proposal(self, **overrides) -> ClaimProposal:
        base = dict(
            judgment_key="INT-BOTH-DOCS",
            dimension=Dimension.INTEGRATION,
            fact_class="integration.both_sides_docs",
            proposed_anchor=4,
            device_row="XRD5000",
            device_version="V-TEST.01",
        )
        base.update(overrides)
        return make_proposal(**base)

    def test_integration_four_requires_device_table(self):
        ctx = make_ctx(config=config_with_table(None))
        decision = verifier.verify_claim(self.integration_proposal(), ctx, now=NOW)
        self.assertEqual(decision.reason_code, "R_DEVICE_TABLE_REQUIRED")

    def test_integration_four_requires_matching_version(self):
        ctx = make_ctx(config=config_with_table(make_table()))
        decision = verifier.verify_claim(
            self.integration_proposal(device_version="V-OLD"), ctx, now=NOW
        )
        self.assertEqual(decision.reason_code, "R_DEVICE_TABLE_REQUIRED")

    def test_integration_four_requires_existing_row(self):
        ctx = make_ctx(config=config_with_table(make_table()))
        decision = verifier.verify_claim(
            self.integration_proposal(device_row="NOT-A-MODEL"), ctx, now=NOW
        )
        self.assertEqual(decision.reason_code, "R_DEVICE_ROW_MISSING")

    def test_integration_four_accepted_with_matching_row(self):
        ctx = make_ctx(config=config_with_table(make_table()))
        decision = verifier.verify_claim(self.integration_proposal(), ctx, now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertEqual(decision.claim.validated_anchor, 4)
        self.assertEqual(decision.claim.device_version, "V-TEST.01")
        self.assertEqual(decision.claim.device_row, "XRD5000")

    def test_integration_three_needs_no_device_table(self):
        ctx = make_ctx(config=config_with_table(None))
        proposal = make_proposal(
            judgment_key="INT-CUSTOMER-EVIDENCE",
            dimension=Dimension.INTEGRATION,
            fact_class="integration.customer_side_evidence",
            proposed_anchor=3,
        )
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertEqual(decision.claim.validated_anchor, 3)


class VerifierTaxonomyTest(unittest.TestCase):
    def test_unknown_judgment_key(self):
        decision = verifier.verify_claim(make_proposal(judgment_key="NOPE-KEY"), make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_KEY_UNKNOWN")

    def test_dimension_mismatch(self):
        decision = verifier.verify_claim(make_proposal(dimension=Dimension.PAIN), make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_DIM_MISMATCH")

    def test_fact_class_mismatch(self):
        decision = verifier.verify_claim(
            make_proposal(fact_class="pain.bottleneck_located"), make_ctx(), now=NOW
        )
        self.assertEqual(decision.reason_code, "R_FACT_CLASS_MISMATCH")

    def test_unregistered_fact_class(self):
        decision = verifier.verify_claim(
            make_proposal(fact_class="willingness.not_registered"), make_ctx(), now=NOW
        )
        self.assertEqual(decision.reason_code, "R_FACT_CLASS_MISMATCH")

    def test_rebuttal_accepts_zero_anchor(self):
        proposal = make_proposal(
            judgment_key="WIL-CANCELLED",
            fact_class="willingness.rebuttal_cancelled",
            support=Support.REBUTTAL,
            proposed_anchor=0,
        )
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertEqual(decision.claim.validated_anchor, 0)

    def test_support_claim_cannot_occupy_zero_anchor(self):
        proposal = make_proposal(
            judgment_key="WIL-CANCELLED",
            fact_class="willingness.rebuttal_cancelled",
            proposed_anchor=None,
        )
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_REBUTTAL_NEEDED")

    def test_rebuttal_rejected_for_positive_fact_class(self):
        proposal = make_proposal(support=Support.REBUTTAL, proposed_anchor=0)
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertEqual(decision.reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_window_event_key_accepted_unscored(self):
        proposal = make_proposal(
            judgment_key="WIL-PROC-INTENT",
            fact_class="willingness.procurement_event",
            proposed_anchor=0,
            support=Support.SUPPORT,
        )
        decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        assert decision.claim is not None
        self.assertIsNone(decision.claim.validated_anchor)
        self.assertIn("WINDOW_EVENT_ONLY", decision.claim.reasons)

    def test_all_window_event_keys_are_accept_able(self):
        for key in (
            "WIL-PROC-INTENT",
            "WIL-PROC-OPEN",
            "WIL-PROC-CLOSED-PENDING",
            "WIL-PROC-AWARDED",
            "WIL-PROC-TERMINATED",
            "WIL-PROC-ACCEPTED",
            "WIL-PROC-OPERATIONAL",
        ):
            with self.subTest(key=key):
                proposal = make_proposal(
                    judgment_key=key,
                    fact_class="willingness.procurement_event",
                    proposed_anchor=0,
                )
                decision = verifier.verify_claim(proposal, make_ctx(), now=NOW)
                self.assertIs(decision.status, ClaimStatus.ACCEPTED)
                assert decision.claim is not None
                self.assertIsNone(decision.claim.validated_anchor)

    def test_procurement_candidate_publicity_does_not_prove_final_award(self):
        quote = "项目 P-2026 评标工作结束，现将中标候选人公示"
        document = make_doc(title="项目 P-2026 中标候选人公示")
        ctx = make_ctx(documents={"D-1": document}, texts={"D-1": quote})
        for key, status in (("WIL-PROC-AWARDED", ClaimStatus.REJECTED),
                            ("WIL-PROC-CLOSED-PENDING", ClaimStatus.ACCEPTED)):
            with self.subTest(key=key):
                proposal = make_proposal(judgment_key=key, quote=quote,
                                         fact_class="willingness.procurement_event",
                                         proposed_anchor=0)
                self.assertIs(verifier.verify_claim(proposal, ctx, now=NOW).status, status)

    def test_annual_report_engineering_budget_is_not_unbound_group_purchasing_power(self):
        entity = make_entity()
        quote = "示例矿一期采矿工程预算总额人民币8.3亿元，工程正在建设。"
        doc = make_doc(doc_type=DocType.ANNUAL_REPORT)
        opp = make_opp(entity, execution_unit=entity.canonical_name, project_ref=None)
        proposal = make_proposal(judgment_key="PUR-AMOUNT-OWNER",
                                 dimension=Dimension.PURCHASING_POWER,
                                 fact_class="purchase.amount_or_owner", proposed_anchor=4,
                                 quote=quote, applicable_unit=entity.canonical_name)
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc},
                       texts={"D-1": quote})
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code,
                         "R_REVIEW_REQUIRED")
        willingness = make_proposal(quote=quote, applicable_unit=entity.canonical_name)
        self.assertEqual(verifier.verify_claim(willingness, ctx, now=NOW).reason_code,
                         "R_REVIEW_REQUIRED")
        unrelated = "产业大厦预算15.37亿元，累计投入占预算70.68%。"
        unbound = make_proposal(judgment_key="PUR-PROJECT-FUND",
                                dimension=Dimension.PURCHASING_POWER,
                                fact_class="purchase.project_fund_general", proposed_anchor=2,
                                quote=unrelated, fact=unrelated, applicable_unit=entity.canonical_name)
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc},
                       texts={"D-1": unrelated})
        self.assertIs(verifier.verify_claim(unbound, ctx, now=NOW).status, ClaimStatus.GAP)

    def test_procurement_notice_willingness_requires_matching_opportunity_project(self):
        entity = make_entity()
        for reference in (None, "示例(招)字2026120号", PROJECT_REF):
            with self.subTest(reference=reference):
                opportunity = make_opp(entity, project_ref=reference)
                ctx = make_ctx(entity=entity, opportunity=opportunity)
                expected = ClaimStatus.ACCEPTED if reference == PROJECT_REF else ClaimStatus.GAP
                for key in ("WIL-TASK", "WIL-TIMELINE"):
                    proposal = make_proposal(judgment_key=key, fact_class="")
                    decision = verifier.verify_claim(proposal, ctx, now=NOW)
                    self.assertIs(decision.status, expected)
                    self.assertEqual(decision.claim.quote, QUOTE)

    def test_project_news_mention_is_not_evidence_of_funds(self):
        document = make_doc(doc_type=DocType.NEWS)
        for quote, expected in (("中试工程为国家重点研发项目成果转化提供支持。", ClaimStatus.GAP),
                                ("中试工程项目设备经费预算150万元，资金已经落实。", ClaimStatus.ACCEPTED)):
            with self.subTest(quote=quote):
                context = make_ctx(documents={"D-1": document}, texts={"D-1": quote})
                proposal = make_proposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
                                         fact_class="purchase.project_fund_general", proposed_anchor=2,
                                         fact=quote, quote=quote)
                self.assertIs(verifier.verify_claim(proposal, context, now=NOW).status, expected)

    def test_site_operating_results_and_unbound_construction_funds_stay_as_gaps(self):
        entity = make_entity()
        site = make_opp(entity, opportunity_type="site_research", project_ref=None)
        cases = (
            (DocType.NEWS, "PAIN-PARTIAL-METRIC", Dimension.PAIN,
             "测试材料集团研发中心年度产量增长、试产成本降低29%。"),
            (DocType.ANNUAL_REPORT, "PUR-AMOUNT-OWNER", Dimension.PURCHASING_POWER,
             "测试材料集团研发中心扩建工程预算8亿元，研发仪器另行立项。"),
        )
        for doc_type, key, dimension, quote in cases:
            with self.subTest(key=key):
                proposal = make_proposal(judgment_key=key, dimension=dimension, fact_class="",
                                         proposed_anchor=None, quote=quote, fact=quote)
                ctx = make_ctx(entity=entity, opportunity=site, texts={"D-1": quote},
                               documents={"D-1": make_doc(doc_type=doc_type)})
                self.assertIs(verifier.verify_claim(proposal, ctx, now=NOW).status, ClaimStatus.GAP)

    def test_tender_candidate_price_stays_out_of_project_funding(self):
        quote = "第一中标候选人报价380万元，公示期内可提出异议。"
        ctx = make_ctx(documents={"D-1": make_doc(title="测试材料集团中标候选人公示")},
                       texts={"D-1": PROJECT_HEADER + quote})
        proposal = make_proposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
                                 fact="第一中标候选人报价380万元", fact_class="purchase.project_fund_general",
                                 proposed_anchor=2, quote=quote)
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code,
                         "R_REVIEW_REQUIRED")
        budget = "本项目预算人民币195万元（含税），资金为企业自筹。"
        ctx = make_ctx(texts={"D-1": PROJECT_HEADER + budget})
        proposal = make_proposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
                                 fact="本项目预算人民币195万元", fact_class="purchase.project_fund_general",
                                 proposed_anchor=2, quote=budget)
        self.assertIs(verifier.verify_claim(proposal, ctx, now=NOW).status, ClaimStatus.ACCEPTED)
        entity = make_entity()
        unbound = make_ctx(entity=entity, opportunity=make_opp(entity, project_ref=None),
                           texts={"D-1": PROJECT_HEADER + budget})
        self.assertIs(verifier.verify_claim(proposal, unbound, now=NOW).status, ClaimStatus.GAP)


class VerifierNewEvidenceSourcesTest(unittest.TestCase):
    def test_paper_acknowledgment_does_not_establish_purchasing_power(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="Test Researcher", primary_unit="Example University")
        opportunity = make_opp(entity, project_ref=None, opportunity_type="research_task")
        document = make_doc(source_id="S39", doc_type=DocType.PAPER, title="A test research paper")
        quote = "This work was financially supported by the National Science Foundation (grant No. 12345678)."
        context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document}, texts={"D-1": quote})
        proposal = make_proposal(judgment_key="PUR-PROJECT-FUND", dimension=Dimension.PURCHASING_POWER,
                                 fact_class="purchase.project_fund_general", fact="The paper acknowledges grant 12345678.",
                                 quote=quote, source_id="S39", applicable_unit=opportunity.execution_unit)
        decision = verifier.verify_claim(proposal, context, now=NOW)
        self.assertEqual(decision.status, ClaimStatus.GAP)
        self.assertEqual(decision.reason_code, "R_REVIEW_REQUIRED")
        self.assertIsNone(decision.claim.validated_anchor)

    def test_joint_paper_research_software_supports_only_low_automation_anchor(self):
        unit = "Example University"
        entity = make_entity(track=Track.ACADEMIC, canonical_name="Alex Chen", primary_unit=unit)
        opportunity = make_opp(entity, execution_unit=unit, project_ref=None, opportunity_type="research_task")
        document = make_doc(source_id="S39", doc_type=DocType.PAPER, title="An image analysis workflow")
        body = (
            "Authors: Alex Chen1, Jordan Wang1\nAffiliations:\n"
            "1Department of Materials Science, Example University.\n"
            "Abstract\nWe implemented a digital image analysis workflow for electron microscopy.\n"
            "Introduction\nThis paper evaluates analysis of recorded images.\n"
            "Author contributions\nA.C. provided scientific guidance. "
            "J.W. developed and implemented the entire framework, performed the computational experiments.\n"
            "Competing interests\nThe authors declare no competing interests."
        )
        context = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document}, texts={"D-1": body})
        weak, = [proposal for proposal in joint_paper_evidence(document, body, entity, opportunity, CFG)
                 if proposal.judgment_key == "AUT-MENTION"]
        accepted = verifier.verify_claim(weak, context, now=NOW)
        self.assertTrue(accepted.accepted)
        self.assertEqual(accepted.claim.validated_anchor, 1)
        self.assertIn("JOINT_PAPER_DIGITAL_WORKFLOW_WEAK", accepted.reasons)

        for key, dimension, fact_class in (
            ("AUT-PARTIAL", Dimension.AUTOMATION, "automation.partial"),
            ("AUT-IN-USE", Dimension.AUTOMATION, "automation.in_use"),
            ("INT-GENERIC", Dimension.INTEGRATION, "integration.generic"),
        ):
            with self.subTest(key=key):
                higher = dataclasses.replace(weak, judgment_key=key, dimension=dimension, fact_class=fact_class)
                self.assertEqual(verifier.verify_claim(higher, context, now=NOW).status, ClaimStatus.GAP)

        qualification = {k: v for k, v in CFG.thresholds.raw["qualification"].items()
                         if k != "bounded_joint_paper_digital_workflow"}
        thresholds = dataclasses.replace(CFG.thresholds, raw={**CFG.thresholds.raw, "qualification": qualification})
        disabled = dataclasses.replace(context, config=dataclasses.replace(CFG, thresholds=thresholds))
        self.assertEqual(verifier.verify_claim(weak, disabled, now=NOW).status, ClaimStatus.GAP)

        for forged in (dataclasses.replace(weak, additional_citations=weak.additional_citations[1:]),
                       dataclasses.replace(weak, fact="The target laboratory routinely operates the workflow")):
            self.assertEqual(verifier.verify_claim(forged, context, now=NOW).status, ClaimStatus.GAP)

        external_body = body.replace("Jordan Wang1", "Jordan Wang2").replace(
            "\nAbstract", "\n2Department of Materials Science, External University.\nAbstract")
        external = joint_paper_evidence(document, external_body, entity, opportunity, CFG)
        self.assertNotIn("AUT-MENTION", {proposal.judgment_key for proposal in external})

    def test_bid_equipment_list_is_background_and_cannot_support_use_or_interface(self):
        entity = make_entity()
        buyer = entity.primary_unit
        opp = make_opp(entity, buyer=buyer, opportunity_type="procurement_lot")
        supply = "设备供应：按技术规格提供压力变送器、自动分析器及气体检测报警器。"
        interface = "技术规格：标配4-20mA及HART输出，支持RS485/Modbus。"
        parent = make_doc("D-PARENT", source_id="S37")
        for role in ("tender_specification", "evaluation"):
            with self.subTest(role=role):
                ids = {"procurement_attachment": True, "parent_notice_id": parent.document_id,
                       "project_ref": PROJECT_REF, "buyer": buyer, "attachment_role": role}
                doc = make_doc(source_id="S37", identifiers=ids)
                parent.identifiers = {"procurement_attachments": [{"url": doc.url}]}
                ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": doc, "D-PARENT": parent},
                               texts={"D-1": supply + "\n" + interface})
                automatic = make_proposal(judgment_key="AUT-MENTION", dimension=Dimension.AUTOMATION,
                    fact_class="automation.mention", quote=supply, fact="采购文件列有自动分析器", source_id="S37")
                integration = make_proposal(judgment_key="INT-GENERIC", dimension=Dimension.INTEGRATION,
                    fact_class="integration.generic", quote=supply, fact="设备提供 HART 和 Modbus 接口", source_id="S37")
                direct_reference = dataclasses.replace(integration, quote=interface)
                for attempt in (automatic, integration, direct_reference):
                    self.assertEqual(verifier.verify_claim(attempt, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
                background = dataclasses.replace(direct_reference, support=Support.BACKGROUND,
                    fact="采购规格列有HART和Modbus接口。")
                decision = verifier.verify_claim(background, ctx, now=NOW)
                self.assertTrue(decision.accepted)
                self.assertIsNone(decision.claim.validated_anchor)

    def test_actual_equipment_use_requires_positive_record(self):
        spec = "设备运行前，投标人须提供拟安装仪器的调试记录。"
        observed = "现场台账记录，压力变送器已正式投运并连续运行120小时。"
        ctx = make_ctx(documents={"D-1": make_doc(doc_type=DocType.FACILITY_NOTICE)},
                       texts={"D-1": spec + "\n" + observed})
        proposal = make_proposal(judgment_key="AUT-IN-USE", dimension=Dimension.AUTOMATION,
                                 fact_class="automation.in_use", quote=spec, fact="压力变送器已经投入运行。")
        self.assertEqual(verifier.verify_claim(proposal, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")
        self.assertTrue(verifier.verify_claim(dataclasses.replace(proposal, quote=observed), ctx, now=NOW).accepted)

    def test_current_inventory_registration_stays_unscored_and_has_no_backdating(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="测试学者", primary_unit="测试大学")
        document = make_doc(source_id="S08", doc_type=DocType.FACILITY_NOTICE, publish_date=None,
                            fetched_at="2026-11-24T18:30:00Z",
                            identifiers={"facility_scope": "shared_inventory", "catalog_institution": "测试大学",
                                         "facility_name": "高精度磁致伸缩测量系统"})
        text = "设备名称：高精度磁致伸缩测量系统\n型号：XJ-102"
        ctx = make_ctx(entity=entity, documents={document.document_id: document}, texts={document.document_id: text})
        (proposal,) = verifier.shared_inventory_facts(document, text, entity)
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(decision.accepted)
        self.assertIsNone(decision.claim.validated_anchor)
        self.assertIn("2026-11-25", decision.claim.fact)
        self.assertIsNone(document.publish_date)
        forbidden = dataclasses.replace(proposal, support=Support.SUPPORT)
        self.assertEqual(verifier.verify_claim(forbidden, ctx, now=NOW).reason_code, "R_REVIEW_REQUIRED")
        self.assertEqual(verifier.verify_claim(proposal, dataclasses.replace(ctx, cutoff=dt.date(2026, 11, 24)),
                                              now=NOW).reason_code, RC.R_DATE_AFTER_CUTOFF)
        undated = dataclasses.replace(document, fetched_at=None)
        registration = dataclasses.replace(proposal, fact="测试大学共享目录登记有高精度磁致伸缩测量系统。")
        without_date = verifier.verify_claim(registration, dataclasses.replace(ctx, documents={"D-1": undated}), now=NOW)
        self.assertTrue(without_date.accepted)
        self.assertIsNone(without_date.claim.validated_anchor)
        self.assertIn(verifier.UNDATED_EVIDENCE, without_date.claim.reasons)
        self.assertFalse(verifier.shared_inventory_facts(document, text,
                         dataclasses.replace(entity, primary_unit="其他大学")))

    def test_laboratory_rules_and_unattributed_metrics_cannot_score(self):
        entity = make_entity(track=Track.ACADEMIC, canonical_name="测试学者", primary_unit="测试大学")
        document = make_doc(source_id="S40", doc_type=DocType.FACILITY_NOTICE, title="测试大学实验中心运行资料")
        procedure = "测试学者课题组在送样前请至少提前3天预约，并填写样品信息。"
        other = "测试大学实验中心按运行记录统计，仪器实际等待时间为5.2天。"
        observed = "运行记录显示，测试学者课题组十月送检实际等待时间中位数为4.1天。"
        ctx = make_ctx(entity=entity, documents={"D-1": document},
                       texts={"D-1": "\n".join((procedure, other, observed))})
        proposal = make_proposal(judgment_key="PAIN-PARTIAL-METRIC", dimension=Dimension.PAIN,
                                 fact_class="pain.partial_metric", applicable_unit="测试大学", proposed_anchor=2,
                                 source_id="S40", quote=procedure)
        for quote, expected in ((procedure, "R_ANCHOR_UNSUPPORTED"), (other, "R_REVIEW_REQUIRED"),
                                (observed, "OK_ACCEPTED")):
            with self.subTest(quote=quote):
                picked = dataclasses.replace(proposal, quote=quote, fact=quote)
                self.assertEqual(verifier.verify_claim(picked, ctx, now=NOW).reason_code, expected)
        background = dataclasses.replace(proposal, support=Support.BACKGROUND, quote=other, fact=other)
        self.assertIsNone(verifier.verify_claim(background, ctx, now=NOW).claim.validated_anchor)

    def test_attachment_limit_stays_background_and_window_and_usage_need_other_evidence(self):
        entity = make_entity()
        buyer = entity.primary_unit
        opp = make_opp(entity, buyer=buyer, opportunity_type="procurement_lot", window_status=WindowStatus.AWARDED)
        ceiling = "最高投标限价:人民币425.9970万元"
        equipment = "本包要求交付高精度样品测量设备及配套控制器。"
        body = f"采购技术文件\n5.{ceiling}\n{equipment}"
        attachment = make_doc(source_id="S37", locator_kind="page", identifiers={
            "procurement_attachment": True, "parent_notice_id": "D-PARENT", "project_ref": PROJECT_REF,
            "buyer": buyer, "attachment_role": "tender_specification", "pdf_page_ranges": [(0, len(body))],
        })
        parent = make_doc("D-PARENT", source_id="S37", identifiers={"procurement_attachments": [{"url": attachment.url}]})
        ctx = make_ctx(entity=entity, opportunity=opp, documents={"D-1": attachment, "D-PARENT": parent},
                       texts={"D-1": body})
        (proposal,) = verifier.procurement_attachment_facts(attachment, body, opp)
        self.assertEqual(proposal.locator, "PDF 第 1 页")
        self.assertEqual(proposal.quote, ceiling)
        accepted = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertTrue(accepted.accepted)
        self.assertIsNone(accepted.claim.validated_anchor)
        for wrong in (dataclasses.replace(opp, buyer="其他单位"),
                      dataclasses.replace(opp, project_ref="另一个包号"),
                      dataclasses.replace(opp, opportunity_type="site_research")):
            self.assertEqual(verifier.verify_claim(proposal, dataclasses.replace(ctx, opportunity=wrong),
                                                   now=NOW).reason_code, "R_REVIEW_REQUIRED")
        self.assertEqual(verifier.verify_claim(dataclasses.replace(proposal, support=Support.SUPPORT), ctx,
                                               now=NOW).reason_code, "R_REVIEW_REQUIRED")
        for key, dimension, fact_class in (("WIL-PROC-AWARDED", Dimension.WILLINGNESS, "willingness.procurement_event"),
                                           ("AUT-IN-USE", Dimension.AUTOMATION, "automation.in_use")):
            attempted = make_proposal(judgment_key=key, dimension=dimension, fact_class=fact_class,
                                      source_id="S37", quote=equipment, locator="PDF 第 1 页")
            self.assertEqual(verifier.verify_claim(attempted, ctx, now=NOW).reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_specification_attachment_extracts_at_most_two_original_unscored_device_lines(self):
        entity = make_entity()
        opportunity = make_opp(entity, buyer=entity.primary_unit, opportunity_type="procurement_lot")
        supply = "2、设备供应:提供满足技术规格要求的全新仪器仪表含自动分析器,压力变送器,热式气体质量流量计等"
        table = "1 | 高精度压力变送器 | 量程：0–1 MPa | 2台"
        general = "1、性能参数:量程、精度、重复性等指标须严格满足招标文件中的施工图要求。"
        body = f"招标文件\n{supply}。\n{supply}。\n设备清单\n{table}\n{general}"
        ids = {"procurement_attachment": True, "parent_notice_id": "D-PARENT", "project_ref": PROJECT_REF,
               "buyer": entity.primary_unit, "attachment_role": "tender_specification"}
        document = make_doc(source_id="S37", identifiers=ids)
        parent = make_doc("D-PARENT", source_id="S37", identifiers={"procurement_attachments": [{"url": document.url}]})
        ctx = make_ctx(entity=entity, opportunity=opportunity, documents={"D-1": document, "D-PARENT": parent},
                       texts={"D-1": body})
        proposals = verifier.procurement_attachment_facts(document, body, opportunity)
        self.assertEqual({proposal.quote for proposal in proposals}, {supply, table})
        for proposal in proposals:
            self.assertEqual(proposal.judgment_key, "AUT-MENTION")
            self.assertEqual(proposal.support, Support.BACKGROUND)
            decision = verifier.verify_claim(proposal, ctx, now=NOW)
            self.assertTrue(decision.accepted)
            self.assertIsNone(decision.claim.validated_anchor)
        unknown_role = dataclasses.replace(document, title="评标公告", identifiers={**ids, "attachment_role": "evaluation"})
        self.assertEqual(verifier.procurement_attachment_facts(unknown_role, supply, opportunity), [])
        self.assertEqual(len(verifier.procurement_attachment_facts(unknown_role, f"设备清单\n{table}", opportunity)), 1)


class VerifierBatchAndConflictTest(unittest.TestCase):
    def test_verify_batch_keeps_order(self):
        ctx = make_ctx()
        batch = [
            make_proposal(),
            make_proposal(document_id="D-MISSING"),
            make_proposal(judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
                          fact_class="direction.mention", proposed_anchor=1),
        ]
        decisions = verifier.verify_batch(batch, ctx, now=NOW)
        self.assertEqual(len(decisions), 3)
        self.assertIs(decisions[0].status, ClaimStatus.ACCEPTED)
        self.assertEqual(decisions[1].reason_code, "R_DOC_MISSING")
        self.assertIs(decisions[2].status, ClaimStatus.ACCEPTED)

    def _accepted_claim(self, claim_id: str, support: Support) -> Claim:
        return Claim(
            claim_id=claim_id,
            run_id=RUN_ID,
            opportunity_id="O-IND-00001-01",
            entity_id="E-IND-00001",
            judgment_key="PUR-GROUP-REVENUE",
            dimension=Dimension.PURCHASING_POWER,
            fact="营收事实",
            quote=QUOTE,
            locator="p1",
            document_id="D-1",
            support=support,
            validated_anchor=0 if support is Support.REBUTTAL else None,
            status=ClaimStatus.ACCEPTED,
        )

    def test_detect_conflicts_flags_support_and_rebuttal(self):
        claims = [
            self._accepted_claim("C-1", Support.SUPPORT),
            self._accepted_claim("C-2", Support.REBUTTAL),
        ]
        conflicts = verifier.detect_conflicts(
            "O-IND-00001-01", claims, {}, run_id=RUN_ID, now=NOW
        )
        self.assertEqual(len(conflicts), 1)
        conflict = conflicts[0]
        self.assertEqual(conflict.judgment_key, "PUR-GROUP-REVENUE")
        self.assertEqual(set(conflict.claim_ids), {"C-1", "C-2"})
        self.assertEqual(conflict.status, "open")
        self.assertEqual(conflict.created_at, NOW)
        for claim in claims:
            self.assertIs(claim.status, ClaimStatus.CONFLICT)
            self.assertIn("R_CONFLICT", claim.reasons)

    def test_detect_conflicts_ignores_single_direction(self):
        claims = [self._accepted_claim("C-1", Support.SUPPORT)]
        self.assertEqual(
            verifier.detect_conflicts("O-1", claims, {}, run_id=RUN_ID), []
        )

    def test_detect_conflicts_ignores_rejected_claims(self):
        claims = [
            self._accepted_claim("C-1", Support.SUPPORT),
            self._accepted_claim("C-2", Support.REBUTTAL),
        ]
        claims[1].status = ClaimStatus.REJECTED
        self.assertEqual(verifier.detect_conflicts("O-1", claims, {}, run_id=RUN_ID), [])

    def test_conflict_id_is_stable(self):
        claims = [
            self._accepted_claim("C-1", Support.SUPPORT),
            self._accepted_claim("C-2", Support.REBUTTAL),
        ]
        first = verifier.detect_conflicts("O-1", claims, {}, run_id=RUN_ID)
        again = [
            self._accepted_claim("C-1", Support.SUPPORT),
            self._accepted_claim("C-2", Support.REBUTTAL),
        ]
        second = verifier.detect_conflicts("O-1", again, {}, run_id=RUN_ID)
        self.assertEqual(first[0].conflict_id, second[0].conflict_id)


class QualificationTest(unittest.TestCase):
    def test_academic_identity_verified_passes(self):
        entity = make_entity(track=Track.ACADEMIC, identity_status="verified",
                             primary_unit="北京大学", group_name=None)
        opp = make_opp(entity, track=Track.ACADEMIC)
        result = verifier.qualification(opp, entity, [], CFG)
        self.assertEqual(result["status"], "pass")

    def test_academic_identity_via_claim(self):
        entity = make_entity(track=Track.ACADEMIC, identity_status="pending",
                             primary_unit="北京大学", group_name=None)
        opp = make_opp(entity, track=Track.ACADEMIC)
        claim = Claim(
            claim_id="C-1", run_id=RUN_ID, opportunity_id=opp.opportunity_id,
            entity_id=entity.entity_id, judgment_key="DIR-IDENTITY",
            dimension=Dimension.DIRECTION, fact="身份", quote=QUOTE, locator="p1",
            document_id="D-1", fact_class="direction.identity", status=ClaimStatus.ACCEPTED,
        )
        result = verifier.qualification(opp, entity, [claim], CFG)
        self.assertEqual(result["status"], "pass")

    def test_academic_identity_pending_without_evidence(self):
        # name + unit from the accepted roster is enough to disambiguate identity
        entity = make_entity(track=Track.ACADEMIC, identity_status="pending",
                             primary_unit="北京大学", group_name=None)
        opp = make_opp(entity, track=Track.ACADEMIC)
        result = verifier.qualification(opp, entity, [], CFG)
        self.assertEqual(result["status"], "pass")
        self.assertIn("IDENTITY_INPUT_DISAMBIGUATED", result["reasons"])
        # without a unit the row stays unidentifiable
        bare = make_entity(track=Track.ACADEMIC, identity_status="pending",
                           primary_unit="", group_name=None)
        self.assertEqual(verifier.qualification(make_opp(bare, track=Track.ACADEMIC), bare, [], CFG)["status"],
                         "pending")

    def test_industry_revenue_pass_from_attrs(self):
        entity = make_entity(
            attrs={"revenue_cny_100m": 12.5, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "合并"}
        )
        opp = make_opp(entity)
        self.assertEqual(verifier.qualification(opp, entity, [], CFG)["status"], "pass")

    def test_industry_revenue_fail_below_threshold(self):
        entity = make_entity(
            attrs={"revenue_cny_100m": 3.2, "revenue_currency": "CNY",
                   "fiscal_year": "2025", "revenue_scope": "单体"}
        )
        opp = make_opp(entity)
        result = verifier.qualification(opp, entity, [], CFG)
        self.assertEqual(result["status"], "fail")
        self.assertIn("REVENUE_BELOW_MIN", result["reasons"])

    def test_industry_revenue_pending_when_missing(self):
        entity = make_entity(attrs={})
        opp = make_opp(entity)
        result = verifier.qualification(opp, entity, [], CFG)
        self.assertEqual(result["status"], "pending")
        self.assertIn("REVENUE_MISSING", result["reasons"])

    def test_industry_revenue_from_group_revenue_claim(self):
        entity = make_entity(attrs={})
        opp = make_opp(entity)
        claim = Claim(
            claim_id="C-1", run_id=RUN_ID, opportunity_id=opp.opportunity_id,
            entity_id=entity.entity_id, judgment_key="PUR-GROUP-REVENUE",
            dimension=Dimension.PURCHASING_POWER,
            fact="2025年集团合并营业收入 12.5 亿元人民币", quote=QUOTE, locator="p1",
            document_id="D-1", fact_class="purchase.group_revenue",
            status=ClaimStatus.ACCEPTED,
        )
        result = verifier.qualification(opp, entity, [claim], CFG)
        self.assertEqual(result["status"], "pass")
        self.assertAlmostEqual(result["revenue"]["cny_100m"], 12.5)

    def test_industry_track_mismatch_fails(self):
        entity = make_entity(track=Track.ACADEMIC)
        opp = make_opp(entity, track=Track.INDUSTRY)
        result = verifier.qualification(opp, entity, [], CFG)
        self.assertEqual(result["status"], "fail")
        self.assertIn("TRACK_MISMATCH", result["reasons"])


if __name__ == "__main__":
    unittest.main()
