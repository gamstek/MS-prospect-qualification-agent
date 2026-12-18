"""卡片失败分类与重试：把"一张卡空一次就永久作废"改成可解释、有上限的处置。"""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from mca_harness import domain
from mca_harness.runtime.async_runtime import CancellationToken
from mca_harness.runtime.context import build_planning_context
from mca_harness.runtime.planner import HeuristicPlanner, LlmConfig
from mca_harness.runtime.policy import PolicyEnforcer
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.retry_policy import (
    GIVE_UP, RETRY_NEW_QUERY, RETRY_SAME, SWITCH_SOURCE,
    attempts_by_card, build_card_states, classify_failure, unavailable_search_sources,
)
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import RequestScope, Scheduling, request_scope
from mca_harness.tools.base import ExecutionResult, HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.web_search import BochaSearchProvider, SearchAuthError

from tests.test_acceptance import AcceptanceBase, legacy_q_config

NOW = "2026-11-25T00:00:00Z"


class ClassifyFailureTests(unittest.TestCase):
    def test_exception_and_degraded_are_retried_as_is(self):
        for status in ("failed", "degraded"):
            with self.subTest(status=status):
                kind, hint = classify_failure(status=status)
                self.assertEqual(kind, RETRY_SAME)
                self.assertTrue(hint)

    def test_certificate_failures_require_a_different_official_endpoint(self):
        for stop, error in (("TLS_CERTIFICATE_UNVERIFIED", ""),
                            ("S_TOOL_FAILED", "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")):
            with self.subTest(stop=stop):
                kind, hint = classify_failure(status="degraded", stop_reason=stop, error=error)
                self.assertEqual(kind, SWITCH_SOURCE)
                self.assertIn("HTTPS 证书校验失败", hint)

    def test_quota_and_policy_blocks_give_up(self):
        kind, _ = classify_failure(status="blocked", stop_reason="SEARCH_QUOTA_EXHAUSTED")
        self.assertEqual(kind, GIVE_UP)
        kind, _ = classify_failure(status="blocked", stop_reason="P_POLICY_DENIED")
        self.assertEqual(kind, GIVE_UP)

    def test_other_blocks_switch_source(self):
        kind, _ = classify_failure(status="blocked", stop_reason="ACCESS_DENIED")
        self.assertEqual(kind, SWITCH_SOURCE)

    def test_empty_requires_a_new_query(self):
        kind, hint = classify_failure(status="empty")
        self.assertEqual(kind, RETRY_NEW_QUERY)
        self.assertIn("换查询", hint)
        kind, hint = classify_failure(status="empty", stop_reason="OPEN_PAPER_NOT_FOUND")
        self.assertEqual(kind, RETRY_NEW_QUERY)
        self.assertIn("入口", hint)

    def test_usable_observations_need_no_retry(self):
        self.assertEqual(classify_failure(status="ok", items=3), ("", ""))
        self.assertEqual(classify_failure(status="partial", items=5, documents=1), ("", ""))


class CardStateTests(unittest.TestCase):
    @staticmethod
    def _task(task_id: str, card_id: str, query: str = "查询") -> SimpleNamespace:
        return SimpleNamespace(task_id=task_id, card_id=card_id, query_version=1,
                               params={"query": query}, sources=("S29",))

    @staticmethod
    def _obs(task_id: str, status: str, *, stop: str = "", items: int = 0,
             documents: int = 0, error: str = "") -> SimpleNamespace:
        return SimpleNamespace(task_id=task_id, stop_reason=stop, error=error,
                               status=SimpleNamespace(value=status),
                               items=[object()] * items, document_ids=["D-1"] * documents)

    def test_attempts_and_retry_hint_are_reported(self):
        tasks = [self._task("T-1", "Q07"), self._task("T-2", "Q07")]
        observations = [self._obs("T-1", "empty"), self._obs("T-2", "empty")]
        states = build_card_states(tasks, observations, attempts_max=2)
        state = states[0]
        self.assertEqual(state["card_id"], "Q07")
        self.assertEqual(state["attempts"], 2)
        self.assertFalse(state["usable"])
        self.assertEqual(state["retry"], GIVE_UP)  # 已到上限
        self.assertIn("2 次", state["hint"])

    def test_successful_card_is_marked_usable(self):
        tasks = [self._task("T-1", "Q04")]
        states = build_card_states(tasks, [self._obs("T-1", "ok", items=2)], attempts_max=2)
        self.assertTrue(states[0]["usable"])
        self.assertEqual(states[0]["retry"], "")

    def test_card_retains_the_certificate_diagnosis_of_its_linked_read(self):
        search = self._task("T-1", "Q01")
        read = self._task("T-2", "READ")
        read.tool = "read_document"
        read.params["search_task_id"] = search.task_id
        observations = [self._obs("T-1", "ok", items=1),
                        self._obs("T-2", "degraded", stop="TLS_CERTIFICATE_UNVERIFIED")]
        states = build_card_states([search, read], observations, attempts_max=2, original_ids=set())
        state = next(item for item in states if item["card_id"] == "Q01")
        self.assertEqual(state["retry"], SWITCH_SOURCE)
        self.assertIn("HTTPS 证书校验失败", state["hint"])

    def test_attempts_by_card_counts_every_issue(self):
        tasks = [self._task("T-1", "Q04"), self._task("T-2", "Q04"), self._task("T-3", "Q05")]
        self.assertEqual(attempts_by_card(tasks), {"Q04": 2, "Q05": 1})


class PolicyRetryGateTests(AcceptanceBase):
    def test_only_a_provider_response_disables_its_peers(self) -> None:
        _, opportunity = self.add_entity()
        run_id, oid = self.run.run_id, opportunity.opportunity_id
        scope = RequestScope(self.ledger, run_id, oid, "QT-mixed", Scheduling(),
                             CancellationToken(), lambda: None)
        responses = iter((200, 403, 403))

        def send(request: HttpRequest) -> HttpResponse:
            return HttpResponse(next(responses), b'{"data":{"webPages":{"value":[]}}}',
                                url=request.url)

        transport = scheduled_transport(send)
        provider = BochaSearchProvider(api_key="fixture", transport=transport)
        sources = {"S29": {"provider": "bocha"}, "S27": {"provider": "bocha"}, "S03": {}}
        binding = request_scope.set(scope)
        try:
            self.assertFalse(provider.search("测试查询"))
            transport(HttpRequest("https://example.com/catalog"))
            scope.log("tool_request_released", {"reason": "SEARCH_ADMISSION_DENIED"})
            counts, refused = self.ledger.external_request_activity(run_id, oid)
            self.assertEqual(counts, {"QT-mixed": 2})
            self.assertEqual(unavailable_search_sources(refused, sources), set())

            with self.assertRaises(SearchAuthError) as upstream:
                provider.search("测试查询")
            self.assertEqual(upstream.exception.status, 403)
            counts, refused = self.ledger.external_request_activity(run_id, oid)
            self.assertEqual(unavailable_search_sources(refused, sources), {"S29", "S27"})
            self.assertEqual(counts, {"QT-mixed": 3})
            with self.assertRaises(SearchAuthError) as preflight:
                provider.search("配额已停用")
            self.assertIsNone(preflight.exception.status)
            self.assertEqual(self.ledger.external_request_activity(run_id, oid)[0], counts)
        finally:
            request_scope.reset(binding)

    def _proposal(self, card_id: str = "Q04") -> domain.ActionProposal:
        return domain.ActionProposal(action=domain.ActionName.SEARCH, card_id=card_id,
                                     target_gap="核实共享仪器", tool="search_records",
                                     params={"query": "测试查询"})

    def test_first_issue_and_retry_are_allowed(self):
        _, opportunity = self.add_entity()
        enforcer = PolicyEnforcer(self.config, self.ledger)
        for attempts in (0, 1):
            with self.subTest(attempts=attempts):
                errors = enforcer.check_action(
                    self._proposal(), stage="gap_check", opportunity=opportunity,
                    run_id=self.run.run_id, card_attempts={"Q04": attempts})
                self.assertEqual(errors, [])

    def test_empty_card_pool_only_blocks_new_cards(self):
        _, opportunity = self.add_entity()
        run_id = self.run.run_id
        enforcer = PolicyEnforcer(legacy_q_config(self.config), self.ledger)
        self.ledger.add_budget(run_id, opportunity.opportunity_id, "cards", enforcer.cards_limit)
        self.assertEqual(enforcer.check_action(
            self._proposal(), stage="gap_check", opportunity=opportunity, run_id=run_id),
            [domain.RC.P_BUDGET_EXHAUSTED + ":cards"])
        self.assertEqual(enforcer.check_action(
            self._proposal(), stage="gap_check", opportunity=opportunity, run_id=run_id,
            card_attempts={"Q04": 1}), [])

    def test_empty_request_budget_blocks_retries(self):
        _, opportunity = self.add_entity()
        run_id = self.run.run_id
        enforcer = PolicyEnforcer(self.config, self.ledger)
        self.ledger.add_budget(run_id, opportunity.opportunity_id, "requests", enforcer.requests_per_opportunity)
        self.assertEqual(enforcer.check_action(
            self._proposal(), stage="gap_check", opportunity=opportunity, run_id=run_id,
            card_attempts={"Q04": 1}), [domain.RC.P_BUDGET_EXHAUSTED + ":requests"])

    def test_attempt_limit_blocks_the_card(self):
        _, opportunity = self.add_entity()
        enforcer = PolicyEnforcer(self.config, self.ledger)
        errors = enforcer.check_action(
            self._proposal(), stage="gap_check", opportunity=opportunity,
            run_id=self.run.run_id, card_attempts={"Q04": enforcer.card_attempts_max})
        self.assertEqual(errors, [f"{domain.RC.P_BUDGET_EXHAUSTED}:card_attempts(Q04={enforcer.card_attempts_max})"])


class RunnerRetryTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opportunity = self.add_entity()
        config = legacy_q_config(self.config)
        self.runner = ResearchRunner(config=config, store=self.ledger,
                                     registry=SimpleNamespace(execute=self._empty_search),
                                     planner=HeuristicPlanner(config), clock=lambda: NOW)

    def _empty_search(self, task, opportunity, entity, *, now):
        self.ledger.add_budget(task.run_id, task.opportunity_id, "requests")
        return ExecutionResult(domain.ToolObservation(
            observation_id=f"TO-{task.task_id}", run_id=task.run_id,
            opportunity_id=task.opportunity_id, task_id=task.task_id,
            tool=task.tool, status=domain.ObsStatus.EMPTY, request_count=1, created_at=now))

    def _proposal(self, card_id: str = "Q04", *, query_suffix: str = "") -> domain.ActionProposal:
        return domain.ActionProposal(action=domain.ActionName.SEARCH, card_id=card_id,
                                     target_gap="核实共享仪器", tool="search_records",
                                     params={"query": f"测试对象 测试大学 采购公告{query_suffix}"})

    def _store_task(self, task_id: str, card_id: str = "Q04") -> domain.QueryTask:
        task = domain.QueryTask(
            task_id=task_id, run_id=self.run.run_id,
            opportunity_id=self.opportunity.opportunity_id, card_id=card_id,
            target_gap=card_id, tool="search_records", sources=("S29",),
            params={"query": "测试对象 测试大学 采购公告"}, idempotency_key=f"K-{task_id}",
            status=domain.TaskStatus.DONE, created_at=NOW, updated_at=NOW)
        self.ledger.add_task(task)
        return task

    def _store_observation(self, task: domain.QueryTask, status: str, *,
                           stop: str = "", items: int = 0) -> None:
        observation = domain.ToolObservation(
            observation_id=f"TO-{task.task_id}", run_id=self.run.run_id,
            opportunity_id=self.opportunity.opportunity_id, task_id=task.task_id,
            tool=task.tool, status=domain.ObsStatus(status), stop_reason=stop or None,
            items=tuple(domain.ObservationItem(item_id=f"I-{i}", title=f"标题{i}",
                                               url=f"https://www.bit.edu.cn/{i}")
                        for i in range(items)),
            created_at=NOW)
        self.ledger.record_observation(observation)

    def test_identical_query_is_allowed_again_after_an_empty_result(self):
        task = self._store_task("T-DONE-1")
        self._store_observation(task, "empty")
        rebuilt = self.runner._build_task(self._proposal(), self.run, self.opportunity,
                                          self.entity, NOW)
        self.assertIsNotNone(rebuilt)
        self.assertEqual(rebuilt.query_version, 2)

    def test_identical_query_is_deduplicated_after_a_usable_result(self):
        task = self._store_task("T-DONE-2")
        self._store_observation(task, "ok", items=2)
        rebuilt = self.runner._build_task(self._proposal(), self.run, self.opportunity,
                                          self.entity, NOW)
        self.assertIsNone(rebuilt)

    def test_retry_does_not_consume_a_second_card(self):
        task = self._store_task("T-DONE-3")
        self._store_observation(task, "empty")
        self.runner._record_card_once(self.run.run_id, self.opportunity.opportunity_id, card_id="Q04")
        # 第二次是同卡重试：先落任务（生产路径也是 add_task 之后才记账）。
        self._store_task("T-RETRY-1")
        self.runner._record_card_once(self.run.run_id, self.opportunity.opportunity_id, card_id="Q04")
        used = self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
        self.assertEqual(int(used.get("cards", 0)), 1)

    def test_empty_card_pool_allows_retry_in_next_round(self):
        self.runner.enforcer.cards_limit = 1
        self.runner.max_rounds = 2
        with mock.patch.object(self.runner.planner, "propose_actions", side_effect=[
            [self._proposal()], [self._proposal(query_suffix=" 仪器平台")],
        ]) as propose:
            result = self.runner.run_opportunity(self.opportunity.opportunity_id)

        retry_context = propose.call_args_list[1].args[0]
        self.assertEqual(retry_context.card_ids(), [])
        self.assertEqual(retry_context.card_states[0]["retry"], RETRY_NEW_QUERY)
        self.assertEqual(result.rounds, 2)
        self.assertEqual(result.stop_reason, domain.RC.S_MAX_ROUNDS)
        tasks = self.ledger.list_tasks(self.opportunity.opportunity_id, self.run.run_id)
        self.assertCountEqual([(t.card_id, t.query_version, t.status) for t in tasks], [
            ("Q04", 1, domain.TaskStatus.DONE), ("Q04", 2, domain.TaskStatus.DONE),
        ])
        used = self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
        self.assertEqual((used["cards"], used["requests"]), (1, 2))
        self.assertEqual(result.observations, 2)

    def test_multiple_rewrites_in_one_round_respect_attempt_cap(self):
        task = self._store_task("T-FIRST")
        self._store_observation(task, "empty")
        self.runner._record_card_once(self.run.run_id, self.opportunity.opportunity_id, card_id=task.card_id)
        self.runner.max_rounds = 1
        with mock.patch.object(self.runner.planner, "propose_actions", return_value=[
            self._proposal(query_suffix=" 仪器平台"), self._proposal(query_suffix=" 测试平台"),
        ]):
            self.runner.run_opportunity(self.opportunity.opportunity_id)

        tasks = self.ledger.list_tasks(self.opportunity.opportunity_id, self.run.run_id)
        self.assertCountEqual([t.query_version for t in tasks], [1, 2])
        rejections = [item for e in self.ledger.list_events(self.run.run_id)
                      if e["event_type"] == "plan_rejected" for item in e["payload"]["rejected"]]
        self.assertEqual([item["errors"] for item in rejections], [
            [f"{domain.RC.P_BUDGET_EXHAUSTED}:card_attempts(Q04=2)"],
        ])

    def test_actual_request_exhaustion_stops_before_round_limit(self):
        self.runner.enforcer.requests_per_opportunity = 1
        self.runner.max_rounds = 2
        with mock.patch.object(self.runner.planner, "propose_actions",
                               return_value=[self._proposal()]) as propose:
            result = self.runner.run_opportunity(self.opportunity.opportunity_id)

        propose.assert_called_once()
        self.assertEqual(result.rounds, 1)
        self.assertEqual(result.stop_reason, domain.RC.S_BUDGET)
        used = self.ledger.budget_used(self.run.run_id, self.opportunity.opportunity_id)
        self.assertEqual(used["requests"], 1)

    def test_planner_budget_label_does_not_stop_with_requests_left(self):
        self.runner.max_rounds = 2
        with mock.patch.object(self.runner.planner, "propose_actions", side_effect=[
            [self._proposal(), domain.ActionProposal(action=domain.ActionName.FINISH,
                                                     stop_reason=domain.RC.S_BUDGET)],
            [domain.ActionProposal(action=domain.ActionName.FINISH,
                                   stop_reason=domain.RC.S_REVIEWABLE)],
        ]):
            result = self.runner.run_opportunity(self.opportunity.opportunity_id)

        self.assertEqual(result.rounds, 2)
        self.assertEqual(result.stop_reason, domain.RC.S_REVIEWABLE)
        self.assertGreater(self.runner.enforcer.budget(
            self.run.run_id, self.opportunity.opportunity_id).requests_remaining, 0)

    def test_transient_failure_is_requeued_once(self):
        task = self._store_task("T-DEG-1", card_id="Q05")
        self._store_observation(task, "degraded", stop="SEARCH_RATE_LIMITED")
        queued = self.runner._queue_transient_retries(self.run, self.opportunity, now=NOW)
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].card_id, "Q05")
        self.assertEqual(queued[0].status, domain.TaskStatus.QUEUED)
        # 再次调用不应重复排队：该卡已有 queued 任务。
        self.assertEqual(self.runner._queue_transient_retries(self.run, self.opportunity, now=NOW), [])

    def test_empty_result_is_not_requeued_verbatim(self):
        task = self._store_task("T-EMPTY-1", card_id="Q06")
        self._store_observation(task, "empty")
        self.assertEqual(self.runner._queue_transient_retries(self.run, self.opportunity, now=NOW), [])

    def test_card_with_a_successful_attempt_is_not_retried(self):
        failed = self._store_task("T-DEG-2", card_id="Q03")
        self._store_observation(failed, "degraded", stop="SEARCH_RATE_LIMITED")
        succeeded = self._store_task("T-OK-1", card_id="Q03")
        self._store_observation(succeeded, "ok", items=3)
        self.assertEqual(self.runner._queue_transient_retries(self.run, self.opportunity, now=NOW), [])


class ReActRetryAffordanceTests(AcceptanceBase):
    """失败的卡必须重新出现在可选集合里，否则"反思"没有合法出口。"""

    def test_failed_card_can_be_proposed_again(self):
        entity, opportunity = self.add_entity()
        task = domain.QueryTask(
            task_id="T-Q07", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, card_id="Q07", target_gap="跨机构",
            tool="search_records", sources=("S20",),
            params={"query": "测试对象 跨机构"}, idempotency_key="K-Q07",
            status=domain.TaskStatus.DONE, created_at=NOW, updated_at=NOW)
        self.ledger.add_task(task)
        self.ledger.record_observation(domain.ToolObservation(
            observation_id="TO-Q07", run_id=self.run.run_id,
            opportunity_id=opportunity.opportunity_id, task_id="T-Q07",
            tool="search_records", status=domain.ObsStatus.EMPTY, created_at=NOW))
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="gap_check",
            round_index=1, gaps=[], claims=[], documents=[],
            observations=self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id),
            tasks=self.ledger.list_tasks(opportunity.opportunity_id, self.run.run_id),
            config=self.config, cards_remaining=0, rounds_remaining=2,
            requests_remaining=30, requests_used=10)
        self.assertEqual(context.card_ids(), [])
        self.assertEqual(context.card_states[0]["retry"], RETRY_NEW_QUERY)
        planner = ReActPlanner(self.config, LlmConfig("http://127.0.0.1:1/v1", "k", "m"),
                               fallback=HeuristicPlanner(self.config), max_actions=2)
        proposals = planner._parse_actions({"actions": [
            {"action": "search", "card_id": "Q07", "tool": "search_records",
             "params": {"query": "测试对象 跨机构 合作"}}]}, context)
        self.assertEqual([p.card_id for p in proposals], ["Q07"])


if __name__ == "__main__":
    unittest.main()
