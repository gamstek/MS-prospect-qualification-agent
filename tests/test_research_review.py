from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain
from mca_harness.runtime.academic_seeds import paper_funding_seeds
from mca_harness.runtime.context import build_planning_context
from mca_harness.runtime.context_budget import pack_planning_context
from mca_harness.runtime.research_review import comparison_followups, research_review
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpResponse
from mca_harness.tools.connectors.open_paper_methods import OpenPaperMethodsConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import AcceptanceBase, NOW
from tests.test_scoring import make_doc


class ResearchReviewTests(AcceptanceBase):
    def task(self, opportunity, task_id, card, tool, sources, params):
        task = domain.QueryTask(task_id, self.run.run_id, opportunity.opportunity_id, card, "待核原件",
                                tool, sources, params=params, idempotency_key=task_id, created_at=NOW,
                                status=domain.TaskStatus.DONE)
        self.ledger.add_task(task)
        return task

    def observe(self, opportunity, task, status, *, items=(), documents=(), stop=None):
        return domain.ToolObservation(f"O-{task.task_id}", self.run.run_id, opportunity.opportunity_id,
                                      task.task_id, task.tool, status=status, items=items,
                                      document_ids=tuple(doc.document_id for doc in documents),
                                      stop_reason=stop, created_at=NOW)

    def test_industry_search_hit_does_not_hide_failed_read_or_close_the_gap(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY)
        search = self.task(opportunity, "S", "Q09", "search_records", ("S29",), {"query": "核项目预算原表"})
        read = self.task(opportunity, "R", "READ", "read_document", ("S29",), {"search_task_id": search.task_id})
        gap = domain.Gap("G-price", self.run.run_id, opportunity.opportunity_id, "G_MISSING_DIMENSION",
                         "需要同一项目的批准预算", dimension=domain.Dimension.PURCHASING_POWER, suggested_cards=("Q09",))
        hit = self.observe(opportunity, search, domain.ObsStatus.OK, items=(domain.ObservationItem("I", "年度项目"),))
        blocked = self.observe(opportunity, read, domain.ObsStatus.DEGRADED, stop="TRANSPORT_ERROR")

        def context(readback, documents=(), claims=()):
            return build_planning_context(run=self.run, opportunity=opportunity, entity=entity,
                stage="gap_check", round_index=1, gaps=[gap], claims=claims, documents=documents,
                observations=[hit, readback], tasks=[search, read], config=self.config,
                cards_remaining=2, rounds_remaining=2, requests_remaining=8, requests_used=2)

        ctx = context(blocked)
        check, = pack_planning_context(ctx)["research_review"]
        self.assertEqual([row["state"] for row in check["attempts"]], ["access_or_tool_failure", "candidate_only"])
        self.assertEqual(next(state for state in ctx.card_states if state["card_id"] == "Q09")["retry"], "switch_source")
        doc = make_doc("D-income", run_id=self.run.run_id, access_level=domain.AccessLevel.ARTICLE_TEXT)
        fact = domain.Claim("C-direction", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
                            judgment_key="DIR-MENTION", dimension=domain.Dimension.DIRECTION,
                            fact="披露研究方向", quote="披露研究方向", locator="第1页", document_id=doc.document_id,
                            status=domain.ClaimStatus.ACCEPTED)
        result = self.observe(opportunity, read, domain.ObsStatus.OK, documents=(doc,))
        checked = context(result, (doc,), (fact,)).research_review[0]["attempts"][0]
        self.assertEqual((checked["state"], checked["claim_ids"]), ("original_without_matching_evidence", []))

    def test_attempt_feedback_distinguishes_filtered_and_unconfirmed_results(self):
        _, opportunity = self.add_entity()
        older = self.task(opportunity, "S-old", "Q05", "search_records", ("S29",), {"query": "实验室经费"})
        newer = self.task(opportunity, "S-new", "Q05", "search_records", ("S29",), {"query": "项目经费"})
        filtered = self.observe(opportunity, older, domain.ObsStatus.EMPTY)
        filtered.per_source = {"S29": {"error": "relevance_filtered=4"}}
        unconfirmed = self.observe(opportunity, newer, domain.ObsStatus.UNKNOWN_EMPTY)
        unconfirmed.actual_params = {"query": "按实际项目号查立项"}
        gap = domain.Gap("G-fund", self.run.run_id, opportunity.opportunity_id, "G_MISSING_DIMENSION",
                         "核实项目批准经费", suggested_cards=("Q05",))
        checked, = research_review([gap], [], {}, [older, newer], [filtered, unconfirmed])
        retry, narrow = checked["attempts"]
        self.assertEqual((retry["state"], retry["target"]), ("retrieval_unconfirmed", "按实际项目号查立项"))
        self.assertIn("独立来源", retry["next_evidence"])
        self.assertEqual(narrow["state"], "relevance_filtered")

    def test_failed_archive_read_recovers_same_doi_from_independent_publisher_once(self):
        entity, opportunity = self.add_entity()
        doi = "10.1002/advs.202501111"
        archive = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC1111111/fullTextXML"
        search = self.task(opportunity, "S", "Q02", "search_papers", ("S39",), {"query": doi})
        read = self.task(opportunity, "R", "READ", "read_document", ("S39",),
                         {"search_task_id": search.task_id, "document_ref": doi, "url": archive})
        item = domain.ObservationItem("I-paper", "Porous specimen characterization", archive,
                                      source_id="S39", identifiers={"doi": doi}, publish_date="2025-04-06")
        self.ledger.record_observation(self.observe(opportunity, search, domain.ObsStatus.OK, items=(item,)))
        self.ledger.record_observation(self.observe(opportunity, read, domain.ObsStatus.DEGRADED,
                                                     stop="PAPER_ARCHIVE_UNAVAILABLE"))
        landing = publisher_route(doi)
        calls = []

        def transport(request):
            calls.append(request.url)
            if request.url == landing:
                html = f'''<meta name="citation_doi" content="{doi}">
                <meta name="citation_title" content="Porous specimen characterization">
                <meta name="citation_publication_date" content="2025/04/06">'''
                return HttpResponse(200, html.encode(), {"Content-Type": "text/html"}, request.url)
            self.assertEqual(request.url, landing.replace("/doi/", "/doi/pdfdirect/"))
            return HttpResponse(200, b"%PDF-1.7", {"Content-Type": "application/pdf"}, request.url)

        connector = OpenPaperMethodsConnector(transport=transport)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger,
                                {"papers": connector, "reader": DocumentReaderConnector(policy=self.config.policy)})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        text = (f"DOI {doi}\nMethods\n" + "Measured diffraction of synthesized porous specimens. " * 11
                + "\nAcknowledgments\nThis work was funded by the research foundation (No. 20250111).")
        with patch("mca_harness.tools.connectors.publisher_papers.extract_document_text", return_value={
                "text": text, "pdf_page_ranges": [(0, len(text))]}):
            self.assertTrue(runner._run_evidence_followups(self.run, opportunity, entity, 1, now=NOW, errors=[]))
            self.assertFalse(runner._run_evidence_followups(self.run, opportunity, entity, 2, now=NOW, errors=[]))
        doc, = self.ledger.list_documents(self.run.run_id)
        self.assertEqual(doc.identifiers["doi"], doi)
        self.assertIn("Measured diffraction", self.ledger.get_document_text(doc.document_id))
        seed, = paper_funding_seeds(doc, self.ledger.get_document_text(doc.document_id))
        self.assertEqual(seed.identifier, "20250111")
        self.assertEqual(len(calls), 2)

    def test_platform_followup_uses_measured_original_and_current_matched_doi_without_scoring(self):
        entity, opportunity = self.add_entity(track=domain.Track.ACADEMIC)
        doi = "10.1234/analysis"
        title = "Quantitative imaging of porous materials"
        method = "The in situ experiment was conducted using a probe-corrected transmission electron microscope."
        body = f"题名：{title}\n【正文节：Actual testing】\n{method}"
        document = self.add_document(text=body, title=title, source_id="S39", doc_type=domain.DocType.PAPER,
                                     url=f"https://doi.org/{doi}")
        self.ledger.upsert_document(replace(document, identifiers={"doi": doi}), text=body)
        original = self.task(opportunity, "R-sample", "Q02", "read_document", ("S39",), {})
        discovery = self.task(opportunity, "S-index", "Q02", "search_papers", ("S03",), {})
        item = domain.ObservationItem("I-sample", title, doc_type=domain.DocType.PAPER, source_id="S03",
                                      identifiers={"doi": doi, "author_affiliation_status": "matched"})
        observations = [self.observe(opportunity, discovery, domain.ObsStatus.OK, items=(item,)),
                        self.observe(opportunity, original, domain.ObsStatus.OK, documents=(document,))]
        for observation in observations:
            self.ledger.record_observation(observation)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=None)
        platform, = [row for row in runner._evidence_followup_specs(self.run, opportunity, entity, observations)
                     if row[4].get("stage") == "measured_platform"]
        self.assertEqual(platform[:2], ("Q04", "S40"))
        self.assertEqual(platform[4]["quotes"], [method])
        self.assertEqual(platform[4]["locator"], "正文第 3 行")
        self.assertEqual(self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id), [])

    def test_followup_keeps_alternatives_open_when_a_read_returns_an_unrelated_fact(self):
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY)
        comparison = {"claim_ids": ["C-baseline"], "hypotheses": ["实际扩建", "仅公告规划"],
                      "discriminator": "明确施工节点及本基地的项目原件", "if_present": "进一步核实施工范围",
                      "if_conflicting": "保留规划态", "target_dimensions": ["willingness"]}
        task = self.task(opportunity, "S", "Q27", "search_records", ("S29",),
                         {"evidence_decision": {"decision_id": "ED-1", "comparison": comparison}})
        read = self.task(opportunity, "R", "READ", "read_document", ("S29",),
                         {"evidence_followup_search_task_id": task.task_id})
        doc = make_doc("D-record", run_id=self.run.run_id, access_level=domain.AccessLevel.ARTICLE_TEXT)
        basis = domain.Claim("C-baseline", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
                            "DIR-MENTION", domain.Dimension.DIRECTION, "有相应研发任务", "原文", "第1段", "D-base",
                            status=domain.ClaimStatus.ACCEPTED)
        extra = domain.Claim("C-extra", self.run.run_id, opportunity.opportunity_id, entity.entity_id,
                            "DIR-MENTION", domain.Dimension.DIRECTION, "同项目方向资料", "原文", "第2段", doc.document_id,
                            status=domain.ClaimStatus.ACCEPTED)
        observed = self.observe(opportunity, read, domain.ObsStatus.OK, documents=(doc,))
        records = comparison_followups([task, read], [observed], [basis, extra], {doc.document_id: doc})
        self.assertEqual(records[0]["outcome"], "original_without_matching_evidence")
        self.assertEqual(records[0]["discriminator"], comparison["discriminator"])
        extra.dimension = domain.Dimension.WILLINGNESS
        records = comparison_followups([task, read], [observed], [basis, extra], {doc.document_id: doc})
        self.assertEqual(records[0]["outcome"], "related_verified_evidence")
        self.assertEqual(records[0]["related_claim_ids"], [extra.claim_id])
