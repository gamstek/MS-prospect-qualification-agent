"""Frozen issuer discovery through real follow-up, search and reader paths."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain as d
from mca_harness import util
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import (
    ConnectorContext,
    HttpRequest,
    HttpResponse,
    SearchRequest,
    scheduled_transport,
)
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.industry_originals import issuer_original_routes
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import BochaSearchProvider
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_scoring import make_doc

ISSUER = "江苏星辰材料科技股份有限公司"
ALIAS = "星辰材料"
HOST = "www.issuer.example.cn"
PROFILE = f"https://{HOST}/research"
FILING = "https://static.cninfo.com.cn/finalpage/2026-08-27/223456.PDF"
NOTICE = "https://environment.example.gov.cn/notice/123"
ANNUAL = "https://static.cninfo.com.cn/finalpage/2026-04-22/123456.PDF"


class IndustryRecoveryTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.op = self.add_entity(
            track=d.Track.INDUSTRY, name=ISSUER, unit=ISSUER, attrs={"stock_code": "688123"}
        )
        policy = self.config.policy
        self.policy = replace(
            policy,
            raw={**policy.raw, "allowed_domains": (*policy.allowed_domains, "issuer.example.cn")},
        )
        config = replace(self.config, policy=self.policy)
        self.queries: list[str] = []
        self.reads: list[str] = []
        self.body = ""
        self.pages: list[dict[str, str]] = []
        transport = scheduled_transport(self.transport)
        self.connector = BochaSearchConnector(
            provider=BochaSearchProvider(api_key="offline", transport=transport)
        )
        registry = ToolRegistry(
            config,
            self.policy,
            self.ledger,
            {
                "search": self.connector,
                "reader": DocumentReaderConnector(DocumentReader(self.policy, transport=transport)),
            },
            transport_accounting=True,
        )
        self.runner = ResearchRunner(
            config=config, store=self.ledger, registry=registry, clock=lambda: NOW, max_workers=1
        )
        self.doc = make_doc(
            "annual",
            run_id=self.run.run_id,
            source_id="S11",
            url=ANNUAL,
            title=f"{ISSUER}2025年年度报告",
            doc_type=d.DocType.ANNUAL_REPORT,
            publish_date="2026-04-22",
        )
        self.cover = f"{ISSUER}\n股票代码：688123\n公司网址 https://{HOST}/"
        self.ledger.record_observation(
            d.ToolObservation(
                "annual-read",
                self.run.run_id,
                self.op.opportunity_id,
                "read",
                "read_document",
                document_ids=("annual",),
            ),
            [self.doc],
            {"annual": self.cover},
        )
        item = d.ObservationItem(
            "annual-hit",
            "年度报告",
            publisher=ALIAS,
            source_id="S11",
            url=ANNUAL,
            identifiers={"provider": "cninfo", "stock_code": "688123"},
        )
        self.ledger.record_observation(
            d.ToolObservation(
                "annual-search",
                self.run.run_id,
                self.op.opportunity_id,
                "search",
                "search_records",
                items=(item,),
            )
        )

    def transport(self, request: HttpRequest) -> HttpResponse:
        if request.method == "POST":
            self.queries.append(json.loads(request.body)["query"])
            body = json.dumps({"data": {"webPages": {"value": self.pages}}})
            return HttpResponse(200, body.encode(), {}, request.url)
        self.reads.append(request.url)
        if request.url == FILING:
            return HttpResponse(200, b"%PDF-1.7", {"Content-Type": "application/pdf"}, FILING)
        page = f"<html><body><article><p>{self.body}</p></article></body></html>"
        return HttpResponse(
            200, page.encode(), {"Content-Type": "text/html; charset=utf-8"}, request.url
        )

    def trace(self, stage: str) -> list[str]:
        """Select one offered stage and let the host reconstruct and read it."""
        obs = self.ledger.list_observations(self.run.run_id, self.op.opportunity_id)
        specs = self.runner._industry_original_specs(self.run, self.op, self.entity, obs)
        card, source, gap, query, proof, params = next(s for s in specs if s[4]["stage"] == stage)
        task = d.QueryTask(
            stage,
            self.run.run_id,
            self.op.opportunity_id,
            card,
            gap,
            "search_records",
            sources=(source,),
            params={**params, "query": query, "evidence_followup": proof},
            idempotency_key=stage,
        )
        self.ledger.add_task(task)
        errors: list[str] = []
        args = (self.run, self.op, self.entity)
        results = self.runner._execute_tasks([task], *args, 1, now=NOW, errors=errors)
        self.assertFalse(errors)
        self.assertEqual(results[0].observation.request_count, 1, results[0].observation)
        self.runner._persist_execution(results[0], (), self.run, self.op, 1, now=NOW)
        hits = results[0].observation.items
        self.assertTrue(all(hit.access_level == d.AccessLevel.METADATA for hit in hits))
        reads = self.runner._auto_read_tasks(results, *args, now=NOW, followup_search=task)
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=[self.body]):
            opened = self.runner._execute_tasks(reads, *args, 1, now=NOW, errors=errors)
        self.assertFalse(errors)
        for result in opened:
            self.assertEqual(result.observation.request_count, 1, result.observation)
            self.runner._persist_execution(result, (), self.run, self.op, 1, now=NOW)
            (doc,) = result.documents
            self.assertIn(util.nfkc(self.body), self.ledger.get_document_text(doc.document_id))
        return [item.url for item in hits]

    def test_originals_use_one_search_and_one_linked_read_each(self) -> None:
        recovered = []
        for stage, url, title, snippet in (
            ("official_profile", PROFILE, "分析测试中心 - 星辰材料", "获CNAS实验室认可"),
            (
                "environmental_pilot",
                NOTICE,
                "建设项目环境影响报告表受理公示",
                f"{ISSUER}新材料研发中心建设项目",
            ),
            (
                "investment_archive",
                FILING,
                "星辰材料：关于部分募投项目延期的公告",
                "证券代码：688123",
            ),
        ):
            self.pages = [{"name": title, "url": url, "summary": snippet}]
            self.body = f"{ISSUER}。{title}。{snippet}。研发中心建设项目开展样品检测。"
            recovered.extend(self.trace(stage))
        self.assertEqual(len(self.queries), 3)
        self.assertEqual(recovered, [PROFILE, NOTICE, FILING], self.queries)
        self.assertEqual(self.reads, recovered)
        self.assertEqual(
            self.queries,
            [
                f'"{ALIAS}" 研发 检测 site:{HOST}',
                f'"{ISSUER}" 研发中心 环境影响 site:gov.cn',
                f'688123 "{ALIAS}" 募投项目 site:cninfo.com.cn',
            ],
        )
        events = self.ledger.list_events(self.run.run_id, opportunity_id=self.op.opportunity_id)
        self.assertEqual(sum(e["event_type"] == "upstream_request_started" for e in events), 6)
        usage = self.ledger.budget_used(self.run.run_id, self.op.opportunity_id)
        self.assertEqual(usage["requests"], 6)
        self.assertFalse(self.ledger.list_claims(self.op.opportunity_id, self.run.run_id))

    def test_company_profile_table_labels_and_ambiguous_or_disallowed_hosts(self) -> None:
        def domain(text: str) -> str | None:
            routes = issuer_original_routes(self.doc, text, ISSUER, self.policy)
            return routes.get("official_profile", {}).get("domain")

        for row in (
            f"公司国际互联网网址：http://{HOST}/index.html",
            f"| 公司的互联网网址 | {HOST} |",
            f"公司网站\nhttps://{HOST}",
            f"公司官方网址 {HOST}",
        ):
            self.assertEqual(domain(row), HOST)
        self.assertIsNone(domain(f"子公司网址 {HOST}"))
        self.assertIsNone(domain(f"公司网址 {HOST}\n公司网址 different.example.org"))
        self.assertIsNone(domain(f"公司网址 {HOST}@different.example.org"))
        self.assertEqual(domain(f"公司网址 {HOST}.example.org"), "gov.cn")
        self.assertFalse(issuer_original_routes(self.doc, self.cover, "另一法人", self.policy))

    def test_wrong_subject_or_project_is_not_a_read_candidate(self) -> None:
        for stage, url, rejected in (
            (
                "official_profile",
                PROFILE,
                (
                    ("分析测试中心", "获实验室认可"),
                    ("分析测试中心 - 新星辰材料", ""),
                    ("分析测试中心 - 星辰材料研究院有限公司", ""),
                    ("星辰材料研发中心", "子公司开展材料试验"),
                    ("星辰材料东部基地研发中心", ISSUER),
                    ("星辰材料研发中心", "证券代码：688124"),
                    ("技术创新 - 星辰材料", "产品发布"),
                ),
            ),
            (
                "environmental_pilot",
                NOTICE,
                (
                    ("环境影响报告表受理公示", f"{ISSUER}生产线项目；另一企业研发中心项目"),
                    ("环境影响报告表受理公示", f"{ISSUER}子公司研发中心建设项目"),
                    ("关于生产线项目环境影响报告表批复", f"{ISSUER}分析测试中心建设项目"),
                ),
            ),
            (
                "investment_archive",
                FILING,
                (
                    ("星辰材料：募投项目延期公告", "证券代码：688124"),
                    ("星辰材料：募投项目延期公告", ""),
                    ("星辰材料：关于子公司募投项目延期的公告", "证券代码：688123"),
                    ("星辰材料：董事会公告", "证券代码：688123"),
                ),
            ),
        ):
            self.pages = [
                {"name": title, "url": url, "summary": snippet} for title, snippet in rejected
            ]
            self.pages.append({"name": f"{ISSUER}研发中心", "url": f"{NOTICE}/other"})
            if stage == "official_profile":
                self.pages.append(
                    {"name": "星辰材料研发中心", "url": f"https://sub.{HOST}/research"}
                )
            self.assertFalse(self.trace(stage), stage)
        self.assertEqual(len(self.queries), 3)
        self.assertFalse(self.reads)

    def test_environmental_query_uses_only_a_facility_type_from_the_issuer(self) -> None:
        for line, topic in (
            ("本公司正在建设分析测试中心", "分析测试中心"),
            (f"{ISSUER}扩建中试平台", "中试"),
            ("子公司拟建设实验室", "研发中心"),
            ("本公司西部基地扩建中试线", "研发中心"),
        ):
            routes = issuer_original_routes(self.doc, line, ISSUER, self.policy)
            self.assertEqual(routes["environmental_pilot"]["query"], f'"{ISSUER}" {topic} 环境影响')

    def test_issuer_scope_cannot_be_reused_by_site_buyer_or_project(self) -> None:
        ctx = ConnectorContext(store=self.ledger, policy=self.policy, run_id=self.run.run_id)
        for change in (
            {"opportunity_type": "site_research"},
            {"opportunity_type": "project_research"},
            {"execution_unit": "其他执行方"},
            {"parent_opportunity_id": "parent"},
            {"site": "北方基地"},
            {"buyer": "子公司"},
            {"project_ref": "PRJ-01"},
            {"lot_ref": "LOT-01"},
        ):
            request = SearchRequest(
                query=ISSUER,
                sources=("S29",),
                card_id="Q08",
                track="industry",
                entity=self.entity.to_dict(),
                opportunity={**self.op.to_dict(), **change},
                filters={
                    "verified_industry_original": {"kind": "official_profile", "domain": HOST}
                },
            )
            result = self.connector.search(request, ctx)
            self.assertEqual(result.status, d.ObsStatus.BLOCKED)
            self.assertEqual(result.request_count, 0)
        self.assertFalse(self.queries)

    def test_issuer_full_name_survives_wrapping_but_an_unverified_alias_does_not(self) -> None:
        item = d.ObservationItem(
            "ambiguous",
            "公告",
            publisher="星辰",
            source_id="S11",
            url=ANNUAL,
            identifiers={"provider": "cninfo", "stock_code": "688123"},
        )
        self.ledger.record_observation(
            d.ToolObservation(
                "alias-conflict",
                self.run.run_id,
                self.op.opportunity_id,
                "other",
                "search_records",
                items=(item,),
            )
        )
        self.pages = [
            {"name": "分析测试中心 - 星辰材料", "url": f"{PROFILE}/other"},
            {
                "name": "技术创新",
                "summary": "江苏星辰材料 科技股份有限公司设立研发中心",
                "url": PROFILE,
            },
        ]
        self.body = f"{ISSUER}设立研发中心，分析测试中心开展样品检测。"
        self.assertEqual(self.trace("official_profile"), [PROFILE])
        self.assertEqual(self.queries, [f'"{ISSUER}" 研发 检测 site:{HOST}'])
        self.assertEqual(self.reads, [PROFILE])
