"""Durable LangGraph orchestration for one academic opportunity."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, TypedDict

from .. import util
from ..domain import RC, Checkpoint, Claim, Entity, Opportunity, Run, TaskStatus
from ..errors import McaError
from ..events import EventType
from ..store import Store
from ..tools.base import ExecutionResult
from .async_runtime import ModelBudgetExceeded, RunCancelled
from .runner import RoundPlan

if TYPE_CHECKING:
    from .runner import ResearchRunner


class GraphRoundState(TypedDict, total=False):
    round_index: int
    now: str
    stop_reason: str
    stale_rounds: int
    model_calls_before_plan: int
    plan: RoundPlan
    cancelled_error: str


def check_unconfirmed_requests(
    store: Store, run_id: str, opportunity_id: str, *, transport_only: bool = False,
) -> None:
    """Stop when the ledger cannot establish an outbound request outcome."""
    started: set[str] = set()
    model_started: set[tuple[str, str | None]] = set()
    for event in store.list_events(run_id, opportunity_id=opportunity_id):
        event_type = event["event_type"]
        task_id = event["task_id"]
        model_call = (event["payload"].get("kind", ""), task_id)
        if event_type == EventType.TOOL_CALL_STARTED.value and not transport_only:
            started.add(task_id)
        elif (event_type == EventType.UPSTREAM_REQUEST_STARTED.value
              and event["payload"].get("resource") == "external"):
            started.add(task_id)
        elif event_type == EventType.TOOL_DISPATCH_PAUSED.value:
            if event["payload"].get("sent_or_unconfirmed"):
                started.add(task_id)
            else:
                started.discard(task_id)
        elif event_type == EventType.TOOL_ERROR.value:
            if event["payload"].get("request_outcome_unknown"):
                started.add(task_id)
            else:
                started.discard(task_id)
        elif event_type == EventType.MODEL_CALL_STARTED.value and not transport_only:
            model_started.add(model_call)
        elif event_type in (
            EventType.MODEL_CALL_FINISHED.value, EventType.MODEL_CALL_CANCELLED.value,
        ):
            model_started.discard(model_call)
    observed = {
        observation.task_id for observation in store.list_observations(run_id, opportunity_id)
        if observation.stop_reason != RC.P_DUPLICATE_TASK or observation.request_count
    }
    unresolved = started - observed
    unconfirmed = [
        task.task_id for task in store.list_tasks(opportunity_id, run_id)
        if task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}
        and task.task_id in unresolved
        and not store.has_staged_tool_result(run_id, task.task_id)
    ]
    if unconfirmed:
        raise McaError(
            "Unconfirmed tool request(s) / 工具请求结果待核，未自动重发："
            + ", ".join(unconfirmed),
            detail={"task_ids": unconfirmed, "opportunity_id": opportunity_id},
        )
    if model_started:
        model_kinds = sorted({kind for kind, _ in model_started})
        raise McaError(
            "Unconfirmed model request(s) / 模型请求结果待核，未自动重发："
            + ", ".join(model_kinds),
            detail={"model_kinds": model_kinds, "opportunity_id": opportunity_id},
        )


def run_academic_graph(
    runner: ResearchRunner, run: Run, opportunity: Opportunity, entity: Entity,
    prior_claims: Sequence[Claim], errors: list[str],
    *, round_index: int, stop_reason: str, resume: bool,
) -> tuple[int, str]:
    """Run or resume the academic flow with SQLite graph checkpoints.

    The graph stores the round cursor and prior progress needed to choose the
    next step. Evidence, task state, and request counts live in the run ledger.
    """
    from langgraph.checkpoint.sqlite import SqliteSaver
    from langgraph.graph import END, START, StateGraph

    run_id, opportunity_id = run.run_id, opportunity.opportunity_id

    def execution_refs(state: GraphRoundState) -> dict[str, list[str]]:
        return runner.store.round_execution_refs(run_id, opportunity_id, state["round_index"])

    def check_round(state: GraphRoundState) -> GraphRoundState:
        reason = state["stop_reason"]
        if not reason and state["round_index"] >= runner.max_rounds:
            reason = RC.S_MAX_ROUNDS
        elif not reason:
            reason = runner._check_round(run, opportunity, prior_claims)
        return {"stop_reason": reason} if reason else {
            "now": runner.clock(), "cancelled_error": "",
        }

    def model_calls_used() -> int:
        return runner.store.budget_used(run_id, opportunity_id).get("model_calls", 0)

    def restore_queued(state: GraphRoundState) -> GraphRoundState:
        runner._restore_queued_round(
            run, opportunity, entity, state["round_index"], now=state["now"], errors=errors,
        )
        return {"model_calls_before_plan": model_calls_used()}

    def legacy_plan_may_have_run(round_index: int) -> bool:
        # Older batches only saved the pre-call counter in the graph database.
        for event in reversed(runner.store.list_events(run_id, opportunity_id=opportunity_id)):
            details = event["payload"]
            if details.get("kind") != "planning" or details.get("round_index") != round_index:
                continue
            if event["event_type"] == EventType.MODEL_CALL_CANCELLED.value:
                return False
            if event["event_type"] == EventType.MODEL_CALL_FINISHED.value:
                return True
        return False

    def plan_queries(state: GraphRoundState) -> GraphRoundState:
        round_index = state["round_index"]
        checkpoint_id = util.make_id("CP", run_id, opportunity_id, "graph-plan", round_index)
        saved = runner.store.get_checkpoint(run_id, checkpoint_id)
        ledger_state = saved["state"] if saved else {}
        if "graph_plan" in ledger_state:
            return ledger_state["graph_plan"]

        def save_plan_state(fields: dict[str, Any]) -> None:
            runner.store.save_checkpoint(Checkpoint(
                checkpoint_id=checkpoint_id, run_id=run_id, opportunity_id=opportunity_id,
                stage=opportunity.stage or "planning",
                state={"round_index": round_index, "stale_rounds": state["stale_rounds"], **fields},
                created_at=runner.clock(),
            ))

        model_calls_before = ledger_state.get(
            "model_calls_before_plan", state["model_calls_before_plan"],
        )
        used_model_calls = model_calls_used()
        if used_model_calls > model_calls_before or (
            saved is None and used_model_calls and legacy_plan_may_have_run(round_index)
        ):
            raise McaError(
                "Unconfirmed model plan / 模型规划已调用但发卡记录未完整入账，未自动重发。",
                detail={"opportunity_id": opportunity_id, "round_index": round_index},
            )
        if saved is None:
            save_plan_state({"model_calls_before_plan": model_calls_before})
        plan = runner._plan_round(run, opportunity, entity, round_index, now=state["now"])
        if plan == RC.S_CANCELLED:
            # An explicitly cancelled attempt can be restarted without hiding its budget charge.
            save_plan_state({"model_calls_before_plan": model_calls_used()})
            return {"stop_reason": plan}
        outcome: GraphRoundState
        if isinstance(plan, str):
            outcome = {"stop_reason": plan}
        else:
            outcome = {"plan": plan}
        save_plan_state({"graph_plan": outcome})
        return outcome

    def collect_evidence(state: GraphRoundState) -> GraphRoundState:
        # A process can commit primary observations before the graph checkpoint.
        # The ledger queue skips settled tasks and their originals still nominate linked reads.
        document_ids = dict.fromkeys(
            doc_id for ids in execution_refs(state).values() for doc_id in ids
        )
        recovered = [
            document for doc_id in document_ids
            if (document := runner.store.find_document(doc_id)) is not None
        ]
        outcome = runner._collect_round(
            run, opportunity, entity, state["round_index"], now=state["now"], errors=errors,
            recovered_documents=recovered,
        )
        return {"stop_reason": outcome if isinstance(outcome, str) else ""}

    def review_gaps(state: GraphRoundState) -> GraphRoundState:
        by_id = {
            item.observation_id: item
            for item in runner.store.list_observations(run_id, opportunity_id)
        }
        documents = runner._documents(run_id)
        executions = []
        for obs_id, doc_ids in execution_refs(state).items():
            item = by_id[obs_id]
            original_docs = tuple(documents[doc_id] for doc_id in doc_ids if doc_id in documents)
            texts = {
                doc.document_id: runner.store.get_document_text(doc.document_id) or ""
                for doc in original_docs
            }
            executions.append(ExecutionResult(item, original_docs, texts))
        runner._stale_rounds = state["stale_rounds"]
        reason = runner._review_round(
            run, opportunity, entity, state["round_index"], state["plan"], executions,
            now=state["now"], errors=errors,
        )
        return {"stop_reason": reason, "stale_rounds": runner._stale_rounds}

    def advance_round(state: GraphRoundState) -> GraphRoundState:
        rounds = state["round_index"] + 1
        runner._stale_rounds = state["stale_rounds"]
        runner._save_round_boundary(run, opportunity, rounds, state["stop_reason"])
        return {"round_index": rounds}

    def guarded(
        node: Callable[[GraphRoundState], GraphRoundState],
    ) -> Callable[[GraphRoundState], GraphRoundState]:
        def run_node(state: GraphRoundState) -> GraphRoundState:
            try:
                runner.cancel_token.check()
                return node(state)
            except RunCancelled:
                return {
                    "stop_reason": RC.S_CANCELLED,
                    "cancelled_error": f"cancelled: {runner.cancel_token.reason}",
                }
            except ModelBudgetExceeded:
                return {"stop_reason": RC.S_BUDGET}
        return run_node

    def branch(
        next_node: str, *, stop_node: str = "advance_round",
    ) -> Callable[[GraphRoundState], str]:
        def route(state: GraphRoundState) -> str:
            reason = state["stop_reason"]
            if reason in (RC.S_CANCELLED, RC.S_CUTOFF_REACHED):
                return END
            return stop_node if reason else next_node
        return route

    flow = StateGraph(GraphRoundState)
    flow.add_node("check_round", check_round)
    flow.add_node("restore_queued", guarded(restore_queued))
    flow.add_node("plan_queries", guarded(plan_queries))
    flow.add_node("collect_evidence", guarded(collect_evidence))
    flow.add_node("review_gaps", guarded(review_gaps))
    flow.add_node("advance_round", advance_round)
    flow.add_edge(START, "check_round")
    flow.add_conditional_edges(
        "check_round", branch("restore_queued", stop_node=END), ["restore_queued", END],
    )
    flow.add_conditional_edges(
        "restore_queued", branch("plan_queries"), ["plan_queries", "advance_round", END],
    )
    flow.add_conditional_edges(
        "plan_queries", branch("collect_evidence"), ["collect_evidence", "advance_round", END],
    )
    flow.add_conditional_edges(
        "collect_evidence", branch("review_gaps"), ["review_gaps", "advance_round", END],
    )
    flow.add_conditional_edges(
        "review_gaps", branch("advance_round"), ["advance_round", END],
    )
    flow.add_conditional_edges(
        "advance_round", branch("check_round", stop_node=END), ["check_round", END],
    )

    with SqliteSaver.from_conn_string(str(runner.store.base_dir / "langgraph.sqlite")) as saver:
        graph = flow.compile(checkpointer=saver)
        config = {
            "configurable": {"thread_id": util.make_id("LG", run_id, opportunity_id)},
            "recursion_limit": 6 * runner.max_rounds + 8,
        }
        snapshot = graph.get_state(config)
        if snapshot.values and not resume:
            raise McaError("该对象已有 LangGraph 检查点，请用 --resume 续跑。")
        if snapshot.next:
            result = graph.invoke(None, config=config, durability="sync")
        else:
            checkpoint_reason = snapshot.values.get("stop_reason")
            if checkpoint_reason and checkpoint_reason not in (RC.S_CANCELLED, RC.S_CUTOFF_REACHED):
                return snapshot.values["round_index"], checkpoint_reason
            boundary = runner.store.get_checkpoint(
                run_id, util.make_id("CP", run_id, opportunity_id, round_index),
            ) if resume else None
            stale_rounds = snapshot.values.get("stale_rounds", runner._stale_rounds)
            if boundary:
                stale_rounds = boundary["state"].get("stale_rounds", stale_rounds)
            result = graph.invoke({
                "round_index": round_index,
                "stop_reason": stop_reason,
                "stale_rounds": stale_rounds,
                "cancelled_error": "",
            }, config=config, durability="sync")
    if result.get("cancelled_error"):
        errors.append(result["cancelled_error"])
    return result["round_index"], result["stop_reason"]
