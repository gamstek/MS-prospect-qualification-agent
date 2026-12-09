"""Exercise gap-round reads without external calls or changes to frozen originals."""

import json
from dataclasses import replace
from unittest.mock import Mock, patch

from mca_harness import domain
from mca_harness.runtime.context import build_reading_context
from mca_harness.runtime.context_budget import ContextBudget
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.reading_passages import document_passages
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ExecutionResult, ToolDocument, build_document, make_result
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import AcceptanceBase, NOW, legacy_q_config


class PlannedReadTests(AcceptanceBase):
    def test_comprehensive_review_reuses_previously_inspected_paper_method(self):
        entity, opportunity = self.add_entity(name="林秋实", unit="山海大学")
        observed = "Ceramic filters were characterized using optical microscopy."
        text = ("题名：Ceramic filters\n署名机构：林秋实 | 山海大学\n" + "引言和背景信息。\n" * 60
                + "【正文节：Experimental section / Morphology】\n" + observed
                + "\n【正文节：Experimental section / Preparation】\n"
                + "Ceramic filters were fabricated by slip casting. " + "其他工艺说明。\n" * 40)
        document = self.add_document(text=text, title="Ceramic filters", publisher="Fixture",
                                     url="https://sample.edu.cn/article/ceramics", source_id="S39",
                                     doc_type=domain.DocType.PAPER, access_level=domain.AccessLevel.ARTICLE_TEXT)
        budget = ContextBudget(max_chars=10000, max_document_chars=600)
        parts = document_passages(document.document_id, text, {}, budget.max_document_chars)
        method = next(part for part in parts if observed in text[part.start:part.end])
        receipt = domain.ToolObservation("OBS-paper-method", self.run.run_id, opportunity.opportunity_id,
            "QT-paper-method", "read_document", document_ids=(document.document_id,), request_count=0,
            article_reading={"inspected_passages": [method.passage_id, document.document_id + ":7-8"]})
        self.ledger.record_observation(receipt)
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"),
                              budget=budget)
        self.addCleanup(planner.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), planner=planner)
        documents, texts = {document.document_id: document}, {document.document_id: text}
        preferred = runner._paper_review_passages(documents, texts, (receipt,), ())
        self.assertEqual(preferred, (method.passage_id,))

        def model(_, user):
            payload = json.loads(user)
            self.assertTrue(any(observed in p["text"] for doc in payload["documents"]
                                for p in doc.get("passages", ())))
            return {"claims": []}

        planner._chat = model
        ctx = build_reading_context(run=self.run, opportunity=opportunity, entity=entity,
            observation=receipt, documents=documents, texts=texts, claims=(),
            question="本轮核对经费来源与采购时点。", preferred_passages=preferred)
        review = planner.review_evidence(ctx)
        self.assertIn(method.passage_id, review.inspected_passages)

    def test_gap_round_reads_requested_retained_passage_without_network(self):
        entity, opportunity = self.add_entity(name="林秋实", unit="山海大学")
        quote = "林秋实任山海大学材料学院教授，研究方向为多孔陶瓷制备。"
        body = "导航信息及院系公开介绍。\n" * 150 + "\n【正文节：教师任职信息】\n" + quote
        document = self.add_document(text=body, title="林秋实 -- 山海大学", publisher="山海大学",
                                     url="https://sample.edu.cn/teacher/1", source_id="S29",
                                     doc_type=domain.DocType.NEWS, access_level=domain.AccessLevel.ARTICLE_TEXT)
        self.ledger.record_observation(domain.ToolObservation(
            "OBS-retained-profile", self.run.run_id, opportunity.opportunity_id, "QT-retained-profile",
            "read_document", document_ids=(document.document_id,), request_count=0))
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"),
                              budget=ContextBudget(max_chars=9000, max_document_chars=1400))
        self.addCleanup(planner.close)
        inspected = []

        def fake_model(_, user):
            payload = json.loads(user)
            if payload.get("verification_feedback") is not None:
                return {"claims": []}
            if "documents" in payload:
                inspected.extend(p for doc in payload["documents"] for p in doc.get("passages", ()))
                return {"claims": []}
            return {"actions": [{"action": "read", "tool": "read_document", "card_id": "Q03",
                                 "target_gap": "核对已保存的任职段落", "params": {
                                     "document_ref": document.document_id,
                                     "offset": [body.index(quote), len(body)],
                                 }}]}

        planner._chat = fake_model
        registry = Mock(offline_only=True)
        registry.historical_papers.return_value = ()
        runner = ResearchRunner(config=legacy_q_config(self.config), store=self.ledger,
                                registry=registry, planner=planner)
        runner._ensure_deferred_academic_coverage = lambda _, proposals, **kwargs: proposals
        runner._round(self.run, opportunity, entity, 1, now=NOW, errors=[])

        receipts = self.ledger.list_events(self.run.run_id, event_type="planned_read_result")
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["payload"]["documents"], [document.document_id])
        self.assertTrue(receipts[0]["payload"]["examined_passages"])
        self.assertTrue(any(quote in span["text"] and span["start"] > 1400 for span in inspected))
        self.assertEqual(self.ledger.get_document_text(document.document_id), body)
        self.assertEqual(runner.enforcer.budget(self.run.run_id, opportunity.opportunity_id).requests_used, 0)
        self.assertFalse(registry.execute.called)
        self.assertFalse(any("P_STAGE_GATE" in str(event["payload"]) for event in
                             self.ledger.list_events(self.run.run_id, event_type="plan_rejected")))

    def test_planned_network_read_requires_saved_candidate_in_same_opportunity(self):
        entity, opportunity = self.add_entity(name="林秋实", unit="山海大学")
        _, other = self.add_entity(name="赵青", unit="平江大学")
        item = domain.ObservationItem("I-verified-link", "林秋实", "https://sample.edu.cn/faculty/1",
                                      source_id="S29", doc_type=domain.DocType.NEWS)
        obs = domain.ToolObservation("O-verified-link", self.run.run_id, opportunity.opportunity_id,
                                     "T-prior-search", "search_records", items=(item,))
        original = domain.QueryTask(obs.task_id, self.run.run_id, opportunity.opportunity_id, "Q01", "搜主页",
                                    "search_records", idempotency_key="prior-profile-search")
        self.ledger.add_task(original)
        self.ledger.record_observation(obs)
        proposal = domain.ActionProposal(domain.ActionName.READ, target_gap="核对个人主页", card_id="Q03",
                                         tool="read_document", params={"observation_id": obs.observation_id,
                                                                      "item_id": item.item_id})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        task, reason = runner._schedule_planned_read(proposal, self.run, opportunity, {}, (obs,), now=NOW)
        self.assertFalse(reason)
        self.assertEqual(task.params["url"], item.url)
        self.assertEqual(task.params["search_task_id"], obs.task_id)
        wrong, reason = runner._schedule_planned_read(proposal, self.run, other, {}, (), now=NOW)
        self.assertIsNone(wrong)
        self.assertEqual(reason, domain.RC.P_DEPENDENCY_UNMET)

    def test_affiliation_read_is_scoped_to_saved_candidate_and_excluded_from_verification(self):
        from mca_harness.runtime.affiliation_conflict import academic_affiliation_candidates

        entity, opportunity = self.add_entity(name="林秋实", unit="山海大学")
        rejected_url = "http://new-campus.edu.cn/faculty/profile.pdf"
        obs = domain.ToolObservation("O-affiliation-lead", self.run.run_id, opportunity.opportunity_id,
                                     "T-search-affiliation", "search_records", status=domain.ObsStatus.EMPTY,
                                     actual_params={"relevance_rejected": [{"url": rejected_url,
                                         "title": "林秋实", "source_id": "S29", "reason": "target_unit_missing"}]})
        self.ledger.record_observation(obs)
        reader = DocumentReaderConnector(policy=self.config.policy)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"read_document": reader})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry)
        runner._plan_round(self.run, opportunity, entity, 0, now=NOW)
        self.assertFalse(any(task.params.get("affiliation_candidate_id") for task in
                             self.ledger.list_tasks(opportunity.opportunity_id, self.run.run_id)))
        lead, = academic_affiliation_candidates(entity, (obs,), self.config.policy)
        task = domain.QueryTask(
            "QT-historical-affiliation", self.run.run_id, opportunity.opportunity_id, "READ",
            "历史任职核查", "read_document", ("S29",), idempotency_key="past-affiliation-check",
            params={"url": lead.url, "source_id": "S29", "planned_read": True,
                    "candidate_scope": "affiliation_diagnosis", "affiliation_candidate_id": lead.candidate_id,
                    "affiliation_observation_id": lead.observation_id},
        )
        self.ledger.add_task(task)
        text = "姓名：林秋实\n2005-2016 山海大学教授\n2016-现在天川大学教授"
        document = build_document(run_id=self.run.run_id, source_id="S29", url=task.params["url"], text=text,
                                  publisher="天川大学", title="林秋实", doc_type=domain.DocType.NEWS,
                                  access_level=domain.AccessLevel.ARTICLE_TEXT)
        result = make_result("read_document", domain.ObsStatus.OK, documents=[ToolDocument(document, text)])
        with patch.object(reader, "read", return_value=result) as read:
            wrong = replace(task, params={**task.params, "affiliation_candidate_id": "AFF-wrong"})
            denied = registry.execute(wrong, opportunity, entity, now=NOW)
            self.assertEqual(denied.observation.stop_reason, domain.RC.P_DEPENDENCY_UNMET)
            read.assert_not_called()
            acquired = registry.execute(task, opportunity, entity, now=NOW)
            read.assert_called_once()
        retained, = acquired.documents
        self.assertEqual(retained.identifiers["candidate_scope"], "affiliation_diagnosis")
        self.assertEqual(retained.identifiers["affiliation_observation_id"], obs.observation_id)
        self.assertIsNone(runner._reading_context_for_execution(self.run, opportunity, entity, acquired, now=NOW))

    def test_reads_one_ranked_faculty_profile_across_sources(self) -> None:
        preferred = "https://sample.edu.cn/faculty/selected"
        supplied = "https://sample.edu.cn/faculty/supplied"
        items = tuple(domain.ObservationItem(
            f"I-{rank}", f"林秋实 · {unit}材料学院", url, publisher=f"{unit}材料学院",
            source_id=source, doc_type=domain.DocType.NEWS, snippet=snippet, rank=rank,
            identifiers={"discovery_route": "official_faculty_directory"},
        ) for source, url, unit, snippet, rank in (
            ("S33", "https://sample.edu.cn/faculty/unrelated", "山海大学", "研究多孔陶瓷", 1),
            ("S29", "https://other.edu.cn/faculty/another", "西川大学", "研究薄膜光学", 2),
            ("S33", "https://sample.edu.cn/faculty/second", "山海大学", "研究薄膜光学", 6),
            ("S29", preferred, "山海大学", "研究薄膜光学", 3),
        ))
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object())
        for hits, profile_url, expected in ((items, "", preferred), (items[::-1], "", preferred),
                                            (items, supplied, supplied)):
            with self.subTest(profile_url=profile_url, first_hit=hits[0].url):
                entity, opportunity = self.add_entity(
                    name="林秋实", unit="山海大学", attrs={"profile_url": profile_url,
                                                              "main_direction": "薄膜光学"},
                )
                observation = domain.ToolObservation(
                    "O-profiles", self.run.run_id, opportunity.opportunity_id, "T-profiles",
                    "search_records", items=hits,
                )
                tasks = runner._auto_read_tasks(
                    [ExecutionResult(observation)], self.run, opportunity, entity, now=NOW,
                )
                self.assertEqual([task.params["url"] for task in tasks], [expected])
