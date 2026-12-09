import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mca_harness.errors import ConfigError, InputError


def message(content, elements=()):
    return SimpleNamespace(content=content, elements=elements)


@unittest.skipUnless(importlib.util.find_spec("chainlit"), "requires the Chainlit environment")
class FrozenComparisonChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(folder) / "runs"
        self.enterContext(patch.dict(os.environ, {"CHAINLIT_AUTH_SECRET": "test-only-signing-key"}))
        from mca_harness import chainlit_app

        self.ui = chainlit_app
        self.archive = self.root / "archive" / "frozen"
        self.archive.mkdir(parents=True)
        (self.archive / "ledger.sqlite").touch()
        self.enterContext(patch.object(self.ui.app, "runs_root", return_value=self.root))

    def test_frozen_command_accepts_only_existing_runs_inside_configured_root(self):
        for path in ("runs/archive/frozen", "archive/frozen", str(self.archive)):
            with self.subTest(path=path):
                self.assertEqual(self.ui._frozen_input(message(f"冻结对照 ｜ {path}")), self.archive)

        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "ledger.sqlite").touch()
        for content in ("冻结对照", "冻结对照 | .", "冻结对照 | archive/missing",
                        "冻结对照 | ../outside", f"冻结对照 | {outside}"):
            with self.subTest(content=content), self.assertRaises(InputError):
                self.ui._frozen_input(message(content))

    async def test_normal_research_still_uses_selected_chat_profile(self):
        self._replace_chat(profile="offline")
        with patch.object(self.ui, "_show_run", new_callable=AsyncMock) as show_run:
            await self.ui.research(message("苏良碧、中国科学院上海硅酸盐研究所"))
        show_run.assert_awaited_once()
        request, offline, _ = show_run.await_args.args
        self.assertEqual((request.name, request.track), ("苏良碧", "academic"))
        self.assertEqual(request.text.splitlines()[1].split("\t")[:2],
                         ["苏良碧", "中国科学院上海硅酸盐研究所"])
        self.assertTrue(offline)

    async def test_live_browser_uses_model_fields_before_research_and_history_naming(self):
        self._replace_chat(profile="live")
        settings = self.ui.LlmConfig("http://127.0.0.1:1/v1", "", "fixture")
        response = {"targets": [{"index": 1, "name": "单智伟", "unit": "西安交通大学"}]}
        with (patch.object(self.ui.LlmConfig, "from_env", return_value=settings),
              patch.object(self.ui.LlmPlanner, "_chat", return_value=response) as chat,
              patch.object(self.ui, "_show_run", new_callable=AsyncMock) as show_run):
            await self.ui.research(message("单智伟 西安交通大学"))
        chat.assert_called_once()
        self.assertEqual(json.loads(chat.call_args.args[1]), [{"index": 1, "input": "单智伟 西安交通大学"}])
        request, offline, _ = show_run.await_args.args
        self.assertFalse(offline)
        self.assertEqual(request.name, "单智伟")
        self.assertEqual(request.text.splitlines()[1], "单智伟\t西安交通大学")

    async def test_report_rate_limit_is_shown_after_the_saved_research(self):
        steps, messages = self._replace_chat(profile="offline")
        failure = ConfigError("LLM HTTP/协议错误（HTTP 429），不应显示的诊断细节")
        with (patch.object(self.ui, "get_data_layer", return_value=None),
              patch.object(self.ui.app, "create_run", return_value={"run_dir": self.archive, "opportunities": 1}),
              patch.object(self.ui.app, "run_batch", return_value={"status": "partial", "cancelled": False}),
              patch.object(self.ui.app, "generate_reports", side_effect=failure),
              self.assertLogs(self.ui.LOGGER, level="ERROR")):
            await self.ui.research(message("测试对象 | 测试大学"))
        parent, report = steps
        self.assertIn("阶段结果已保存在本地账本", parent.output)
        self.assertTrue(parent.is_error)
        self.assertIn("报告", report.name)
        self.assertIn("HTTP 429", report.output)
        self.assertNotIn("诊断细节", report.output)
        self.assertEqual(messages, [])

    async def test_concurrent_turn_is_rejected_before_first_browser_announcement_finishes(self):
        _, messages = self._replace_chat(profile="offline")
        announcing, release_announcement = asyncio.Event(), asyncio.Event()

        async def announce(_data):
            announcing.set()
            await release_announcement.wait()

        with (patch.object(self.ui.cl, "send_window_message", new=announce),
              patch.object(self.ui, "_show_run", new_callable=AsyncMock) as show_run):
            first = asyncio.create_task(self.ui.research(message("甲学者 | 甲大学")))
            try:
                await asyncio.wait_for(announcing.wait(), timeout=5)
                await asyncio.wait_for(self.ui.research(message("产业 | 乙科技有限公司")), timeout=5)
                self.assertIn("请等本次任务结束后再提交", messages[-1].content)
                self.assertEqual(show_run.await_count, 0)
            finally:
                release_announcement.set()
                await first
            show_run.assert_awaited_once()
            self.assertEqual(show_run.await_args.args[0].name, "甲学者")
            await self.ui.research(message("产业 | 乙科技有限公司"))
            self.assertEqual(show_run.await_count, 2)
            self.assertEqual(show_run.await_args.args[0].name, "乙科技有限公司")

    async def test_mixed_turn_creates_independent_offline_ledgers_and_answers_from_them(self):
        _, messages = self._replace_chat(profile="offline")
        session = self.ui.context.session
        history_path = self.root.parent / "chat.sqlite"
        history = self.ui.LocalHistoryDataLayer(history_path)
        session.user = await history.create_user(self.ui.LOCAL_USER)
        self.enterContext(patch.dict(os.environ, {
            "BOCHA_API_KEY": "", "MCA_LLM_API_KEY": "", "MCA_LLM_BASE_URL": "", "MCA_LLM_MODEL": "",
        }))

        from mca_harness.store import Store

        scholar = "A. Cooper"
        company = "万华化学集团股份有限公司"
        published = {}

        def publish_fixture_reports(run_dir, *, cancel_token):
            cancel_token.check()
            with Store(Path(run_dir) / "ledger.sqlite", frozen_read_only=True) as ledger:
                run, = ledger.list_runs()
                entity, = ledger.list_entities(run.run_id)
                self.assertTrue(ledger.list_scores(run.run_id))
            reports = Path(run_dir) / "reports"
            reports.mkdir()
            files = {}
            for kind, filename in (("summary", "summary.md"), ("report", "report.md")):
                files[kind] = reports / filename
                files[kind].write_text(f"# {entity.canonical_name}\n", encoding="utf-8")
            published[run.run_id] = (entity.canonical_name, entity.track.value, files)
            return {"files": files}

        with (patch.object(self.ui, "get_data_layer", return_value=history),
              patch.object(self.ui.app, "generate_reports", side_effect=publish_fixture_reports)):
            await self.ui.research(message(
                f"学术 | {scholar} | University of Liverpool | 自主合成\n产业 | {company} | 聚氨酯 | 600309",
            ))
            run_ids = await history.list_thread_research_run_ids(session.thread_id, session.user.id)
            self.assertEqual(len(run_ids), 2)
            self.assertEqual(set(run_ids), set(published))
            self.assertEqual([item[1] for item in published.values()], ["academic", "industry"])
            self.assertEqual(len({item[2]["report"].parent for item in published.values()}), 2)
            self.assertTrue(all(item[2]["report"].exists() for item in published.values()))
            self.assertEqual(len(messages), 4)
            labels = await history.get_thread_labels(session.user.id, [session.thread_id])
            label = labels[session.thread_id]
            self.assertEqual(label["title"], f"{scholar}、{company}（2 个对象）")
            self.assertEqual(label["subtitle"], "学术 1 · 产业 1")
            title_updates = [call.args[0] for call in self.ui.cl.send_window_message.await_args_list
                             if call.args[0]["type"] == "mca:thread-title-updated"]
            self.assertEqual(title_updates, [{"type": "mca:thread-title-updated", "threadId": session.thread_id}] * 2)

        # Reopen the conversation index, as after a fresh browser session or service restart.
        with patch.object(self.ui, "get_data_layer", return_value=self.ui.LocalHistoryDataLayer(history_path)):
            await self.ui.research(message(f"追问 | {scholar} | 有哪些自动化合成证据？"))
            self.assertIn(scholar, messages[-1].content)
            self.assertNotIn(company, messages[-1].content)
            await self.ui.research(message(f"对比 | {scholar} | {company}"))
            self.assertIn(scholar, messages[-1].content)
            self.assertIn(company, messages[-1].content)
            self.assertIn("覆盖", messages[-1].content)

    async def test_interrupted_chat_resumes_only_unfinished_persisted_targets(self) -> None:
        self._replace_chat(profile="offline")
        session = self.ui.context.session
        history_path = self.root.parent / "resume.sqlite"
        history = self.ui.LocalHistoryDataLayer(history_path)
        session.user = await history.create_user(self.ui.LOCAL_USER)
        original_ids = {}

        async def interrupt(request, offline, token, *, job):
            self.assertTrue(offline)
            original_ids[request.name] = job.run_id
            if request.name == "乙学者":
                token.cancel("网页连接中断")
                return False
            return True

        with (patch.object(self.ui, "get_data_layer", return_value=history),
              patch.object(self.ui, "_show_run", side_effect=interrupt)):
            await self.ui.research(message(
                "学术 | 甲学者 | 甲大学\n学术 | 乙学者 | 乙大学\n学术 | 丙学者 | 丙大学",
            ))

        reopened = self.ui.LocalHistoryDataLayer(history_path)
        pending = await reopened.pending_research_jobs(session.thread_id, session.user.id)
        self.assertEqual([job.request.name for job in pending], ["乙学者", "丙学者"])
        self.assertEqual(pending[0].run_id, original_ids["乙学者"])
        with (patch.object(self.ui, "get_data_layer", return_value=reopened),
              patch.object(self.ui, "_show_run", new=AsyncMock(return_value=True)) as process):
            await self.ui.research(message("继续评估"))
            self.assertEqual([call.kwargs["job"] for call in process.await_args_list], pending)
            self.assertTrue(all(call.args[1] for call in process.await_args_list))
        self.assertFalse(await reopened.pending_research_jobs(session.thread_id, session.user.id))

    async def test_explicit_stop_does_not_requeue_cancelled_targets(self) -> None:
        self._replace_chat(profile="offline")
        session = self.ui.context.session
        history = self.ui.LocalHistoryDataLayer(self.root.parent / "stop.sqlite")
        session.user = await history.create_user(self.ui.LOCAL_USER)

        async def request_stop(_request, _offline, token, *, job):
            token.cancel(self.ui.USER_STOP_REASON)
            return False

        with (patch.object(self.ui, "get_data_layer", return_value=history),
              patch.object(self.ui, "_show_run", side_effect=request_stop) as process):
            await self.ui.research(message("学术 | 甲学者 | 甲大学\n学术 | 乙学者 | 乙大学"))
        process.assert_awaited_once()
        self.assertFalse(await history.pending_research_jobs(session.thread_id, session.user.id))

    async def test_saved_job_reuses_original_run_and_published_reports(self) -> None:
        self._replace_chat(profile="offline")
        session = self.ui.context.session
        history = self.ui.LocalHistoryDataLayer(self.root.parent / "saved.sqlite")
        session.user = await history.create_user(self.ui.LOCAL_USER)
        request = self.ui.parse_turn("学术 | 陈某 | 测试大学").targets[0]
        await history.enqueue_research_jobs(
            session.thread_id, session.user.id, "prompt", [request], offline=True,
        )
        job, = await history.pending_research_jobs(session.thread_id, session.user.id)
        run = self.ui.app.create_run(
            text=request.text, track=request.track, cutoff=job.cutoff_date,
            run_id=job.run_id, run_name=job.run_name,
        )
        run_dir = Path(run["run_dir"])
        from mca_harness.store import Store

        def publish(directory: Path, *, cancel_token: object) -> dict:
            del cancel_token
            with Store(directory / "ledger.sqlite", read_only=True) as ledger:
                snapshot = ledger.latest_snapshot(job.run_id)
            reports = directory / "reports"
            reports.mkdir(exist_ok=True)
            files = {kind: reports / f"{kind}.md" for kind in ("summary", "report")}
            for artifact in files.values():
                artifact.write_text("# 冻结结果\n", encoding="utf-8")
            self.ui.util.save_json(reports / "manifest.json", {
                "validation": {"ok": True}, "snapshot_id": snapshot.snapshot_id,
                "evidence_digest": snapshot.evidence_digest,
            })
            return {"files": files}

        def no_action(*args, **kwargs):
            del args, kwargs

        with (patch.object(self.ui.app, "create_run") as create,
              patch.object(self.ui.app, "run_batch", wraps=self.ui.app.run_batch) as execute,
              patch.object(self.ui.app, "generate_reports", side_effect=publish) as report):
            for _ in range(2):
                result = await asyncio.to_thread(
                    self.ui._research, request, True, self.ui.CancellationToken(),
                    self.ui.ProgressLog(), no_action, no_action, job=job,
                )
                self.assertEqual([path.parent for path in result[:2]], [run_dir / "reports"] * 2)
            create.assert_not_called()
            execute.assert_called_once()
            self.assertTrue(execute.call_args.kwargs["resume"])
            report.assert_called_once()

    async def test_natural_general_question_and_continuation_use_the_chat_model(self):
        from mca_harness.runtime.planner import LlmPlanner

        steps, messages = self._replace_chat()
        session = self.ui.context.session
        history_path = self.root.parent / "chat.sqlite"
        history = self.ui.LocalHistoryDataLayer(history_path)
        session.user = await history.create_user(self.ui.LOCAL_USER)
        await history.update_thread(session.thread_id, user_id=session.user.id)
        first = "什么是实验过程溯源？"
        captured = []

        def model(_planner, _system, message, **kwargs):
            packet = json.loads(message)
            captured.append(packet)
            self.assertIsNone(packet["assessment"])
            self.assertEqual(packet["evidence"], {})
            return {"items": [{"kind": "knowledge", "text": "记录样品从接收到处理和结果回传的全过程。",
                               "citations": []}]}

        with (patch.object(self.ui, "get_data_layer", return_value=history),
              patch.object(self.ui.app, "create_run") as research_run,
              patch.object(LlmPlanner, "_chat", model),
              patch.dict(os.environ, {"MCA_LLM_BASE_URL": "http://127.0.0.1:1/v1", "MCA_LLM_API_KEY": "fake",
                                      "MCA_LLM_MODEL": "glm-5.3-flash"})):
            await self.ui.research(message(first))
            self.assertIn("全过程", messages[-1].content)
            self.assertEqual(steps[-1].name, "回答问题")
            await history.create_step({
                "id": "saved-model-answer", "threadId": session.thread_id, "type": "assistant_message",
                "output": messages[-1].content, "metadata": messages[-1].metadata,
            })
            await self.ui.research(message("那怎么做？"))
            self.assertEqual(captured[1]["history"][0]["question"], first)
            self.assertIn("结果回传", captured[1]["history"][0]["answer"])
            research_run.assert_not_called()
        self.assertEqual(await history.list_thread_research_run_ids(session.thread_id, session.user.id), [])

    async def test_chat_streams_engine_steps_then_publishes_real_artifacts(self):
        first_step_sent = threading.Event()
        stages = [("锁定冻结输入", "账本与原件"), ("A 组｜证据核验", "原文引证"),
                  ("B 组｜七维评分", "维度覆盖"), ("对照结果", "关键缺口变化")]
        steps, messages = self._replace_chat(
            on_step=lambda step: first_step_sent.set() if step.name == stages[0][0] else None,
        )
        report = self.root / "report.md"
        report.write_text("# 实际对照报告", encoding="utf-8")
        analysis = self.root / "analysis.json"
        analysis.write_text("{}", encoding="utf-8")

        def engine(archive_dir, *, progress, cancel_token):
            self.assertEqual(archive_dir, self.archive)
            self.assertFalse(cancel_token.cancelled)
            progress(*stages[0])
            self.assertTrue(first_step_sent.wait(5), "the chat must show progress before the engine returns")
            for stage in stages[1:]:
                progress(*stage)
            return {"report_md": str(report), "analysis_json": analysis}

        self._replace_engine(engine)
        await self.ui.research(message("冻结对照 | runs/archive/frozen"))
        parent, *children = steps
        self.assertEqual(parent.name, "冻结原件对照过程")
        self.assertTrue(parent.default_open)
        self.assertEqual([(child.name, child.output) for child in children], stages)
        self.assertTrue(all(child.parent_id == parent.id for child in children))
        published, = messages
        preview, markdown, data = published.elements
        self.assertEqual(preview.content, "# 实际对照报告")
        self.assertEqual((Path(markdown.path), Path(data.path)), (report, analysis))

    async def test_stop_cancels_same_engine_token_without_publishing(self):
        first_step_sent = asyncio.Event()
        steps, messages = self._replace_chat(
            on_step=lambda step: first_step_sent.set() if step.name == "读取中" else None,
        )

        def engine(archive_dir, *, progress, cancel_token):
            progress("读取中", "已交给智谱阅读器")
            self.assertTrue(cancel_token.wait(5))
            cancel_token.check()

        self._replace_engine(engine)
        task = asyncio.create_task(self.ui.research(message("冻结对照 | archive/frozen")))
        await asyncio.wait_for(first_step_sent.wait(), timeout=5)
        await self.ui.stop()
        await task
        self.assertIn("已停止冻结对照", steps[0].output)
        self.assertFalse(messages)

    def _replace_engine(self, engine):
        entry = {"mca_harness.frozen_read_comparison": SimpleNamespace(run_frozen_read_comparison=engine)}
        self.enterContext(patch.dict(sys.modules, entry))

    def _replace_chat(self, *, profile="live", on_step=None):
        steps, messages = [], []
        session = {"chat_profile": profile}

        class Step(SimpleNamespace):
            def __init__(self, **kwargs):
                super().__init__(id=str(id(self)), end=None, output="", **kwargs)

            async def send(self):
                steps.append(self)
                if on_step:
                    on_step(self)
                return self

            async def update(self):
                pass

            async def __aenter__(self):
                return await self.send()

            async def __aexit__(self, *exc):
                pass

        class Message(SimpleNamespace):
            async def send(self):
                messages.append(self)

        self.enterContext(patch.multiple(
            self.ui.cl, Step=Step, Message=Message, Text=SimpleNamespace, File=SimpleNamespace,
            send_window_message=AsyncMock(),
            user_session=SimpleNamespace(get=session.get, set=session.__setitem__),
        ))
        self.enterContext(patch.object(self.ui, "context", SimpleNamespace(
            session=SimpleNamespace(thread_id=self.id()),
        )))
        return steps, messages
