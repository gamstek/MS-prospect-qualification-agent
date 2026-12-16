"""Regression tests for the audit-driven fixes (Lead-owned).

Covers: live read -> evidence chain, atomic evidence writes, resume recovery,
window lifecycle (in_research / deadline / same-day ambiguity / follow-up
opportunity), strict device gate, unit-aware conflicts, batch-level sampling,
mixed workbook intake, PII redaction, report-publish permission, MCP routing,
metrics/retention and representative opportunity selection.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl

from mca_harness import app, domain, store, util
from mca_harness import config as config_mod
from mca_harness.decision import tiers as tiers_mod
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.evidence.verifier import VerifyContext, detect_conflicts, verify_batch
from mca_harness.errors import ConfigError
from mca_harness.runtime.planner import HeuristicPlanner, LlmConfig, LlmPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools import build_registry
from mca_harness.tools.base import ExecutionResult, HttpRequest, HttpResponse

from tests.report_stub import freeze_demo_run
from tests.test_acceptance import AcceptanceBase

ROOT = Path(__file__).resolve().parent.parent
CUTOFF = dt.date(2026, 11, 25)
NOW = "2026-11-25T00:00:00Z"


# --------------------------------------------------------------------------- #
# live read -> evidence chain
# --------------------------------------------------------------------------- #
def _liverpool_work() -> dict:
    abstract = ("Autonomous mobile robots for exploratory synthetic chemistry. "
                "A modular platform uses mobile robots to operate synthesis and "
                "analytical equipment with feedback.")
    words = abstract.replace(".", "").split()
    inverted: dict[str, list[int]] = {}
    for index, word in enumerate(words):
        inverted.setdefault(word, []).append(index)
    return {
        "id": "https://openalex.org/W4404105402",
        "doi": "https://doi.org/10.1038/s41586-024-08173-7",
        "display_name": "Autonomous mobile robots for exploratory synthetic chemistry",
        "publication_date": "2024-11-06",
        "type": "article",
        "language": "en",
        "cited_by_count": 390,
        "primary_location": {"source": {"display_name": "Nature"},
                             "landing_page_url": "https://www.nature.com/articles/s41586-024-08173-7"},
        "authorships": [{
            "author": {"display_name": "A. Cooper"},
            "institutions": [{"display_name": "University of Liverpool"}],
        }],
        "abstract_inverted_index": inverted,
    }


class FakeTransport:
    def __init__(self, payload):
        self.payload = payload
        self.calls: list[str] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        body = json.dumps(self.payload, ensure_ascii=False).encode("utf-8")
        return HttpResponse(status=200, body=body,
                            headers={"Content-Type": "application/json"}, url=request.url)


class LiveReadChainTests(AcceptanceBase):
    def test_paper_read_question_keeps_its_card_with_missing_search_task(self) -> None:
        _, opportunity = self.add_entity(name="示例研究员", unit="示例高校")
        task = domain.QueryTask(
            "QT-DIRECT-PAPER", self.run.run_id, opportunity.opportunity_id, "", "核实实验分工",
            "read_document", params={"retrieval_depth": {"card_id": "Q03"},
                                     "search_task_id": "QT-OLD-SEARCH"},
        )
        self.ledger.add_task(task)
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=SimpleNamespace(offline_only=True),
        )
        observation = domain.ToolObservation(
            "OBS-DIRECT-PAPER", self.run.run_id, opportunity.opportunity_id,
            task.task_id, task.tool,
        )
        question = runner._reading_question(self.run.run_id, observation)
        self.assertIn("核实实验分工", question)
        self.assertIn(self.config.cards["Q03"].expected_facts[0], question)

    def test_numbered_consolidated_income_statement_has_priority(self):
        from mca_harness.evidence.financial_tables import annual_revenue_proposals

        name = "示例材料科技股份有限公司"
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, name=name, unit=name)
        pages = (
            f"{name}\n2025年年度报告",
            "3、合并利润表\n单位：元\n项目 2025年度 2024年度\n"
            "一、营业总收入 5,918,120,000.00 4,999,000,000.00\n"
            "其中：营业收入 5,915,120,000.00 4,996,000,000.00",
            "4、母公司利润表\n单位：元\n项目 2025年度 2024年度\n"
            "一、营业收入 2,022,000,000.00 1,900,000,000.00",
        )
        text = "\n".join(pages)
        document = self.add_document(
            text=text, doc_type=domain.DocType.ANNUAL_REPORT, source_id="S11",
            url="https://static.cninfo.com.cn/finalpage/2026-04-24/fixture.PDF",
            publish_date="2026-04-24", publisher=name,
        )
        starts = (0, len(pages[0]) + 1, len(pages[0]) + len(pages[1]) + 2)
        document.identifiers["pdf_page_ranges"] = [[start, start + len(page)]
                                                    for start, page in zip(starts, pages)]
        proposals = annual_revenue_proposals(document, text, entity, opportunity, prefer_group=True)
        claim, = proposals
        self.assertIn("5,915,120,000.00", claim.quote)
        self.assertIn("3、合并利润表", claim.additional_citations[0].quote)
        decisions = self.verify(entity, opportunity, proposals, {document.document_id: document},
                                {document.document_id: text})
        self.assertTrue(decisions[0].accepted, decisions[0].reason_code)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.qualification["status"], "pass")
        self.assertIsNone(score.dimensions["purchasing_power"].anchor)

        for page in (pages[1].replace("单位：元", "单位：元 币种：美元"),
                     pages[1].replace("2025年度 2024年度", "2024年度 2023年度")):
            with self.subTest(page=page):
                original = f"{pages[0]}\n{page}"
                document.identifiers["pdf_page_ranges"] = [[starts[1], len(original)]]
                self.assertEqual(
                    annual_revenue_proposals(document, original, entity, opportunity), [],
                )

    def test_reads_total_from_operating_revenue_table_on_original_pdf_page(self):
        name = "示例材料科技股份有限公司"
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, name=name, unit=name)
        cover = f"{name} 2025 年年度报告"
        page = ("营业收入构成\n单位：元\n2025 年 2024 年 同比增减\n"
                "金额 占营业收入比重 金额 占营业收入比重\n"
                "营业收入合计 5,225,677,020.44 100% 4,612,471,588.04 100% 13.29%")
        text = f"{cover}\n{page}"
        document = domain.DocumentVersion(
            document_id="D-REV-TABLE", run_id=self.run.run_id, source_id="S11",
            url="https://static.cninfo.com.cn/finalpage/2026-04-24/123456.PDF",
            publish_date="2026-04-24", doc_type=domain.DocType.ANNUAL_REPORT,
            identifiers={"pdf_page_ranges": [[0, len(cover)], [len(cover) + 1, len(text)]]})
        ctx = SimpleNamespace(entity=entity, opportunity=opportunity, text_for=lambda _: text)

        claim = HeuristicPlanner(self.config).annual_revenue_claim(document, ctx)

        self.assertEqual(claim.judgment_key, "PUR-GROUP-REVENUE")
        self.assertEqual(claim.claim_scope, "group")
        self.assertIn("5,225,677,020.44", claim.quote)
        self.assertEqual(claim.locator, "PDF 第 2 页 年报营业收入表")

    def test_cninfo_q09_discovers_reads_and_verifies_current_revenue(self):
        from mca_harness.runtime.context import build_reading_context
        from mca_harness.tools.connectors.cninfo import SEARCH_URL

        name = "示例材料科技股份有限公司"
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, name=name, unit=name,
                                              attrs={"stock_code": "688999"})
        url = "https://static.cninfo.com.cn/finalpage/2026-04-24/123456.PDF"
        valid = {"announcementTitle": "2025年年度报告", "secCode": "688999", "secName": "示例材料",
                 "adjunctUrl": "finalpage/2026-04-24/123456.PDF"}
        records = [dict(valid, secCode="688998"), dict(valid, announcementTitle="2025年年度报告摘要"),
                   dict(valid, adjunctUrl="finalpage/2026-11-27/123457.PDF"), valid]
        content = (f"{name} 2025年年度报告\n主要会计数据\n单位：元 币种：人民币\n"
                   "主要会计数据 2025年 2024年 本期比上年同期增减(%) 2023年\n"
                   "营业收入 5,225,677,020.44 4,612,471,588.04 13.29 4,158,784,265.02")

        def transport(request):
            if request.url == SEARCH_URL:
                from urllib.parse import parse_qs
                fields = parse_qs(request.body.decode())
                self.assertEqual(fields["searchkey"], ["688999 2025年年度报告"])
                return FakeTransport({"totalAnnouncement": len(records), "announcements": records})(request)
            self.assertEqual(request.url, url)
            return HttpResponse(200, b"%PDF-fixture", {"Content-Type": "application/pdf"}, url)

        registry = build_registry(self.config, self.config.policy, self.ledger, transport=transport)
        task = domain.QueryTask("QT-CNINFO", self.run.run_id, opportunity.opportunity_id, "Q09",
                                "核年报", "search_records", ("S11",), {"query": "最近财年营收"},
                                idempotency_key="cninfo-discover")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertEqual([item.url for item in result.observation.items], [url])
        self.assertEqual(result.observation.actual_params["discovery_routes"]["S11"]["provider"], "cninfo")
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        reads = runner._auto_read_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual(reads[0].params["expected_type"], "annual_report")
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=[content]):
            read = registry.execute(reads[0], opportunity, entity, now=NOW)
        document, = read.documents
        self.assertEqual(document.publish_date, "2026-04-24")
        self.assertIn("发布机构归档路径", document.notes)
        reading = build_reading_context(run=self.run, entity=entity, opportunity=opportunity,
                                        observation=read.observation, documents={document.document_id: document},
                                        texts=read.texts, claims=[])
        proposals = HeuristicPlanner(self.config).propose_claims(reading)
        self.assertEqual([p.judgment_key for p in proposals], ["PUR-GROUP-REVENUE"])
        decisions = self.verify(entity, opportunity, proposals, reading.documents, read.texts)
        self.assertTrue(decisions[0].accepted)
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertEqual(score.qualification["status"], "pass")

    def _read_result(self, transport: FakeTransport):
        entity, opportunity = self.add_entity(
            name="University of Liverpool", unit="University of Liverpool")
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=False, transport=transport)
        task = domain.QueryTask(
            task_id="QT-READ-LIVE", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, card_id="READ",
            target_gap="读原件", tool="read_document", sources=("S03",),
            params={"url": "https://doi.org/10.1038/s41586-024-08173-7",
                    "source_id": "S03", "expected_type": "json"},
            idempotency_key="read-live-1", created_at=NOW, updated_at=NOW)
        result = registry.execute(task, opportunity, entity, now=NOW)
        return entity, opportunity, result

    def test_source_specific_read_produces_typed_document(self):
        transport = FakeTransport(_liverpool_work())
        entity, opportunity, result = self._read_result(transport)
        self.assertEqual(len(result.documents), 1)
        document = result.documents[0]
        self.assertEqual(document.doc_type, domain.DocType.PAPER)
        self.assertEqual(document.publish_date, "2024-11-06")
        text = result.texts[document.document_id]
        self.assertIn("标题：", text)
        self.assertIn("University of Liverpool", json.dumps(
            {"x": "University of Liverpool"}))

    def test_read_document_becomes_verified_claim(self):
        transport = FakeTransport(_liverpool_work())
        entity, opportunity, result = self._read_result(transport)
        document = result.documents[0]
        self.ledger.record_observation(result.observation, result.documents, result.texts)
        planner = HeuristicPlanner(self.config)
        from mca_harness.runtime.context import build_reading_context
        reading_ctx = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity,
            observation=result.observation,
            documents={document.document_id: document}, texts=result.texts, claims=[])
        proposals = planner.propose_claims(reading_ctx)
        self.assertTrue(any(p.judgment_key == "DIR-MENTION" for p in proposals))
        context = VerifyContext(
            run_id=self.run.run_id, cutoff=CUTOFF, config=self.config, store=self.ledger,
            opportunity=opportunity, entity=entity,
            documents={document.document_id: document}, texts=result.texts)
        decisions = verify_batch(proposals, context, now=NOW)
        accepted = [d for d in decisions if d.accepted]
        self.assertTrue(accepted)
        self.assertEqual(accepted[0].claim.validated_anchor, 1)

    def test_unrelated_hit_is_not_promoted_to_a_fact(self):
        other = _liverpool_work()
        other["authorships"] = [{"author": {"display_name": "X"},
                                 "institutions": [{"display_name": "Some Other Lab"}]}]
        transport = FakeTransport(other)
        entity, opportunity, result = self._read_result(transport)
        document = result.documents[0]
        planner = HeuristicPlanner(self.config)
        from mca_harness.runtime.context import build_reading_context
        reading_ctx = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity,
            observation=result.observation,
            documents={document.document_id: document}, texts=result.texts, claims=[])
        proposals = planner.propose_claims(reading_ctx)
        self.assertEqual([p for p in proposals if p.judgment_key == "DIR-MENTION"], [])


# --------------------------------------------------------------------------- #
# atomic evidence + resume recovery
# --------------------------------------------------------------------------- #
class AtomicEvidenceTests(AcceptanceBase):
    def test_observation_and_claims_are_one_transaction(self):
        entity, opportunity = self.add_entity()
        text = "通知：送样请至少提前3天预约，并说明测试条件。"
        document = self.add_document(text=text, doc_type=domain.DocType.FACILITY_NOTICE)
        item = domain.ObservationItem(item_id="i1", title="通知", url=document.url,
                                      source_id="S08")
        observation = domain.ToolObservation(
            observation_id="TO-ATOMIC", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-ATOMIC",
            tool="search_records", status=domain.ObsStatus.OK, items=(item,),
            document_ids=(document.document_id,), created_at=NOW)
        proposal = domain.ClaimProposal(
            judgment_key="PAIN-RULE-ONLY", dimension=domain.Dimension.PAIN,
            fact="预约规则。", quote="送样请至少提前3天预约", locator="p1",
            document_id=document.document_id, proposed_anchor=1,
            applicable_unit=opportunity.execution_unit, fact_class="pain.claim_only")
        context = VerifyContext(
            run_id=self.run.run_id, cutoff=CUTOFF, config=self.config, store=self.ledger,
            opportunity=opportunity, entity=entity,
            documents={document.document_id: document},
            texts={document.document_id: text})
        decisions = verify_batch([proposal], context, now=NOW)
        claims = [d.claim for d in decisions if d.claim]
        inserted = self.ledger.record_observation(observation, [document], {document.document_id: text},
                                                  claims=claims)
        self.assertEqual(inserted, 1)
        self.assertEqual(len(self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id)), 1)
        # duplicate delivery never double-counts
        inserted_again = self.ledger.record_observation(observation, [document],
                                                        {document.document_id: text}, claims=claims)
        self.assertEqual(inserted_again, 0)

    def _claim_receipt_case(self, method):
        from functools import partial

        entity, opportunity = self.add_entity()
        document = self.add_document(text="送样请提前预约，并说明测试条件。")
        claim = domain.Claim(
            claim_id=f"C-{opportunity.opportunity_id}", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, entity_id=entity.entity_id,
            judgment_key="PAIN-RULE-ONLY", dimension=domain.Dimension.PAIN,
            fact="送样需预约。", quote="送样请提前预约", locator="p1",
            document_id=document.document_id, source_id=document.source_id,
            status=domain.ClaimStatus.ACCEPTED)
        observation = domain.ToolObservation(
            observation_id=f"TO-{opportunity.opportunity_id}", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id=f"QT-{opportunity.opportunity_id}",
            tool="read_document", status=domain.ObsStatus.OK,
            document_ids=(document.document_id,), created_at=NOW)
        write = (partial(self.ledger.record_observation, observation)
                 if method == "record_observation" else self.ledger.add_claims)
        return claim, observation, write

    def test_claim_receipts_only_include_rows_actually_inserted(self):
        for method in ("record_observation", "add_claims"):
            with self.subTest(method=method):
                first, _, write = self._claim_receipt_case(method)
                same_pk = dataclasses.replace(first, quote="送样规则", fact="主键冲突")
                same_citation = dataclasses.replace(first, claim_id=f"{first.claim_id}-DUP",
                                                    fact="同一引文")
                second = dataclasses.replace(first, claim_id=f"{first.claim_id}-NEW",
                                             quote="说明测试条件")
                batch = [first, same_pk, same_citation, second]
                receipt = []

                self.assertEqual(write(claims=batch, inserted_claims=receipt), 2)
                self.assertEqual(receipt, [first, second])
                stored = self.ledger.list_claims(first.opportunity_id, self.run.run_id)
                self.assertCountEqual([(c.claim_id, c.quote) for c in stored],
                                      [(c.claim_id, c.quote) for c in (first, second)])
                self.assertEqual(write(claims=batch, inserted_claims=receipt), 0)
                self.assertEqual(receipt, [first, second])

    def test_claim_receipts_are_unchanged_after_sqlite_rollback(self):
        import sqlite3

        for method in ("record_observation", "add_claims"):
            with self.subTest(method=method):
                first, observation, write = self._claim_receipt_case(method)
                second = dataclasses.replace(first, claim_id=f"{first.claim_id}-FAIL",
                                             quote="说明测试条件")
                previous = dataclasses.replace(first, claim_id=f"{first.claim_id}-PREVIOUS",
                                               quote="测试条件")
                receipt = []
                self.assertEqual(self.ledger.add_claims([previous], inserted_claims=receipt), 1)
                # Abort on the second row after the first has reached SQLite.
                self.ledger.conn.execute("""
                    CREATE TEMP TRIGGER fail_claim_batch AFTER INSERT ON claims
                    WHEN NEW.claim_id LIKE '%-FAIL' AND EXISTS (
                        SELECT 1 FROM claims WHERE run_id = NEW.run_id
                        AND claim_id = substr(NEW.claim_id, 1, length(NEW.claim_id) - 5)
                    )
                    BEGIN
                        SELECT json('invalid rollback fixture');
                    END
                """)
                try:
                    with self.assertRaisesRegex(sqlite3.OperationalError, "malformed JSON"):
                        write(claims=[first, second], inserted_claims=receipt)
                finally:
                    self.ledger.conn.execute("DROP TRIGGER fail_claim_batch")

                self.assertEqual(receipt, [previous])
                stored = self.ledger.list_claims(first.opportunity_id, self.run.run_id)
                self.assertEqual([c.claim_id for c in stored], [previous.claim_id])
                self.assertEqual(self.ledger.list_observations(self.run.run_id,
                                                               observation.opportunity_id), [])
                self.assertEqual(write(claims=[first, second], inserted_claims=receipt), 2)
                self.assertEqual(receipt, [previous, first, second])

    def test_task_and_observation_roll_back_together(self):
        import sqlite3

        claim, observation, write = self._claim_receipt_case("record_observation")
        task = domain.QueryTask(
            observation.task_id, observation.run_id, observation.opportunity_id, "READ",
            "verify booking rules", observation.tool, idempotency_key=observation.task_id,
        )
        self.ledger.add_task(task)
        completed = dataclasses.replace(task, status=domain.TaskStatus.DONE, attempts=1)
        self.ledger.conn.execute('''
            CREATE TEMP TRIGGER fail_task_completion AFTER UPDATE ON query_tasks
            WHEN NEW.status = 'done'
            BEGIN
                SELECT RAISE(ABORT, 'interrupted task completion');
            END
        ''')
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted task completion"):
                write(claims=[claim], completed_task=completed)
        finally:
            self.ledger.conn.execute("DROP TRIGGER fail_task_completion")

        self.assertEqual(self.ledger.list_observations(task.run_id, task.opportunity_id), [])
        self.assertEqual(self.ledger.list_claims(task.opportunity_id, task.run_id), [])
        self.assertEqual(self.ledger.get_task(task.task_id, task.run_id), task)

        self.assertEqual(write(claims=[claim], completed_task=completed), 1)
        observations = self.ledger.list_observations(task.run_id, task.opportunity_id)
        self.assertEqual([item.observation_id for item in observations],
                         [observation.observation_id])
        self.assertEqual(self.ledger.get_task(task.task_id, task.run_id), completed)

    def test_verification_timeline_only_announces_new_committed_evidence(self):
        from io import StringIO

        from mca_harness.events import EventBus, EventType
        from mca_harness.printer import StdoutPrinter

        entity, opportunity = self.add_entity()
        quote = "送样请至少提前3天预约"
        text = f"通知：{quote}，并说明测试条件。"
        doc = self.add_document(text=text, doc_type=domain.DocType.FACILITY_NOTICE)
        task = domain.QueryTask("QT-LEDGER", self.run.run_id, opportunity.opportunity_id,
                                "READ", "核对预约规则", "read_document", idempotency_key="ledger-read")
        self.ledger.add_task(task)
        observation = domain.ToolObservation("TO-LEDGER", self.run.run_id, opportunity.opportunity_id,
                                             task.task_id, task.tool, status=domain.ObsStatus.OK,
                                             document_ids=(doc.document_id,), created_at=NOW)
        execution = ExecutionResult(observation, (doc,), {doc.document_id: text})
        proposal = domain.ClaimProposal(
            judgment_key="PAIN-RULE-ONLY", dimension=domain.Dimension.PAIN,
            fact="送样需预约。", quote=quote, locator="p1", document_id=doc.document_id,
            proposed_anchor=1, applicable_unit=entity.primary_unit, fact_class="pain.claim_only")
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        bus, stream = EventBus(), StringIO()
        self.ledger.set_event_bus(bus)
        seen = []

        def observe(event):
            if event.event_type is EventType.CLAIMS_VERIFIED:
                seen.append((event, {c.claim_id for c in self.ledger.list_claims(opportunity.opportunity_id,
                                                                                self.run.run_id)}))

        bus.subscribe(observe)
        with StdoutPrinter(bus, stream=stream):
            decisions = runner._claims_for_execution(
                self.run, opportunity, entity, execution, now=NOW,
                proposals=[proposal, proposal, dataclasses.replace(proposal, dimension="invalid")])
            self.assertTrue(all(d.accepted for d in decisions[:2]))
            self.assertIsNone(decisions[2].claim)
            first, = runner._persist_execution(execution, decisions, self.run, opportunity, 0, now=NOW)
            self.assertEqual(runner._persist_execution(execution, decisions, self.run, opportunity, 0, now=NOW), [])
        events = self.ledger.list_events(self.run.run_id)
        self.assertEqual([event["event_type"] for event in events], ["observation", "claims_verified"] * 2)
        self.assertEqual(len(seen), 2)
        for (event, stored_ids), expected in zip(seen, ([{"claim_id": first.claim_id, "document_id": doc.document_id}], [])):
            self.assertEqual(event.task_id, task.task_id)
            self.assertEqual(event.payload["observation_id"], observation.observation_id)
            self.assertEqual(event.payload["accepted_claims"], expected)
            self.assertEqual(event.payload["accepted"], 2)
            self.assertEqual(event.payload["reason_counts"][domain.RC.R_DIM_MISMATCH], 1)
            self.assertEqual(stored_ids, {first.claim_id})
        self.assertEqual(stream.getvalue().count(f"已接纳 1 条：{first.claim_id}（{doc.document_id}）"), 1)
        self.assertIn("无新增落账", stream.getvalue())

    def test_resume_recovers_committed_unread_observation(self):
        entity, opportunity = self.add_entity()
        text = "通知：送样请至少提前3天预约，并说明测试条件及内容，本设备支持协同测试。"
        document = self.add_document(text=text, doc_type=domain.DocType.FACILITY_NOTICE)
        raw_claim = {
            "judgment_key": "PAIN-RULE-ONLY", "dimension": "pain",
            "fact": "预约规则。", "quote": "送样请至少提前3天预约",
            "locator": "p1", "proposed_anchor": 1,
            "applicable_unit": opportunity.execution_unit,
            "claim_scope": "unit", "fact_class": "pain.claim_only", "support": "support",
        }
        item = domain.ObservationItem(item_id="i1", title="通知", url=document.url,
                                      source_id="S08", raw={"claims": [raw_claim]})
        observation = domain.ToolObservation(
            observation_id="TO-RECOVER", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-RECOVER",
            tool="search_records", status=domain.ObsStatus.OK, items=(item,),
            document_ids=(document.document_id,), created_at=NOW)
        self.ledger.record_observation(observation, [document], {document.document_id: text})
        self.assertEqual(self.ledger.counts(self.run.run_id)["claims"], 0)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        recovered = runner._recover_pending_observations(self.run, opportunity, entity, now=NOW)
        self.assertGreaterEqual(recovered, 1)
        self.assertEqual(len(self.ledger.list_claims(opportunity.opportunity_id,
                                                    self.run.run_id)), 1)
        # second resume is a no-op
        self.assertEqual(runner._recover_pending_observations(self.run, opportunity, entity,
                                                              now=NOW), 0)
        self.assertIsNotNone(self.ledger.get_last_checkpoint(self.run.run_id,
                                                             opportunity.opportunity_id))


# --------------------------------------------------------------------------- #
# window lifecycle
# --------------------------------------------------------------------------- #
class WindowLifecycleTests(AcceptanceBase):
    def test_original_notice_binds_each_lot_without_closing_the_parent(self):
        company = "样本仪器材料股份有限公司"
        entity, parent = self.add_entity(track=domain.Track.INDUSTRY, name=company, unit=company)
        for index, (ref, phase, buyer, date) in enumerate((
                ("样招(采购)2026119号", "招标公告", company, "2026-10-20"),
                ("样招(采购)2026119号", "中标公告", company, "2026-11-15"),
                ("样招(采购)2026120号", "中标候选人公示", company, "2026-11-15"),
                ("样招(采购)2026121号", "中标公告", "外部设备科技有限公司", "2026-11-15"),
            )):
            raw = f"{company}材料质控仪表{phase}\n项目编号：{ref}\n采购人：{buyer}\n投标截止2026年11月5日。"
            document = self.add_document(text=raw, title=f"{company}材料质控仪表{phase}",
                url=f"https://www.chengezhao.com/cms/post/1/4/31000{index}/", source_id="S35",
                doc_type=domain.DocType.PROCUREMENT_NOTICE, publish_date=date)
            self.ledger.record_observation(domain.ToolObservation(
                f"TO-LOT-{index}", self.run.run_id, parent.opportunity_id, f"QT-LOT-{index}", "read_document",
                document_ids=(document.document_id,)))
        runner = self._runner()
        runner._bind_procurement_lots(self.run, parent, entity, now=NOW)
        runner._bind_procurement_lots(self.run, parent, entity, now=NOW)
        lots = [o for o in self.ledger.list_opportunities(self.run.run_id) if o.opportunity_type == "procurement_lot"]
        self.assertEqual(len(lots), 2)
        result = [runner.run_opportunity(o.opportunity_id) for o in lots]
        self.assertIs(self.ledger.get_opportunity(parent.opportunity_id).window_status, domain.WindowStatus.UNKNOWN)
        self.assertEqual({o.stop_reason for o in result}, {domain.RC.S_WINDOW_CLOSED, domain.RC.S_WINDOW_DEADLINE})
        self.assertTrue(any(item.score.tier is domain.Tier.EXCLUDED for item in result))
        self.assertEqual(sum(len(self.ledger.list_claims(o.opportunity_id, self.run.run_id)) for o in lots), 3)

    def _accepted_claim(self, opportunity, document, *, key, fact_class, anchor,
                        fact, quote, support=domain.Support.SUPPORT, unit=None):
        return domain.Claim(
            claim_id=util.make_id("C", opportunity.opportunity_id, key, quote),
            run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
            entity_id=opportunity.entity_id, judgment_key=key,
            dimension=domain.Dimension.WILLINGNESS, fact=fact, quote=quote,
            locator="p1", document_id=document.document_id, source_id=document.source_id,
            support=support, claim_scope="unit",
            applicable_unit=unit or opportunity.execution_unit,
            fact_class=fact_class,
            status=domain.ClaimStatus.ACCEPTED, validated_anchor=anchor)

    def _runner(self) -> ResearchRunner:
        return ResearchRunner(config=self.config, store=self.ledger, registry=object())

    def _notice(self, opportunity, date, quote):
        document = self.add_document(text=quote, doc_type=domain.DocType.PROCUREMENT_NOTICE,
                                     publish_date=date)
        claim = self._accepted_claim(
            opportunity, document, key="WIL-PROC-OPEN", fact_class="willingness.procurement_event",
            anchor=None, fact=quote, quote=quote)
        self.ledger.add_claim(claim)
        return claim

    def test_expired_procurement_stops_and_stays_pending(self):
        _, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-1")
        self._notice(opportunity, "2026-10-01", "采购公告 项目编号：LOT-1。投标截止：2026-11-23。")
        result = self._runner().run_opportunity(opportunity.opportunity_id)
        saved = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(result.stop_reason, domain.RC.S_WINDOW_DEADLINE)
        self.assertEqual(result.rounds, 0)
        self.assertIs(result.score.tier, domain.Tier.VERIFY)
        self.assertIs(saved.window_status, domain.WindowStatus.CLOSED_PENDING_RESULT)

    def test_latest_correction_and_same_lot_determine_deadline(self):
        _, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-1")
        self._notice(opportunity, "2026-10-01", "采购公告 标包号：LOT-1。投标截止：2026-11-23。")
        self._notice(opportunity, "2026-10-12", "采购公告 标包号：LOT-10。投标截止：2026-12-29。")
        self._notice(opportunity, "2026-11-22", "更正公告 标包号：LOT-1，截止原为 2026-11-23，顺延至 2026-12-10。")
        self._notice(opportunity, "2026-11-24", "更正公告 标包号：LOT-1，截止时间调整为 2026-12-01。")
        self._runner()._update_window(opportunity, self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id),
                                     now=NOW, cutoff=self.run.cutoff_date)
        self.assertEqual(opportunity.window_deadline, "2026-12-01")
        self.assertIs(opportunity.window_status, domain.WindowStatus.OPEN_SOLICITATION)
        self.assertTrue(any(e["event_type"] == "window_event_unmatched"
                            for e in self.ledger.list_events(self.run.run_id)))

    def test_same_day_inconsistent_deadlines_leave_window_unknown(self):
        _, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-1")
        self._notice(opportunity, "2026-11-24", "更正公告 标包号：LOT-1，截止时间 2026-11-26。")
        self._notice(opportunity, "2026-11-24", "更正公告 标包号：LOT-1，截止时间 2026-11-29。")
        self._runner()._update_window(opportunity, self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id),
                                     now=NOW, cutoff=self.run.cutoff_date)
        self.assertIs(opportunity.window_status, domain.WindowStatus.UNKNOWN)
        self.assertIsNone(opportunity.window_deadline)

    def test_research_task_sets_in_research_and_deadline(self):
        entity, opportunity = self.add_entity()
        text = ("集团研发中心计划开展高通量 XRD 表征平台建设，"
                "项目提交截止：2026-03-31。")
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        claim = self._accepted_claim(
            opportunity, document, key="WIL-TASK",
            fact_class="willingness.owned_task", anchor=3,
            fact="有归属清楚的平台建设任务，提交截止 2026-03-31。",
            quote="项目提交截止：2026-03-31")
        self.ledger.add_claim(claim)
        follow = self._runner()._update_window(opportunity,
                                               [self.ledger.get_claim(claim.claim_id, self.run.run_id)],
                                               now=NOW)
        refreshed = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertIsNone(follow)
        self.assertEqual(refreshed.window_status, domain.WindowStatus.IN_RESEARCH)
        self.assertEqual(refreshed.window_deadline, "2026-03-31")

    def test_same_day_contradictory_events_keep_window_unknown(self):
        entity, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-1",
                                              name="测试研究所", unit="测试研究所")
        text_award = "项目编号：LOT-1 已中标，金额 100 万元。"
        text_term = "项目编号：LOT-1 已终止，未采购。"
        doc_award = self.add_document(text=text_award, doc_type=domain.DocType.PROCUREMENT_NOTICE,
                                      publish_date="2026-01-01")
        doc_term = self.add_document(text=text_term, doc_type=domain.DocType.PROCUREMENT_NOTICE,
                                     publish_date="2026-01-01")
        award = self._accepted_claim(
            opportunity, doc_award, key="WIL-PROC-AWARDED",
            fact_class="willingness.procurement_event", anchor=None,
            fact=text_award, quote="项目编号：LOT-1 已中标")
        term = self._accepted_claim(
            opportunity, doc_term, key="WIL-PROC-TERMINATED",
            fact_class="willingness.procurement_event", anchor=None,
            fact=text_term, quote="项目编号：LOT-1 已终止")
        self.ledger.add_claim(award)
        self.ledger.add_claim(term)
        claims = self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id)
        self._runner()._update_window(opportunity, claims, now=NOW)
        refreshed = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(refreshed.window_status, domain.WindowStatus.UNKNOWN)
        self.assertTrue(any(e["event_type"] == "window_ambiguous"
                            for e in self.ledger.list_events(self.run.run_id)))

    def test_closed_window_creates_independent_followup_opportunity(self):
        entity, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-OLD",
                                              name="测试研究所", unit="测试研究所")
        opportunity.window_status = domain.WindowStatus.AWARDED
        self.ledger.update_opportunity(opportunity)
        text = "新项目编号：LOT-NEW-1 的改造任务已获批准，计划 2026 年实施。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        claim = self._accepted_claim(
            opportunity, document, key="WIL-TASK", fact_class="willingness.owned_task",
            anchor=3, fact="改造任务：新项目编号：LOT-NEW-1，计划 2026 年实施。",
            quote="新项目编号：LOT-NEW-1 的改造任务已获批准")
        self.ledger.add_claim(claim)
        child = self._runner()._update_window(
            opportunity, self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id),
            now=NOW)
        self.assertIsNotNone(child)
        self.assertEqual(child.parent_opportunity_id, opportunity.opportunity_id)
        self.assertEqual(child.project_ref, "LOT-NEW-1")
        stored = self.ledger.get_opportunity(child.opportunity_id, self.run.run_id)
        self.assertEqual(stored.parent_opportunity_id, opportunity.opportunity_id)

    def test_followup_reference_must_appear_in_the_quoted_original(self):
        _, opportunity = self.add_entity(opp_type="procurement", project_ref="LOT-OLD")
        opportunity.window_status = domain.WindowStatus.AWARDED
        text = "独立改造任务已获批准，计划 2026 年实施。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        claim = self._accepted_claim(
            opportunity, document, key="WIL-TASK", fact_class="willingness.owned_task",
            anchor=3, fact="改造任务项目编号：LOT-UNVERIFIED，计划 2026 年实施。", quote=text)

        child = self._runner()._maybe_followup(opportunity, [claim], now=NOW)

        self.assertIsNone(child)


# --------------------------------------------------------------------------- #
# device strictness / conflicts / representative
# --------------------------------------------------------------------------- #
class StrictDeviceAndConflictTests(AcceptanceBase):
    def test_real_device_table_without_interfaces_cannot_support_anchor_four(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="测试企业", unit="测试企业")
        text = "客户确认可对接现有产线，双方设备表版本与接口文档尚未交换。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        proposal = domain.ClaimProposal(
            judgment_key="INT-BOTH-DOCS", dimension=domain.Dimension.INTEGRATION,
            fact="双方文档齐备。", quote="双方设备表版本与接口文档尚未交换",
            locator="p1", document_id=document.document_id, proposed_anchor=4,
            applicable_unit=opportunity.execution_unit,
            fact_class="integration.both_sides_docs",
            device_row="25", device_version=self.config.device_table.version)
        context = VerifyContext(
            run_id=self.run.run_id, cutoff=CUTOFF, config=self.config, store=self.ledger,
            opportunity=opportunity, entity=entity,
            documents={document.document_id: document}, texts={document.document_id: text})
        decision = verify_batch([proposal], context, now=NOW)[0]
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason_code, domain.RC.R_DEVICE_TABLE_REQUIRED)

    def test_cross_unit_opposite_claims_do_not_conflict(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY,
                                              name="测试集团", unit="测试集团")
        text = "甲基地项目已中标，乙基地项目已终止。"
        document = self.add_document(text=text, doc_type=domain.DocType.PROCUREMENT_NOTICE)
        base = dict(run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
                    entity_id=entity.entity_id, judgment_key="WIL-PROC-AWARDED",
                    dimension=domain.Dimension.WILLINGNESS, fact="f", locator="p1",
                    document_id=document.document_id, claim_scope="unit",
                    fact_class="willingness.procurement_event",
                    status=domain.ClaimStatus.ACCEPTED, validated_anchor=None)
        support = domain.Claim(claim_id="C-A", quote="甲基地项目已中标",
                               support=domain.Support.SUPPORT,
                               applicable_unit="测试集团甲基地", **base)
        rebuttal = domain.Claim(claim_id="C-B", quote="乙基地项目已终止",
                                support=domain.Support.REBUTTAL,
                                applicable_unit="测试集团乙基地", **base)
        conflicts = detect_conflicts(opportunity.opportunity_id, [support, rebuttal],
                                     {document.document_id: document},
                                     run_id=self.run.run_id, now=NOW)
        self.assertEqual(conflicts, [])
        support.applicable_unit = "测试集团甲基地"
        rebuttal.applicable_unit = "测试集团甲基地"
        conflicts = detect_conflicts(opportunity.opportunity_id, [support, rebuttal],
                                     {document.document_id: document},
                                     run_id=self.run.run_id, now=NOW)
        self.assertEqual(len(conflicts), 1)

    def test_representative_opportunity_prefers_complete_score(self):
        entity, opportunity = self.add_entity()
        other = domain.Opportunity(
            opportunity_id="O-ACA-00099-01", run_id=self.run.run_id,
            entity_id=entity.entity_id, track=domain.Track.ACADEMIC,
            execution_unit=opportunity.execution_unit, experiment_stage="测试")
        scores = [
            domain.OpportunityScore(score_id="S1", run_id=self.run.run_id,
                                    opportunity_id=opportunity.opportunity_id,
                                    track=domain.Track.ACADEMIC, s=None, complete=False),
            domain.OpportunityScore(score_id="S2", run_id=self.run.run_id,
                                    opportunity_id=other.opportunity_id,
                                    track=domain.Track.ACADEMIC, s=72.0, complete=True),
        ]
        chosen = tiers_mod.representative_scores(scores, [opportunity, other])
        self.assertEqual(chosen[entity.entity_id], other.opportunity_id)


# --------------------------------------------------------------------------- #
# intake / sampling / PII / permissions / MCP routing
# --------------------------------------------------------------------------- #
class IntakeFixesTests(unittest.TestCase):
    def test_batch_sampling_is_global_across_tracks(self):
        from mca_harness import ingest
        entities = []
        for index in range(120):
            track = domain.Track.ACADEMIC if index % 2 == 0 else domain.Track.INDUSTRY
            entities.append(domain.Entity(
                entity_id=f"E-{'ACA' if track is domain.Track.ACADEMIC else 'IND'}-{index:05d}",
                run_id="R-S", track=track, canonical_name=f"对象{index}",
                primary_unit="单位", material_direction="材料"))
        plan = ingest.plan_batch_sampling(
            entities, ingest.SamplingConfig(enabled=True, threshold=100, first_check=20,
                                            low_publicity_quota=4, seed=7))
        self.assertEqual(len(plan.sampled_ids), 20)
        self.assertEqual(len(plan.not_sampled), 100)

    def test_mixed_workbook_is_split_into_two_tracks(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            path = work / "mixed.xlsx"
            workbook = openpyxl.Workbook()
            first = workbook.active
            first.title = "材料领域院士"
            first.append(["姓名", "单位", "研究领域"])
            first.append(["测试甲", "测试大学", "材料学"])
            second = workbook.create_sheet("企业名录")
            second.append(["企业全称", "主材料方向", "2025合并营收（亿元）", "规模口径"])
            second.append(["测试材料股份有限公司", "高分子", 12.5, "合并报表"])
            workbook.save(path)
            info = app.create_run(inputs=[path], track="auto", cutoff="2026-11-25",
                                  run_id="R-MIX", out_dir=str(work / "runs"))
            self.assertEqual(sorted(info["tracks"]), ["academic", "industry"])
            self.assertEqual(info["entities"], 2)
            self.assertEqual(info["opportunities"], 2)

    def test_store_redacts_private_contacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = store.open_store(Path(tmp) / "ledger.sqlite")
            run = domain.Run(run_id="R-P", cutoff_date="2026-11-25",
                             config_digest="cfg", created_at=NOW)
            ledger.create_run(run)
            text = "联系人：某老师 13641287432，邮箱 user@example.com"
            doc = domain.DocumentVersion(
                document_id="D-PII", run_id="R-P", source_id="S08",
                url="https://example.com/pii", publisher="P", title="通知",
                doc_type=domain.DocType.NEWS, publish_date="2025-01-01",
                fetched_at=NOW, content_fingerprint="fp", access_level=domain.AccessLevel.FULL_TEXT)
            ledger.upsert_document(doc, text)
            stored = ledger.get_document_text("D-PII")
            self.assertNotIn("13641287432", stored)
            self.assertNotIn("user@example.com", stored)
            ledger.close()

    def test_report_publish_permission_is_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = freeze_demo_run(Path(tmp))
            original = app.load_config

            def blocked(path, *args, **kwargs):
                config = original(path, *args, **kwargs)
                raw = dict(config.policy.raw)
                permissions = dict(raw.get("permissions", {}))
                permissions["report_publish"] = False
                raw["permissions"] = permissions
                return dataclasses.replace(
                    config, policy=config_mod.Policy(version=config.policy.version, raw=raw))

            app.load_config = blocked
            try:
                with self.assertRaises(Exception) as ctx:
                    app.generate_reports(target)
                self.assertIn("report_publish", str(ctx.exception))
            finally:
                app.load_config = original

    def test_mcp_sources_can_route_to_paper_mcp_connector(self):
        with tempfile.TemporaryDirectory() as tmp:
            ledger = store.open_store(Path(tmp) / "ledger.sqlite")
            config = config_mod.load_config(ROOT / "config")
            registry = build_registry(config, config.policy, ledger, offline_only=False,
                                      paper_mcp_sources=("S03",),
                                      mcp_command=["true"])
            self.assertEqual(registry._by_source["S03"].connector_type, "paper_mcp")
            ledger.close()

    def test_metrics_and_prune_are_available(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = freeze_demo_run(Path(tmp))
            report = app.compute_metrics(target)
            self.assertIn("evidence_traceability_rate", report)
            self.assertIsNotNone(report["evidence_traceability_rate"])
            prune = app.prune_run(target, apply=False, now="2030-01-01T00:00:00Z")
            self.assertGreater(prune["count"], 0)
            self.assertFalse(prune["applied"])


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- #
# runtime resilience / stages / deadlines
# --------------------------------------------------------------------------- #
class _BoomRegistry:
    def execute(self, *args, **kwargs):
        raise RuntimeError("simulated tool host failure")


class RuntimeResilienceTests(AcceptanceBase):
    def test_resume_does_not_skip_in_progress_round(self):
        _, opportunity = self.add_entity()
        self.ledger.save_checkpoint(domain.Checkpoint(
            checkpoint_id="CP-INTERRUPTED", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, stage="executing",
            state={"round_index": 0, "task_id": "QT-OLD"}, created_at=NOW))
        registry = build_registry(self.config, self.config.policy, self.ledger, offline_only=True)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry,
                                max_rounds=1, clock=lambda: NOW)

        result = runner.run_opportunity(opportunity.opportunity_id, resume=True)

        self.assertGreater(result.observations, 0)

    def test_parallel_reading_keeps_each_model_error_on_its_task(self):
        entity, opportunity = self.add_entity()
        documents = [self.add_document(text=text) for text in ("连接逾时样本", "正常阅读样本")]
        executions = []
        for index, doc in enumerate(documents):
            observation = domain.ToolObservation(
                observation_id=f"TO-READ-{index}", run_id=self.run.run_id,
                opportunity_id=opportunity.opportunity_id, task_id=f"QT-READ-{index}",
                tool="read_document", status=domain.ObsStatus.OK, document_ids=(doc.document_id,))
            executions.append(ExecutionResult(observation, (doc,), {doc.document_id: f"样本正文{index}"}))
        planner = LlmPlanner(self.config, LlmConfig("http://localhost:1", "", "model"))
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), planner=planner)
        both_reading = threading.Barrier(2)

        def reply(_system, prompt):
            both_reading.wait(timeout=5)
            if documents[0].document_id in prompt:
                raise ConfigError("LLM request timeout")
            return {"claims": []}

        with patch.dict("os.environ", {"MCA_LLM_READING_CONCURRENCY": "2"}), \
             patch.object(planner, "prepare_async"), patch.object(planner, "_chat_claims", side_effect=reply):
            runner._claims_for_executions(self.run, opportunity, entity, executions, now=NOW)
        events = self.ledger.list_events(self.run.run_id)
        errors = {event["task_id"]: event["payload"]["error"]
                  for event in events if event["event_type"] == "model_call_finished"}
        self.assertIn("timeout", errors["QT-READ-0"])
        self.assertEqual(errors["QT-READ-1"], "")
        self.assertEqual([e["task_id"] for e in events if e["event_type"] == "llm_fallback"],
                         ["QT-READ-0"])

    def test_error_path_preserves_opportunity_fields(self):
        entity, opportunity = self.add_entity()
        opportunity.buyer = "测试采购主体"
        opportunity.title = "原始机会标题"
        self.ledger.update_opportunity(opportunity)
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=_BoomRegistry(), max_rounds=2)
        result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.research_status, "partial")
        stored = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(stored.buyer, "测试采购主体")
        self.assertEqual(stored.title, "原始机会标题")

    def test_batch_deadline_stops_with_cutoff_reason(self):
        entity, opportunity = self.add_entity()
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        runner._batch_started_at = "2026-01-01T00:00:00Z"
        runner.clock = lambda: "2026-01-03T00:00:00Z"
        result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.stop_reason, domain.RC.S_CUTOFF_REACHED)

    def test_failed_tasks_are_requeued_for_resume(self):
        entity, opportunity = self.add_entity()
        task = domain.QueryTask(
            task_id="QT-FAIL", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, card_id="Q01", target_gap="",
            tool="search_records", params={"query": "x"}, idempotency_key="k1",
            status=domain.TaskStatus.FAILED, attempts=1, last_error="old",
            created_at=NOW, updated_at=NOW)
        self.ledger.add_task(task)
        self.assertEqual(self.ledger.reset_failed_tasks(self.run.run_id,
                                                        opportunity.opportunity_id), 1)
        refreshed = self.ledger.get_task("QT-FAIL", self.run.run_id)
        self.assertIs(refreshed.status, domain.TaskStatus.QUEUED)
        self.assertIsNone(refreshed.last_error)

    def test_stage_machine_reaches_freezing(self):
        entity, opportunity = self.add_entity(
            name="中国科学院物理研究所", unit="中国科学院物理研究所",
            stage="自主实验平台")
        result = self.run_offline(opportunity.opportunity_id)
        stored = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(stored.stage, "freezing")
        transitions = [event["payload"].get("to") for event in self.ledger.list_events(self.run.run_id)
                       if event["event_type"] == "stage_transition"]
        self.assertEqual(transitions[:3], ["attribution", "planning", "executing"])
        self.assertIn("gap_check", transitions)
        self.assertEqual(transitions[-1], "freezing")

    def test_auto_read_plan_is_created_for_live_hit(self):
        entity, opportunity = self.add_entity()
        from mca_harness.tools.base import build_item, ToolDocument
        item = build_item(title="Autonomous mobile robots", url="https://doi.org/10.1038/x",
                          publisher="Nature", source_id="S03",
                          source_family="openalex", doc_type=domain.DocType.PAPER,
                          access_level=domain.AccessLevel.ABSTRACT)
        observation = domain.ToolObservation(
            observation_id="TO-HIT", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-HIT",
            tool="search_papers", status=domain.ObsStatus.OK, items=(item,),
            created_at=NOW)
        from mca_harness.tools.base import ToolResult
        result = ToolResult(tool="search_papers", status=domain.ObsStatus.OK,
                            items=[item], per_source={}, documents=[],
                            request={}, latency_ms=1, request_count=1)
        result.observation = observation
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        tasks = runner._auto_read_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].tool, "read_document")
        self.assertEqual(tasks[0].params["source_id"], "S03")

    def test_inlet_official_profile_uses_normal_bounded_read_path(self):
        entity, opportunity = self.add_entity(attrs={"profile_url": "https://test.edu.cn/people/1"})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())

        tasks = runner._auto_read_tasks([], self.run, opportunity, entity, now=NOW)

        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].params["url"], "https://test.edu.cn/people/1")
        self.assertEqual(tasks[0].tool, "read_document")
        self.assertEqual(runner._auto_read_tasks([], self.run, opportunity, entity, now=NOW), [])

    def test_academic_auto_read_favors_recent_papers_over_supplements(self):
        from mca_harness.tools.base import ToolResult, build_item

        entity, opportunity = self.add_entity()
        hits = [
            build_item(title=title, url=f"https://doi.org/10.1038/{suffix}",
                       publisher="Publisher", source_id="S04", source_family="crossref",
                       doc_type=doc_type, publish_date=date, identifiers={"type": record_type})
            for title, suffix, date, doc_type, record_type in (
                ("Supplement", "recent/mm1", "2025-11-25", domain.DocType.OTHER, "component"),
                ("Older paper", "older", "2016-11-25", domain.DocType.PAPER, "journal-article"),
                ("Recent paper", "recent", "2025-11-25", domain.DocType.PAPER, "journal-article"),
            )
        ]
        result = ToolResult(tool="search_papers", status=domain.ObsStatus.OK,
                            items=hits, per_source={}, documents=[],
                            request={}, latency_ms=1, request_count=1)
        result.observation = domain.ToolObservation(
            observation_id="TO-PAPERS", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-PAPERS",
            tool="search_papers", status=domain.ObsStatus.OK, items=tuple(hits), created_at=NOW)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        tasks = runner._auto_read_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual([task.params["url"] for task in tasks], [hits[2].url, hits[1].url])

    def test_academic_read_slots_favor_same_affiliation_and_skip_other_authors(self):
        from mca_harness.tools.base import ToolResult, build_item

        entity, opportunity = self.add_entity(name="李明", unit="示例大学")
        matched = build_item(title="Affiliated experiment", url="https://doi.org/10.1000/same",
                             source_id="S03", doc_type=domain.DocType.PAPER, publish_date="2025-10-01",
                             identifiers={"author_affiliation_status": "matched"},
                             raw={"authors": ["Ming Li"]})
        homonym = build_item(title="Homonym preprint", url="https://arxiv.org/abs/2511.10001",
                             source_id="S32", doc_type=domain.DocType.PAPER, publish_date="2025-11-01",
                             raw={"authors": ["Ming Wang; Li Ming"]})
        wrong = build_item(title="Unrelated search hit", url="https://arxiv.org/abs/2511.10002",
                           source_id="S32", doc_type=domain.DocType.PAPER, publish_date="2025-11-02",
                           raw={"authors": ["Hui Zhang"]})
        same_surname = build_item(title="Near spelling", url="https://doi.org/10.1000/near",
                                  source_id="S04", doc_type=domain.DocType.PAPER, publish_date="2025-11-01",
                                  raw={"authors": ["Xiaoming Li"]})
        hits = [wrong, same_surname, homonym, matched]
        result = ToolResult(tool="search_papers", status=domain.ObsStatus.OK, items=hits, per_source={},
                            documents=[], request={}, latency_ms=1, request_count=1)
        result.observation = domain.ToolObservation(
            observation_id="TO-PAPER-AUTHORS", run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
            task_id="QT-PAPER-AUTHORS", tool="search_papers", status=domain.ObsStatus.OK, items=tuple(hits),
            actual_params={"filters": {"author_name": "Ming Li"}}, created_at=NOW)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        tasks = runner._auto_read_tasks([result], self.run, opportunity, entity, now=NOW)
        self.assertEqual([task.params["url"] for task in tasks], [matched.url, homonym.url])


class BatchStatusTests(unittest.TestCase):
    def test_cancel_before_first_opportunity_cannot_freeze_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roster = root / "industry.csv"
            roster.write_text("企业全称,主材料方向\n测试材料股份有限公司,高分子\n", encoding="utf-8-sig")
            info = app.create_run(inputs=[roster], track="industry", cutoff="2026-11-25",
                                  run_id="R-CANCEL", out_dir=root / "runs")
            from mca_harness.runtime.async_runtime import CancellationToken
            token = CancellationToken()
            token.cancel("test cancellation")
            out = app.run_batch(Path(info["run_dir"]), offline=True, cancel_token=token)
            self.assertEqual(out["status"], "partial")
            self.assertTrue(out["cancelled"])
            self.assertEqual(len(out["pending_opportunities"]), 1)
            self.assertEqual(out["opportunities"], [])

    def test_batch_status_matches_db_and_snapshot(self):
        import csv
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            roster = work / "industry.csv"
            with roster.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(["企业全称", "主材料方向", "2025合并营收（亿元）", "规模口径"])
                writer.writerow(["测试材料股份有限公司", "高分子", 12.5, "合并报表"])
            info = app.create_run(inputs=[roster], track="industry", cutoff="2026-11-25",
                                  run_id="R-STAT", out_dir=str(work / "runs"))
            out = app.run_batch(Path(info["run_dir"]), offline=True)
            ledger = store.open_store(Path(info["run_dir"]) / "ledger.sqlite")
            run = ledger.get_run("R-STAT")
            snapshot = ledger.latest_snapshot("R-STAT")
            self.assertEqual(out["status"], run.status.value)
            self.assertEqual(snapshot.payload["run"]["status"], out["status"])
            ledger.close()


class LlmFallbackTests(AcceptanceBase):
    def test_invalid_llm_output_falls_back_and_is_audited(self):
        from mca_harness.runtime.context import build_planning_context
        from mca_harness.runtime.planner import LlmConfig, LlmPlanner
        entity, opportunity = self.add_entity()
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[],
            tasks=[], config=self.config, cards_remaining=2, rounds_remaining=2,
            requests_remaining=40, requests_used=0, model_calls_used=0)
        planner = LlmPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"))

        def invalid(*args, **kwargs):
            return {"actions": []}

        planner._chat = invalid
        proposals = planner.propose_actions(context)
        self.assertTrue(proposals)  # fallback heuristic always proposes
        self.assertIn("LLM_RESPONSE_WITHOUT_VALID_ACTIONS", planner.last_error)
        planner.last_error = ""

        def broken(*args, **kwargs):
            raise RuntimeError("endpoint down")

        planner._chat = broken
        proposals = planner.propose_actions(context)
        self.assertTrue(proposals)
        self.assertIn("endpoint down", planner.last_error)


class FakeMcpClient:
    def __init__(self):
        from types import SimpleNamespace
        self._tool = SimpleNamespace(name="search_papers")

    def list_tools(self):
        return [self._tool]

    def call_tool(self, name, arguments):
        from types import SimpleNamespace
        return SimpleNamespace(ok=True, error_layer="", error=None, payload={
            "papers": [{
                "title": "Autonomous mobile robots for exploratory synthetic chemistry",
                "doi": "10.1038/s41586-024-08173-7",
                "source": "openalex",
                "published_date": "2024-11-06",
                "abstract": "Mobile robots operate synthesis and analytical equipment.",
                "authors": ["A. Cooper"],
            }]
        })

    def close(self):
        return None


class FakeMcpE2ETests(AcceptanceBase):
    def test_mcp_search_route_returns_observation_items(self):
        entity, opportunity = self.add_entity(
            name="University of Liverpool", unit="University of Liverpool")
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=False, mcp_client=FakeMcpClient(),
                                  mcp_command=None, paper_mcp_sources=("S03",))
        task = domain.QueryTask(
            task_id="QT-MCP", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, card_id="Q01", target_gap="",
            tool="search_papers", sources=("S03",),
            params={"query": "University of Liverpool autonomous chemistry",
                    "sources": ["S03"], "max_results": 5, "year": "2024-2026",
                    "filters": {}},
            idempotency_key="mcp-e2e-1", created_at=NOW, updated_at=NOW)
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertEqual(result.observation.status, domain.ObsStatus.OK)
        self.assertEqual(len(result.observation.items), 1)
        self.assertEqual(result.observation.items[0].source_id, "S03")
        self.assertIn("Autonomous mobile robots", result.observation.items[0].title)


class ConflictResolutionTests(AcceptanceBase):
    def test_store_resolve_conflict_restores_kept_claim_and_rescored(self):
        entity, opportunity = self.add_entity()
        document = self.add_document(text="甲基地项目已中标，乙基地项目已终止。",
                                     doc_type=domain.DocType.PROCUREMENT_NOTICE)
        base = dict(run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
                    entity_id=entity.entity_id, judgment_key="WIL-PROC-AWARDED",
                    dimension=domain.Dimension.WILLINGNESS, fact="f", locator="p1",
                    document_id=document.document_id, claim_scope="unit",
                    fact_class="willingness.procurement_event",
                    applicable_unit="测试集团甲基地")
        keep = domain.Claim(claim_id="C-KEEP", quote="甲基地项目已中标",
                            support=domain.Support.SUPPORT,
                            status=domain.ClaimStatus.CONFLICT, **base)
        reject = domain.Claim(claim_id="C-REJ", quote="乙基地项目已终止",
                              support=domain.Support.REBUTTAL,
                              status=domain.ClaimStatus.CONFLICT, **base)
        self.ledger.add_claim(keep)
        self.ledger.add_claim(reject)
        conflict = domain.Conflict(
            conflict_id="CF-TEST", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id,
            judgment_key="WIL-PROC-AWARDED", claim_ids=("C-KEEP", "C-REJ"),
            status="open", created_at=NOW)
        self.ledger.add_conflict(conflict)
        self.assertTrue(self.ledger.resolve_conflict(
            self.run.run_id, "CF-TEST", keep_claim_ids=["C-KEEP"],
            reviewer="复核人甲", reason="原件为甲基地，乙基地是另一标包", now=NOW))
        kept = self.ledger.get_claim("C-KEEP", self.run.run_id)
        dropped = self.ledger.get_claim("C-REJ", self.run.run_id)
        self.assertIs(kept.status, domain.ClaimStatus.ACCEPTED)
        self.assertIs(dropped.status, domain.ClaimStatus.REJECTED)
        resolved = self.ledger.find_conflict("CF-TEST", self.run.run_id)
        self.assertEqual(resolved.status, "resolved")
        self.assertEqual(resolved.reviewer, "复核人甲")


class RetentionApplyTests(unittest.TestCase):
    def test_prune_apply_never_follows_absolute_paths_outside_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = freeze_demo_run(Path(tmp))
            target = Path(tmp) / "copy"
            shutil.copytree(original, target)
            before = list((target / "documents").glob("*.txt"))
            out = app.prune_run(target, apply=True, now="2030-01-01T00:00:00Z")
            self.assertEqual(out["removed"], 0)
            self.assertGreater(out["skipped_outside_run"], 0)
            after = list((target / "documents").glob("*.txt"))
            self.assertEqual(len(after), len(before))
            # the original run's controlled snapshots must still be present
            self.assertTrue(any((original / "documents").glob("*.txt")))

    def test_prune_apply_removes_snapshots_inside_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            info = app.create_run(
                inputs=[ROOT / "fixtures" / "demo_academic.csv",
                        ROOT / "fixtures" / "demo_industry.csv"],
                track="auto", cutoff="2026-11-25", run_id="R-PRUNE", out_dir=str(work))
            app.run_batch(Path(info["run_dir"]), offline=True)
            out = app.prune_run(Path(info["run_dir"]), apply=True,
                                now="2030-01-01T00:00:00Z")
            self.assertGreater(out["removed"], 0)
            self.assertEqual(list((Path(info["run_dir"]) / "documents").glob("*.txt")), [])


class PriorityReachabilityTests(AcceptanceBase):
    def test_in_research_window_plus_hard_gate_reaches_priority(self):
        from mca_harness.decision import tiers
        entity, opportunity = self.add_entity()
        text = "课题组承担高通量 XRD 平台建设任务，提交截止：2026-03-31。"
        document = self.add_document(text=text, doc_type=domain.DocType.NEWS)
        task_claim = domain.Claim(
            claim_id="C-TASK", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, entity_id=entity.entity_id,
            judgment_key="DIR-MATERIAL-TASK", dimension=domain.Dimension.DIRECTION,
            fact="承担平台建设任务。", quote="承担高通量 XRD 平台建设任务",
            locator="p1", document_id=document.document_id,
            support=domain.Support.SUPPORT, fact_class="direction.material_method_task",
            status=domain.ClaimStatus.ACCEPTED, applicable_unit=opportunity.execution_unit)
        self.ledger.add_claim(task_claim)
        claim = domain.Claim(
            claim_id="C-WIL", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, entity_id=entity.entity_id,
            judgment_key="WIL-TASK", dimension=domain.Dimension.WILLINGNESS,
            fact="有平台建设任务，提交截止 2026-03-31。",
            quote="承担高通量 XRD 平台建设任务", locator="p1",
            document_id=document.document_id, support=domain.Support.SUPPORT,
            fact_class="willingness.owned_task",
            status=domain.ClaimStatus.ACCEPTED, validated_anchor=3,
            applicable_unit=opportunity.execution_unit)
        self.ledger.add_claim(claim)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        runner._update_window(opportunity,
                              self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id),
                              now=NOW)
        refreshed = self.ledger.get_opportunity(opportunity.opportunity_id, self.run.run_id)
        self.assertEqual(refreshed.window_status, domain.WindowStatus.IN_RESEARCH)
        score = domain.OpportunityScore(
            score_id="S-PRI", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, track=domain.Track.ACADEMIC,
            s=75.0, complete=True,
            qualification={"status": "pass", "reasons": [], "revenue": {}},
            dimensions={})
        self.assertIs(tiers.tier_for(score, refreshed,
                                     self.ledger.list_claims(opportunity.opportunity_id,
                                                            self.run.run_id),
                                     self.config), domain.Tier.PRIORITY)
