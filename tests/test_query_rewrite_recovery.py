"""Offline coverage rewrites with fixed model replies and captured outbound queries."""

from collections.abc import Callable
from dataclasses import replace
from json import loads
from unittest.mock import patch

from mca_harness import domain, util
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpRequest, HttpResponse
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase


class QueryRewriteRecoveryTests(AcceptanceBase):
    def context(self, *card_ids: str, material: str = "改性 树脂") -> PlanningContext:
        entity, opportunity = self.add_entity(
            track=domain.Track.INDUSTRY,
            name="甲号合成企业",
            unit="甲号合成企业",
            attrs={"main_direction": material, "sample": "连接器 试样"},
            project_ref="FIXTURE-LOCAL-8",
        )
        return PlanningContext(
            self.run,
            opportunity,
            entity,
            "gap_check",
            1,
            available_cards=tuple(self.config.cards[card_id] for card_id in card_ids),
            coverage_due_cards=card_ids,
        )

    def fixed_wave(
        self,
        runner: ResearchRunner,
        ctx: PlanningContext,
        reply: list[dict],
    ) -> list[domain.QueryTask]:
        with patch.object(runner.planner, "_chat", return_value={"actions": reply}) as model:
            proposals = runner.planner.propose_actions(ctx)
        self.assertEqual(model.call_count, 1)
        self.assertEqual(len(proposals), len(reply))
        tasks = []
        actions = runner._q_coverage_actions(ctx, proposals, ctx.available_cards)
        for rank, action in enumerate(actions):
            task = runner._build_task(action, ctx.run, ctx.opportunity, ctx.entity, NOW)
            self.assertIsNotNone(task)
            task.params["q_coverage_rank"] = rank
            tasks.append(task)
        return tasks

    def runner(self, registry: ToolRegistry | None = None) -> ResearchRunner:
        if registry is None:
            registry = ToolRegistry(self.config, self.config.policy, self.ledger, {})
            self.addCleanup(registry.close)
        return ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            planner=ReActPlanner(
                self.config,
                LlmConfig("https://model.invalid/v1", "", "synthetic"),
                planning_output="structured",
            ),
            clock=lambda: NOW,
            max_workers=1,
        )

    def audit(self, ctx: PlanningContext) -> dict[str, dict]:
        return {
            event["payload"]["card_id"]: event["payload"]
            for event in self.ledger.list_events(
                ctx.run.run_id,
                opportunity_id=ctx.opportunity.opportunity_id,
                event_type="query_sanitized",
            )
            if event["payload"].get("kind") == "rewrite_gate"
        }

    @staticmethod
    def proposal(card_id: str, **params: object) -> dict:
        return {"action": "search", "card_id": card_id, "params": params}

    def test_fixed_model_and_outbound_transport_against_template(self) -> None:
        self.run.budget = {"requests_per_opportunity": 4, "requests_per_run": 8}
        self.ledger.update_run(self.run)
        sent: list[tuple[str, str]] = []

        def transport_for(source: str) -> Callable[[HttpRequest], HttpResponse]:
            def transport(request: HttpRequest) -> HttpResponse:
                sent.append((source, loads(request.body)["query"]))
                return HttpResponse(status=200, body=b'{"data":{"webPages":{"value":[]}}}')

            return transport

        connectors = {
            source: BochaSearchConnector(
                (source,),
                api_key="fixture-only",
                transport=transport_for(source),
            )
            for source in ("S14", "S19", "S29")
        }
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, connectors)
        self.addCleanup(registry.close)
        runner = self.runner(registry)
        control = self.context("Q08", "Q10")
        recovery = self.context("Q08", "Q10")
        q08_sources = self.config.cards["Q08"].source_ids
        raw_q08 = "检测 中心　甲号合成企业 改性树脂"
        raw_q10 = "检验报告 甲号合成企业 连接器试样"
        expected_q08 = "检测中心 甲号合成企业 改性 树脂"
        expected_q10 = "检验报告 甲号合成企业 连接器 试样"
        control_reply = [self.proposal("Q10"), self.proposal("Q08")]
        recovery_reply = [
            self.proposal("Q10", query=raw_q10, sources=[], filters={}),
            self.proposal("Q08", query=raw_q08, sources=list(reversed(q08_sources))),
        ]

        def deliver(
            ctx: PlanningContext, reply: list[dict]
        ) -> tuple[
            list[domain.QueryTask],
            list[domain.ToolObservation],
            list[tuple[str, str, str]],
        ]:
            sent.clear()
            tasks = self.fixed_wave(runner, ctx, reply)
            observations = []
            rows = []
            for task in tasks:
                previous = len(sent)
                result = registry.execute(task, ctx.opportunity, ctx.entity, now=NOW)
                observations.append(result.observation)
                rows.extend((task.card_id, source, query) for source, query in sent[previous:])
            return tasks, observations, rows

        before, before_obs, before_sent = deliver(control, control_reply)
        after, after_obs, after_sent = deliver(recovery, recovery_reply)
        self.assertEqual([task.card_id for task in after], ["Q08", "Q10"])
        self.assertEqual(
            [(task.card_id, task.sources) for task in before],
            [(task.card_id, task.sources) for task in after],
        )
        for baseline, rewrite in zip(before, after, strict=True):
            self.assertEqual(baseline.params | {"query": rewrite.params["query"]}, rewrite.params)
        call_order = [(card, source) for card, source, _ in before_sent]
        self.assertEqual(call_order, [(card, source) for card, source, _ in after_sent])
        self.assertEqual(
            call_order, [("Q08", "S29"), ("Q08", "S19"), ("Q10", "S29"), ("Q10", "S14")]
        )
        self.assertEqual([obs.request_count for obs in before_obs], [2, 2])
        self.assertEqual([obs.request_count for obs in after_obs], [2, 2])
        self.assertEqual(
            self.ledger.budget_used(self.run.run_id, control.opportunity.opportunity_id),
            self.ledger.budget_used(self.run.run_id, recovery.opportunity.opportunity_id),
        )
        self.assertEqual(self.ledger.budget_used(self.run.run_id)["requests"], 8)
        self.assertEqual(
            [query for _, _, query in after_sent],
            [
                expected_q08,
                expected_q08,
                before_sent[2][2],
                expected_q10,
            ],
        )
        self.assertEqual(before_sent[0][2], before[0].params["query"])
        self.assertNotEqual(before_sent[0][2], expected_q08)
        self.assertNotEqual(before_sent[3][2], expected_q10)
        self.assertEqual(after_obs[1].actual_params["source_queries"]["S29"], after_sent[2][2])
        self.assertNotEqual(after_sent[2][2], expected_q10)

        audits = self.audit(recovery)
        for card_id, suggested, adopted in (
            ("Q08", raw_q08, expected_q08),
            ("Q10", raw_q10, expected_q10),
        ):
            audit = audits[card_id]
            self.assertEqual((audit["mode"], audit["reason"]), ("agent_rewrite", "validated"))
            self.assertEqual(audit["suggested_sha256"], util.sha256_text(suggested))
            self.assertEqual(audit["accepted_query_sha256"], util.sha256_text(adopted))
            self.assertEqual(audit["task_query_sha256"], util.sha256_text(adopted))
            self.assertNotIn(recovery.entity.canonical_name, str(audit))
        self.assertEqual(
            audits["Q08"]["normalizations"],
            [
                "source_order",
                "cjk_phrase_spacing",
                "text_normalized",
            ],
        )
        self.assertEqual(
            audits["Q10"]["normalizations"],
            [
                "sources_unspecified",
                "redundant_host_params",
                "cjk_phrase_spacing",
            ],
        )

    def test_unauthorized_source_scope_and_parameters_fall_back(self) -> None:
        runner = self.runner()
        ctx = self.context("Q26")
        (card,) = ctx.available_cards
        query = "甲号合成企业 第三方检测"
        sources = list(card.source_ids)
        for params, reason in (
            ({"sources": ["S29"]}, "different_sources"),
            ({"sources": sources + ["S99"]}, "different_sources"),
            ({"sources": sources + [sources[0]]}, "different_sources"),
            ({"sources": [source.lower() for source in sources]}, "different_sources"),
            ({"filters": {"project_ref": "FIXTURE-OTHER-8"}}, "different_search_params"),
            ({"lot_ref": "FIXTURE-LOT-2"}, "different_search_params"),
            ({"max_results": card.max_results + 1}, "different_search_params"),
        ):
            with self.subTest(params=params):
                reply = [self.proposal("Q26", query=query, **params)]
                (task,) = self.fixed_wave(runner, ctx, reply)
                audit = self.audit(ctx)["Q26"]
                self.assertEqual((audit["mode"], audit["reason"]), ("template_fallback", reason))
                self.assertIsNone(audit["accepted_query_sha256"])
                self.assertEqual(task.sources, card.source_ids)
                self.assertEqual(task.params["max_results"], card.max_results)
                self.assertNotEqual(task.params["query"], query)

        (task,) = self.fixed_wave(runner, ctx, [self.proposal("Q26", query=query, sources=sources)])
        self.assertEqual(task.params["query"], query)
        self.assertEqual(self.audit(ctx)["Q26"]["normalizations"], ["redundant_sources"])

    def test_foreign_terms_punctuation_seams_and_unverified_identifiers_fall_back(self) -> None:
        runner = self.runner()
        ctx = self.context("Q10")
        for added, reason in (
            ("乙号合成企业", "ungrounded_term"),
            ("伪造工程项目", "ungrounded_term"),
            ("FIXTURE-LOCAL-8", "ungrounded_term"),
            ("标包二", "ungrounded_term"),
            ("S29", "ungrounded_term"),
            ("site:fixture.invalid", "ungrounded_term"),
            ("检验报告乙号合成企业", "ungrounded_term"),
            ("检验 报告检测报告", "ungrounded_term"),
            ('甲号合成企业"检验报告"', "malformed_or_ambiguous"),
            ("虚构邮箱@example.invalid", "sensitive_query"),
            ("密钥", "sensitive_query"),
        ):
            with self.subTest(added=added):
                query = f"甲号合成企业 检验报告 {added}"
                (task,) = self.fixed_wave(runner, ctx, [self.proposal("Q10", query=query)])
                audit = self.audit(ctx)["Q10"]
                self.assertEqual(audit["reason"], reason)
                self.assertEqual(audit["suggested_sha256"], util.sha256_text(query))
                self.assertNotIn(added, task.params["query"])
                self.assertNotIn(ctx.entity.canonical_name, str(audit))

    def test_ambiguous_spacing_cannot_adopt_multiple_catalog_phrases(self) -> None:
        ctx = self.context("Q10", material="合成树 脂片、合成 树脂片")
        query = "甲号合成企业 合成树脂片 检验报告"
        runner = self.runner()
        (task,) = self.fixed_wave(runner, ctx, [self.proposal("Q10", query=query)])
        self.assertEqual(self.audit(ctx)["Q10"]["reason"], "ambiguous_term")
        self.assertNotEqual(task.params["query"], query)

    def test_exact_phrase_boundaries_and_business_word_order(self) -> None:
        runner = self.runner()
        ctx = self.context("Q10")
        for query in (
            '试样 检测报告 "甲号合成企业"',
            '"test report" 甲号合成企业',
            "甲号合成企业 试样检测报告",
        ):
            with self.subTest(query=query):
                (task,) = self.fixed_wave(runner, ctx, [self.proposal("Q10", query=query)])
                self.assertEqual(task.params["query"], query)
                self.assertEqual(self.audit(ctx)["Q10"]["normalizations"], [])

    def test_child_execution_subject_and_protected_q02(self) -> None:
        runner = self.runner()
        ctx = self.context("Q10")
        child = replace(
            ctx.opportunity,
            execution_unit="甲号合成试验站",
            parent_opportunity_id="O-P",
        )
        child_ctx = replace(ctx, opportunity=child)
        for subject, reason in (
            ("甲号合成企业", "missing_execution_scope"),
            ("甲号合成 试验站", "validated"),
        ):
            with self.subTest(subject=subject):
                reply = [self.proposal("Q10", query=f"{subject} 检验报告")]
                self.fixed_wave(runner, child_ctx, reply)
                self.assertEqual(self.audit(child_ctx)["Q10"]["reason"], reason)

        entity, opportunity = self.add_entity(name="合成人乙", unit="合成大学")
        academic = PlanningContext(
            self.run,
            opportunity,
            entity,
            "planning",
            0,
            available_cards=(self.config.cards["Q02"],),
            coverage_due_cards=("Q02",),
        )
        (task,) = self.fixed_wave(
            runner,
            academic,
            [
                self.proposal("Q02", query="合成人乙 组合 材料", sources=[]),
            ],
        )
        self.assertEqual(self.audit(academic)["Q02"]["reason"], "protected_author_search")
        self.assertEqual(task.params["filters"]["author_name"], entity.canonical_name)

    def test_protected_first_search_keeps_rationale_without_query_or_credentials(self) -> None:
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {}, offline_only=True)
        self.addCleanup(registry.close)
        runner = self.runner(registry)
        runner.max_rounds = 1
        for query in ("合成查询    不可回显", "API_KEY=fixture-sensitive-value"):
            with self.subTest(query=query):
                entity, opportunity = self.add_entity(name="合成人乙", unit="合成大学")
                reason = "先锁定实验方法"
                echoed = util.norm_text(query)
                proposed = self.proposal("Q02", query=query, sources=["S03"])
                proposed["decision_summary"] = (
                    f"{reason}。\n{echoed}。 ＡＰＩ＿ＫＥＹ=fixture-private-value"
                )
                reply = {
                    "decision_summary": f"先定位同一作者的论文。{echoed}",
                    "actions": [proposed],
                }
                with patch.object(runner.planner, "_chat", return_value=reply):
                    runner.run_opportunity(opportunity.opportunity_id)
                plan = self.ledger.list_events(
                    self.run.run_id,
                    opportunity_id=opportunity.opportunity_id,
                    event_type="plan_proposed",
                )[0]["payload"]
                q02 = next(action for action in plan["actions"] if action["card_id"] == "Q02")
                if query.startswith("API_KEY"):
                    self.assertEqual(q02["decision_summary"], "先沿已知作者和单位定位论文。")
                else:
                    self.assertIn(reason, q02["decision_summary"])
                    self.assertIn("先定位同一作者的论文", plan["decision_summary"])
                self.assertNotIn("\n", q02["decision_summary"])
                ctx = PlanningContext(self.run, opportunity, entity, "planning", 0)
                audit = self.audit(ctx)["Q02"]
                self.assertEqual(audit["reason"], "protected_author_search")
                self.assertEqual(audit["suggested_sha256"], util.sha256_text(query))
                for forbidden in (echoed, "fixture-private-value", "fixture-sensitive-value"):
                    self.assertNotIn(forbidden, str((plan, audit)))
