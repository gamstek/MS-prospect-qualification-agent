"""Regressions for scoped academic follow-up and experiment-oriented reading."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from mca_harness import app
from mca_harness.academic_papers import PAPER_NEED_LEAD, paper_task_material, paper_task_priority
from mca_harness.decision.workflow import academic_construction_background, academic_schoolwide_call
from mca_harness.domain import (
    AccessLevel, ActionName, ActionProposal, CitationExcerpt, Dimension, DocType, Gap,
    ObservationItem, ObsStatus, QueryTask, RC, TaskStatus, ToolObservation, Track,
)
from mca_harness.errors import PolicyDenied
from mca_harness.experiment_review import experiment_review, find_experiment_focus, probe_item_state
from mca_harness.reporting.narrative import _ReportWriter
from mca_harness.reporting.report import _paper_manual_review_section
from mca_harness.runtime.academic_seeds import academic_funding_programs, unrelated_faculty_candidate
from mca_harness.runtime.context import build_planning_context
from mca_harness.runtime.context_budget import pack_planning_context
from mca_harness.runtime.evidence_recovery import original_recoveries, paper_recovery_dimensions
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.stop_rules import academic_progress, academic_progress_delta
from mca_harness.tools.base import (
    ConnectorContext, HttpResponse, ReadRequest, SearchRequest, scheduled_transport,
)
from mca_harness.tools.connectors.academic_portal import faculty_candidate_campus
from mca_harness.tools.connectors.crossref import CrossrefConnector
from mca_harness.tools.connectors.institution_directory import InstitutionDirectoryConnector
from mca_harness.tools.connectors.lab_operations import LabOperationsConnector
from mca_harness.tools.connectors.openalex import OpenAlexConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route, read_publisher_paper
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import AcceptanceBase
from tests.test_report_narrative import _reply
from tests.test_scoring import CFG, make_doc, make_entity, make_opp


class AcademicPaperQueueTests(AcceptanceBase):
    def test_continue_only_once_on_an_untried_source_for_the_open_card(self) -> None:
        entity, opportunity, _ = self._case()
        run_id, oid = self.run.run_id, opportunity.opportunity_id
        previous = QueryTask(
            "QT-METHODS-FIRST", run_id, oid, "Q03", "核实验方法", "search_records",
            ("S03",), status=TaskStatus.DONE,
        )
        self.ledger.add_task(previous)
        self.ledger.record_observation(ToolObservation(
            "OBS-METHODS-EMPTY", run_id, oid, previous.task_id, previous.tool,
            status=ObsStatus.EMPTY, per_source={"S03": {"status": "empty"}}, request_count=1,
        ))
        self.ledger.log_event(run_id, "executing", "upstream_request_started", {
            "request_id": previous.task_id, "resource": "external", "origin": "api.openalex.org",
        }, opportunity_id=oid, task_id=previous.task_id)
        calls = []

        def transport(request):
            calls.append(request.url)
            return HttpResponse(
                status=200, url=request.url, headers={"Content-Type": "application/json"},
                body=b'{"message":{"items":[]}}',
            )

        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {
            "crossref": CrossrefConnector(transport=scheduled_transport(transport)),
        }, transport_accounting=True)
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        runner._continue_gap_routes(self.run, opportunity, entity, 5, RC.S_MAX_ROUNDS, [])
        retried = [t for t in self.ledger.list_tasks(oid, run_id)
                   if t.card_id == "Q03" and t.params.get("gap_source_followup")]
        retry, = retried
        self.assertEqual(retry.sources, ("S04",))
        self.assertTrue(calls)
        self.assertTrue(all(urlsplit(url).hostname == "api.crossref.org" for url in calls))
        sent = len(calls)
        runner._continue_gap_routes(self.run, opportunity, entity, 5, RC.S_MAX_ROUNDS, [])
        self.assertEqual(len(calls), sent)

    def _record_index(self, opportunity, items):
        task = QueryTask("QT-index", self.run.run_id, opportunity.opportunity_id, "Q02", "作者论文",
                         "search_papers", ("S03",), idempotency_key="index", status=TaskStatus.DONE)
        self.ledger.add_task(task)
        self.ledger.record_observation(ToolObservation(
            "OBS-index", self.run.run_id, opportunity.opportunity_id, task.task_id,
            task.tool, items=items, request_count=0))

    def _case(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        self.ledger.save_gaps([Gap("G-method", self.run.run_id, opportunity.opportunity_id,
                                   "G_ACADEMIC_ASSOCIATION", "核实制样和表征执行方",
                                   Dimension.DIRECTION, suggested_cards=("Q03",))])
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace())
        return entity, opportunity, runner

    @staticmethod
    def _hit(key, rank, *, affiliation="matched", date="2025-02-01"):
        return ObservationItem(
            key, f"Preparation and optical characterization of thin films {key}",
            url=f"https://doi.org/10.1021/{key}", source_id="S03", doc_type=DocType.PAPER,
            rank=rank, publish_date=date,
            snippet="Samples were prepared by sputtering and characterized using X-ray diffraction.",
            identifiers={"doi": f"10.1021/{key}", "author_affiliation_status": affiliation})

    def test_retained_papers_supply_a_different_exact_followup_after_a_miss(self):
        entity, opportunity, runner = self._case()
        self._record_index(opportunity, (
            self._hit("unmatched", 1, affiliation="unverified"), self._hit("a", 2),
            self._hit("b", 3), self._hit("c", 4)))

        first, = runner._followup_search_tasks((), self.run, opportunity, entity, now=self.run.created_at)
        self.assertEqual((first.card_id, first.sources, first.params["query"]),
                         ("Q02", ("S39",), "10.1021/a"))
        first.status = TaskStatus.DONE
        self.ledger.update_task(first)
        self.ledger.record_observation(ToolObservation(
            "OBS-empty", self.run.run_id, opportunity.opportunity_id, first.task_id, first.tool,
            status=ObsStatus.EMPTY, stop_reason="OPEN_PAPER_NOT_FOUND"))

        second, = runner._followup_search_tasks((), self.run, opportunity, entity, now=self.run.created_at)
        self.assertEqual(second.params["query"], "10.1021/b")
        self.assertEqual(runner._followup_search_tasks((), self.run, opportunity, entity,
                                                       now=self.run.created_at), [])

    def test_scope_and_method_original_are_checked_before_scheduling(self):
        _, opportunity, runner = self._case()
        _, unrelated = self.add_entity(name="另一个对象", unit="西川大学")
        self._record_index(opportunity, (self._hit("old", 1, date="2020-01-01"), self._hit("read", 2)))
        document = self.add_document(text="The samples were characterized by scanning electron microscopy.",
                                     url="https://doi.org/10.1021/read", access_level=AccessLevel.ARTICLE_TEXT)
        task = QueryTask("QT-original", self.run.run_id, opportunity.opportunity_id, "READ", "方法原件",
                         "read_document", ("S39",), idempotency_key="original", status=TaskStatus.DONE)
        self.ledger.add_task(task)
        self.ledger.record_observation(ToolObservation(
            "OBS-original", self.run.run_id, opportunity.opportunity_id, task.task_id, task.tool,
            document_ids=(document.document_id,)))
        self.assertIsNone(runner._queue_open_paper_methods(self.run, unrelated, now=self.run.created_at))
        self.assertIsNone(runner._queue_open_paper_methods(self.run, opportunity, now=self.run.created_at))


class AcademicFundingProgramTests(AcceptanceBase):
    def test_undated_official_profile_prefers_explicit_award_year_for_followup(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        award = "(1) 2021年国家自然科学基金杰出青年科学基金获得者;"
        original = "\n".join((
            "林华",
            "职称：研究员",
            "专家类别：博导、国家杰出青年科学基金获得者",
            "科研项目",
            award,
            "来访学者赵宁：2025年国家杰出青年科学基金获得者",
        ))
        profile = self.add_document(
            text=original, title="林华 -- 东川大学", publisher="东川大学",
            source_id="S29", doc_type=DocType.NEWS, publish_date=None,
            access_level=AccessLevel.ARTICLE_TEXT, url="https://www.east.edu.cn/faculty/lin",
        )
        observed_profile = ToolObservation(
            "TO-profile", self.run.run_id, opportunity.opportunity_id, "QT-profile",
            "read_document", document_ids=(profile.document_id,),
        )
        self.ledger.record_observation(observed_profile)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {})
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)

        route, = (
            item for item in runner._evidence_followup_specs(
                self.run, opportunity, entity, [observed_profile]
            )
            if item[4]["kind"] == "named_funding_program"
        )
        card, source, goal, query_text, proof, _ = route
        self.assertEqual((card, source), ("Q05", "S29"))
        self.assertEqual(proof["identifier"], "杰出青年科学基金")
        self.assertEqual(proof["award_year"], "2021")
        self.assertEqual(proof["quotes"], [award])
        self.assertEqual(proof["lines"], [5])
        query = QueryTask(
            "QT-award", self.run.run_id, opportunity.opportunity_id, card, goal, "search_records",
            (source,), {"query": query_text, "evidence_followup": proof}, idempotency_key="award",
        )
        request = registry._plan_search(query, opportunity, entity).request
        self.assertEqual(request.query, '"林华" "东川大学" "杰出青年科学基金" 项目 2021 资助名单 获批')
        altered_proof = {**proof, "award_year": "2025"}
        altered_query = replace(query, params={**query.params, "evidence_followup": altered_proof})
        with self.assertRaises(PolicyDenied):
            registry._plan_search(altered_query, opportunity, entity)

        self.ledger.add_task(query)
        url = "https://east.edu.cn/news/award"
        self.ledger.record_observation(ToolObservation(
            "TO-award", self.run.run_id, opportunity.opportunity_id, query.task_id, query.tool,
            items=(ObservationItem(
                "I-award", "东川大学杰出青年科学基金获批公告", url, source_id=source,
                identifiers={"funding_program": proof["identifier"]},
            ),),
        ))
        scope = registry._academic_evidence_read_scope(
            query, query.task_id, url, opportunity, entity,
        )
        self.assertEqual((scope["program"], scope["origin_document_id"], scope["person"]),
                         ("杰出青年科学基金", profile.document_id, "林华"))

    def test_same_name_profile_from_a_different_unit_does_not_seed_funding(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        original = "林华\n职称：研究员\n2021年国家杰出青年科学基金获得者。"
        profile = self.add_document(
            text=original, title="林华 -- 西川大学", publisher="西川大学",
            source_id="S29", doc_type=DocType.NEWS, publish_date=None,
            access_level=AccessLevel.ARTICLE_TEXT, url="https://www.west.edu.cn/faculty/lin",
        )

        self.assertEqual(academic_funding_programs(
            profile, original, entity=entity, opportunity=opportunity,
            config=self.config, cutoff=self.run.cutoff_date,
        ), ())


class AcademicPaperNeedTests(AcceptanceBase):
    def test_topic_abstract_becomes_a_scoped_followup_lead_with_no_authorship_match(self):
        topic = "oxide thin films"
        entity, opportunity = self.add_entity(name="林华", unit="东川大学", attrs={"main_direction": topic})
        self.ledger.save_gaps([Gap("G-paper-flow", self.run.run_id, opportunity.opportunity_id,
                                   "G_FIXTURE", "核实制样交接", Dimension.DIRECTION, suggested_cards=("Q03",))])
        self.ledger.add_task(QueryTask(
            "QT-material-done", self.run.run_id, opportunity.opportunity_id, "Q02", "作者论文已查",
            "search_papers", ("S03",), {"academic_discovery": {"kind": "material", "identifier": topic}},
            status=TaskStatus.DONE, idempotency_key="material-done"))
        title = "Parallel screening of oxide thin films"
        abstract = "Parallel annealing of oxide thin films creates repeated sample transfer steps."
        work = {
            "id": "https://openalex.org/W81", "doi": "https://doi.org/10.1234/oxide",
            "display_name": title, "publication_date": "2025-02-01", "type": "article",
            "abstract_inverted_index": {word: [i] for i, word in enumerate(abstract.split())},
            "authorships": [{"author": {"display_name": "Other Author"},
                             "institutions": [{"display_name": "Other University"}]}],
        }
        calls = []

        def transport(request):
            calls.append(parse_qs(urlsplit(request.url).query))
            return HttpResponse(url=request.url, status=200, body=json.dumps({"results": [work]}).encode())

        connector = OpenAlexConnector(transport=transport)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"openalex": connector})
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.addCleanup(registry.close)
        self.addCleanup(planner.close)
        next_check = "是否有同类退火批次及样品交接记录"

        def model(system, user):
            planner._model_call_hook()
            payload = json.loads(user)
            document, = payload["documents"]
            self.assertIn("Q03", payload["paper_questions"])
            lead = {"document_id": document["document_id"], "quote": abstract, "value": "sample transfer",
                    "signal": "可调查薄膜样品的批量转运是否有自动化切口", "verify_next": next_check,
                    "q_card": "Q03"}
            return {"need_leads": [lead, {**lead, "quote": title, "value": "screening"}],
                    "claims": [{"document_id": document["document_id"], "judgment_key": "DIR-MENTION",
                                "fact": "林华团队实施了这篇论文的实验。", "quote": abstract}]}

        planner._chat = model
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry, planner=planner)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        self.assertTrue(runner._run_academic_discovery(self.run, opportunity, entity, 0,
                                                      now=self.run.created_at, errors=[]))
        self.assertFalse(runner._run_academic_discovery(self.run, opportunity, entity, 1,
                                                       now=self.run.created_at, errors=[]))
        query, = calls
        self.assertEqual(query["search"], [topic])
        self.assertEqual(query["filter"], [f"to_publication_date:{self.run.cutoff_date}"])
        self.assertEqual(self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["requests"], 1)

        observation, = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        lead, = observation.article_reading["leads"]
        self.assertEqual((lead["kind"], lead["quote"], lead["verify_next"]), (PAPER_NEED_LEAD, abstract, next_check))
        self.assertEqual(lead["q_card"], "Q03")
        self.assertIn(next_check, observation.article_reading["decision_summary"])
        self.assertTrue(any(ref.endswith("摘要") for ref in observation.article_reading["section_refs"]))
        route, = [option for option in runner._evidence_followup_specs(self.run, opportunity, entity, [observation])
                  if option[4]["kind"] == "paper_gap_lead"]
        self.assertEqual(route[:3], ("Q03", "S29", next_check))
        self.assertIn('"林华" "东川大学" "sample transfer"', route[3])
        self.assertEqual(route[4]["quotes"], [abstract])
        score, claims, documents = self.evaluate(entity, opportunity)
        self.assertEqual(claims, [])
        self.assertEqual(score.coverage, 0)
        self.assertEqual(academic_progress_delta(academic_progress(score, ()),
                         academic_progress(score, [observation]))["relevant_new_leads"], 1)
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check", round_index=1,
            gaps=[], claims=[], documents=list(documents.values()), observations=[observation],
            tasks=self.ledger.list_tasks(opportunity.opportunity_id, self.run.run_id), config=self.config,
            cards_remaining=2, rounds_remaining=2, requests_remaining=50, requests_used=1)
        self.assertEqual(pack_planning_context(context)["article_leads"][0]["verify_next"], next_check)

        views = app._collect_views(self.ledger, self.run.run_id)
        writer = _ReportWriter(lambda _, user, **kw: _reply(json.loads(user)), "fixture", 5, max_tokens=3000)
        report = writer.render(self.run, self.config, views, traceable=set(),
                               read_document=self.ledger.get_verified_document_text)
        self.assertIn("文献提示的需求方向（待现场核实）", report)
        self.assertIn(next_check, report)
        self.assertIn("https://doi.org/10.1234/oxide", report)

    def test_original_workload_lead_routes_to_a_card_without_becoming_an_owned_fact(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        self.ledger.save_gaps([Gap(
            "G-workload", self.run.run_id, opportunity.opportunity_id, "G_FIXTURE",
            "核实批量样品交接", Dimension.PAIN, suggested_cards=("Q28",),
        )])
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        paper = make_doc("D-workload", run_id=self.run.run_id, doc_type=DocType.PAPER, source_id="S39",
                         access_level=AccessLevel.ARTICLE_TEXT)
        quote = "Each specimen was transferred by hand from the preparation bench to the measurement rack."
        need = {"kind": PAPER_NEED_LEAD, "document_id": paper.document_id, "quote": quote,
                "value": "transferred by hand", "q_card": "Q28", "locator": "第 3 页",
                "signal": "样品交接可能有改造空间", "verify_next": "核本团队样品交接记录"}
        obs = ToolObservation(
            "TO-workload", self.run.run_id, opportunity.opportunity_id, "QT-workload", "read_document",
            document_ids=(paper.document_id,), article_reading={"leads": [need]}, created_at=self.run.created_at,
        )
        self.ledger.record_observation(obs, [paper], {paper.document_id: quote})
        card, source, gap, query, proof, params = next(
            row for row in runner._evidence_followup_specs(self.run, opportunity, entity, [obs])
            if row[4]["kind"] == "paper_gap_lead"
        )
        self.assertEqual((card, source, proof["locator"]), ("Q28", "S29", "第 3 页"))
        task = QueryTask("QT-workload-check", self.run.run_id, opportunity.opportunity_id, card,
                         gap, "search_records", (source,), dict(params, query=query, evidence_followup=proof))
        check = registry._plan_search(task, opportunity, entity)
        self.assertTrue(check.request.filters["verified_evidence_followup"])
        self.assertEqual(self.ledger.list_claims(opportunity.opportunity_id, self.run.run_id), [])
        forged = replace(task, params=dict(task.params, evidence_followup={**proof, "quotes": ["无原文"]}))
        with self.assertRaises(PolicyDenied):
            registry._plan_search(forged, opportunity, entity)

    def test_previously_read_campus_url_is_shared_by_the_planner_and_host(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        url = "https://www.sample.edu.cn/news/methods.htm"
        duplicate = "http://sample.edu.cn/news/methods.htm"
        alternative = "https://sample.edu.cn/news/methods.htm?id=2"
        original = self.add_document(text="公开团队介绍", source_id="S29", url=url, doc_type=DocType.NEWS)
        run_id, opportunity_id = self.run.run_id, opportunity.opportunity_id
        done = QueryTask("QT-read-earlier", run_id, opportunity_id, "READ", "读原件", "read_document", ("S29",),
                         {"url": url}, status=TaskStatus.DONE, idempotency_key="fixture-original")
        self.ledger.add_task(done)
        opened = ToolObservation("TO-read-earlier", run_id, opportunity_id, done.task_id, done.tool,
                                 status=ObsStatus.OK, document_ids=(original.document_id,))
        filler = [ToolObservation(f"TO-filler-{idx}", run_id, opportunity_id, f"QT-filler-{idx}", "search_records",
                                  status=ObsStatus.EMPTY) for idx in range(12)]
        items = tuple(ObservationItem(f"I-{idx}", "林华 东川大学 实验方法", url=link, source_id="S29")
                      for idx, link in enumerate((duplicate, alternative)))
        recent = ToolObservation("TO-search", run_id, opportunity_id, "QT-search", "search_records",
                                 status=ObsStatus.OK, items=items)
        observations = [opened, *filler, recent]
        for entry in observations:
            self.ledger.record_observation(entry)
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check", round_index=2,
            gaps=[], claims=[], documents=[original], observations=observations, tasks=[done], config=self.config,
            cards_remaining=2, rounds_remaining=2, requests_remaining=30, requests_used=10)
        packed = pack_planning_context(context)
        self.assertNotIn(opened.observation_id, str(packed["recent_observations"]))
        self.assertEqual(packed["original_read_counts"]["read"], 1)
        self.assertEqual(packed["original_reads"][0]["document_id"], original.document_id)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace())
        read = ActionProposal(ActionName.READ, tool="read_document", params={"url": duplicate, "source_id": "S29"})
        self.assertIsNone(runner._build_task(read, self.run, opportunity, entity, self.run.created_at))
        tasks = runner._auto_read_tasks([SimpleNamespace(observation=recent, documents=[])],
                                        self.run, opportunity, entity, now=self.run.created_at)
        self.assertEqual([task.params["url"] for task in tasks], [alternative])

    def test_faculty_recovery_skips_certificate_alias_and_unrelated_same_name(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        run_id, oid = self.run.run_id, opportunity.opportunity_id
        correct = ObservationItem("correct", "林华 · 东川大学材料学院", "https://www.east.edu.cn/profile/1",
                                  publisher="东川大学材料学院", source_id="S29")
        older = replace(correct, item_id="same-url", url="http://east.edu.cn/profile/1")
        wrong = ObservationItem("wrong", "西川大学教师主页 林华 中文主页", "https://faculty.west.edu.cn/linhua",
                                source_id="S29", snippet="西川大学体育系讲师")
        linked = replace(wrong, item_id="linked", url="https://news.west.edu.cn/info/team.htm",
                         snippet="该记录同时明确东川大学林华在两校项目中的分工")
        new_original = replace(correct, item_id="other-source", url="https://lab.east.edu.cn/groups/1")
        done = QueryTask("QT-profile", run_id, oid, "READ", "原件", "read_document", ("S29",),
                         {"url": correct.url}, status=TaskStatus.DONE, idempotency_key="cert-profile")
        check = ToolObservation("TO-cert", run_id, oid, done.task_id, "read_document", status=ObsStatus.DEGRADED,
                                error="[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local issuer certificate")
        latest = ToolObservation("TO-candidates", run_id, oid, "QT-candidates", "search_records",
                                 items=(wrong, older, new_original, linked))
        self.ledger.add_task(done)
        self.ledger.record_observation(check)
        self.ledger.record_observation(latest)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace())
        tasks = runner._auto_read_tasks([SimpleNamespace(observation=latest, documents=[])],
                                        self.run, opportunity, entity, now=self.run.created_at)
        self.assertEqual({task.params["url"] for task in tasks}, {new_original.url, linked.url})
        proposed = ActionProposal(ActionName.READ, tool="read_document", params={"url": wrong.url, "source_id": "S29"})
        self.assertIsNone(runner._build_task(proposed, self.run, opportunity, entity, self.run.created_at))
        dual_role = "林华现任东川大学材料学院教授，兼任西川大学材料科学学院教授。"
        self.assertFalse(unrelated_faculty_candidate(wrong, entity, self.config, {"east.edu.cn"},
                                                    identity_excerpts=(dual_role,)))

    def test_blocked_platform_routes_the_paper_method_to_an_official_original(self):
        entity, opportunity = self.add_entity(name="林华", unit="东川大学")
        run_id, opportunity_id = self.run.run_id, opportunity.opportunity_id
        text = "Methods\nThe measurements were carried out using a time-resolved spectrometer."
        paper = self.add_document(text=text, source_id="S39", title="A thin film measurement",
                                  doc_type=DocType.PAPER)
        doi = "10.1234/experimental-method"
        paper = replace(paper, identifiers={"doi": doi})
        self.ledger.upsert_document(paper, text)
        self.ledger.save_gaps([Gap("G-method", run_id, opportunity_id, "G_FIXTURE", "核实执行方",
                                   Dimension.DIRECTION, suggested_cards=("Q03",))])
        item = ObservationItem("I-matched", paper.title, source_id="S04", doc_type="paper",
                               identifiers={"author_affiliation_status": "matched", "doi": doi})
        found = ToolObservation("TO-paper", run_id, opportunity_id, "QT-paper", "search_papers",
                                items=(item,))
        cue = {"document_id": paper.document_id, "kind": "instrument_name", "value": "time-resolved spectrometer",
               "quote": text.splitlines()[1], "locator": "Methods"}
        read = ToolObservation("TO-method", run_id, opportunity_id, "QT-method", "read_document",
                               document_ids=(paper.document_id,), article_reading={"leads": [cue]})
        platform = QueryTask("QT-platform", run_id, opportunity_id, "Q04", "查共享平台", "search_records", ("S40",),
                             {"evidence_followup": {"kind": "instrument_name", "identifier": cue["value"]}},
                             status=TaskStatus.DONE, idempotency_key="method-platform")
        self.ledger.add_task(platform)
        blocked = ToolObservation("TO-platform", run_id, opportunity_id, platform.task_id, platform.tool,
                                  status=ObsStatus.BLOCKED)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace())
        before = runner._evidence_followup_specs(self.run, opportunity, entity, [found, read])
        self.assertFalse(any(option[4]["kind"] == "paper_method_original" for option in before))
        after = runner._evidence_followup_specs(self.run, opportunity, entity, [found, read, blocked])
        recovered, = [option for option in after if option[4]["kind"] == "paper_method_original"]
        self.assertEqual(recovered[:2], ("Q03", "S29"))
        self.assertIn(f'"{cue["value"]}"', recovered[3])
        self.assertEqual(recovered[4]["quotes"], [cue["quote"]])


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
        same_anchor = SimpleNamespace(dimensions={"direction": SimpleNamespace(anchor=1, confidence="high")})
        self.assertEqual(academic_progress_delta(before, academic_progress(same_anchor, []))["improved_dimensions"], [])
