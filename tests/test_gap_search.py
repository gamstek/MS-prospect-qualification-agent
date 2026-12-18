"""Fixed opportunity-local gaps, model replies, and offline search transport."""

from contextlib import nullcontext
from dataclasses import replace
from json import loads
from unittest.mock import patch

from mca_harness import domain
from mca_harness.evidence.gap import G_MISSING_DIMENSION, G_WINDOW_UNKNOWN
from mca_harness.runtime.context import BudgetView, PlanningContext
from mca_harness.runtime.context_budget import pack_planning_context
from mca_harness.runtime.evidence_decision import (
    EvidenceOption,
    choose_evidence_next,
    comparison_evidence,
)
from mca_harness.runtime.gap_search import scoped_originals
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.research_profile import build_research_profile, validate_query_rewrite
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase


class GapSearchTests(AcceptanceBase):
    def context(self, track: domain.Track, *card_ids: str) -> PlanningContext:
        entity, opp = self.add_entity(track=track, name="合成测试主体", unit="合成实验单元")
        quote = "合成测试主体在合成实验单元完成了甲号试样的制备与表征。"
        doc = self.add_document(text=quote, url="https://fixture.edu.cn/test-original")
        claim = domain.Claim(
            "C-direction", self.run.run_id, opp.opportunity_id, entity.entity_id,
            "DIR-MATERIAL-TASK", domain.Dimension.DIRECTION, quote, quote, "正文第一段",
            doc.document_id, doc.source_id, applicable_unit=opp.execution_unit,
            status=domain.ClaimStatus.ACCEPTED, validated_anchor=2,
        )
        return PlanningContext(
            self.run, opp, entity, "gap_check", 1,
            available_cards=tuple(self.config.cards[key] for key in card_ids),
            coverage_due_cards=card_ids, claims=(claim,), documents=(doc,),
            budget=BudgetView(round_index=1, cards_remaining=len(card_ids), requests_remaining=1),
        )

    def gap(self, ctx: PlanningContext, dimension: domain.Dimension, priority: int = 200,
            code: str = G_MISSING_DIMENSION) -> domain.Gap:
        return domain.Gap(
            f"G-{dimension.value}", ctx.run.run_id, ctx.opportunity.opportunity_id, code,
            "待核同一对象的实际原件字段", dimension, priority=priority,
        )

    def test_each_track_has_seven_distinct_objectives_on_declared_sources(self) -> None:
        cards = tuple(self.config.cards)
        for track in domain.Track:
            with self.subTest(track=track):
                ctx = self.context(track)
                ctx.available_cards = tuple(
                    self.config.cards[key] for key in cards
                    if self.config.cards[key].track in (track.value, "both")
                )
                ctx.gaps = tuple(self.gap(ctx, dim) for dim in domain.Dimension)
                profile = build_research_profile(ctx, self.config)
                self.assertEqual({target.dimension for target in profile.gap_search},
                                 set(domain.Dimension))
                self.assertEqual(len({target.terms for target in profile.gap_search}), 7)
                self.assertFalse(profile.prefer_missing)
                for target in profile.gap_search:
                    for card_id, sources in target.routes:
                        self.assertTrue(set(sources) <= set(self.config.cards[card_id].source_ids))
                        self.assertTrue(sources)

    def test_confirmed_direction_prioritizes_only_open_dimensions_of_this_opportunity(self) -> None:
        ctx = self.context(domain.Track.ACADEMIC, "Q28", "Q29", "Q30")
        direction = self.gap(ctx, domain.Dimension.DIRECTION)
        pain = self.gap(ctx, domain.Dimension.PAIN, 100)
        integration = self.gap(ctx, domain.Dimension.INTEGRATION, 200)
        compliance = self.gap(ctx, domain.Dimension.COMPLIANCE, 300)
        ctx.gaps = (replace(direction, status="closed"), pain, integration,
                    replace(compliance, opportunity_id="O-other"))
        partial = replace(
            ctx.claims[0], claim_id="C-partial", dimension=domain.Dimension.INTEGRATION,
            judgment_key="INT-PARTIAL", validated_anchor=None,
        )
        ctx.claims = (*ctx.claims, partial)
        view = pack_planning_context(ctx, config=self.config)["gap_search"]
        self.assertTrue(view["prefer_missing"])
        self.assertEqual(view["direction_basis"]["claim_id"], "C-direction")
        self.assertEqual([row["dimension"] for row in view["targets"]], ["integration", "pain"])
        self.assertEqual(view["targets"][0]["original_basis"]["claim_id"], "C-partial")
        ctx.current_dimension_anchors = {"integration": 1}
        hard_gate = self.gap(ctx, domain.Dimension.WILLINGNESS, 400, G_WINDOW_UNKNOWN)
        ctx.gaps = (*ctx.gaps, hard_gate)
        view = pack_planning_context(ctx, config=self.config)["gap_search"]
        self.assertFalse(view["prefer_missing"])
        self.assertEqual([row["dimension"] for row in view["targets"]], ["pain"])

    def test_protected_author_and_previously_attempted_card_get_no_new_terms(self) -> None:
        ctx = self.context(domain.Track.ACADEMIC, "Q02", "Q03", "Q28")
        ctx.round_index = 0
        ctx.tried_cards = ("Q28",)
        ctx.gaps = (self.gap(ctx, domain.Dimension.DIRECTION), self.gap(ctx, domain.Dimension.PAIN))
        payload = pack_planning_context(ctx, config=self.config)
        self.assertEqual(payload["available_cards"][0]["search_mode"], "protected_author_search")
        routes = [row for target in payload["gap_search"]["targets"] for row in target["routes"]]
        self.assertEqual({route["card_id"] for route in routes}, {"Q03"})

    def test_other_subject_or_stale_original_cannot_establish_direction_priority(self) -> None:
        ctx = self.context(domain.Track.INDUSTRY, "Q29")
        ctx.gaps = (self.gap(ctx, domain.Dimension.INTEGRATION),)
        claim, doc = ctx.claims[0], ctx.documents[0]
        cases = (
            (replace(claim, entity_id="E-alien"), doc),
            (replace(claim, applicable_unit="另一执行单元"), doc),
            (replace(claim, status=domain.ClaimStatus.CONFLICT), doc),
            (replace(claim, quote=""), doc),
            (claim, replace(doc, publish_date="2015-01-01")),
            (claim, replace(doc, event_date="2027-01-01")),
            (claim, replace(doc, access_level=domain.AccessLevel.ABSTRACT)),
        )
        for source_claim, source_doc in cases:
            with self.subTest(claim=source_claim, document=source_doc):
                view = build_research_profile(replace(ctx, claims=(source_claim,),
                                                      documents=(source_doc,)), self.config)
                self.assertIsNone(view.direction_basis)
                self.assertFalse(view.prefer_missing)

    def test_project_term_is_required_and_wrong_project_cannot_enable_rewrite(self) -> None:
        ctx = self.context(domain.Track.ACADEMIC, "Q05")
        ctx.opportunity.project_ref = "TEST-1001"
        ctx.gaps = (self.gap(ctx, domain.Dimension.PURCHASING_POWER),)
        card, claim, doc = ctx.available_cards[0], ctx.claims[0], ctx.documents[0]
        doc.doc_type = domain.DocType.PROJECT_RECORD
        wrong = replace(claim, quote="项目编号 TEST-1002，合成测试主体完成试样表征。")
        wrong_project = build_research_profile(replace(ctx, claims=(wrong,)), self.config)
        self.assertFalse(wrong_project.gap_search)
        ctx.claims = (replace(claim, quote="项目编号 TEST-1001，合成测试主体完成试样表征。"),)
        profile = build_research_profile(ctx, self.config)
        term = profile.gap_search[0].terms[0]
        query = f"合成测试主体 TEST-1001 {term}"
        self.assertEqual(validate_query_rewrite(query, ctx, card, profile)[0], query)
        _, audit = validate_query_rewrite(f"合成测试主体 {term}", ctx, card, profile)
        self.assertEqual(audit.reason, "missing_gap_search_project")
        ctx.opportunity.lot_ref = "02"
        self.assertFalse(build_research_profile(ctx, self.config).gap_search)

    def test_comparison_originals_exclude_other_lots_and_entities(self) -> None:
        ctx = self.context(domain.Track.INDUSTRY, "Q29")
        ctx.opportunity.project_ref = "TEST-1001"
        ctx.opportunity.lot_ref = "02"
        claim, doc = ctx.claims[0], ctx.documents[0]
        quote = "项目编号：TEST-1001，标包编号：02，合成实验单元完成试样表征。"
        claim = replace(claim, quote=quote)
        other = replace(doc, document_id="D-other", source_family="other")
        wrong_lot = replace(claim, claim_id="C-lot", document_id="D-other",
                            quote=claim.quote.replace("02", "03"))
        wrong_entity = replace(claim, claim_id="C-entity", document_id="D-other", entity_id="E-X")
        docs = {doc.document_id: doc, other.document_id: other}
        self.assertEqual(scoped_originals((wrong_lot, wrong_entity, claim), docs, ctx.opportunity,
                                          ctx.run.cutoff_date), ((claim, doc),))
        option = EvidenceOption("trace", "Q29", "interface", "对接原件",
                                target_dimensions=("direction",))
        rows = comparison_evidence([option], (wrong_lot, wrong_entity, claim), docs,
                                   ctx.opportunity, ctx.run.cutoff_date)
        self.assertEqual([row["claim_id"] for row in rows["trace"]], [claim.claim_id])

    def test_query_terms_stay_bound_to_the_current_dimension_and_card(self) -> None:
        ctx = self.context(domain.Track.INDUSTRY, "Q29", "Q30")
        ctx.gaps = tuple(self.gap(ctx, dim) for dim in
                         (domain.Dimension.COMPLIANCE, domain.Dimension.INTEGRATION))
        q29, q30 = ctx.available_cards
        profile = build_research_profile(ctx, self.config)
        terms = {target.dimension: target.terms[0] for target in profile.gap_search}
        integration = terms[domain.Dimension.INTEGRATION]
        compliance = terms[domain.Dimension.COMPLIANCE]
        query = f"合成测试主体 {integration}"
        self.assertEqual(validate_query_rewrite(query, ctx, q29, profile)[0], query)
        self.assertEqual(validate_query_rewrite(query, ctx, q30, profile)[1].reason,
                         "ungrounded_term")
        _, audit = validate_query_rewrite(f"{query} {compliance}", ctx, q29, profile)
        self.assertEqual(audit.reason, "mixed_gap_search_terms")
        ctx.gaps = (ctx.gaps[0],)
        profile = build_research_profile(ctx, self.config)
        self.assertEqual(validate_query_rewrite(query, ctx, q29, profile)[1].reason,
                         "ungrounded_term")

    def test_evidence_model_keeps_choice_and_existing_request_ranking(self) -> None:
        options = (
            EvidenceOption("a", "Q29", "interface", "在用设备接口", estimated_requests=2,
                           target_dimensions=("integration",),
                           route=("search_records", "Q29", ("S29",), "")),
            EvidenceOption("b", "Q28", "operating_record", "批次检测周转", estimated_requests=1,
                           target_dimensions=("pain",),
                           route=("search_records", "Q28", ("S40",), "")),
        )
        args = {"requests_remaining": 2, "max_choices": 1,
                "missing_weights": {"integration": 10, "pain": 15}}
        self.assertEqual(choose_evidence_next(options, **args).option_ids, ("b",))

        def reply(payload: dict) -> dict:
            self.assertEqual([row["option_id"] for row in payload["options"]], ["b", "a"])
            self.assertEqual(payload["options"][1]["missing_dimensions"], ["integration"])
            self.assertEqual(payload["options"][1]["route_sources"], ["S29"])
            return {"option_ids": ["a"], "reason": "先核设备对接。"}

        choice = choose_evidence_next(options, model=reply, **args)
        self.assertEqual((choice.option_ids, choice.method), (("a",), "model"))

    def test_fixed_reply_changes_sent_query_at_equal_cost_on_both_tracks(self) -> None:
        for track, term in ((domain.Track.ACADEMIC, "课题组数据权限审查"),
                            (domain.Track.INDUSTRY, "质检数据留存审计")):
            with self.subTest(track=track):
                baseline = self.send_fixed_rewrite(track, term, enable_targets=False)
                targeted = self.send_fixed_rewrite(track, term, enable_targets=True)
                self.assertEqual(baseline[1:], targeted[1:])
                self.assertEqual(targeted[1], 1)
                self.assertNotIn(term, baseline[0])
                self.assertIn(term, targeted[0])

    def send_fixed_rewrite(self, track: domain.Track, term: str, *,
                           enable_targets: bool) -> tuple[str, int, tuple[str, ...]]:
        sent: list[str] = []

        class FrozenProvider:
            name = "offline-gap-search"

            def search(self, query: str, *, count: int, domain: str) -> list:
                sent.append(query)
                return []

        ctx = self.context(track, "Q30")
        ctx.gaps = (self.gap(ctx, domain.Dimension.COMPLIANCE),)
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        reply = {"actions": [{"action": "search", "card_id": "Q30",
                              "params": {"query": f"合成测试主体 {term}"}}]}
        connector = BochaSearchConnector(provider=FrozenProvider(), source_ids=("S29",))
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"web": connector})
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry,
                                planner=planner, clock=lambda: NOW, max_workers=1)
        baseline = (nullcontext() if enable_targets else patch(
            "mca_harness.runtime.research_profile.build_gap_search", return_value=(),
        ))
        with patch.object(planner, "_chat", return_value=reply) as model, baseline:
            proposals = planner.propose_actions(ctx)
            (planned,) = runner._q_coverage_actions(ctx, proposals, ctx.available_cards)
        self.assertEqual(model.call_count, 1)
        payload = loads(model.call_args.args[1])
        self.assertEqual("gap_search" in payload, enable_targets)
        errors = runner.enforcer.check_action(planned, stage=ctx.stage, opportunity=ctx.opportunity,
                                              run_id=ctx.run.run_id, card_attempts={})
        self.assertFalse(errors)
        task = runner._build_task(planned, ctx.run, ctx.opportunity, ctx.entity, NOW)
        self.assertIsNotNone(task)
        expected = "validated" if enable_targets else "ungrounded_term"
        self.assertEqual(planned.query_audit.reason, expected)
        result = registry.execute(task, ctx.opportunity, ctx.entity, now=NOW)
        self.assertEqual(len(sent), 1)
        return sent[0], result.observation.request_count, task.sources
