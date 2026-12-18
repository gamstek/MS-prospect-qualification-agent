"""Industry follow-up hits must come from the same verifiable disclosure and search."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock, patch

from mca_harness import domain as d
from mca_harness.errors import StoreError
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase

_NAME = "示例试验材料股份有限公司"
_URL = "https://static.cninfo.com.cn/finalpage/2026-06-10/1234567890.PDF"


class IndustryReadBindingTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.ent, self.opp = self.add_entity(track=d.Track.INDUSTRY, name=_NAME, unit=_NAME)
        self.transport = Mock(side_effect=AssertionError("unexpected original read"))
        reader = DocumentReader(self.config.policy, transport=self.transport)
        self.registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {"reader": DocumentReaderConnector(reader)},
        )
        doc = self.add_document(
            text=f"{_NAME}2025年年度报告\n公司代码:600123",
            source_id="S11",
            doc_type=d.DocType.ANNUAL_REPORT,
            url="https://static.cninfo.com.cn/finalpage/2026-03-21/1234567888.PDF",
            publish_date="2026-03-21",
        )
        self.original = doc.document_id
        self.ledger.record_observation(
            d.ToolObservation(
                "origin",
                self.run.run_id,
                self.opp.opportunity_id,
                "report",
                "read_document",
                document_ids=(self.original,),
            )
        )

    def candidate(
        self, source: str = "S29", *, status: d.ObsStatus = d.ObsStatus.OK
    ) -> d.QueryTask:
        """Record one controlled search and return its proposed read."""
        proof = {
            "kind": "industry_original",
            "stage": "investment_archive" if source == "S29" else "investment_filing",
            "identifier": _NAME,
            "origin_document_id": self.original,
        }
        key = "search-" + source
        query = d.QueryTask(
            key,
            self.run.run_id,
            self.opp.opportunity_id,
            "Q27",
            "募投项目",
            "search_records",
            sources=(source,),
            params={"evidence_followup": proof},
            idempotency_key=key,
        )
        self.ledger.add_task(query)
        self.ledger.record_observation(
            d.ToolObservation(
                "obs-" + key,
                query.run_id,
                query.opportunity_id,
                key,
                query.tool,
                status=status,
                items=(d.ObservationItem("hit", "募投项目公告", _URL, source_id=source),),
            )
        )
        return replace(
            query,
            task_id="read-" + source,
            card_id="READ",
            tool="read_document",
            params={
                "url": _URL,
                "source_id": source,
                "search_task_id": key,
                "evidence_followup_search_task_id": key,
            },
            idempotency_key="read-" + source,
        )

    def denied(self, read: d.QueryTask) -> None:
        """Reject incorrect bindings before requesting an original."""
        result = self.registry.execute(read, self.opp, self.ent, now=NOW)
        self.transport.assert_not_called()
        self.assertEqual(result.observation.stop_reason, d.RC.P_DEPENDENCY_UNMET)
        self.assertEqual(result.observation.request_count, 0)

    def test_same_issuer_hits_are_valid_on_each_registered_route(self) -> None:
        for source in ("S29", "S11"):
            task = self.candidate(source)
            self.assertTrue(self.registry._industry_read(task, self.opp, self.ent, source, _URL))

    def test_replaced_url_is_not_a_candidate(self) -> None:
        task = self.candidate()
        self.denied(replace(task, params={**task.params, "url": _URL + "?other=1"}))

    def test_another_source_cannot_claim_an_identical_url(self) -> None:
        task = self.candidate("S11")
        self.denied(replace(task, sources=("S29",), params={**task.params, "source_id": "S29"}))

    def test_origin_is_rechecked_before_opening(self) -> None:
        task = self.candidate()
        with patch.object(self.ledger, "get_verified_document_text", side_effect=StoreError("bad")):
            self.denied(task)

    def test_a_different_opportunity_cannot_reuse_the_hit(self) -> None:
        task = self.candidate()
        self.ent, self.opp = self.add_entity(track=d.Track.INDUSTRY, name=_NAME, unit=_NAME)
        self.denied(replace(task, opportunity_id=self.opp.opportunity_id))

    def test_blocked_search_cannot_authorize_a_read(self) -> None:
        self.denied(self.candidate(status=d.ObsStatus.BLOCKED))

    def test_different_search_ids_fail_even_if_both_urls_are_known(self) -> None:
        task = self.candidate()
        self.candidate("S11")
        self.denied(replace(task, params={**task.params, "search_task_id": "search-S11"}))
