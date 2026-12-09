"""Async bridge, async HTTP client, cancellation and capability-flag tests.

These are fully offline: a local asyncio TCP server stands in for an LLM/HTTP
provider.  No real API is called and no credentials are read.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from unittest import mock
import time
import unittest
from pathlib import Path
from typing import Literal

from mca_harness import config as config_mod
from mca_harness.events import EventType
from mca_harness.runtime.async_runtime import (
    AsyncRuntime,
    CancellationToken,
    RunCancelled,
)
from mca_harness.runtime.llm_probe import probe_models
from mca_harness.runtime.planner import LlmConfig, LlmPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.async_http import AsyncHttpClient
from tests.test_acceptance import AcceptanceBase

ROOT = Path(__file__).resolve().parents[1]


class LocalAsyncServer:
    """Tiny HTTP server running on its own asyncio loop/thread."""

    def __init__(self, responder):
        self._responder = responder
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_requested: asyncio.Event | None = None
        self._ready = threading.Event()
        self.port = 0

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc_info):
        self.stop()

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("local async server did not start")

    def _run(self):
        asyncio.run(self._serve())

    async def _serve(self):
        self._loop = asyncio.get_running_loop()
        self._stop_requested = asyncio.Event()
        server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = server.sockets[0].getsockname()[1]
        self._ready.set()
        try:
            await self._stop_requested.wait()
        finally:
            server.close()
            # This loop belongs to the server. Reap pending accepts and request
            # handlers before waiting for transports to close on Windows.
            current = asyncio.current_task()
            pending = [task for task in asyncio.all_tasks() if task is not current]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await server.wait_closed()

    async def _handle(self, reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = 0
            for line in header.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    length = int(line.split(b":", 1)[1].strip())
            body = await reader.readexactly(length) if length else b""
            await self._responder(reader, writer, header, body)
        except (ConnectionError, asyncio.IncompleteReadError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    def stop(self):
        loop = self._loop
        stop_requested = self._stop_requested
        if loop is not None and loop.is_running() and stop_requested is not None:
            loop.call_soon_threadsafe(stop_requested.set)
        if self._thread is not None:
            self._thread.join(timeout=3)
            if self._thread.is_alive():
                raise RuntimeError("local async server did not stop")


def _json_responder(payload: dict, *, delay: float = 0.0):
    async def _respond(reader, writer, header, body):
        if delay:
            await asyncio.sleep(delay)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        writer.write(
            b"HTTP/1.1 200 OK\r\n"
            + b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(data)}\r\n".encode()
            + b"Connection: close\r\n\r\n" + data)
        await writer.drain()

    return _respond


def _chunked_responder(chunks: list[bytes]):
    async def _respond(reader, writer, header, body):
        writer.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                     b"Content-Type: application/json\r\nConnection: close\r\n\r\n")
        for chunk in chunks:
            writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
        writer.write(b"0\r\n\r\n")
        await writer.drain()

    return _respond


class AsyncRuntimeTests(unittest.TestCase):
    def test_run_coroutine(self):
        runtime = AsyncRuntime("t").start()
        try:
            async def add():
                return 2 + 3
            self.assertEqual(runtime.run(add(), timeout=2), 5)
        finally:
            runtime.close()

    def test_cancel_token_propagates(self):
        runtime = AsyncRuntime("t").start()
        token = CancellationToken()
        timer = threading.Timer(0.1, lambda: token.cancel("test cancel"))
        timer.start()
        try:
            started = time.monotonic()
            with self.assertRaises(RunCancelled):
                runtime.run(asyncio.sleep(5), timeout=4, token=token)
            self.assertLess(time.monotonic() - started, 2)
        finally:
            timer.cancel()
            runtime.close()

    def test_timeout(self):
        runtime = AsyncRuntime("t").start()
        try:
            with self.assertRaises(TimeoutError):
                runtime.run(asyncio.sleep(5), timeout=0.2)
        finally:
            runtime.close()


class AsyncHttpClientTests(unittest.TestCase):
    def test_post_json(self):
        with LocalAsyncServer(_json_responder({"ok": True})) as server:
            client = AsyncHttpClient()
            runtime = AsyncRuntime("t").start()
            try:
                response = runtime.run(
                    client.post_json(f"http://127.0.0.1:{server.port}/v1",
                                     {"question": "ping"}, timeout=3),
                    timeout=4)
                self.assertEqual(response.status, 200)
                self.assertEqual(response.json(), {"ok": True})
            finally:
                runtime.close()

    def test_timeout(self):
        with LocalAsyncServer(_json_responder({"ok": True}, delay=2)) as server:
            client = AsyncHttpClient()
            runtime = AsyncRuntime("t").start()
            try:
                with self.assertRaises(Exception):
                    runtime.run(
                        client.post_json(f"http://127.0.0.1:{server.port}/v1",
                                         {"q": "slow"}, timeout=0.2),
                        timeout=2)
            finally:
                runtime.close()

    def test_cancellation(self):
        with LocalAsyncServer(_json_responder({"ok": True}, delay=3)) as server:
            client = AsyncHttpClient()
            runtime = AsyncRuntime("t").start()
            token = CancellationToken()
            timer = threading.Timer(0.1, lambda: token.cancel("http cancel"))
            timer.start()
            try:
                with self.assertRaises(RunCancelled):
                    runtime.run(
                        client.post_json(f"http://127.0.0.1:{server.port}/v1",
                                         {"q": "slow"}, timeout=5, token=token),
                        timeout=6, token=token)
            finally:
                timer.cancel()
                runtime.close()

    def test_chunked_stream_callback(self):
        chunks = [b'{"a":', b'1}']
        with LocalAsyncServer(_chunked_responder(chunks)) as server:
            client = AsyncHttpClient()
            runtime = AsyncRuntime("t").start()
            seen: list[bytes] = []
            try:
                response = runtime.run(
                    client.get(f"http://127.0.0.1:{server.port}/stream",
                               timeout=3, on_chunk=seen.append),
                    timeout=4)
                self.assertEqual(response.body, b"".join(chunks))
                self.assertEqual(b"".join(seen), b"".join(chunks))
            finally:
                runtime.close()


class LlmAsyncTransportTests(unittest.TestCase):
    def test_planner_assembles_fragmented_sse_content(self):
        content = {"status": "流式完成"}
        text = json.dumps(content, ensure_ascii=False)
        events = (
            {"choices": [{"delta": {"reasoning_content": "internal-only"}}]},
            {"choices": [{"delta": {"content": text[:14]}}]},
            {"choices": [{"delta": {"content": text[14:]}, "finish_reason": "stop"}]},
        )
        wire = b"".join(b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\r\n\r\n"
                        for event in events) + b"data: [DONE]\r\n\r\n"
        chunks = [wire[index:index + 7] for index in range(0, len(wire), 7)]
        progress = []
        with LocalAsyncServer(_chunked_responder(chunks)) as server:
            planner = LlmPlanner(config_mod.load_config(ROOT / "config"),
                                 LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m", stream=True))
            planner.set_stream_hook(lambda frames, chars: progress.append((frames, chars)))
            try:
                self.assertEqual(planner._chat("system", "user"), content)
            finally:
                planner.close()
        self.assertIn((1, 0), progress)
        self.assertEqual(progress[-1], (3, len(text)))

    def test_planner_chat_uses_async_http(self):
        content = {"actions": [{"action": "finish", "stop_reason": "S_REVIEWABLE"}]}
        response = {"choices": [{"message": {"content": json.dumps(content)}}]}
        with LocalAsyncServer(_json_responder(response)) as server:
            cfg = config_mod.load_config(ROOT / "config")
            planner = LlmPlanner(
                cfg, LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m",
                               timeout=3.0))
            try:
                self.assertEqual(planner._chat("system", "user"), content)
            finally:
                planner.close()

    def test_planner_cancel_is_not_swallowed(self):
        with LocalAsyncServer(_json_responder({"choices": []}, delay=3)) as server:
            cfg = config_mod.load_config(ROOT / "config")
            planner = LlmPlanner(
                cfg, LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m",
                               timeout=5.0))
            timer = threading.Timer(0.1, lambda: planner.cancel("test"))
            timer.start()
            try:
                with self.assertRaises(RunCancelled):
                    planner._chat("system", "user")
            finally:
                timer.cancel()
                planner.close()


class RunnerCancellationTests(AcceptanceBase):
    def test_cancelled_before_opportunity(self):
        entity, opportunity = self.add_entity()
        token = CancellationToken()
        token.cancel("pre-cancel")
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=object(), cancel_token=token)
        result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.stop_reason, "S_CANCELLED")
        events = self.ledger.list_events(self.run.run_id)
        self.assertTrue(any(event.get("event_type") == "run_cancelled"
                            for event in events))


    def test_cancelled_after_dispatch_keeps_result_and_resumes_the_same_round(self):
        self._check_cancel_after_dispatch("native")

    def test_graph_cancel_after_dispatch_resumes_without_repeating_tool_call(self):
        try:
            import langgraph.checkpoint.sqlite
        except ImportError:
            self.skipTest("requires the LangGraph environment")
        self._check_cancel_after_dispatch("langgraph")

    def _check_cancel_after_dispatch(self, engine: Literal["native", "langgraph"]) -> None:
        from mca_harness import domain
        from mca_harness.tools.base import ExecutionResult

        entity, opportunity = self.add_entity()
        now = "2026-11-25T00:00:00Z"
        text = "测试对象在测试大学从事材料表征和试样制备。"
        original = self.add_document(text=text)
        self.ledger.add_claims([domain.Claim(
            claim_id="C-PRIOR", run_id=self.run.run_id, opportunity_id=opportunity.opportunity_id,
            entity_id=entity.entity_id, document_id=original.document_id,
            judgment_key="DIR-IDENTITY",
            dimension=domain.Dimension.DIRECTION, fact=text, quote=text, locator="p1",
            status=domain.ClaimStatus.ACCEPTED, created_at=now,
        )])
        token = CancellationToken()
        dispatched = []

        class Registry:
            offline_only = True

            def execute(self, task, _opportunity, _entity, *, now):
                dispatched.append(task.task_id)
                first = len(dispatched) == 1
                observation = domain.ToolObservation(
                    observation_id=f"OBS-{task.task_id}",
                    run_id=task.run_id, opportunity_id=task.opportunity_id, task_id=task.task_id,
                    tool=task.tool, status=domain.ObsStatus.OK if first else domain.ObsStatus.EMPTY,
                    document_ids=(original.document_id,) if first else (),
                    created_at=now,
                )
                if first:
                    token.cancel("first response already returned")
                    return ExecutionResult(
                        observation, (original,),
                        {original.document_id: text},
                    )
                return ExecutionResult(observation)

        for card_id in ("Q01", "Q02"):
            self.ledger.add_task(domain.QueryTask(
                task_id=f"QT-{card_id}", run_id=self.run.run_id,
                opportunity_id=opportunity.opportunity_id, card_id=card_id,
                target_gap="测试", tool="search_records", sources=("S01",),
                params={"query": "测试对象"}, idempotency_key=f"cancel-{card_id}",
                created_at=now, updated_at=now,
            ))
        registry = Registry()
        runner = ResearchRunner(
            config=self.config, store=self.ledger, registry=registry,
            cancel_token=token, clock=lambda: now, max_rounds=1, max_workers=1,
            academic_engine=engine,
        )

        result = runner.run_opportunity(opportunity.opportunity_id)
        self.assertEqual(result.stop_reason, domain.RC.S_CANCELLED)
        self.assertEqual(result.rounds, 0)
        self.assertEqual(len(dispatched), 1)
        first_id = dispatched[0]
        first = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)[0]
        self.assertEqual(first.task_id, first_id)
        self.assertIsNone(first.read_at)
        finished_task = self.ledger.get_task(first_id, self.run.run_id)
        self.assertIs(finished_task.status, domain.TaskStatus.DONE)

        resumed = ResearchRunner(
            config=self.config, store=self.ledger, registry=registry,
            clock=lambda: now, max_rounds=1, max_workers=1, academic_engine=engine,
        ).run_opportunity(opportunity.opportunity_id, resume=True)
        self.assertNotEqual(resumed.stop_reason, domain.RC.S_CANCELLED)
        self.assertEqual(resumed.rounds, 1)
        self.assertEqual(dispatched.count(first_id), 1)
        self.assertGreater(len(dispatched), 1)
        observations = self.ledger.list_observations(self.run.run_id, opportunity.opportunity_id)
        self.assertTrue(next(item for item in observations if item.task_id == first_id).read_at)


class CapabilityFlagTests(AcceptanceBase):
    def test_sync_connectors_declare_not_cancellable(self):
        from mca_harness.tools import build_registry
        registry = build_registry(self.config, self.config.policy, self.ledger,
                                  offline_only=True)
        snapshot = registry.capability_snapshot()
        self.assertTrue(snapshot["connectors"])
        for connector in snapshot["connectors"].values():
            self.assertIn("transport", connector)
            self.assertIn("cancellable", connector)
            self.assertIn("supports_stream", connector)
        self.assertTrue(any(connector["transport"] == "sync"
                            for connector in snapshot["connectors"].values()))

    def test_doctor_reports_async_llm_capability(self):
        from mca_harness import app
        report = app.doctor()
        self.assertEqual(report["llm"]["transport"], "async_stdlib")
        self.assertTrue(report["llm"]["cancellable"])
        self.assertTrue(report["llm"]["supports_stream"])


if __name__ == "__main__":
    unittest.main()


class ModelCallAccountingTests(AcceptanceBase):
    def test_react_repair_calls_are_counted(self):
        from mca_harness.runtime.context import build_planning_context
        from mca_harness.runtime.planner import HeuristicPlanner
        from mca_harness.runtime.react import ReActPlanner
        entity, opportunity = self.add_entity()
        context = build_planning_context(
            run=self.run, opportunity=opportunity, entity=entity, stage="planning",
            round_index=0, gaps=[], claims=[], documents=[], observations=[], tasks=[],
            config=self.config, cards_remaining=2, rounds_remaining=2,
            requests_remaining=40, requests_used=0)
        content = {"actions": [{"action": "invalid"}]}
        response = {"choices": [{"message": {"content": json.dumps(content)}}]}
        with LocalAsyncServer(_json_responder(response)) as server:
            planner = ReActPlanner(
                self.config,
                LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m", timeout=3.0),
                fallback=HeuristicPlanner(self.config), repair_attempts=1)
            calls = []
            planner.set_model_call_hook(lambda: calls.append(1))
            try:
                planner.propose_actions(context)
            finally:
                planner.close()
        # first call + one repair attempt; both must count as actual model calls
        self.assertEqual(len(calls), 2)

    def test_runner_model_budget_stops_at_actual_call_limit(self):
        from mca_harness.runtime.async_runtime import ModelBudgetExceeded
        entity, opportunity = self.add_entity()

        class HookPlanner:
            name = "fake-llm"

            def set_model_call_hook(self, hook):
                self.hook = hook

        planner = HookPlanner()
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=object(), planner=planner)
        runner._install_model_budget_hook(self.run.run_id, opportunity.opportunity_id)
        limit = runner.enforcer.model_calls_per_opportunity
        for _ in range(limit):
            planner.hook()
        with self.assertRaises(ModelBudgetExceeded):
            planner.hook()
        used = self.ledger.budget_used(self.run.run_id, opportunity.opportunity_id)
        self.assertEqual(used.get("model_calls"), limit)


class LlmLimitAndBenchmarkTests(unittest.TestCase):
    def test_env_token_and_sampling_limits(self):
        env = {
            "MCA_LLM_BASE_URL": "http://127.0.0.1:1/v1",
            "MCA_LLM_MODEL": "m",
            "MCA_LLM_MAX_TOKENS": "4096",
            "MCA_LLM_TEMPERATURE": "0.2",
            "MCA_LLM_TOP_P": "0.9",
            "MCA_LLM_TIMEOUT": "75",
            "MCA_LLM_READING_MAX_TOKENS": "777",
            "MCA_LLM_READING_TIMEOUT": "55",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            cfg = LlmConfig.from_env()
        self.assertEqual(cfg.max_tokens, 4096)
        self.assertEqual(cfg.temperature, 0.2)
        self.assertEqual(cfg.top_p, 0.9)
        self.assertEqual(cfg.timeout, 75.0)
        self.assertEqual(cfg.reading_max_tokens, 777)
        self.assertEqual(cfg.reading_timeout, 55.0)

    def test_chat_payload_contains_limits(self):
        captured = {}

        async def responder(reader, writer, header, body):
            captured["body"] = json.loads(body)
            data = json.dumps({"choices": [{"message": {"content": "{\"ok\": true}"}}]}).encode()
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                         + f"Content-Length: {len(data)}\r\n\r\n".encode() + data)
            await writer.drain()

        with LocalAsyncServer(responder) as server:
            cfg = config_mod.load_config(ROOT / "config")
            planner = LlmPlanner(
                cfg, LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m",
                               timeout=3.0, max_tokens=123, top_p=0.8,
                               temperature=0.1))
            try:
                planner._chat("system", "user")
            finally:
                planner.close()
        self.assertEqual(captured["body"]["max_tokens"], 123)
        self.assertEqual(captured["body"]["top_p"], 0.8)
        self.assertEqual(captured["body"]["temperature"], 0.1)

    def test_probe_models_recommends_valid_fast_model(self):
        response = {"choices": [{"message": {"content": "{\"ok\": true}"}}]}
        with LocalAsyncServer(_json_responder(response)) as server:
            cfg = LlmConfig(f"http://127.0.0.1:{server.port}/v1", "", "m",
                            timeout=3.0, max_tokens=64)
            result = probe_models(cfg, ["m-slow", "m-fast"], runs=1)
        self.assertEqual(len(result["models"]), 2)
        self.assertTrue(all(item["valid_responses"] == 1 for item in result["models"]))
        self.assertIn(result["recommended_model"], {"m-slow", "m-fast"})
