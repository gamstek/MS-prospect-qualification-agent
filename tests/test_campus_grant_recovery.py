"""Follow public grant links from two independently bound frozen originals."""

from dataclasses import replace

from mca_harness import domain
from mca_harness.runtime.academic_seeds import paper_funding_seeds
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpResponse, TransportError
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.institution_directory import InstitutionDirectoryConnector
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import AcceptanceBase, NOW
from tests.test_scoring import make_doc


class CampusGrantRecoveryTests(AcceptanceBase):
    profile_url = "https://mat.shanhai.edu.cn/szdw/lin.htm"
    projects_url = "https://mat.shanhai.edu.cn/research/projects.htm"
    award_url = "https://research.shanhai.edu.cn/public/award.htm"
    cross_campus_url = "https://other.edu.cn/public/award.htm"
    reference = "52601238"

    def setUp(self):
        super().setUp()
        self.entity, self.opportunity = self.add_entity(name="林秋实", unit="山海大学")
        self.requests = []
        profile = make_doc("D-CAMPUS", run_id=self.run.run_id, url=self.profile_url, source_id="S33",
                           title="林秋实", publisher="山海大学", doc_type=domain.DocType.NEWS,
                           access_level=domain.AccessLevel.ARTICLE_TEXT, publish_date="2026-02-05")
        paper = make_doc("D-PAPER", run_id=self.run.run_id, url="https://doi.org/10.1234/fixture",
                         source_id="S39", doc_type=domain.DocType.PAPER, publish_date="2026-04-12",
                         access_level=domain.AccessLevel.ARTICLE_TEXT)
        funding = ("Acknowledgments\nThis work was funded by the National Natural Science Foundation "
                   f"of China (No. {self.reference}).")
        seed, = paper_funding_seeds(paper, funding)
        for doc, text in ((profile, "林秋实\n山海大学教授"), (paper, funding)):
            self.ledger.record_observation(domain.ToolObservation(
                f"TO-{doc.document_id}", self.run.run_id, self.opportunity.opportunity_id,
                f"QT-{doc.document_id}", "read_document", document_ids=(doc.document_id,), created_at=NOW),
                [doc], {doc.document_id: text})
        self.task = domain.QueryTask(
            "QT-CAMPUS-GRANT", self.run.run_id, self.opportunity.opportunity_id, "Q05", "查正式批准金额",
            "search_records", ("S33",), {"query": "历史宽查询将被锁定为确切号", "evidence_followup": {
                "kind": "project_number", "stage": "grant_campus", "identifier": self.reference,
                "origin_document_id": paper.document_id, "campus_document_id": profile.document_id,
                "quotes": [seed.quote], "funding_acknowledgment": True}},
            idempotency_key="grant-campus", created_at=NOW)
        self.ledger.add_task(self.task)
        self.pages = {
            self.profile_url: '<title>林秋实</title><a href="/research/projects.htm">科研项目</a>',
            self.projects_url: (f'<title>项目目录</title><a href="{self.cross_campus_url}">资助 {self.reference}</a>'
                                f'<a href="{self.award_url}">项目获批 {self.reference}</a>'),
            self.award_url: ('''<html><head><title>2025年度自然科学基金项目立项</title>
                <meta name="citation_publication_date" content="2026-02-11"></head>
                <body><h1>2025年度自然科学基金项目立项</h1><p>发布日期：2026-02-11</p>
                <table><tr><th>批准号</th><th>项目名称</th><th>负责人</th><th>依托单位</th><th>批准金额/万元</th></tr>
                <tr><td>52608003</td><td>邻行对照</td><td>林秋实</td><td>山海大学</td><td>999</td></tr>'''
                f'<tr><td>{self.reference}</td><td>多孔材料原位表征</td><td>林秋实</td><td>山海大学</td><td>280</td></tr>'
                '</table></body></html>'),
        }

        def transport(request):
            self.requests.append(request.url)
            page = self.pages[request.url]
            if page is None:
                raise TransportError("frozen transport failure")
            return HttpResponse(200, page.encode(), {"Content-Type": "text/html; charset=utf-8"}, request.url)

        class NoSearchProvider:
            def search(self, *args, **kwargs):
                raise AssertionError("verified campus route must not call a generic web search provider")

        self.registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            "institution_directory": InstitutionDirectoryConnector(transport=transport, provider=NoSearchProvider()),
            "reader": DocumentReaderConnector(DocumentReader(self.config.policy, transport=transport)),
        })
        self.runner = ResearchRunner(config=self.config, store=self.ledger, registry=self.registry)

    def read(self):
        result = self.registry.execute(self.task, self.opportunity, self.entity, now=NOW)
        self.ledger.record_observation(result.observation)
        self.assertEqual([item.url for item in result.observation.items], [self.award_url])
        read, = self.runner._auto_read_tasks([result], self.run, self.opportunity, self.entity,
                                             now=NOW, followup_search=self.task)
        return self.registry.execute(read, self.opportunity, self.entity, now=NOW)

    def test_independent_campus_route_recovers_exact_award_without_search_provider(self):
        result = self.read()
        doc, = result.documents
        self.assertEqual(doc.identifiers["grant_followup_reference"], self.reference)
        self.assertEqual(doc.identifiers["grant_campus_profile_id"], "D-CAMPUS")
        decisions = self.runner._claims_for_execution(self.run, self.opportunity, self.entity, result,
                                                      now=NOW, proposals=[])
        award, = [decision.claim for decision in decisions
                  if decision.accepted and decision.claim.fact_class == "purchase.unit_project_fund"]
        self.assertIn("280 万元", award.fact)
        self.assertNotIn("999", award.quote)
        self.assertEqual(self.requests, [self.profile_url, self.projects_url, self.award_url])
        self.assertEqual(self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)["requests"], 3)

    def test_equal_looking_candidate_cannot_supply_different_number(self):
        self.pages[self.award_url] = self.pages[self.award_url].replace(self.reference, f"X{self.reference}")
        result = self.read()
        self.assertEqual(result.documents, ())
        self.assertEqual(result.observation.stop_reason, "P_DEPENDENCY_UNMET")

    def test_campus_search_after_navigation_failure_uses_same_exact_number_and_domain(self):
        owner = self
        calls = []

        class FrozenSearchProvider:
            name = "frozen"

            def search(self, query, *, count, domain):
                calls.append((query, domain))
                return [SearchHit("项目获批名单", url, f"资助编号 {owner.reference} 林秋实 山海大学")
                        for url in (owner.cross_campus_url, owner.award_url)]

        self.registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            **self.registry.connectors, "search": BochaSearchConnector(provider=FrozenSearchProvider()),
        })
        self.runner = ResearchRunner(config=self.config, store=self.ledger, registry=self.registry)
        params = {**self.task.params, "evidence_followup": {
            **self.task.params["evidence_followup"], "stage": "grant_institution",
            "exact_number_institution": True}}
        task = replace(self.task, task_id="QT-CAMPUS-GRANT-EXACT", idempotency_key="grant-campus-exact",
                       sources=("S29",), params=params)
        self.ledger.add_task(task)
        search = self.registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.ledger.record_observation(search.observation)
        self.assertEqual(calls, [(f'"{self.reference}" "林秋实" "山海大学" 科研项目 基金 立项 资助', "shanhai.edu.cn")],
                         search.observation.to_dict())
        self.assertEqual([item.url for item in search.observation.items], [self.award_url])
        read, = self.runner._auto_read_tasks([search], self.run, self.opportunity, self.entity,
                                             now=NOW, followup_search=task)
        result = self.registry.execute(read, self.opportunity, self.entity, now=NOW)
        doc, = result.documents
        self.assertEqual(doc.identifiers["grant_followup_reference"], self.reference)
        self.assertEqual(doc.identifiers["grant_campus_profile_id"], "D-CAMPUS")
        self.assertEqual(self.requests, [self.award_url])

    def test_rejects_unrelated_profile_without_transport(self):
        forged = replace(self.task, idempotency_key="forged-grant", params={**self.task.params, "evidence_followup": {
            **self.task.params["evidence_followup"], "campus_document_id": "D-PAPER"}})
        result = self.registry.execute(forged, self.opportunity, self.entity, now=NOW)
        self.assertEqual(result.observation.stop_reason, "P_DEPENDENCY_UNMET")
        self.assertEqual(self.requests, [])

    def test_unavailable_campus_does_not_retry_the_same_navigation(self):
        self.pages[self.profile_url] = None
        result = self.registry.execute(self.task, self.opportunity, self.entity, now=NOW)
        self.assertEqual(result.observation.stop_reason, "DIRECTORY_UNAVAILABLE")
        self.assertEqual(result.observation.request_count, 1)
        self.assertEqual(self.requests, [self.profile_url])

    def test_dated_campus_biography_seeds_https_without_affiliation_score(self):
        archived = "http://mat.shanhai.edu.cn/info/1001/10.htm"
        biography = make_doc("D-BIO", run_id=self.run.run_id, url=archived, source_id="S29",
                             title="林秋实-山海大学材料实验室", doc_type=domain.DocType.NEWS,
                             access_level=domain.AccessLevel.ARTICLE_TEXT, publish_date="2021-04-02")
        text = "现任山海大学材料系教授、博士生导师，研究方向为界面表征。"
        self.ledger.record_observation(domain.ToolObservation(
            "TO-BIO", self.run.run_id, self.opportunity.opportunity_id,
            "QT-BIO", "read_document", document_ids=(biography.document_id,), created_at=NOW),
            [biography], {biography.document_id: text})
        task = replace(self.task, idempotency_key="historical-grant", params={**self.task.params, "evidence_followup": {
            **self.task.params["evidence_followup"], "campus_document_id": biography.document_id}})
        entry = archived.replace("http://", "https://", 1)
        self.pages[entry] = self.pages[self.profile_url]
        observation = self.registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual([item.url for item in observation.items], [self.award_url])
        self.assertEqual(self.requests, [entry, self.projects_url])
        self.assertFalse(self.ledger.list_claims(self.opportunity.opportunity_id, self.run.run_id))
