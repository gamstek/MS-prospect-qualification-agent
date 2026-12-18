"""Synthetic profile, routing, and model rewrite regression tests."""

from dataclasses import replace
from json import loads
from unittest.mock import patch

from mca_harness import domain, util
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.context_budget import pack_planning_context
from mca_harness.runtime.planner import HeuristicPlanner, LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.store import Store
from mca_harness.tools.base import ExecutionResult
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase


class RecordingRegistry:
    offline_only = True

    def __init__(self, store: Store) -> None:
        self.store = store
        self.requests: list[domain.QueryTask] = []

    def execute(
        self,
        task: domain.QueryTask,
        opportunity: domain.Opportunity,
        entity: domain.Entity,
        *,
        now: str,
    ) -> ExecutionResult:
        self.requests.append(task)
        self.store.add_budget(task.run_id, task.opportunity_id, "requests", 1)
        observation = domain.ToolObservation(
            f"OBS-{task.task_id}",
            task.run_id,
            opportunity.opportunity_id,
            task.task_id,
            task.tool,
            status=domain.ObsStatus.EMPTY,
            actual_params={"query": task.params["query"], "fixture_requests": 1},
            request_count=1,
            created_at=now,
        )
        return ExecutionResult(observation)


class ResearchProfilePlanningTests(AcceptanceBase):
    def context(self, card_id: str = "Q10") -> PlanningContext:
        entity, opp = self.add_entity(
            track=domain.Track.INDUSTRY,
            name="甲号合成企业",
            unit="甲号合成企业",
            attrs={
                "main_direction": "高分子",
                "sub_direction": "改性树脂、循环树脂",
                "representative_products": "连接器试样；联络邮箱 fake@example.invalid",
                "stock_code": "999999",
                "private_notes": "未获准字段",
            },
        )
        return PlanningContext(
            self.run, opp, entity, "gap_check", 1, available_cards=(self.config.cards[card_id],)
        )

    def runner(self, planner: ReActPlanner | None = None) -> ResearchRunner:
        return ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=RecordingRegistry(self.ledger),
            planner=planner or HeuristicPlanner(self.config),
            clock=lambda: NOW,
            max_workers=1,
        )

    def apply_rewrite(
        self,
        ctx: PlanningContext,
        query: str,
        **params: object,
    ) -> tuple[domain.QueryTask, dict]:
        (card,) = ctx.available_cards
        action = domain.ActionProposal(
            domain.ActionName.SEARCH, card_id=card.card_id, params={"query": query, **params}
        )
        runner = self.runner()
        (planned,) = runner._q_coverage_actions(ctx, [action], ctx.available_cards)
        task = runner._build_task(planned, ctx.run, ctx.opportunity, ctx.entity, NOW)
        self.assertIsNotNone(task)
        row = self.ledger.list_events(
            ctx.run.run_id,
            opportunity_id=ctx.opportunity.opportunity_id,
            event_type="query_sanitized",
        )[-1]["payload"]
        return task, row

    def test_react_material_rewrite_reaches_registry_with_same_card_source_and_wave(self) -> None:
        prompts = []

        def reply(
            _system: str,
            payload: str,
            *,
            use_rewrite: bool = True,
            **_options: object,
        ) -> dict:
            data = loads(payload)
            prompts.append(data)
            if not any(card["card_id"] == "Q10" for card in data["available_cards"]):
                return {"actions": [{"action": "finish", "stop_reason": "S_REVIEWABLE"}]}
            terms = {row["field"]: row["term"] for row in data["research_profile"]["input_hints"]}
            query = (
                f"{data['entity']['name']} {terms['representative_products']} 可靠性验证 检测报告"
            )
            params = {"query": query} if use_rewrite else {}
            return {"actions": [{"action": "search", "card_id": "Q10", "params": params}]}

        ctx = self.context()
        planner = ReActPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        model_runner = self.runner(planner)
        with patch.object(planner, "_chat", side_effect=reply):
            model_runner.run_opportunity(ctx.opportunity.opportunity_id)
        rule_ctx = self.context()
        rule_runner = self.runner(planner)

        def reply_with_template(*args: str, **options: object) -> dict:
            return reply(*args, use_rewrite=False, **options)

        with patch.object(planner, "_chat", side_effect=reply_with_template):
            rule_runner.run_opportunity(rule_ctx.opportunity.opportunity_id)
        model_requests = model_runner.registry.requests
        rule_requests = rule_runner.registry.requests
        self.assertEqual(
            [(row.card_id, row.sources) for row in model_requests],
            [(row.card_id, row.sources) for row in rule_requests],
        )
        self.assertEqual(model_runner.config.digest, rule_runner.config.digest)
        model_query = next(row.params["query"] for row in model_requests if row.card_id == "Q10")
        rule_query = next(row.params["query"] for row in rule_requests if row.card_id == "Q10")
        self.assertEqual(model_query, "甲号合成企业 连接器试样 可靠性验证 检测报告")
        self.assertNotEqual(model_query, rule_query)
        before = str(prompts[0]["research_profile"])
        self.assertIn("改性树脂", before)
        self.assertIn("可靠性验证", before)
        self.assertNotIn("example.invalid", before)
        self.assertNotIn("未获准字段", before)
        self.assertEqual(ctx.entity.attrs["sub_direction"], "改性树脂、循环树脂")
        audit = self.ledger.list_events(
            ctx.run.run_id,
            opportunity_id=ctx.opportunity.opportunity_id,
            event_type="query_sanitized",
        )
        row = next(
            event["payload"]
            for event in audit
            if event["payload"]["card_id"] == "Q10"
            and event["payload"].get("kind") == "rewrite_gate"
        )
        self.assertEqual(row["mode"], "agent_rewrite")
        self.assertEqual(row["suggested_sha256"], util.sha256_text(model_query))
        self.assertEqual(row["task_query_sha256"], util.sha256_text(model_query))
        self.assertNotIn(ctx.entity.canonical_name, str(row))

    def test_mixed_wave_proposes_query_only_for_due_card_and_cites_old_card(self) -> None:
        entity, opp = self.add_entity(
            name="合成人甲",
            unit="合成研究院",
            attrs={"main_direction": "高分子"},
        )
        new_card = self.config.cards["Q26"]
        old_card = replace(self.config.cards["Q24"], source_ids=("S29",))
        anchor = "原位样品交换装置"
        quote = f"实验组测试了{anchor}。"
        original = self.add_document(text=quote)
        claim = domain.Claim(
            "CL-mixed-wave",
            self.run.run_id,
            opp.opportunity_id,
            entity.entity_id,
            "DIR-MENTION",
            domain.Dimension.DIRECTION,
            "测试装置",
            quote,
            "正文",
            original.document_id,
            original.source_id,
            status=domain.ClaimStatus.ACCEPTED,
        )
        ctx = PlanningContext(
            self.run,
            opp,
            entity,
            "gap_check",
            1,
            tried_cards=(old_card.card_id,),
            available_cards=(new_card, old_card),
            claims=(claim,),
            documents=(original,),
            card_states=({"card_id": old_card.card_id, "attempts": 1},),
            coverage_due_cards=(new_card.card_id,),
            coverage_revisit_cards=(old_card.card_id,),
        )

        def reply(_system: str, payload: str, **_options: object) -> dict:
            data = loads(payload)
            rows = {card["search_mode"]: card for card in data["available_cards"]}
            new = rows["rewrite_query"]
            old = rows["coverage_revisit"]
            self.assertEqual(new["proposal_params"], ["query"])
            self.assertIn("委外检测", new["query_terms"])
            self.assertEqual(new["declared_sources"], list(new_card.source_ids))
            self.assertNotIn("sources", new)
            self.assertEqual(old["proposal_params"], ["query", "sources", "revisit_basis"])
            self.assertEqual(old["sources"], ["S29"])
            self.assertNotIn("declared_sources", old)
            self.assertIn("一张 rewrite_query 卡提出改词", data["instructions"])
            return {
                "actions": [
                    {
                        "action": "search",
                        "card_id": new["card_id"],
                        "params": {"query": f"{data['entity']['name']} 高分子 委外检测"},
                    },
                    {
                        "action": "search",
                        "card_id": old["card_id"],
                        "params": {
                            "query": f"{anchor} 数据接口 使用手册",
                            "sources": old["sources"],
                            "revisit_basis": {
                                "claim_id": data["known_facts"][0]["claim_id"],
                                "anchor": anchor,
                            },
                        },
                    },
                ]
            }

        planner = ReActPlanner(
            self.config,
            LlmConfig("https://model.invalid/v1", "", "fixture"),
            planning_output="structured",
        )
        runner = self.runner(planner)
        with patch.object(planner, "_chat", side_effect=reply) as model:
            proposals = planner.propose_actions(ctx)
        self.assertEqual(model.call_count, 1)
        (first,) = runner._q_coverage_actions(ctx, proposals, (new_card,))
        self.assertEqual(first.params["query"], "合成人甲 高分子 委外检测")
        self.assertEqual(first.params["sources"], list(new_card.source_ids))
        self.assertEqual(first.query_audit.mode, "agent_rewrite")
        revisit = runner._coverage_revisit(ctx, proposals, ())
        self.assertIsNotNone(revisit)
        followup, proof = revisit
        self.assertEqual(followup.card_id, old_card.card_id)
        self.assertEqual(followup.params["sources"], ["S29"])
        self.assertEqual(proof["claim_id"], claim.claim_id)
        wrong_route = replace(proposals[0], params={**proposals[0].params, "sources": ["S29"]})
        (fallback,) = runner._q_coverage_actions(ctx, [wrong_route], (new_card,))
        self.assertEqual(fallback.query_audit.reason, "different_sources")
        self.assertEqual(fallback.params["sources"], first.params["sources"])

    def test_rewrite_reaches_registered_web_connector_with_fake_transport(self) -> None:
        sent = []

        class FrozenProvider:
            name = "offline-profile"

            def search(self, query: str, *, count: int, domain: str) -> list:
                sent.append(query)
                return []

        ctx = self.context("Q08")
        query = "甲号合成企业 连接器试样 检测中心"
        task, row = self.apply_rewrite(ctx, query)
        connector = BochaSearchConnector(provider=FrozenProvider(), source_ids=("S29",))
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"web": connector})
        self.addCleanup(registry.close)
        result = registry.execute(task, ctx.opportunity, ctx.entity, now=NOW)
        self.assertEqual(sent, [query])
        self.assertEqual(result.observation.request_count, 1)
        self.assertEqual(row["task_query_sha256"], util.sha256_text(sent[0]))

    def test_rejects_other_entity_sensitive_terms_and_wrong_question(self) -> None:
        for query, reason in (
            ("乙号合成企业 检测报告", "ungrounded_term"),
            ("甲号合成企业 乙号合成企业 检测报告", "ungrounded_term"),
            ("甲号合成企业 检测报告 fake@example.invalid", "sensitive_query"),
            ("甲号合成企业 伪造国际项目 999999 检测报告", "ungrounded_term"),
            ("甲号合成企业 site:impostor.invalid 检测报告", "ungrounded_term"),
            ("甲号合成企业 OR 检测报告", "ungrounded_term"),
            ("甲号合成企业 可靠性验证", "missing_task_term"),
            ("甲号合成企业 研发费用表", "ungrounded_term"),
            ("甲号合成企业 检测报告 \ud800", "sensitive_query"),
        ):
            with self.subTest(reason=reason):
                ctx = self.context()
                task, audit = self.apply_rewrite(ctx, query)
                self.assertEqual((audit["mode"], audit["reason"]), ("template_fallback", reason))
                self.assertNotEqual(task.params["query"], query)

    def test_keeps_source_and_host_parameters(self) -> None:
        ctx = self.context()
        query = "甲号合成企业 连接器试样 检测报告"
        task, audit = self.apply_rewrite(ctx, query, sources=["S99"], max_results=9999)
        (card,) = ctx.available_cards
        self.assertEqual(audit["reason"], "different_sources")
        self.assertEqual(task.sources, card.source_ids)
        self.assertEqual(task.params["max_results"], card.max_results)

    def test_valid_doi_replaces_name_but_foreign_unverified_or_future_doi_does_not(self) -> None:
        self.check_paper_anchor()
        self.check_paper_anchor(opportunity_id="O-other")
        self.check_paper_anchor(status=domain.ClaimStatus.PROPOSED)
        self.check_paper_anchor(publish_date="2027-01-01")

    def check_paper_anchor(
        self,
        *,
        opportunity_id: str | None = None,
        status: domain.ClaimStatus | None = None,
        publish_date: str | None = None,
    ) -> None:
        entity, opp = self.add_entity(name="合成人甲", unit="合成理工大学")
        original = self.add_document(
            text="合成理工大学实验组制备样品。", publish_date=publish_date or "2025-01-01"
        )
        doc = replace(original, identifiers={"doi": "10.5555/synthetic-test"})
        claim = domain.Claim(
            "CL-synthetic",
            self.run.run_id,
            opportunity_id or opp.opportunity_id,
            entity.entity_id,
            "DIR-MENTION",
            domain.Dimension.DIRECTION,
            "制备样品",
            "合成理工大学实验组制备样品。",
            "正文",
            doc.document_id,
            doc.source_id,
            status=status or domain.ClaimStatus.ACCEPTED,
            applicable_unit=opp.execution_unit,
        )
        card = self.config.cards["Q03"]
        ctx = PlanningContext(
            self.run,
            opp,
            entity,
            "gap_check",
            1,
            available_cards=(card,),
            documents=(doc,),
            claims=(claim,),
        )
        query = "10.5555/synthetic-test 作者贡献"
        task, audit = self.apply_rewrite(ctx, query)
        if opportunity_id or status or publish_date:
            self.assertEqual(audit["reason"], "ungrounded_term")
            self.assertNotEqual(task.params["query"], query)
        else:
            self.assertEqual(task.params["query"], query)
            self.assertIn("doi", audit["term_origins"])

    def test_industry_accepts_only_document_bound_stock_code(self) -> None:
        ctx = self.context("Q09")
        original = self.add_document(
            text="证券代码：999999",
            publisher=ctx.entity.canonical_name,
            doc_type=domain.DocType.ANNUAL_REPORT,
        )
        claim = domain.Claim(
            "CL-code",
            self.run.run_id,
            ctx.opportunity.opportunity_id,
            ctx.entity.entity_id,
            "DIR-IDENTITY",
            domain.Dimension.DIRECTION,
            "证券代码",
            "证券代码：999999",
            "封面",
            original.document_id,
            original.source_id,
            status=domain.ClaimStatus.ACCEPTED,
            applicable_unit=ctx.opportunity.execution_unit,
        )
        ctx = replace(ctx, claims=(claim,), documents=(original,))
        task, audit = self.apply_rewrite(ctx, "999999 年度报告")
        self.assertEqual(task.params["query"], "999999 年度报告")
        self.assertIn("stock_code", audit["term_origins"])

    def test_verified_project_ref_is_scoped_to_the_current_opportunity(self) -> None:
        entity, opp = self.add_entity(unit="合成研究院", project_ref="FIXTURE-PROJECT-3")
        quote = "项目编号：FIXTURE-PROJECT-3，由合成研究院承担。"
        original = self.add_document(text=quote, doc_type=domain.DocType.PROJECT_RECORD)
        claim = domain.Claim(
            "CL-project",
            self.run.run_id,
            opp.opportunity_id,
            entity.entity_id,
            "PUR-PROJECT-FUND",
            domain.Dimension.PURCHASING_POWER,
            "项目承担单位",
            quote,
            "正文",
            original.document_id,
            original.source_id,
            status=domain.ClaimStatus.ACCEPTED,
            applicable_unit=opp.execution_unit,
        )
        ctx = PlanningContext(
            self.run,
            opp,
            entity,
            "gap_check",
            1,
            claims=(claim,),
            documents=(original,),
            available_cards=(self.config.cards["Q05"],),
        )
        task, audit = self.apply_rewrite(ctx, "FIXTURE-PROJECT-3 立项公告")
        self.assertEqual(task.params["query"], "FIXTURE-PROJECT-3 立项公告")
        self.assertIn("project_ref", audit["term_origins"])

    def test_verified_campus_domain_limits_institutional_search(self) -> None:
        entity, opp = self.add_entity(name="合成人丙", unit="合成技术大学")
        quote = "合成人丙任职于合成技术大学。"
        original = self.add_document(
            text=quote,
            doc_type=domain.DocType.NEWS,
            publisher=entity.primary_unit,
            source_id="S33",
            url="https://fixture-campus.edu.cn/faculty",
        )
        claim = domain.Claim(
            "CL-campus",
            self.run.run_id,
            opp.opportunity_id,
            entity.entity_id,
            "DIR-IDENTITY",
            domain.Dimension.DIRECTION,
            "任职机构",
            quote,
            "正文",
            original.document_id,
            original.source_id,
            status=domain.ClaimStatus.ACCEPTED,
            applicable_unit=opp.execution_unit,
        )
        ctx = PlanningContext(
            self.run,
            opp,
            entity,
            "gap_check",
            1,
            claims=(claim,),
            documents=(original,),
            available_cards=(self.config.cards["Q04"],),
        )
        query = "site:fixture-campus.edu.cn 预约记录"
        task, audit = self.apply_rewrite(ctx, query)
        self.assertEqual(task.params["query"], query)
        self.assertIn("official_domain", audit["term_origins"])

    def test_keeps_first_author_search(self) -> None:
        entity, opp = self.add_entity(name="合成人乙", unit="合成大学")
        card = self.config.cards["Q02"]
        ctx = PlanningContext(self.run, opp, entity, "planning", 0, available_cards=(card,))
        packed = pack_planning_context(
            replace(
                ctx,
                available_cards=(card, self.config.cards["Q03"]),
                coverage_due_cards=("Q02", "Q03"),
            )
        )
        author, methods = packed["available_cards"]
        self.assertEqual(author["search_mode"], "protected_author_search")
        self.assertEqual(author["proposal_params"], [])
        self.assertEqual(methods["search_mode"], "rewrite_query")
        self.assertEqual(methods["proposal_params"], ["query"])
        task, audit = self.apply_rewrite(ctx, "合成人乙 可靠性验证")
        self.assertEqual(task.params["filters"]["author_name"], entity.canonical_name)
        self.assertEqual(audit["reason"], "protected_author_search")
