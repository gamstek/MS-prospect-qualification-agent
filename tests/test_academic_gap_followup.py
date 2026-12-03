"""Regressions for scoped academic follow-up and experiment-oriented reading."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace

from mca_harness.academic_papers import paper_task_material, paper_task_priority
from mca_harness.decision.workflow import academic_construction_background, academic_schoolwide_call
from mca_harness.domain import AccessLevel, CitationExcerpt, Confidence, DocType, ObservationItem, ObsStatus, QueryTask, TaskStatus, ToolObservation, Track
from mca_harness.errors import PolicyDenied
from mca_harness.experiment_review import experiment_review, find_experiment_focus, probe_item_state
from mca_harness.reporting.report import _paper_manual_review_section
from mca_harness.runtime.academic_seeds import academic_funding_programs
from mca_harness.runtime.evidence_recovery import original_recoveries, paper_recovery_dimensions
from mca_harness.runtime.stop_rules import academic_progress, academic_progress_delta
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.academic_portal import faculty_candidate_campus
from mca_harness.tools.connectors.institution_directory import InstitutionDirectoryConnector
from mca_harness.tools.connectors.lab_operations import LabOperationsConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route, read_publisher_paper
from mca_harness.tools.registry import ToolRegistry
from tests.test_scoring import CFG, make_doc, make_entity, make_opp


class AcademicFollowupTests(unittest.TestCase):
    def setUp(self):
        self.entity = make_entity(track=Track.ACADEMIC, canonical_name="张海林", primary_unit="山海大学",
                                  group_name="薄膜测试研究组")
        self.opportunity = make_opp(track=Track.ACADEMIC, execution_unit="薄膜测试研究组")

    def test_direct_publisher_read_uses_identity_matched_experimental_doi_and_routes_integration(self):
        doi = "10.1002/advs.202501212"
        matched = ObservationItem("I-matched", "Preparation of thin films and atomic force microscopy",
            url=f"https://doi.org/{doi}", source_id="S03", doc_type=DocType.PAPER, publish_date="2025-03-01",
            identifiers={"doi": doi, "author_affiliation_status": "matched"})
        wrong_identity = replace(matched, item_id="I-unmatched", identifiers={
            "doi": "10.1002/advs.202501211", "author_affiliation_status": "unverified"})
        observation = ToolObservation("TO-paper", self.opportunity.run_id, self.opportunity.opportunity_id,
                                      "QT-index", "search_papers", items=(wrong_identity, matched))
        candidate, = original_recoveries([observation], (), {}, cutoff="2025-05-01", track=Track.ACADEMIC,
                                         domain_allowed=CFG.policy.domain_allowed, enabled_sources=set(CFG.sources))
        self.assertEqual(candidate.url, publisher_route(doi))
        self.assertEqual(candidate.origin_id, matched.item_id)
        self.assertTrue(candidate.read_params["paper_execution_focus"])
        self.assertEqual(paper_recovery_dimensions(candidate.read_params["task_priority"]), ("direction", "integration"))

    def test_reused_article_only_requests_attribution_refresh_if_missing(self):
        doi = "10.1002/advs.202501212"
        document = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ARTICLE_TEXT, source_id="S39",
            url="https://www.ebi.ac.uk/europepmc/webservices/rest/PMC9999/fullTextXML",
            identifiers={"doi": doi, "historical_original": {"archive": "prior"},
                         "paper_sections": [{"role": "methods"}]})
        observation = ToolObservation("TO-local", self.opportunity.run_id, self.opportunity.opportunity_id,
                                      "QT-local", "read_document", document_ids=(document.document_id,))

        def pending(paper):
            return original_recoveries([observation], (), {paper.document_id: paper}, cutoff="2025-05-01",
                                       track=Track.ACADEMIC, domain_allowed=CFG.policy.domain_allowed,
                                       enabled_sources=set(CFG.sources))

        recovery, = pending(document)
        self.assertEqual(recovery.url, publisher_route(doi))
        self.assertTrue(recovery.read_params["paper_attribution_refresh"])
        self.assertEqual(pending(replace(document, identifiers={**document.identifiers,
                         "paper_sections": [{"role": "methods"}, {"role": "attribution"}]})), [])

    def test_operating_probe_interprets_recruitment_and_changes_entry(self):
        doc = make_doc(title="Epitaxial growth of TiO2", doc_type=DocType.PAPER,
                       access_level=AccessLevel.ARTICLE_TEXT, publish_date="2025-01-01",
                       identifiers={"doi": "10.1234/film"})
        original = ("【正文节：Preparation of the TiO2 thin film】\n"
                    "Thin films were prepared by epitaxial growth.\n"
                    "【正文节：Characterization methods】\nThe surface was measured using an atomic force microscope (AFM).\n"
                    "【正文节：Acknowledgements】\nWe thank the Materials Experiment Center for assistance with XPS analyses.")
        item = ObservationItem("index", doc.title, doc_type=DocType.PAPER,
                               identifiers={"doi": "10.1234/film", "author_affiliation_status": "matched"})
        op = self.opportunity
        origin = ToolObservation("TO-paper", op.run_id, op.opportunity_id, "QT-paper", "read_document",
                                 items=(item,), document_ids=(doc.document_id,))
        read_text = lambda _: original
        docs = {doc.document_id: doc}
        focus = find_experiment_focus([origin], docs, read_text, cutoff="2025-05-01")
        self.assertEqual((focus.sample, focus.technique), ("TiO2 薄膜", "XPS"))
        self.assertIsNone(find_experiment_focus([replace(origin, items=(replace(item, identifiers={
            "doi": "10.1234/another", "author_affiliation_status": "matched"}),))],
            docs, read_text, cutoff="2025-05-01"))

        names, unit = (self.entity.canonical_name,), self.entity.primary_unit
        source, query = focus.route("measurement", name=names[0], unit=unit)
        task = QueryTask("QT-operating", op.run_id, op.opportunity_id, "Q28", focus.question,
                         "search_records", (source,), {"query": "搜索模板可能覆盖这里",
                         "experiment_probe": {"phase": "measurement", "document_id": doc.document_id}},
                         status=TaskStatus.DONE)
        recruiting = ObservationItem("I-job", f"{unit}招聘公告", snippet="参加 TiO2 薄膜 XPS 排期")
        found = ToolObservation("TO-operating", op.run_id, op.opportunity_id, task.task_id, "search_records",
                                items=(recruiting,))
        result = experiment_review(focus, [origin, found], [task], docs, [], names=names, unit=unit)
        self.assertEqual(result["observations"][0]["state"], "irrelevant")
        self.assertEqual(result["observations"][0]["tool_status"], "ok")
        other_source, other_query = focus.route(result["next_phase"], name=names[0], unit=unit)
        self.assertNotEqual(source, other_source)
        self.assertIn("TiO2 薄膜", other_query)
        for title, excerpt, expected in (
            (f"{unit} XPS 测试须知", "须预约及送样", "platform_lead"),
            (f"{unit} TiO2 单晶测试", "送样后排队", "irrelevant"),
            (f"{unit} TiO₂ 薄膜运行记录", "第三批样品预约后因故延期上机", "batch_lead"),
        ):
            self.assertEqual(probe_item_state(focus, title, excerpt, names=names, unit=unit), expected)
        self.assertEqual(result["verified_claim_ids"], [])

        calls = []

        class EmptyProvider:
            name = "test"

            def search(self, query, *, count, domain):
                calls.append(query)
                return []

        store = SimpleNamespace(list_observations=lambda *_: [origin], find_document=lambda _: doc,
                                get_document_text=read_text,
                                get_run=lambda _: SimpleNamespace(cutoff_date="2025-05-01"))
        connector = LabOperationsConnector(provider=EmptyProvider())
        registry = ToolRegistry(CFG, CFG.policy, store, {"lab": connector})
        plan = registry._plan_search(task, op, self.entity)
        self.assertEqual(plan.source_queries, {})
        self.assertEqual(plan.request.query, query)
        self.assertEqual(plan.request.sources, ("S40",))
        result = connector.search(plan.request, ConnectorContext(config=CFG, policy=CFG.policy,
                                                                 reserve_request=lambda: True))
        self.assertEqual(result.status, ObsStatus.EMPTY)
        self.assertEqual(calls, [query])
        with self.assertRaises(PolicyDenied):
            registry._plan_search(replace(task, params={**task.params, "experiment_probe": {
                "phase": "measurement", "document_id": "D-another-opportunity"}}), op, self.entity)

    def test_visitor_page_cannot_bind_affiliation(self):
        domain = faculty_candidate_campus("山海大学", "https://materials.shanhai.edu.cn/staff/one",
                                          "师资队伍", "山海大学材料学院", CFG.policy)
        visitor = faculty_candidate_campus("山海大学", "https://heshan.edu.cn/news/visit",
                                           "山海大学教授来访", "河山学院", CFG.policy)
        self.assertEqual(domain, "shanhai.edu.cn")
        self.assertEqual(visitor, "")

    def test_verified_department_follows_staff_directory_without_search(self):
        root = "https://materials.shanhai.edu.cn"
        calls = []

        def transport(req):
            calls.append(req.url)
            pages = {root + "/": '<a href="/faculty/">师资队伍</a><a href="/faculty/experts">大师风采(院士)</a>',
                     root + "/faculty/": '<a href="/faculty/experts">大师风采(院士)</a>',
                     root + "/faculty/experts": '<a href="/faculty/one">张海林 现任院长、教授</a>'}
            return HttpResponse(200, pages[req.url].encode(), {"Content-Type": "text/html; charset=utf-8"}, req.url)

        request = SearchRequest("张海林", track="academic", card_id="Q01", sources=("S33",),
                                entity={"canonical_name": self.entity.canonical_name, "primary_unit": self.entity.primary_unit},
                                filters={"verified_profile_campus_entries": (root + "/",),
                                         "verified_profile_recovery_host": "shanhai.edu.cn"})
        result = InstitutionDirectoryConnector(transport=transport).search(request, ConnectorContext(config=CFG, policy=CFG.policy))
        self.assertEqual(calls[0], root + "/")
        self.assertEqual(calls[-1], root + "/faculty/experts")
        self.assertEqual([item.url for item in result.items], [root + "/faculty/one"])

    def test_funding_program_requires_the_named_person_as_subject(self):
        doc = make_doc(url="https://forum.heshan.edu.cn/news/one", publish_date="2025-04-30")
        original = ("张海林,山海大学教授。其研究涉及薄膜材料;正在主持国家自然科学基金委创新研究群体项目。\n"
                    "张海林,山海大学教授。同行赵宁主持国家自然科学基金委卓越研究群体项目。")
        seeds = academic_funding_programs(doc, original, entity=self.entity, opportunity=self.opportunity,
                                          config=CFG, cutoff="2025-05-01")
        self.assertEqual([(seed.identifier, seed.line) for seed in seeds], [("创新研究群体", 1)])
        self.assertIn(seeds[0].quote, original)

    def test_program_read_binds_same_search_candidate_without_project_number(self):
        origin = make_doc(url="https://forum.heshan.edu.cn/news/one", publish_date="2025-04-30")
        original = "张海林,山海大学教授。正在主持国家自然科学基金委创新研究群体项目。"
        op = self.opportunity
        followup = {"kind": "named_funding_program", "identifier": "创新研究群体",
                    "origin_document_id": origin.document_id, "quotes": ["正在主持国家自然科学基金委创新研究群体项目"]}
        query = QueryTask("QT-funding", op.run_id, op.opportunity_id, "Q05", "核对获批", "search_records", ("S29",),
                          {"evidence_followup": followup})
        url = "https://shanhai.edu.cn/news/award"
        observations = [ToolObservation("TO-origin", op.run_id, op.opportunity_id, "QT-origin", "read_document",
                                        document_ids=(origin.document_id,)),
                        ToolObservation("TO-search", op.run_id, op.opportunity_id, query.task_id, "search_records",
                                        items=(ObservationItem("I-award", "获批公告", url, source_id="S29",
                                                               identifiers={"funding_program": "创新研究群体"}),))]
        store = SimpleNamespace(list_tasks=lambda *_: [query], list_observations=lambda *_: observations,
                                find_document=lambda _: origin, get_document_text=lambda _: original,
                                get_run=lambda _: SimpleNamespace(cutoff_date="2025-05-01"))
        registry = ToolRegistry(CFG, CFG.policy, store, {})
        scope = registry._academic_evidence_read_scope(query, query.task_id, url, op, self.entity)
        self.assertEqual(scope["program"], "创新研究群体")
        with self.assertRaises(PolicyDenied):
            registry._academic_evidence_read_scope(query, query.task_id, url + "-unseen", op, self.entity)

    def test_springer_reads_exact_open_article_with_methods_and_contributions(self):
        doi = "10.1007/s13000-025-12345-6"
        url = publisher_route(doi)
        title = "Preparation and analysis of a representative thin film"
        work = dict(DOI=doi, title=[title], author=[{"given": "Jane", "family": "Sample"}],
                    license=[{"URL": "https://creativecommons.org/licenses/by/4.0"}])
        view = (f"Title: {title}\nURL Source: {url}\nMarkdown Content:\n## 2 Experimental section\n"
                "### Preparation of the film\nWe grew thin films.\n## Acknowledgements\nThe local facility assisted.\n"
                "### Contributions\nJS carried out sample preparation.\n## References\nUnrelated work.\n")
        calls = []

        def transport(req):
            calls.append(req.url)
            if req.url.startswith("https://api.crossref.org/"):
                return HttpResponse(200, json.dumps({"message": work}).encode(), {"Content-Type": "application/json"}, req.url)
            return HttpResponse(200, view.encode(), {"Content-Type": "text/plain"}, req.url)

        req = ReadRequest(url=url, source_id="S39")
        ctx = ConnectorContext(policy=CFG.policy, run_id=self.opportunity.run_id, reserve_request=lambda: True)
        status, _, used, document = read_publisher_paper(req, ctx, transport=transport, timeout=1, doi=doi)
        self.assertEqual(status.value, "ok")
        self.assertEqual(used, 2)
        self.assertEqual(calls[-1], "https://r.jina.ai/" + url)
        self.assertEqual(document.document.identifiers["doi"], doi)
        self.assertIn("JS carried out sample preparation.", document.text)
        self.assertNotIn("Unrelated work.", document.text)

    def test_university_call_does_not_attest_team_intent(self):
        doc = make_doc(title="实验室研究立项申报通知")
        call = "请各学院组织本单位人员填写申报材料。"
        campus = SimpleNamespace(citations=(CitationExcerpt(call, "正文"),))
        team = SimpleNamespace(citations=(CitationExcerpt("张海林团队作为建设单位负责本实验室改造项目", "正文"),))
        self.assertTrue(academic_schoolwide_call(doc, call, campus, self.entity))
        self.assertFalse(academic_schoolwide_call(doc, call, team, self.entity))
        discipline = SimpleNamespace(citations=(CitationExcerpt("该校物理学科入选国家一流学科建设名单", "正文"),))
        self.assertTrue(academic_construction_background(doc, "", discipline, self.entity))

    def test_experimental_abstract_ranks_before_theory_and_is_reported(self):
        theory = ObservationItem("I-theory", "We predict a thin film phase", doc_type=DocType.PAPER,
                                 identifiers={"is_oa": True})
        experiment = ObservationItem(
            "I-exp", "Measurements of Bi₄Br₄", "https://doi.org/10.1234/exp", source_id="S03",
            doc_type=DocType.PAPER, snippet="Context sentence.", publish_date="2025-02-01",
            identifiers={"doi": "10.1234/exp", "author_affiliation_status": "matched",
                         "abstract_text": "We grew thin films. X-ray diffraction measurements reveal the crystal phase."},
        )
        self.assertGreater(paper_task_priority(experiment), paper_task_priority(theory))
        self.assertEqual(paper_task_material(experiment), "Bi4Br4")
        abstract = make_doc(doc_type=DocType.PAPER, access_level=AccessLevel.ABSTRACT,
                            identifiers={"doi": "10.1234/exp"})
        obs = ToolObservation("TO-1", self.opportunity.run_id, self.opportunity.opportunity_id, "Q02", "search_papers",
                              items=(theory, experiment), document_ids=(abstract.document_id,))
        result = "\n".join(_paper_manual_review_section([obs], [abstract], "2025-05-01"))
        self.assertIn("人工复核", result)
        self.assertIn("X-ray diffraction measurements reveal", result)
        self.assertIn("TO-1 / S03", result)
        self.assertNotIn("We predict", result)
        original = replace(abstract, access_level=AccessLevel.FULL_TEXT)
        other = replace(obs, opportunity_id="other")
        self.assertEqual(_paper_manual_review_section([obs], [original], "2025-05-01"), [])
        self.assertIn("人工复核", "\n".join(_paper_manual_review_section(
            [obs, replace(other, document_ids=())], [original], "2025-05-01")))

    def test_experimental_hint_survives_a_mixed_abstract(self):
        item = ObservationItem("I-mixed", "Excitation of Bi₄Br₄", doc_type=DocType.PAPER,
                               snippet="Femtosecond excitation drives the transition. First-principles calculations reproduce it.")
        self.assertGreater(paper_task_priority(item), 0)

    def test_full_text_review_keeps_questions_with_the_source_paper(self):
        original = make_doc(doc_type=DocType.PAPER, title="Sample preparation and diffraction")
        obs = ToolObservation("TO-2", self.opportunity.run_id, self.opportunity.opportunity_id, "READ", "read_document",
                              document_ids=(original.document_id,), article_reading={
                                  "leads": [{"document_id": original.document_id, "kind": "test_method", "value": "AFM"}],
                                  "missing_fields": [{"document_id": original.document_id, "field": "turnaround"},
                                                     {"document_id": "D-other", "field": "role"}],
                              })
        report = "\n".join(_paper_manual_review_section([obs], [original], "2025-05-01"))
        self.assertIn("实测方法 AFM", report)
        self.assertIn("周转、等待与重测时长", report)
        self.assertNotIn("谁实际执行", report)

    def test_progress_requires_change_to_anchor_or_concrete_lead(self):
        score = SimpleNamespace(dimensions={"direction": SimpleNamespace(anchor=1)})
        result = ToolObservation("TO-1", self.opportunity.run_id, self.opportunity.opportunity_id,
                                 "Q02", "search_papers")
        before = academic_progress(score, [])
        after = academic_progress(score, [replace(result, items=(ObservationItem("I-person", "任职新闻"),))])
        self.assertEqual(academic_progress_delta(before, after)["relevant_new_leads"], 0)
        paper = ObservationItem("I-paper", "Evidence of magnetic ordering in Fe3GeTe2",
                                url="https://doi.org/10.1234/magnet", doc_type=DocType.PAPER,
                                identifiers={"author_affiliation_status": "matched"})
        relevant = academic_progress(score, [replace(result, items=(paper,))])
        self.assertEqual(academic_progress_delta(before, relevant)["relevant_new_leads"], 1)
        stronger = SimpleNamespace(dimensions={"direction": SimpleNamespace(anchor=3)})
        self.assertEqual(academic_progress_delta(before, academic_progress(stronger, []))["improved_dimensions"],
                         ["direction"])
        better_source = SimpleNamespace(dimensions={"direction": SimpleNamespace(anchor=1, confidence=Confidence.HIGH)})
        self.assertEqual(academic_progress_delta(before, academic_progress(better_source, []))["improved_dimensions"],
                         ["direction"])
