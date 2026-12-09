"""Offline contract tests for the opt-in ReAct planning output."""

from __future__ import annotations

import json
from typing import Any, Literal
from unittest import skipUnless
from unittest.mock import Mock, patch

from mca_harness import app, domain
from mca_harness.errors import ConfigError
from mca_harness.runtime.async_runtime import ModelBudgetExceeded
from mca_harness.runtime.context import (
    PlanningContext,
    build_planning_context,
    build_reading_context,
)
from mca_harness.runtime.planner import LlmConfig, LlmPlanner
from mca_harness.runtime.policy import PolicyEnforcer
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools import build_registry
from mca_harness.tools.async_http import AsyncHttpClient, AsyncHttpError, AsyncHttpResponse
from tests import test_acceptance

try:
    import langgraph.checkpoint.sqlite
    import langgraph.graph  # noqa: F401
except ImportError:
    LANGGRAPH_INSTALLED = False
else:
    LANGGRAPH_INSTALLED = True


NOW = test_acceptance.NOW
PLAN_FUNCTION = "propose_actions"


def model_response(message: dict[str, Any], finish_reason: str = "stop") -> AsyncHttpResponse:
    return AsyncHttpResponse(
        200,
        body=json.dumps({
            "choices": [{"message": message, "finish_reason": finish_reason}],
        }).encode("utf-8"),
    )


def tool_call(arguments: str, *, name: str = PLAN_FUNCTION) -> dict[str, Any]:
    return {
        "id": "call-plan",
        "type": "function",
        "function": {"name": name, "arguments": arguments},
    }


def plan_response(actions: list[dict[str, Any]]) -> AsyncHttpResponse:
    arguments = json.dumps({"actions": actions}, ensure_ascii=False)
    return model_response({"content": None, "tool_calls": [tool_call(arguments)]}, "tool_calls")


class StructuredPlanningTests(test_acceptance.AcceptanceBase):
    def _planner(
        self, *, mode: Literal["json", "structured"] = "structured",
        repair_attempts: int = 1, stream: bool = False,
    ) -> ReActPlanner:
        llm = LlmConfig(
            base_url="https://open.bigmodel.cn/api/paas/v4",
            api_key="fixture-credential",
            model="glm-5.3-flash",
            stream=stream,
        )
        planner = ReActPlanner(
            self.config, llm, planning_output=mode, repair_attempts=repair_attempts,
        )
        self.addCleanup(planner.close)
        return planner

    def _plan_context(self) -> PlanningContext:
        entity, opportunity = self.add_entity()
        return build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[], tasks=[],
            config=self.config, cards_remaining=2, rounds_remaining=2,
            requests_remaining=40, requests_used=0,
        )

    def test_structured_plan_uses_only_proposal_function_and_existing_budget_hook(self) -> None:
        context = self._plan_context()
        planner = self._planner(stream=True)
        reserve = Mock()
        planner.set_model_call_hook(reserve)
        card_id = context.available_cards[0].card_id
        reply = plan_response([{
            "action": "search",
            "card_id": card_id,
            "tool": "search_records",
            "params": {"query": "测试材料研究"},
        }])
        with patch.object(AsyncHttpClient, "post_json", return_value=reply) as transport:
            proposal, = planner.propose_actions(context)
        self.assertEqual(proposal.action, domain.ActionName.SEARCH)
        self.assertEqual(proposal.card_id, card_id)
        self.assertEqual(planner.last_error, "")
        reserve.assert_called_once_with()

        _, payload = transport.await_args.args
        function, = [tool["function"] for tool in payload["tools"]]
        self.assertEqual(function["name"], PLAN_FUNCTION)
        self.assertIn("actions", function["parameters"]["properties"])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertFalse(payload["stream"])
        self.assertNotIn("response_format", payload)
        self.assertIs(transport.await_args.kwargs["token"], planner.cancel_token)

    def test_invalid_tool_envelopes_repair_once_and_fall_back(self) -> None:
        finish = '{"actions":[{"action":"finish"}]}'
        search = {
            "action": "search", "card_id": "Q02", "tool": "search_records",
        }
        malformed = {
            "invalid arguments": [tool_call("{broken")],
            "wrong tool name": [tool_call(finish, name="search_records")],
            "markdown arguments": [tool_call("`" * 3 + "json\n" + finish + "\n" + "`" * 3)],
            "invalid field type": [tool_call('{"actions":[{"action":"finish","target_gap":4}]}')],
            "multiple calls": [tool_call(finish), tool_call(finish)],
            "malformed sources": [tool_call(json.dumps({
                "actions": [{**search, "params": {"query": "fixture", "sources": [{"id": "S03"}]}}],
            }))],
            "malformed filters": [tool_call(json.dumps({
                "actions": [{**search, "params": {"query": "fixture", "filters": ["missing map"]}}],
            }))],
            "non-finite result limit": [tool_call(json.dumps({
                "actions": [{
                    **search, "params": {"query": "fixture", "max_results": float("inf")},
                }],
            }))],
        }
        context = self._plan_context()
        for label, calls in malformed.items():
            with self.subTest(label=label):
                planner = self._planner()
                fallback = domain.ActionProposal(action=domain.ActionName.REQUEST_REVIEW)
                invalid = model_response({"content": None, "tool_calls": calls}, "tool_calls")
                with (
                    patch.object(AsyncHttpClient, "post_json", return_value=invalid) as transport,
                    patch.object(planner.fallback, "propose_actions", return_value=[fallback]),
                ):
                    self.assertEqual(planner.propose_actions(context), [fallback])
                self.assertEqual(transport.await_count, 2)
                self.assertTrue(planner.last_error)
                self.assertEqual(planner.planning_stats["planning_invalid_responses"], 2)

    def test_legacy_react_discards_bad_nested_parameters_but_keeps_valid_actions(self) -> None:
        context = self._plan_context()
        planner = self._planner(mode="json")
        card_id = context.available_cards[0].card_id
        search = {"action": "search", "card_id": card_id, "tool": "search_records"}
        actions = [
            {**search, "params": {"query": "fixture", "sources": [{"id": "S03"}]}},
            {**search, "params": {"query": "fixture", "filters": ["not an object"]}},
            {"action": "finish", "params": None, "rationale_tags": "fixture"},
        ]
        reply = model_response({"content": json.dumps({"actions": actions})})
        with patch.object(AsyncHttpClient, "post_json", return_value=reply) as transport:
            proposal, = planner.propose_actions(context)
        self.assertEqual(proposal.action, domain.ActionName.FINISH)
        self.assertEqual(proposal.rationale_tags, ("fixture",))
        self.assertEqual(planner.planning_stats["planning_rejected_actions"], 2)
        transport.assert_awaited_once()

    def test_legacy_llm_discards_missing_and_untyped_actions(self) -> None:
        context = self._plan_context()
        planner = LlmPlanner(self.config, self._planner().llm)
        self.addCleanup(planner.close)
        raw = {"actions": [{}, {"action": "search", "card_id": ["Q02"]}, {"action": "finish"}]}
        reply = model_response({"content": json.dumps(raw)})
        with patch.object(AsyncHttpClient, "post_json", return_value=reply) as transport:
            proposal, = planner.propose_actions(context)
        self.assertEqual(proposal.action, domain.ActionName.FINISH)
        transport.assert_awaited_once()

    def test_host_rejects_malformed_parameters_from_direct_planners(self) -> None:
        context = self._plan_context()
        enforcer = PolicyEnforcer(self.config, self.ledger)
        proposal = domain.ActionProposal(
            action=domain.ActionName.SEARCH, target_gap="fixture",
            card_id=context.available_cards[0].card_id, tool="search_records",
            params={"query": "fixture", "sources": [{"id": "S03"}], "filters": "bad"},
        )
        errors = enforcer.check_action(
            proposal, stage="planning", opportunity=context.opportunity, run_id=self.run.run_id,
        )
        self.assertCountEqual(errors, ["P_ACTION_INVALID:sources", "P_ACTION_INVALID:filters"])

    def test_provider_http_failure_uses_rule_fallback_without_format_retry(self) -> None:
        context = self._plan_context()
        planner = self._planner()
        fallback = domain.ActionProposal(action=domain.ActionName.REQUEST_REVIEW)
        with (
            patch.object(
                AsyncHttpClient, "post_json",
                side_effect=AsyncHttpError("fixture HTTP rate limit", status=429),
            ) as transport,
            patch.object(planner.fallback, "propose_actions", return_value=[fallback]),
        ):
            self.assertEqual(planner.propose_actions(context), [fallback])
        transport.assert_awaited_once()
        self.assertIn("429", planner.last_error)
        self.assertEqual(planner.planning_stats["planning_attempts"], 1)
        self.assertEqual(planner.planning_stats["planning_invalid_responses"], 0)

    def test_valid_envelope_still_checks_available_cards_and_accepts_repair(self) -> None:
        context = self._plan_context()
        planner = self._planner()
        invalid = plan_response([{
            "action": "search",
            "card_id": "Q999",
            "tool": "search_records",
            "params": {"query": "测试材料"},
        }])
        corrected = plan_response([{"action": "finish"}])
        with patch.object(
            AsyncHttpClient, "post_json", side_effect=[invalid, corrected],
        ) as transport:
            proposal, = planner.propose_actions(context)
        self.assertEqual(proposal.action, domain.ActionName.FINISH)
        self.assertEqual(transport.await_count, 2)
        self.assertEqual(planner.last_error, "")
        self.assertEqual(planner.planning_stats["planning_rejected_actions"], 1)

    def test_exhausted_budget_skips_model_and_fallback(self) -> None:
        context = self._plan_context()
        planner = self._planner()
        reserve = Mock(side_effect=ModelBudgetExceeded(limit=2, used=2))
        planner.set_model_call_hook(reserve)
        with (
            patch.object(AsyncHttpClient, "post_json") as transport,
            patch.object(planner.fallback, "propose_actions") as fallback,
        ):
            with self.assertRaises(ModelBudgetExceeded):
                planner.propose_actions(context)
        transport.assert_not_awaited()
        fallback.assert_not_called()

    def test_legacy_plan_and_structured_planner_reading_keep_json_transport(self) -> None:
        planner = self._planner(mode="json")
        plan = model_response({"content": '{"actions":[{"action":"finish"}]}'})
        with patch.object(AsyncHttpClient, "post_json", return_value=plan) as transport:
            proposal, = planner.propose_actions(self._plan_context())
        self.assertEqual(proposal.action, domain.ActionName.FINISH)
        _, payload = transport.await_args.args
        self.assertNotIn("tools", payload)
        self.assertEqual(payload["response_format"], {"type": "json_object"})

        entity, opportunity = self.add_entity()
        text = "通知：送样请提前 3 天预约。"
        document = self.add_document(text=text, doc_type=domain.DocType.FACILITY_NOTICE)
        observation = domain.ToolObservation(
            observation_id="TO-STRUCTURED-READ", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="QT-STRUCTURED-READ",
            tool="read_document", status=domain.ObsStatus.OK,
            document_ids=(document.document_id,), created_at=NOW,
        )
        context = build_reading_context(
            run=self.run, opportunity=opportunity, entity=entity, observation=observation,
            documents={document.document_id: document},
            texts={document.document_id: text}, claims=[],
        )
        reading = model_response({"content": '{"claims":[]}'})
        structured_planner = self._planner(stream=True)
        with patch.object(AsyncHttpClient, "post_json", return_value=reading) as transport:
            self.assertEqual(structured_planner.propose_claims(context), [])
        self.assertEqual(structured_planner.last_error, "")
        _, payload = transport.await_args.args
        self.assertNotIn("tools", payload)
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertTrue(payload["stream"])

    @skipUnless(LANGGRAPH_INSTALLED, "install the LangGraph extra")
    def test_langgraph_uses_structured_planner_and_shared_budget(self) -> None:
        config = test_acceptance.legacy_q_config(self.config)
        _, opportunity = self.add_entity()
        registry = build_registry(config, config.policy, self.ledger, offline_only=True)
        planner = self._planner()
        runner = ResearchRunner(
            config=config, store=self.ledger, registry=registry, planner=planner,
            clock=lambda: NOW, max_rounds=1, max_workers=1, academic_engine="langgraph",
        )
        invalid = model_response({"content": None, "tool_calls": [tool_call("{broken")]})
        corrected = plan_response([{"action": "finish"}])
        with patch.object(
            AsyncHttpClient, "post_json", side_effect=[invalid, corrected],
        ) as transport:
            result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.rounds, 1)
        self.assertEqual(transport.await_count, 2)
        self.assertEqual(
            self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)["model_calls"], 2,
        )
        self.assertTrue((self.base / "langgraph.sqlite").is_file())
        events = self.ledger.list_events(self.run.run_id, event_type="model_call_finished")
        planning, = [
            event["payload"] for event in events if event["payload"].get("kind") == "planning"
        ]
        self.assertEqual(planning["planning_output"], "structured")
        self.assertEqual(planning["planning_attempts"], 2)
        self.assertEqual(planning["planning_invalid_responses"], 1)
        self.assertEqual(planning["planning_rejected_actions"], 0)


    @skipUnless(LANGGRAPH_INSTALLED, "install the LangGraph extra")
    def test_app_batch_remembers_structured_mode_when_resumed(self) -> None:
        created = app.create_run(
            inputs=[test_acceptance.ROOT / "fixtures" / "demo_live_academic.csv"],
            track="academic", out_dir=self.runs, run_id="R-STRUCTURED-APP",
            cutoff="2026-11-25",
        )
        llm = LlmConfig(base_url="http://localhost", api_key="", model="fixture")

        async def reply(
            _url: str, payload: dict[str, Any], **_options: Any,
        ) -> AsyncHttpResponse:
            if payload.get("tools"):
                return plan_response([{"action": "finish"}])
            return model_response({"content": '{"claims":[]}'})

        with (
            patch.object(LlmConfig, "from_env", return_value=llm),
            patch.object(AsyncHttpClient, "post_json", side_effect=reply) as transport,
        ):
            result = app.run_batch(
                created["run_dir"], offline=True, use_react=True, use_mcp=False,
                academic_engine="langgraph", react_planning_output="structured",
            )
            initial_calls = transport.await_count
            with patch.dict("os.environ", {"MCA_REACT_PLANNING_OUTPUT": "json"}):
                resumed = app.run_batch(
                    created["run_dir"], offline=True, resume=True, use_mcp=False,
                )
                with self.assertRaisesRegex(ConfigError, "已固定为 structured"):
                    app.run_batch(
                        created["run_dir"], offline=True, resume=True, use_mcp=False,
                        react_planning_output="json",
                    )
        self.assertEqual(result["academic_engine"], "langgraph")
        self.assertEqual(result["react_planning_output"], "structured")
        self.assertEqual(resumed["react_planning_output"], "structured")
        self.assertEqual(result["snapshot_id"], resumed["snapshot_id"])
        self.assertEqual(transport.await_count, initial_calls)
        planning = [
            invocation.args[1]["tools"] for invocation in transport.await_args_list
            if "tools" in invocation.args[1]
        ]
        self.assertTrue(planning)
        self.assertTrue(all(len(tools) == 1 for tools in planning))
