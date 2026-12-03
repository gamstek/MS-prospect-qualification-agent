"""Tests for source independence and confidence rules (CONTRACTS §5.1/§5.3)."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import config as config_mod
from mca_harness.decision import confidence as confidence_mod
from mca_harness.domain import (
    AccessLevel,
    Claim,
    ClaimStatus,
    Confidence,
    Dimension,
    DimensionScore,
    DocType,
    DocumentVersion,
    Support,
)
from mca_harness.evidence import independence

CFG = config_mod.load_config(ROOT / "config")
RUN_ID = "R-CONF"
OPP_ID = "O-1"
QUOTE = "计划在2026年完成高通量XRD表征平台建设"


def make_doc(document_id: str = "D-1", **overrides) -> DocumentVersion:
    base = dict(
        document_id=document_id,
        run_id=RUN_ID,
        source_id="S17",
        url=f"https://example.org/{document_id}",
        publisher="测试材料集团",
        title=f"公开记录 {document_id}",
        doc_type=DocType.PROCUREMENT_NOTICE,
        source_family=f"family:{document_id}",
        publish_date="2025-06-01",
        access_level=AccessLevel.FULL_TEXT,
        content_fingerprint=f"fp-{document_id}",
    )
    base.update(overrides)
    return DocumentVersion(**base)


def make_claim(claim_id: str = "C-1", document_id: str = "D-1", **overrides) -> Claim:
    base = dict(
        claim_id=claim_id,
        run_id=RUN_ID,
        opportunity_id=OPP_ID,
        entity_id="E-1",
        judgment_key="K-TEST",
        dimension=Dimension.WILLINGNESS,
        fact="事实",
        quote=QUOTE,
        locator="p1",
        document_id=document_id,
        support=Support.SUPPORT,
        validated_anchor=3,
        status=ClaimStatus.ACCEPTED,
    )
    base.update(overrides)
    return Claim(**base)


def dim_score(confidence: Confidence | None, anchor: int | None = 3) -> DimensionScore:
    return DimensionScore(Dimension.DIRECTION, anchor, (), (), confidence, ())


class ClaimConfidenceTest(unittest.TestCase):
    def test_full_text_single_claim_is_medium(self):
        claim = make_claim()
        conf = confidence_mod.claim_confidence(claim, {"D-1": make_doc()}, CFG)
        self.assertEqual(conf, Confidence.MEDIUM)

    def test_manual_transcription_capped_at_medium(self):
        claim = make_claim()
        doc = make_doc(access_level=AccessLevel.MANUAL_TRANSCRIPTION)
        self.assertEqual(
            confidence_mod.claim_confidence(claim, {"D-1": doc}, CFG), Confidence.MEDIUM
        )

    def test_abstract_single_claim_is_low(self):
        claim = make_claim()
        doc = make_doc(access_level=AccessLevel.ABSTRACT)
        self.assertEqual(
            confidence_mod.claim_confidence(claim, {"D-1": doc}, CFG), Confidence.LOW
        )

    def test_index_and_metadata_are_low(self):
        claim = make_claim()
        for access in (AccessLevel.INDEX, AccessLevel.METADATA):
            with self.subTest(access=access):
                doc = make_doc(access_level=access)
                self.assertEqual(
                    confidence_mod.claim_confidence(claim, {"D-1": doc}, CFG), Confidence.LOW
                )

    def test_conflict_claim_is_low(self):
        claim = make_claim(status=ClaimStatus.CONFLICT)
        self.assertEqual(
            confidence_mod.claim_confidence(claim, {"D-1": make_doc()}, CFG), Confidence.LOW
        )

    def test_missing_document_is_low(self):
        self.assertEqual(
            confidence_mod.claim_confidence(make_claim(), {}, CFG), Confidence.LOW
        )

    def test_claim_confidence_is_restored_from_verifier_module(self):
        from mca_harness.evidence import verifier

        self.assertIs(verifier.claim_confidence, confidence_mod.claim_confidence)


class IndependenceTest(unittest.TestCase):
    def test_source_family_key_prefers_declared_family(self):
        doc = make_doc(source_family="btbu:facility-center:xrd")
        self.assertEqual(independence.source_family_key(doc), "family:btbu:facility-center:xrd")

    def test_source_family_key_falls_back_to_source_and_host(self):
        doc = make_doc(source_family="", url="https://www.btbu.edu.cn/a")
        self.assertEqual(independence.source_family_key(doc), "source:S17:btbu.edu.cn")

    def test_same_event_same_fingerprint(self):
        a = make_doc("D-1", source_family="f1", content_fingerprint="same", title="甲" * 10)
        b = make_doc("D-2", source_family="f2", content_fingerprint="same", title="乙" * 10)
        self.assertTrue(independence.same_event(a, b))

    def test_same_event_title_plus_publisher_mirror(self):
        a = make_doc("D-1", source_family="f1", title="研发中心XRD采购意向公告", publisher="同一单位")
        b = make_doc("D-2", source_family="f2", title="研发中心 XRD 采购意向公告", publisher="同一单位")
        self.assertTrue(independence.same_event(a, b))

    def test_same_event_version_chain(self):
        a = make_doc("D-1", title="论文甲", source_family="f1", related_document_ids=("D-2",))
        b = make_doc("D-2", title="论文乙", source_family="f2")
        self.assertTrue(independence.same_event(a, b))

    def test_unrelated_documents_are_independent(self):
        a = make_doc("D-1", source_family="f1", title="北京工商大学XRD试运行通知")
        b = make_doc("D-2", source_family="f2", title="清华大学电镜采购结果", publisher="清华大学")
        self.assertFalse(independence.same_event(a, b))

    def test_independent_count_two_families(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertEqual(independence.independent_source_count(claims, documents), 2)

    def test_independent_count_same_family_is_one(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {
            "D-1": make_doc("D-1", source_family="mirror:same"),
            "D-2": make_doc("D-2", source_family="mirror:same"),
        }
        self.assertEqual(independence.independent_source_count(claims, documents), 1)

    def test_same_paper_two_index_records_do_not_add_independence(self):
        documents = {
            "D-1": make_doc(
                "D-1", title="High-throughput materials screening", publisher="OpenAlex",
                access_level=AccessLevel.INDEX, source_family="f1",
            ),
            "D-2": make_doc(
                "D-2", title="High-throughput materials screening", publisher="Crossref",
                access_level=AccessLevel.INDEX, source_family="f2",
            ),
        }
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        self.assertEqual(independence.independent_source_count(claims, documents), 1)
        self.assertNotEqual(
            independence.source_family_key(documents["D-1"]),
            independence.source_family_key(documents["D-2"]),
        )

    def test_manual_transcription_does_not_count_toward_two_sources(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {
            "D-1": make_doc("D-1"),
            "D-2": make_doc("D-2", access_level=AccessLevel.MANUAL_TRANSCRIPTION),
        }
        self.assertEqual(independence.independent_source_count(claims, documents), 1)
        self.assertFalse(independence.manual_transcription_only(claims, documents))
        only_manual = [make_claim("C-3", "D-2")]
        self.assertTrue(independence.manual_transcription_only(only_manual, documents))
        self.assertEqual(independence.independent_source_count(only_manual, documents), 0)

    def test_rejected_claims_are_ignored(self):
        claims = [
            make_claim("C-1", "D-1"),
            make_claim("C-2", "D-2", status=ClaimStatus.REJECTED),
        ]
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertEqual(independence.independent_source_count(claims, documents), 1)

    def test_distinct_source_families(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertEqual(independence.distinct_source_families(claims, documents), 2)

    def test_share_same_source(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        mirrored = {
            "D-1": make_doc("D-1", source_family="f"),
            "D-2": make_doc("D-2", source_family="f"),
        }
        independent = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertTrue(independence.share_same_source(claims, mirrored))
        self.assertFalse(independence.share_same_source(claims, independent))


class DimensionConfidenceTest(unittest.TestCase):
    def test_two_independent_families_are_high(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.HIGH
        )

    def test_same_family_mirror_is_medium(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {
            "D-1": make_doc("D-1", source_family="mirror:same"),
            "D-2": make_doc("D-2", source_family="mirror:same"),
        }
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.MEDIUM
        )

    def test_independent_sources_must_support_the_same_judgment_and_unit(self):
        first = make_claim("C-1", "D-1", applicable_unit="研发中心 A")
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        for second in (
            make_claim("C-2", "D-2", judgment_key="WIL-OTHER", applicable_unit="研发中心 A"),
            make_claim("C-2", "D-2", applicable_unit="研发中心 B"),
            make_claim("C-2", "D-2", applicable_unit="研发中心 A", support=Support.REBUTTAL),
        ):
            with self.subTest(second=second):
                self.assertIs(confidence_mod.dimension_confidence(
                    [first, second], documents, CFG, cutoff="2026-11-25",
                ), Confidence.MEDIUM)

    def test_confidence_uses_the_frozen_cutoff_including_the_boundary_day(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {
            "D-1": make_doc("D-1", publish_date="2022-10-01"),
            "D-2": make_doc("D-2", publish_date="2022-11-01"),
        }
        self.assertIs(confidence_mod.dimension_confidence(
            claims, documents, CFG, cutoff="2026-11-25",
        ), Confidence.MEDIUM)
        documents["D-1"].publish_date = "2023-11-25"
        documents["D-2"].publish_date = "2025-01-01"
        self.assertIs(confidence_mod.dimension_confidence(
            claims, documents, CFG, cutoff="2026-11-25",
        ), Confidence.HIGH)

    def test_two_index_records_of_one_paper_is_medium(self):
        documents = {
            "D-1": make_doc("D-1", title="High-throughput materials screening",
                            publisher="OpenAlex", access_level=AccessLevel.INDEX),
            "D-2": make_doc("D-2", title="High-throughput materials screening",
                            publisher="Crossref", access_level=AccessLevel.INDEX),
        }
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        self.assertEqual(independence.independent_source_count(claims, documents), 1)
        self.assertNotEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.HIGH
        )

    def test_manual_transcription_only_is_medium(self):
        claims = [make_claim("C-1", "D-1")]
        documents = {"D-1": make_doc("D-1", access_level=AccessLevel.MANUAL_TRANSCRIPTION)}
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.MEDIUM
        )

    def test_single_abstract_is_low(self):
        claims = [make_claim("C-1", "D-1")]
        documents = {"D-1": make_doc("D-1", access_level=AccessLevel.ABSTRACT)}
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.LOW
        )

    def test_stale_second_source_caps_at_medium(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {
            "D-1": make_doc("D-1", publish_date="2019-01-01"),
            "D-2": make_doc("D-2", publish_date="2026-01-01"),
        }
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG), Confidence.MEDIUM
        )

    def test_empty_claims_return_none(self):
        self.assertIsNone(confidence_mod.dimension_confidence([], {}, CFG))

    def test_conflict_flag_forces_low(self):
        claims = [make_claim("C-1", "D-1"), make_claim("C-2", "D-2")]
        documents = {"D-1": make_doc("D-1"), "D-2": make_doc("D-2")}
        self.assertEqual(
            confidence_mod.dimension_confidence(claims, documents, CFG, conflict=True),
            Confidence.LOW,
        )


class OpportunityConfidenceTest(unittest.TestCase):
    def test_min_of_evaluated_dimensions(self):
        dims = {
            "direction": dim_score(Confidence.HIGH),
            "pain": dim_score(Confidence.MEDIUM),
        }
        self.assertEqual(
            confidence_mod.opportunity_confidence(dims), Confidence.MEDIUM
        )

    def test_missing_dimension_caps_at_medium(self):
        dims = {"direction": dim_score(Confidence.HIGH)}
        self.assertEqual(
            confidence_mod.opportunity_confidence(dims, missing=True), Confidence.MEDIUM
        )

    def test_conflict_forces_low(self):
        dims = {"direction": dim_score(Confidence.HIGH)}
        self.assertEqual(
            confidence_mod.opportunity_confidence(dims, conflict=True), Confidence.LOW
        )

    def test_ban_forces_low(self):
        dims = {"direction": dim_score(Confidence.HIGH)}
        self.assertEqual(
            confidence_mod.opportunity_confidence(dims, banned=True), Confidence.LOW
        )

    def test_none_when_no_dimension_evaluated(self):
        dims = {"direction": dim_score(None, anchor=None)}
        self.assertIsNone(confidence_mod.opportunity_confidence(dims))

    def test_helpers(self):
        self.assertEqual(confidence_mod.min_confidence([Confidence.LOW, Confidence.HIGH]), Confidence.LOW)
        self.assertEqual(
            confidence_mod.cap_confidence(Confidence.HIGH, Confidence.MEDIUM), Confidence.MEDIUM
        )
        self.assertEqual(confidence_mod.confidence_rank("high"), 3)
        self.assertIsNone(confidence_mod.coerce_confidence("nope"))


if __name__ == "__main__":
    unittest.main()
