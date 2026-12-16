"""Exercise Q09 → Q13 through the runner with a frozen CNINFO transport."""

from __future__ import annotations

import json
from unittest.mock import patch
from urllib.parse import parse_qs

from mca_harness import domain as d
from mca_harness.runtime.lead_followup import disclosure_period, disclosure_search
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import (
    ConnectorContext,
    HttpRequest,
    HttpResponse,
    SearchRequest,
    scheduled_transport,
)
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.cninfo import (
    ARCHIVE_URL,
    SEARCH_URL,
    CninfoConnector,
    disclosure_terms,
    disclosure_title,
)
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_lead_followup import EmptySearch
from tests.test_scoring import make_doc

ISSUER = "东部模拟新材股份有限公司"
SYMBOL = "模拟新材"
CODE = "000001"
ANNUAL = "finalpage/2026-04-01/100.pdf"
REPORT = "finalpage/2026-04-01/101.pdf"


def filing(title: str, path: str = REPORT, **values: str) -> dict[str, str]:
    return {
        "secCode": CODE,
        "secName": SYMBOL,
        "announcementTitle": title,
        "adjunctUrl": path,
        **values,
    }


class IssuerDisclosureTests(AcceptanceBase):
    def test_runner_follows_cited_report_with_one_search_and_one_read(self) -> None:
        _, op = self.add_entity(
            track=d.Track.INDUSTRY, name=ISSUER, unit=ISSUER, attrs={"stock_code": CODE + ".SZ"}
        )
        title = f"{SYMBOL}2025社会责任报告"
        queries: list[dict[str, list[str]]] = []
        reads: list[str] = []

        def send(request: HttpRequest) -> HttpResponse:
            if request.method == "POST":
                self.assertEqual(request.url, SEARCH_URL)
                fields = parse_qs(request.body.decode())
                queries.append(fields)
                records = []
                if fields.get("category"):
                    records = [filing("2025年年度报告", ANNUAL)]
                elif "社会责任报告" in fields["searchkey"][0]:
                    records = [
                        filing(title, secCode="000002"),
                        filing(title, secName="其他公司"),
                        filing("其他公司2025社会责任报告"),
                        filing("2024年度ESG报告"),
                        filing(title + "摘要"),
                        filing(title, "finalpage/2026-11-26/102.pdf"),
                        filing(title, "finalpage/2026-04-01/103.html"),
                        filing(title),
                    ]
                body = json.dumps({"totalAnnouncement": len(records), "announcements": records})
                return HttpResponse(200, body.encode(), {}, request.url)
            reads.append(request.url)
            pdf = b"%PDF-" + request.url.rsplit("/", 1)[-1].encode()
            return HttpResponse(200, pdf, {"Content-Type": "application/pdf"}, request.url)

        def pages(body: bytes, **kwargs: object) -> list[str]:
            if body == b"%PDF-100.pdf":
                return [f"{ISSUER}\n2025年年度报告\n证券代码：{CODE}\n详见《{title}》。"]
            return [f"{ISSUER}\n2025社会责任报告\n集团质量体系覆盖试样检验及追溯。"]

        transport = scheduled_transport(send)
        registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "search": BochaSearchConnector(provider=EmptySearch()),
                "reader": DocumentReaderConnector(
                    DocumentReader(self.config.policy, transport=transport)
                ),
                "cninfo": CninfoConnector(transport=transport),
            },
            transport_accounting=True,
        )
        runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            clock=lambda: NOW,
            max_workers=1,
        )
        with patch("mca_harness.tools.reader._extract_pdf_pages", side_effect=pages):
            outcome = runner.run_opportunity(op.opportunity_id)
        self.assertFalse(outcome.errors)
        tasks = self.ledger.list_tasks(op.opportunity_id, op.run_id)
        (search,) = [
            task
            for task in tasks
            if task.params.get("evidence_followup", {}).get("kind") == "issuer_disclosure"
        ]
        self.assertEqual((search.card_id, search.sources), ("Q13", ("S11",)))
        (followup,) = [q for q in queries if q["searchkey"] == [f"{ISSUER} 2025 社会责任报告"]]
        self.assertNotIn("category", followup)
        self.assertEqual(followup["seDate"], ["2025-01-01~2026-11-25"])
        observations = self.ledger.list_observations(op.run_id, op.opportunity_id)
        (obs,) = [obs for obs in observations if obs.task_id == search.task_id]
        self.assertEqual(obs.actual_params["filters"]["annual_publisher"], SYMBOL)
        route = obs.actual_params["discovery_routes"]["S11"]
        self.assertEqual(route["searches"], [{"query": route["query"], "returned": 8, "count": 1}])
        self.assertEqual(obs.request_count, 1)
        self.assertEqual(reads, [ARCHIVE_URL + ANNUAL, ARCHIVE_URL + REPORT])
        events = self.ledger.list_events(op.run_id, opportunity_id=op.opportunity_id)
        sent = [e for e in events if e["event_type"] == "upstream_request_started"]
        usage = self.ledger.budget_used(op.run_id, op.opportunity_id)
        self.assertEqual(len(sent), len(queries) + len(reads))
        self.assertEqual(usage["requests"], len(sent))
        self.assertEqual(len({e["payload"]["reservation_id"] for e in sent}), len(sent))
        (report,) = [
            doc for doc in self.ledger.list_documents(op.run_id) if doc.url == ARCHIVE_URL + REPORT
        ]
        self.assertEqual(report.doc_type, d.DocType.OTHER)
        self.assertIn("集团质量体系", self.ledger.get_document_text(report.document_id))
        self.assertFalse(self.ledger.list_claims(op.opportunity_id, op.run_id))

    def test_formal_titles_and_referenced_search_terms(self) -> None:
        for title in (
            "2025年可持续发展报告",
            "2025年度企业社会责任报告（中文版）",
            "2025社会责任报告",
            "2025 年 E S G 报告",
            "2025年度环境、社会及公司治理（ESG）报告",
            "2025年环境、社会和治理报告",
            "2025年环境、社会及管治报告",
            "2025年度社会责任暨可持续发展报告",
            "2025年可持续发展报告（暨社会责任报告）",
            "社会责任报告（2025年度）",
        ):
            with self.subTest(title=title):
                self.assertTrue(disclosure_title(f"{SYMBOL}：{title}", "2025", {SYMBOL}))
        self.assertEqual(
            disclosure_terms("详见《2025年度ESG报告》。", "2025", {SYMBOL}), "2025年度 ESG报告"
        )
        self.assertEqual(
            disclosure_terms("《其他公司2025年ESG报告》《2024年ESG报告》", "2025", {SYMBOL}),
            "2025年 可持续发展报告",
        )

    def test_reject_unrelated_period_language_and_non_report_documents(self) -> None:
        for title in (
            "2024-2025年ESG报告",
            "2025年半年度可持续发展报告",
            "2025年第一季度社会责任报告",
            "2025年度ESG报告（英文）",
            "2025年可持续发展报告（草案）",
            "2025年度ESG报告（征求意见稿）",
            "2025年可持续发展报告更正公告",
            "关于2025年度社会责任报告的议案",
            "2025年ESG报告鉴证报告",
            "2025年社会责任报告摘要",
            "2025年ESG报告（取消）",
            "2025年环境治理专项报告",
        ):
            with self.subTest(title=title):
                self.assertFalse(disclosure_title(title, "2025", {SYMBOL}))

    def test_conflicting_cover_code_or_summary_cannot_seed_lookup(self) -> None:
        doc = make_doc(doc_type=d.DocType.ANNUAL_REPORT, url=ARCHIVE_URL + ANNUAL)
        text = f"{ISSUER}\n2025年年度报告"
        self.assertFalse(disclosure_period(doc, text + "摘要", ISSUER))
        self.assertIsNone(
            disclosure_search(doc, text + "\n股票代码：000002", "2025", ISSUER, CODE, ())
        )

    def test_old_fiscal_year_and_cutoff_with_no_retry_on_empty(self) -> None:
        def send(request: HttpRequest) -> HttpResponse:
            self.assertEqual(parse_qs(request.body.decode())["seDate"], ["2020-01-01~2026-11-25"])
            return HttpResponse(200, b'{"totalAnnouncement":0}', {}, request.url)

        request = SearchRequest(
            query=f"{ISSUER} 2020年 可持续发展报告",
            card_id="Q13",
            year="2020",
            sources=("S11",),
            filters={"issuer_disclosure": True},
            entity={"canonical_name": ISSUER, "attrs": {"stock_code": CODE}},
        )
        ctx = ConnectorContext(now=NOW, store=self.ledger, run_id=self.run.run_id)
        result = CninfoConnector(transport=send).search(request, ctx)
        self.assertEqual((result.status, result.request_count), (d.ObsStatus.EMPTY, 1))
