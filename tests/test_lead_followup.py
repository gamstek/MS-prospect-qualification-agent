"""Exercise original recovery with a real runner, ledger and frozen transports."""

from __future__ import annotations

import json
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import parse_qs

from mca_harness import domain as d
from mca_harness import util
from mca_harness.runtime.lead_followup import exhausted_grant_routes
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpRequest, HttpResponse
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.cninfo import CninfoConnector
from mca_harness.tools.connectors.institution_directory import (
    InstitutionDirectoryConnector,
)
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_scoring import make_doc


class EmptySearch:
    name = "frozen"

    def search(self, query: str, *, count: int, domain: str) -> list[SearchHit]:
        return []


class LeadFollowupTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.pages: dict[str, str] = {}
        self.urls: list[str] = []
        provider = EmptySearch()
        registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "search": BochaSearchConnector(provider=provider),
                "institution_directory": InstitutionDirectoryConnector(
                    transport=self.transport, provider=provider
                ),
                "reader": DocumentReaderConnector(
                    DocumentReader(self.config.policy, transport=self.transport)
                ),
                "cninfo": CninfoConnector(transport=self.transport),
            },
        )
        self.runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            clock=lambda: NOW,
            max_workers=1,
        )

    def transport(self, request: HttpRequest) -> HttpResponse:
        self.urls.append(request.url)
        if request.method == "POST":
            query = parse_qs(request.body.decode())["searchkey"][0]
            body = self.pages.get(query, '{"totalAnnouncement":0,"announcements":[]}')
            return HttpResponse(200, body.encode(), {}, request.url)
        return HttpResponse(
            200,
            self.pages[request.url].encode(),
            {"Content-Type": "text/html; charset=utf-8"},
            request.url,
        )

    def original(self, op: d.Opportunity, doc: d.DocumentVersion, text: str) -> None:
        self.ledger.record_observation(
            d.ToolObservation(
                f"obs-{doc.document_id}",
                op.run_id,
                op.opportunity_id,
                f"task-{doc.document_id}",
                "read_document",
                document_ids=(doc.document_id,),
                created_at=NOW,
            ),
            [doc],
            {doc.document_id: text},
        )

    def paper(self, op: d.Opportunity, suffix: str, doi: str, codes: str) -> None:
        doc = make_doc(
            f"paper-{suffix}",
            run_id=op.run_id,
            source_id="S39",
            url=f"https://doi.org/{doi}",
            doc_type=d.DocType.PAPER,
            identifiers={"doi": doi},
        )
        self.original(
            op,
            doc,
            "Acknowledgments\nThis work was funded by the National "
            f"Natural Science Foundation of China ({codes}).",
        )
        self.ledger.add_claim(
            d.Claim(
                f"claim-{suffix}",
                op.run_id,
                op.opportunity_id,
                op.entity_id,
                judgment_key="DIR-IDENTITY",
                dimension=d.Dimension.DIRECTION,
                fact="已核论文归属",
                quote="已核论文归属",
                document_id=doc.document_id,
                locator="题名页",
                status=d.ClaimStatus.ACCEPTED,
                fact_class="direction.identity",
            )
        )

    def wave(self, entity: d.Entity, op: d.Opportunity, index: int) -> bool:
        errors: list[str] = []
        attempted = self.runner._run_evidence_followups(
            self.run,
            op,
            entity,
            index,
            now=NOW,
            errors=errors,
        )
        self.assertFalse(errors)
        return attempted

    def test_repeated_code_reaches_campus_table_without_promoting_a_duplicate_doi(
        self,
    ) -> None:
        entity, op = self.add_entity(name="测试甲", unit="示例大学")
        self.paper(op, "a", "10.1234/alpha", "52000101, 52000102")
        self.paper(op, "copy", "10.1234/alpha", "52000101")
        self.paper(op, "b", "10.1234/beta", "52000102")
        profile = "https://mat.fixture.edu.cn/szdw/demo.htm"
        award = "https://mat.fixture.edu.cn/research/award.htm"
        self.original(
            op,
            make_doc(
                "profile",
                run_id=op.run_id,
                url=profile,
                source_id="S33",
                title="测试甲",
                publisher="示例大学",
                doc_type=d.DocType.NEWS,
            ),
            "测试甲\n示例大学教授",
        )
        self.pages[profile] = (
            f'<html><body><a href="{award}">立项 52000102</a></body></html>'
        )
        self.pages[award] = """<html><head><title>自然科学基金项目立项</title>
            <meta name="citation_publication_date" content="2026-02-11"></head>
            <body><h1>自然科学基金项目立项</h1><p>发布日期：2026-02-11</p>
            <table><tr><th>批准号</th><th>项目名称</th><th>负责人</th>
            <th>依托单位</th><th>批准金额/万元</th></tr>
            <tr><td>52000101</td><td>邻行对照</td><td>测试乙</td><td>示例大学</td><td>99</td></tr>
            <tr><td>52000102</td><td>多孔材料实验</td><td>测试甲</td><td>示例大学</td>
            <td>48</td></tr></table></body></html>"""
        self.assertTrue(self.wave(entity, op, 0))
        tasks = self.ledger.list_tasks(op.opportunity_id, op.run_id)
        self.assertEqual(tasks[0].params["evidence_followup"]["identifier"], "52000102")
        self.assertTrue(self.wave(entity, op, 1))
        self.assertEqual(self.urls, [profile, award])
        claims = self.ledger.list_claims(op.opportunity_id, op.run_id)
        (grant,) = [c for c in claims if c.judgment_key == "PUR-UNIT-FUND"]
        self.assertEqual(grant.status, d.ClaimStatus.ACCEPTED)
        self.assertIn("48 万元", grant.fact)
        self.assertNotIn("99", grant.quote)
        self.assertFalse(self.wave(entity, op, 1))
        self.assertEqual(self.urls, [profile, award])

    def test_only_confirmed_empty_variants_converge_in_runner(self) -> None:
        def replay(label: str) -> tuple[int, int]:
            _, op = self.add_entity()
            self.paper(
                op, label, "10.1234/replay", "52000201, 52000202, 52000203, 52000204"
            )
            self.runner.run_opportunity(op.opportunity_id)
            tasks = self.ledger.list_tasks(op.opportunity_id, op.run_id)
            queries = [
                t
                for t in tasks
                if t.params.get("evidence_followup", {}).get("funding_acknowledgment")
            ]
            results = self.ledger.list_observations(op.run_id, op.opportunity_id)
            observed = [
                obs for obs in results if obs.task_id in {t.task_id for t in queries}
            ]
            self.assertTrue(all(obs.status is d.ObsStatus.EMPTY for obs in observed))
            self.assertFalse(
                any(
                    c.dimension == d.Dimension.PURCHASING_POWER
                    for c in self.ledger.list_claims(op.opportunity_id, op.run_id)
                )
            )
            return len(queries), sum(obs.request_count for obs in observed)

        with patch(
            "mca_harness.runtime.runner.exhausted_grant_routes", return_value=set()
        ):
            before = replay("control")
        after = replay("treatment")
        self.assertEqual(before, (8, 12))
        self.assertEqual(after, (4, 6))

    def test_failures_duplicates_and_partial_results_do_not_spend_empty_attempts(
        self,
    ) -> None:
        task = d.QueryTask(
            "a",
            "run",
            "op",
            "Q05",
            "",
            "search_records",
            ("S29",),
            {
                "evidence_followup": {
                    "identifier": "52000301",
                    "funding_acknowledgment": True,
                    "grant_priority": 1,
                    "stage": "grant_issuer",
                }
            },
        )
        obs = d.ToolObservation(
            "o",
            "run",
            "op",
            "a",
            "search_records",
            status=d.ObsStatus.EMPTY,
            per_source={"S29": {"status": "empty", "count": 0}},
        )
        for status in (
            d.ObsStatus.DEGRADED,
            d.ObsStatus.BLOCKED,
            d.ObsStatus.PARTIAL,
            d.ObsStatus.UNKNOWN_EMPTY,
        ):
            self.assertFalse(
                exhausted_grant_routes([task], [replace(obs, status=status)], 1)
            )
        self.assertFalse(exhausted_grant_routes([task], [obs, obs], 2))
        self.assertFalse(
            exhausted_grant_routes([task], [replace(obs, request_count=0)], 1)
        )
        self.assertEqual(
            exhausted_grant_routes([task], [obs], 1), {("grant_issuer", "")}
        )
        for changed in (
            replace(obs, stop_reason=d.RC.P_DUPLICATE_TASK),
            replace(obs, opportunity_id="other"),
            replace(obs, error="transport failure"),
            replace(obs, actual_params={"fixture_requests": 1}),
        ):
            self.assertFalse(exhausted_grant_routes([task], [changed], 1))
        hit = replace(obs, status=d.ObsStatus.OK, document_ids=("doc",))
        self.assertFalse(exhausted_grant_routes([task], [obs, hit], 1))

    def test_exhausted_route_keeps_new_strong_leads_and_respects_card_sources(
        self,
    ) -> None:
        entity, op = self.add_entity()
        self.paper(op, "base", "10.1234/abc", "52000301, 52000302")
        self.paper(op, "repeat", "10.1234/xyz", "52000302")

        def proposals() -> dict[str, str]:
            observations = self.ledger.list_observations(op.run_id, op.opportunity_id)
            specs = self.runner._evidence_followup_specs(
                self.run, op, entity, observations
            )
            return {
                proof["identifier"]: proof["stage"]
                for *_, proof, _params in specs
                if proof.get("funding_acknowledgment")
            }

        host = util.domain_of(self.config.source("S05").url)
        with patch(
            "mca_harness.runtime.runner.exhausted_grant_routes",
            return_value={("grant_issuer", host)},
        ):
            self.assertEqual(
                proposals(),
                {
                    "52000301": "grant_institution",
                    "52000302": "grant_issuer",
                },
            )
        card = self.config.cards["Q05"]
        with patch.dict(self.config.cards, {"Q05": replace(card, source_ids=("S33",))}):
            self.assertFalse(proposals())

    def test_annual_cover_routes_to_same_period_quality_disclosure(self) -> None:
        issuer = "测试材料股份有限公司"
        _, op = self.add_entity(
            track=d.Track.INDUSTRY,
            name=issuer,
            unit=issuer,
            attrs={"stock_code": "000001"},
        )
        self.original(
            op,
            make_doc(
                "annual",
                run_id=op.run_id,
                doc_type=d.DocType.ANNUAL_REPORT,
                source_id="S11",
                url="https://static.cninfo.com.cn/finalpage/2025-04-01/100.pdf",
                title=f"{issuer}2024年年度报告",
            ),
            f"{issuer}\n2024年年度报告\n研发项目与质量控制",
        )
        reports = [
            {
                "announcementTitle": f"测试材料{year}年可持续发展报告",
                "secCode": code,
                "secName": "测试材料",
                "adjunctUrl": f"finalpage/{date}/{index}.pdf",
            }
            for index, (year, date, code) in enumerate(
                (
                    (2023, "2024-04-01", "000001"),
                    (2024, "2025-04-01", "000002"),
                    (2024, "2027-01-01", "000001"),
                    (2024, "2025-04-01", "000001"),
                )
            )
        ]
        self.pages[f"{issuer} 2024年 可持续发展报告"] = json.dumps(
            {"totalAnnouncement": len(reports), "announcements": reports}
        )
        url = "https://static.cninfo.com.cn/finalpage/2025-04-01/3.pdf"
        self.pages[url] = "%PDF-1.7"
        page = f"{issuer}2024年可持续发展报告\n研发测试部门负责试样检验与质量追溯。"
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=[page]):
            self.runner.run_opportunity(op.opportunity_id)
        self.assertEqual(
            [value for value in self.urls if value.endswith(".pdf")], [url]
        )
        docs = self.runner._documents(op.run_id)
        (report,) = [doc for doc in docs.values() if doc.url == url]
        self.assertIn("研发测试部门", self.ledger.get_document_text(report.document_id))

    def test_industry_search_requires_named_cover_period_and_registered_source(
        self,
    ) -> None:
        issuer = "测试材料股份有限公司"
        entity, op = self.add_entity(track=d.Track.INDUSTRY, name=issuer, unit=issuer)

        def has_route() -> bool:
            obs = self.ledger.list_observations(op.run_id, op.opportunity_id)
            specs = self.runner._industry_original_specs(self.run, op, entity, obs)
            return any(row[4]["kind"] == "issuer_disclosure" for row in specs)

        annual = make_doc(
            "undated-cover",
            run_id=op.run_id,
            doc_type=d.DocType.ANNUAL_REPORT,
            source_id="S11",
            url="https://static.cninfo.com.cn/finalpage/2025-04-01/100.pdf",
        )
        self.original(op, annual, f"{issuer}\n年度报告\n发布日期 2025年4月1日")
        self.assertFalse(has_route())
        cover = f"{issuer}\n2024年年度报告"
        self.original(
            op, replace(annual, document_id="future", publish_date="2027-01-01"), cover
        )
        self.assertFalse(has_route())
        self.original(op, replace(annual, document_id="valid"), cover)
        self.assertTrue(has_route())
        card = self.config.cards["Q13"]
        with patch.dict(self.config.cards, {"Q13": replace(card, source_ids=("S40",))}):
            self.assertFalse(has_route())
