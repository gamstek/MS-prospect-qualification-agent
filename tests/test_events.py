"""Typed event bus + terminal printer regression tests."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mca_harness import domain
from mca_harness.cli import build_parser, main
from mca_harness.events import Event, EventBus, EventType
from mca_harness.printer import StdoutPrinter
from mca_harness.store import Store

NOW = "2026-11-25T12:34:56Z"


def _run(run_id="R-EVT"):
    return domain.Run(run_id=run_id, cutoff_date="2026-11-25",
                      config_digest="cfg", created_at=NOW)


class EventTypeTests(unittest.TestCase):
    def test_event_type_is_fixed_string_enum(self):
        self.assertEqual(EventType.BATCH_START, "batch_start")
        self.assertEqual(EventType.STAGE_TRANSITION.value, "stage_transition")
        self.assertEqual(EventType.coerce("tool_error"), EventType.TOOL_ERROR)
        with self.assertRaises(ValueError):
            EventType.coerce("some_typo_event")


class EventBusTests(unittest.TestCase):
    def test_publish_fans_out_and_isolates_failing_subscribers(self):
        bus = EventBus()
        received: list[Event] = []
        bus.subscribe(lambda event: (_ for _ in ()).throw(RuntimeError("bad subscriber")))
        unsubscribe = bus.subscribe(received.append)
        event = bus.publish({
            "event_id": "A-1", "run_id": "R-EVT", "stage": "planning",
            "event_type": "stage_transition",
            "payload": {"from": "planning", "to": "executing"},
            "created_at": NOW,
        })
        self.assertIsInstance(event, Event)
        self.assertIs(event.event_type, EventType.STAGE_TRANSITION)
        self.assertEqual(len(received), 1)
        unsubscribe()
        bus.publish(event)
        self.assertEqual(len(received), 1)


class StoreEventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "ledger.sqlite").connect()
        self.store.create_run(_run())
        self.bus = EventBus()
        self.store.set_event_bus(self.bus)
        self.events: list[Event] = []
        self.bus.subscribe(self.events.append)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_log_event_persists_and_publishes_typed_event(self):
        event_id = self.store.log_event(
            "R-EVT", "planning", "model_call_started",
            {"planner": "react", "kind": "planning"},
            opportunity_id="O-1", task_id="QT-1", now=NOW)
        self.assertTrue(event_id.startswith("A-"))
        self.assertEqual(len(self.events), 1)
        event = self.events[0]
        self.assertIs(event.event_type, EventType.MODEL_CALL_STARTED)
        self.assertEqual(event.opportunity_id, "O-1")
        rows = self.store.list_event_rows("R-EVT")
        self.assertEqual(rows[0]["event_type"], "model_call_started")

    def test_unknown_event_type_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.log_event("R-EVT", "planning", "typo_event", {})

    def test_procurement_followup_publishes_with_live_event_bus(self):
        self.store.log_event("R-EVT", "planning", "procurement_followup_planned",
                             {"buyer": "示例采购单位", "project_ref": "LOT-2026-01"},
                             opportunity_id="O-1", task_id="QT-1", now=NOW)
        event, = self.events
        self.assertIs(event.event_type, EventType.PROCUREMENT_FOLLOWUP_PLANNED)
        self.assertEqual(event.payload["project_ref"], "LOT-2026-01")


class RecordingStream(io.StringIO):
    def __init__(self, *, hold_first=False):
        super().__init__()
        self.writes = []
        self.ready = threading.Condition()
        self.release = threading.Event()
        if not hold_first:
            self.release.set()
        self.first_write_timed_out = False

    def write(self, text):
        with self.ready:
            result = super().write(text)
            self.writes.append(text)
            first = len(self.writes) == 1
            self.ready.notify_all()
        if first:
            self.first_write_timed_out = not self.release.wait(timeout=5)
        return result

    def wait_for(self, *fragments):
        with self.ready:
            return self.ready.wait_for(
                lambda: any(all(fragment in write for fragment in fragments)
                            for write in self.writes), timeout=5)


class StdoutPrinterTests(unittest.TestCase):
    @staticmethod
    def _event(event_type, payload, *, task_id="QT-1"):
        return Event("A-TEST", "R-EVT", "planning", event_type, payload,
                     NOW, opportunity_id="O-1", task_id=task_id)

    def _format(self, event_type, payload):
        return StdoutPrinter.format_event(self._event(event_type, payload), stamp="12:34:56")

    def test_plan_displays_all_public_card_summaries_without_truncating(self):
        actions = [{"card_id": f"Q{number:02d}", "target_gap": f"缺口 {number}，核对原件",
                    "action": "search", "tool": "search_papers",
                    "decision_summary": f"第 {number} 张卡优先查官网原件"}
                   for number in range(1, 7)]
        actions[-1]["decision_summary"] += " 公告页面" + "长" * 800 + "继续核对此处落款"
        actions[-1]["retry_hint"] = "上次零命中，需修改检索语句"
        text = self._format(EventType.PLAN_PROPOSED, {
            "decision_summary": "先补当期资金和采购窗口", "actions": actions,
        })
        lines = [" ".join(line.split()) for line in text.splitlines()]
        self.assertIn("拟执行 6 项", lines[0])
        self.assertIn("摘要 先补当期资金和采购窗口", lines)
        cards = [line for line in lines if line.startswith("拟查 ")]
        reasons = [line for line in lines if line.startswith("依据 ")]
        self.assertEqual(len(cards), 6)
        self.assertEqual(len(reasons), 6)
        for number, (card, reason) in enumerate(zip(cards, reasons), 1):
            self.assertIn(f"Q{number:02d}", card)
            self.assertIn(f"依据 第 {number} 张卡优先查官网原件", reason)
        self.assertIn("重试条件 上次零命中，需修改检索语句", lines)
        self.assertEqual(reasons[-1], "依据 " + actions[-1]["decision_summary"])

    def test_timeline_appends_public_blocks_and_compact_lines_in_order(self):
        cases = (
            (EventType.PLAN_PROPOSED, {
                "decision_summary": "\x1b[31m先核测试方\x1b[0m\r\n再补采购窗口\x07",
                "actions": [{"card_id": "Q01", "action": "search", "tool": "search_papers",
                             "target_gap": "核实样品测试方"}],
                "reasoning_content": "PRIVATE_PLAN",
            }, "规划", True, ("摘要 先核测试方 再补采购窗口", "拟查 Q01")),
            (EventType.EVIDENCE_DECISION, {
                "decision_id": "ED-01", "question": "谁完成测试",
                "reason": "公告缺少试验单位 联系 13800138000",
                "evidence_ids": ["D-NOTICE"], "expected_change": "定位试验单位",
                "stop_if": "已找到试验记录", "selected": [{"card_id": "Q01"}],
                "reasoning": "PRIVATE_DECISION",
            }, "补查", True, ("ED-01", "待核 谁完成测试", "公告缺少试验单位", "D-NOTICE",
                               "定位试验单位", "已找到试验记录", "下一步 Q01")),
            (EventType.TOOL_CALL_STARTED, {
                "card_id": "Q01", "tool": "search_papers", "sources": ["S03"],
                "query": "材料测试 API_KEY=fake-test-value",
            }, "工具调用", False, ("Q01", "search_papers", "S03", "材料测试")),
            (EventType.OBSERVATION, {
                "tool": "search_papers", "status": "ok", "items": 2, "documents": ["D-PAPER"],
                "per_source": {"S03": {"status": "ok", "count": 2}, "S07": {"status": "empty", "count": 0}},
                "raw_response": "PRIVATE_OBSERVATION",
            }, "观察", False, ("成功", "结果 2 条", "D-PAPER", "S03 ok(2)", "S07 empty(0)")),
            (EventType.MODEL_CALL_FINISHED, {
                "kind": "reading", "duration_ms": 1450, "actions": 2,
                "target_gap": "核实样品的实际测试方",
                "decision_summary": "测试方法段落提供制样过程 sk-mca-fake-test-key",
                "section_refs": ["2.2 Test Methods", "3. Results"],
                "document_refs": ["D-PAPER"], "lead_labels": ["Table S2"],
                "article_passages": 3, "additional_reads": 1,
                "raw_response": "PRIVATE_READING", "reasoning_content": "PRIVATE_CHAIN",
            }, "原件阅读", True, ("待核 核实样品的实际测试方", "发现 测试方法段落提供制样过程",
                                  "已读 2.2 Test Methods", "线索 Table S2", "原件 D-PAPER",
                                  "本地补读 1 次")),
            (EventType.CLAIMS_VERIFIED, {
                "proposed": 3, "accepted": 2, "claim_ids": ["C-LEGACY", "C-REJECTED"],
                "accepted_claims": [{"claim_id": "C-NEW", "document_id": "D-PAPER"}],
                "reason_codes": ["OK_ACCEPTED", "R_QUOTE_NOT_FOUND"],
                "reason_counts": {"R_QUOTE_NOT_FOUND": 1},
            }, "核验", False, ("提议 3 条", "通过 2 条", "已接纳 1 条", "C-NEW（D-PAPER）",
                              "引文未能在原件中定位")),
            (EventType.EVIDENCE_DECISION_RESULT, {
                "outcome": "有新增已核事实",
                "accepted": [{"claim_id": "C-NEW", "document_id": "D-PAPER", "fact": "原件确认测试单位"}],
            }, "决策核验结果", False, ("有新增已核事实", "C-NEW D-PAPER 原件确认测试单位")),
        )
        bus = EventBus()
        stream = RecordingStream()
        with StdoutPrinter(bus, stream=stream):
            for event_type, payload, *_ in cases:
                bus.publish(self._event(event_type, payload))

        self.assertEqual(len(stream.writes), len(cases))
        for write, (event_type, _, label, multiline, expected) in zip(stream.writes, cases):
            with self.subTest(event_type=event_type):
                self.assertTrue(write.endswith("\n"))
                self.assertIn(label, write.splitlines()[0])
                self.assertEqual(write.count("\n") > 1, multiline)
                normalized = "\n".join(" ".join(line.split()) for line in write.splitlines())
                for fragment in expected:
                    self.assertIn(fragment, normalized)
        text = stream.getvalue()
        self.assertEqual(text, "".join(stream.writes))
        self.assertTrue(all(char == "\n" or char.isprintable() for char in text))
        for hidden in ("[31m", "[0m", "13800138000", "fake-test-value", "sk-mca-fake-test-key",
                       "PRIVATE_", "C-LEGACY", "C-REJECTED", "OK_ACCEPTED"):
            self.assertNotIn(hidden, text)

    def test_verification_does_not_treat_legacy_ids_as_new_accepted_refs(self):
        for extra in ({}, {"accepted_claims": []}):
            with self.subTest(extra=extra):
                text = self._format(EventType.CLAIMS_VERIFIED, {
                    "proposed": 2, "accepted": 1, "claim_ids": ["C-LEGACY"], **extra,
                })
                self.assertIn("通过 1 条", text)
                self.assertNotIn("C-LEGACY", text)
                self.assertNotIn("已接纳", text)
                if extra:
                    self.assertIn("无新增落账", text)

    def test_rejections_retry_and_stop_explain_outcomes(self):
        cases = (
            (EventType.PLAN_REJECTED,
             {"rejected": [{"card_id": "Q05", "errors": ["P_DEPENDENCY_UNMET"]}]},
             "Q05 · 前置任务未完成"),
            (EventType.CARD_RETRY_PLANNED,
             {"card_id": "Q05", "attempt": 2, "hint": "上游超时，可原样重试一次"},
             "上游超时，可原样重试一次"),
            (EventType.CLAIMS_VERIFIED,
             {"proposed": 3, "accepted": 1, "reason_codes": ["OK_ACCEPTED", "R_QUOTE_NOT_FOUND"],
              "reason_counts": {"R_QUOTE_NOT_FOUND": 2}},
             "引文未能在原件中定位（R_QUOTE_NOT_FOUND） ×2"),
            (EventType.ROUND_PROGRESS,
             {"round_index": 1, "accepted_delta": 0, "new_leads": 1, "stale_rounds": 0,
              "no_new_fact_limit": 2},
             "第 2 轮，已核事实净增 0 条，新线索 1 条"),
            (EventType.SCORE,
             {"tier": "review", "stop_reason": "S_NO_NEW_FACT", "requests_used": 14},
             "连续无新增可用事实（S_NO_NEW_FACT）"),
        )
        for event_type, payload, expected in cases:
            with self.subTest(event_type=event_type):
                self.assertIn(expected, self._format(event_type, payload))

    def test_renders_stage_tool_claims_and_score(self):
        bus = EventBus()
        stream = io.StringIO()
        printer = StdoutPrinter(bus, stream=stream, include_all=True).start()
        try:
            bus.publish({
                "event_id": "A-1", "run_id": "R-EVT", "stage": "planning",
                "event_type": "stage_transition",
                "payload": {"from": "planning", "to": "executing"},
                "created_at": NOW,
            })
            bus.publish({
                "event_id": "A-2", "run_id": "R-EVT", "stage": "executing",
                "event_type": "tool_call_started",
                "payload": {"tool": "search_papers", "sources": ["S03"],
                            "query": "material"},
                "created_at": NOW, "opportunity_id": "O-ACA-00001-01",
                "task_id": "QT-1",
            })
            bus.publish({
                "event_id": "A-3", "run_id": "R-EVT", "stage": "verifying",
                "event_type": "claims_verified",
                "payload": {"proposed": 2, "accepted": 1},
                "created_at": NOW,
            })
            bus.publish({
                "event_id": "A-4", "run_id": "R-EVT", "stage": "freezing",
                "event_type": "score",
                "payload": {"s": 72.0, "tier": "priority", "coverage": 1.0},
                "created_at": NOW,
            })
        finally:
            printer.stop()
        text = stream.getvalue()
        self.assertIn("阶段", text)
        self.assertIn("planning -> executing", text)
        self.assertIn("工具调用", text)
        self.assertIn("search_papers", text)
        self.assertIn("核验", text)
        self.assertIn("通过 1 条", text)
        self.assertIn("评分", text)
        self.assertIn("tier=priority", text)

    def test_printer_heartbeat_during_model_wait(self):
        bus = EventBus()
        stream = RecordingStream()
        with StdoutPrinter(bus, stream=stream, heartbeat_seconds=0.05):
            bus.publish(self._event(EventType.MODEL_CALL_STARTED, {"kind": "planning"}))
            self.assertTrue(stream.wait_for("仍在等待", "task=QT-1"))

    def test_model_stream_coalesces_latest_snapshots_per_task_and_allows_reset(self):
        bus = EventBus()
        stream = RecordingStream(hold_first=True)

        def snapshot(task, frames, characters):
            bus.publish(self._event(EventType.MODEL_STREAM, {
                "kind": "planning", "frames": frames, "characters": characters,
                "delta": "PRIVATE_DELTA",
            }, task_id=task))

        with StdoutPrinter(bus, stream=stream, max_queue=4, heartbeat_seconds=0.05):
            try:
                for task in ("QT-1", "QT-2"):
                    bus.publish(self._event(EventType.MODEL_CALL_STARTED, {"kind": "planning"}, task_id=task))
                self.assertTrue(stream.wait_for("等待模型"))
                for frames in range(1, 101):
                    snapshot("QT-1", frames, frames * 10)
                    snapshot("QT-2", frames * 2, frames * 30)
            finally:
                stream.release.set()
            expected = [("task=QT-1", "已接收 100 帧", "1000 字符"),
                        ("task=QT-2", "已接收 200 帧", "3000 字符"),
                        ("task=QT-1", "已接收 2 帧", "5 字符")]
            for fragments in expected[:2]:
                self.assertTrue(stream.wait_for(*fragments), fragments)
            snapshot("QT-1", 2, 5)
            self.assertTrue(stream.wait_for(*expected[-1]))

        self.assertFalse(stream.first_write_timed_out)
        sampled = [write for write in stream.writes if "模型接收进度" in write]
        self.assertEqual(len(sampled), len(expected))
        for fragments in expected:
            self.assertEqual(sum(all(fragment in write for fragment in fragments) for write in sampled), 1)
        self.assertNotIn("PRIVATE_DELTA", stream.getvalue())
        self.assertNotIn("过载", stream.getvalue())

    def test_stop_drains_full_queue_warns_and_ignores_in_flight_callback(self):
        bus = EventBus()
        stream = RecordingStream(hold_first=True)
        subscribe = bus.subscribe
        late_event = self._event(EventType.STAGE_TRANSITION, {"from": "late-callback", "to": "done"})

        def subscribe_with_in_flight_callback(handler):
            unsubscribe = subscribe(handler)

            def stop_subscription():
                unsubscribe()
                try:
                    # A concurrent publish can already have copied this callback.
                    handler(late_event)
                finally:
                    stream.release.set()

            return stop_subscription

        def transition(label):
            bus.publish(self._event(EventType.STAGE_TRANSITION, {"from": label, "to": "done"}))

        with patch.object(bus, "subscribe", side_effect=subscribe_with_in_flight_callback):
            printer = StdoutPrinter(bus, stream=stream, max_queue=2).start()
            try:
                transition("in-flight")
                self.assertTrue(stream.wait_for("in-flight"))
                transition("queued-1")
                transition("queued-2")
                transition("overflow")
            finally:
                printer.stop()

        transition("after-stop")
        self.assertFalse(stream.first_write_timed_out)
        self.assertEqual(bus.handler_count, 0)
        self.assertEqual(len(stream.writes), 4)
        for write, expected in zip(stream.writes, ("in-flight", "queued-1", "queued-2", "省略 1 条")):
            self.assertIn(expected, write)
        self.assertIn("完整记录可查看 SQLite 审计", stream.writes[-1])
        for ignored in ("overflow", "late-callback", "after-stop"):
            self.assertNotIn(ignored, stream.getvalue())

    def test_cli_progress_is_on_stderr_and_drained_before_auto_report(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        report_progress = []
        buses = []

        def run_batch(_run_dir, *, event_bus, **_kwargs):
            buses.append(event_bus)
            event_bus.publish(self._event(EventType.BATCH_END, {"status": "offline-complete"}))
            return {"status": "ok"}

        def generate_reports(_run_dir, *, cancel_token):
            self.assertIsNotNone(cancel_token)
            report_progress.append((buses[0].handler_count, stderr.getvalue()))
            return {"manifest": {"validation": {"ok": True}}, "files": {"report": "综合报告.md"}}

        with (tempfile.TemporaryDirectory() as run_dir,
              patch("mca_harness.cli.app.run_batch", side_effect=run_batch),
              patch("mca_harness.cli.app.generate_reports", side_effect=generate_reports),
              redirect_stdout(stdout), redirect_stderr(stderr)):
            (Path(run_dir) / "ledger.sqlite").touch()
            code = main(["run", "--run-dir", run_dir, "--progress"])

        self.assertEqual(code, 0)
        self.assertEqual(len(report_progress), 1)
        subscribers_at_report, progress_at_report = report_progress[0]
        self.assertEqual(subscribers_at_report, 0)
        self.assertIn("研究结束", progress_at_report)
        self.assertIn("offline-complete", progress_at_report)
        self.assertLess(progress_at_report.index("研究结束"), progress_at_report.index("生成并校验发布"))
        self.assertTrue(stderr.getvalue().startswith(progress_at_report))
        self.assertIn("报告已发布 · 校验通过", stderr.getvalue()[len(progress_at_report):])
        self.assertIn("综合报告.md", stderr.getvalue())
        result = json.loads(stdout.getvalue())
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["auto_report"]["report_md"], "综合报告.md")
        self.assertNotIn("offline-complete", stdout.getvalue())

    def test_progress_cli_flags_are_available(self):
        args = build_parser().parse_args(["run", "--run-dir", "runs/x",
                                          "--progress"])
        self.assertTrue(args.progress)
        args = build_parser().parse_args(["run", "--run-dir", "runs/x",
                                          "--no-progress"])
        self.assertFalse(args.progress)


if __name__ == "__main__":
    unittest.main()


class AppEventBusIntegrationTests(unittest.TestCase):
    def test_run_batch_publishes_lifecycle_events(self):
        from mca_harness import app
        root = Path(__file__).resolve().parents[1]
        bus = EventBus()
        received: list[Event] = []
        bus.subscribe(received.append)
        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(
                inputs=[root / "fixtures" / "demo_industry.csv"],
                track="industry", cutoff="2026-11-25",
                run_id="R-EVT-BATCH", out_dir=tmp)
            app.run_batch(Path(info["run_dir"]), offline=True, event_bus=bus)
        types = {event.event_type for event in received}
        self.assertIn(EventType.BATCH_START, types)
        self.assertIn(EventType.BATCH_END, types)
        self.assertIn(EventType.SCORE, types)
        self.assertIn(EventType.TOOL_CALL_STARTED, types)
        self.assertGreaterEqual(len(received), 4)

    def test_run_batch_result_exposes_model_runtime(self):
        from mca_harness import app
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            info = app.create_run(
                inputs=[root / "fixtures" / "demo_industry.csv"],
                track="industry", cutoff="2026-11-25",
                run_id="R-EVT-MODELRT", out_dir=tmp)
            result = app.run_batch(Path(info["run_dir"]), offline=True)
        rt = result["model_runtime"]
        self.assertFalse(rt["configured"])
        self.assertEqual(rt["planner"], "heuristic")
        self.assertIn("http_calls", rt["calls"])
        self.assertEqual(rt["calls"]["http_calls"], 0)
        self.assertIn("note", rt)
