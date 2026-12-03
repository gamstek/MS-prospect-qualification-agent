from mca_harness import domain
from mca_harness.evidence.verifier import verified_grant_award_fact
from mca_harness.runtime.academic_seeds import grant_lead_priority, paper_funding_seeds
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpResponse
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.open_paper_methods import parse_jats_article, retain_jats_article
from mca_harness.tools.reader import DocumentReader, DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import AcceptanceBase, NOW
from tests.test_scoring import make_doc


class AcademicGrantRecoveryTests(AcceptanceBase):
    paper_url = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC1234/fullTextXML"
    report_url = "https://hgjz.cip.com.cn/CN/10.16085/j.issn.1000-6613.fixture"
    reference = "52501234"

    def setup_replay(self, *, same_unit=True, header="批准金额/万元", amount="280"):
        self.entity, self.opportunity = self.add_entity(name="林秋实", unit="山海大学")
        self.entity.aliases = ("Qiushi Lin",)
        self.ledger.add_entity(self.entity)
        title = "2025年度自然科学基金项目评审工作综述"
        reported_unit = self.entity.primary_unit if same_unit else "异地大学"
        report = f"""<html><head><title>{title}</title>
        <meta name="citation_publication_date" content="2026-02-11"></head><body>
        <h1>{title}</h1><p>发布日期：2026-02-11</p><p>表6 重点项目资助结果</p>
        <table><tr><th>批准号</th><th>项目名称</th><th>负责人</th><th>依托单位</th><th>{header}</th></tr>
        <tr><td>62518888</td><td>邻行对照</td><td>林秋实</td><td>山海大学</td><td>999</td></tr>
        <tr><td>{self.reference}</td><td>多孔材料原位表征</td><td>林秋实</td><td>{reported_unit}</td><td>{amount}</td></tr>
        </table></body></html>"""
        calls = self.calls = []

        class FrozenProvider:
            name = "frozen"

            def search(inner, query, *, count, domain):
                calls.append((query, domain))
                if "山海大学" in query and "林秋实" in query:
                    return [SearchHit(title, self.report_url, "重点项目评审结果和批准经费表")]
                return []

        def transport(request):
            self.assertEqual(request.url, self.report_url)
            return HttpResponse(200, report.encode(), {"Content-Type": "text/html; charset=utf-8"}, request.url)

        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            "search": BochaSearchConnector(provider=FrozenProvider()),
            "reader": DocumentReaderConnector(DocumentReader(self.config.policy, transport=transport)),
        })
        self.runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        xml = f"""<article><front><article-meta><funding-group><award-group>
        <funding-source>National Natural Science Foundation of China</funding-source><award-id>{self.reference}</award-id>
        </award-group><award-group><funding-source>Other science foundation</funding-source>
        <award-id>OTHER-51836</award-id></award-group></funding-group></article-meta></front>
        <body><sec sec-type="methods"><title>Methods</title><p>{'Measured diffraction. ' * 300}</p></sec></body>
        <back><ack><p>This work was funded by the National Natural Science Foundation of China
        ({self.reference} to Q.L., 62518888 to X.C.).</p></ack></back></article>"""
        root, meta = parse_jats_article(xml.encode())
        paper_text = retain_jats_article(root, meta, doi="10.1234/porous", limit=2100)["text"]
        paper = make_doc("D-paper", run_id=self.run.run_id, url=self.paper_url, source_id="S39",
                         doc_type=domain.DocType.PAPER, publish_date="2025-04-12", access_level=domain.AccessLevel.ARTICLE_TEXT,
                         identifiers={"paper_authorships": [{"name": "Qiushi Lin"}, {"name": "Xiao Chen"}]})
        priorities = {seed.identifier: grant_lead_priority(seed, paper, self.entity)
                      for seed in paper_funding_seeds(paper, paper_text)}
        self.assertEqual(priorities, {self.reference: 0, "62518888": 2, "OTHER-51836": 1})
        self.assertIn("Measured diffraction", paper_text)
        self.ledger.record_observation(domain.ToolObservation(
            "TO-PAPER", self.run.run_id, self.opportunity.opportunity_id, "QT-PAPER", "read_document",
            document_ids=(paper.document_id,), created_at=NOW), [paper], {paper.document_id: paper_text})
        self.ledger.add_claim(domain.Claim(
            "C-PAPER", self.run.run_id, self.opportunity.opportunity_id, self.entity.entity_id,
            judgment_key="DIR-IDENTITY", dimension=domain.Dimension.DIRECTION, fact="论文归属已核对",
            quote="论文归属已核对", locator="题名页", document_id=paper.document_id,
            status=domain.ClaimStatus.ACCEPTED, fact_class="direction.identity"))

    def replay(self):
        for index in range(2):
            errors = []
            self.assertTrue(self.runner._run_evidence_followups(
                self.run, self.opportunity, self.entity, index, now=NOW, errors=errors))
            self.assertFalse(errors)
        self.assertEqual(self.calls, [
            (f'"{self.reference}"', "nsfc.gov.cn"), (f'"{self.reference}"', ""),
            (f'"{self.reference}" "林秋实" "山海大学" 科研项目 基金 立项 资助', ""),
        ])
        return self.ledger.list_claims(self.opportunity.opportunity_id, self.run.run_id)

    def test_reads_funding_table_after_exact_number_route_is_empty(self):
        self.setup_replay()
        claims = self.replay()
        award, = [c for c in claims if c.judgment_key == "PUR-UNIT-FUND"]
        self.assertEqual((award.status, award.validated_anchor), (domain.ClaimStatus.ACCEPTED, 3))
        self.assertIn("280 万元", award.fact)
        self.assertNotIn("999", award.quote)
        documents = self.runner._documents(self.run.run_id)
        score = self.runner._evaluate(self.opportunity, claims, documents, cutoff=self.run.cutoff_date)
        self.assertEqual(score.dimensions["purchasing_power"].anchor, 3)
        self.assertEqual(self.opportunity.window_status, domain.WindowStatus.UNKNOWN)

        from mca_harness.read_ranking_direct import replay_known_original

        search_calls = list(self.calls)
        control = replay_known_original(self.config, self.ledger, self.run, self.opportunity, self.entity,
                                        {"id": "award", "original_url": self.report_url,
                                         "question": "核实项目对应的负责人和批准金额"})
        self.assertEqual(control["status"], "reader_executed")
        replayed, = [row for row in control["decisions"] if row.get("fact_class") == "purchase.unit_project_fund"]
        self.assertEqual((replayed["status"], replayed["anchor"]), ("accepted", 3))
        self.assertIn("280 万元", replayed["fact"])
        self.assertEqual(self.calls, search_calls)

    def test_same_name_from_another_unit_cannot_bind_to_the_adjacent_row(self):
        self.setup_replay(same_unit=False)
        self.assertFalse(any(c.judgment_key == "PUR-UNIT-FUND" for c in self.replay()))

    def test_exact_grant_empty_uses_independent_campus_entry_when_proven(self):
        self.setup_replay()
        self.assertTrue(self.runner._run_evidence_followups(
            self.run, self.opportunity, self.entity, 0, now=NOW, errors=[]))
        profile = make_doc("D-VERIFIED-PROFILE", run_id=self.run.run_id,
                           url="https://faculty.shanhai.edu.cn/szdw/lin.htm", source_id="S33",
                           title="林秋实", publisher="山海大学", doc_type=domain.DocType.NEWS,
                           publish_date="2026-04-12", access_level=domain.AccessLevel.ARTICLE_TEXT)
        self.ledger.record_observation(domain.ToolObservation(
            "TO-PROFILE", self.run.run_id, self.opportunity.opportunity_id, "QT-PROFILE", "read_document",
            document_ids=(profile.document_id,), created_at=NOW), [profile], {profile.document_id: "林秋实\n山海大学教授"})
        observations = self.ledger.list_observations(self.run.run_id, self.opportunity.opportunity_id)
        results = [spec for spec in self.runner._evidence_followup_specs(self.run, self.opportunity, self.entity, observations)
                   if spec[4]["identifier"] == self.reference]
        spec, = results
        self.assertEqual((spec[0], spec[1], spec[4]["stage"], spec[4]["campus_document_id"]),
                         ("Q05", "S33", "grant_campus", profile.document_id))
        self.assertEqual(spec[3], f'"{self.reference}"')
        campus = domain.QueryTask("QT-CAMPUS-FAIL", self.run.run_id, self.opportunity.opportunity_id,
                                  "Q05", spec[2], "search_records", ("S33",),
                                  params={"evidence_followup": spec[4]}, created_at=NOW)
        self.ledger.add_task(campus)
        offline = domain.ToolObservation("TO-CAMPUS-FAIL", self.run.run_id, self.opportunity.opportunity_id,
                                         campus.task_id, campus.tool, status=domain.ObsStatus.DEGRADED,
                                         stop_reason="DIRECTORY_UNAVAILABLE")
        fallback, = [route for route in self.runner._evidence_followup_specs(
            self.run, self.opportunity, self.entity, [*observations, offline]) if route[4]["identifier"] == self.reference]
        self.assertEqual((fallback[1], fallback[4]["stage"]), ("S29", "grant_institution"))
        self.assertEqual(fallback[3], f'"{self.reference}" "林秋实" "山海大学" 科研项目 基金 立项 资助')
        self.assertEqual(fallback[4]["campus_document_id"], profile.document_id)
        self.assertEqual(len(self.calls), 2)

    def test_money_unit_is_from_the_literal_header(self):
        self.setup_replay(header="资助金额（元）", amount="2800000")
        award, = [c for c in self.replay() if c.judgment_key == "PUR-UNIT-FUND"]
        self.assertEqual((award.status, award.validated_anchor), (domain.ClaimStatus.ACCEPTED, 3))
        self.assertIn("2800000 元", award.fact)
        document = self.ledger.find_document(award.document_id)
        document.identifiers["project_rows"][1].pop("funding_unit")
        self.assertIsNone(verified_grant_award_fact(
            document, self.ledger.get_document_text(award.document_id), self.entity, self.opportunity))
