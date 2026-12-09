import unittest

from mca_harness.chainlit_progress import ProgressLog, clean_saved_analysis_markdown
from mca_harness.errors import ContractError
from mca_harness.events import Event, EventType


def event(kind, payload=None, task=None):
    return Event("", "batch", "", kind, payload or {}, task_id=task)


class ChainlitProgressTests(unittest.TestCase):
    def test_saved_original_review_reports_review_and_verification_separately(self):
        log = ProgressLog()
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "evidence_review"}))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"kind": "evidence_review",
                         "decision_summary": "已读的运行记录能够核对检测文件的关联方式。"}))
        log.on_event(event(EventType.EVIDENCE_REVIEW, {"proposed": 2, "accepted": 1}))
        stage, = log.changes(running=False)
        self.assertIn("检测文件", stage.content)
        self.assertIn("2 条候选提交核验，1 条通过", stage.content)

    def test_reading_shows_verified_original_findings_and_distinguishes_semantic_candidates(self):
        log = ProgressLog()
        task = "teacher-page"
        for kind in ("reading", "semantic_review"):
            log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": kind}, task))
            log.on_event(event(EventType.MODEL_CALL_FINISHED, {"kind": kind, "actions": 2}, task))
        log.on_event(event(EventType.SEMANTIC_REVIEW, {"model_status": "used",
                           "findings": [{"status": "kept"}, {"status": "withheld"}]}, task))
        log.on_event(event(EventType.CLAIMS_VERIFIED, {"proposed": 2, "accepted": 1,
                           "reason_counts": {"R_DATE_MISSING": 1},
                           "profile_findings": ["校方教师主页披露团队有研究生30余人。"]}, task))
        thinking = next(step.content for step in log.changes(running=False) if step.title == "模型分析")
        self.assertIn("语义复核保留 1 条候选", thinking)
        self.assertNotIn("模型语义核验完成，暂无可展示的摘要", thinking)
        self.assertIn("原件核验结果", thinking)
        self.assertIn("2 条候选提交核验，1 条通过", thinking)
        self.assertIn("研究生30余人", thinking)

    def test_model_and_its_plan_share_one_stage(self):
        log = ProgressLog()
        log.on_event(event(EventType.MODEL_CALL_STARTED))
        start, = log.changes()
        self.assertEqual(start.title, "模型分析中")
        self.assertTrue(start.active)
        self.assertIsNone(log.changes())

        analysis = "优先核对官方实验室的任职资料。"
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"decision_summary": analysis}))
        log.on_event(event(EventType.PLAN_PROPOSED, {"actions": [
            {"decision_summary": analysis}, {"target_gap": "原始检索词"},
        ]}))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_papers", "query": "原始检索词"}, "p"))
        thinking, search = log.changes()
        self.assertEqual(thinking.title, "模型分析")
        self.assertFalse(thinking.active)
        self.assertEqual(thinking.content.count("优先核对"), 1)
        self.assertEqual(search.title, "搜索文献与资料")
        self.assertTrue(search.active)
        self.assertEqual(search.content, "")

    def test_analysis_hides_internal_label_separators_without_removing_public_slashes(self):
        log = ProgressLog()
        log.on_event(event(EventType.PLAN_PROPOSED, {"actions": [
            {"action": "search", "target_gap": "G_ACADEMIC_INTENT / G_WINDOW_UNKNOWN：核实采购窗口与成交原件"},
            {"action": "search", "target_gap": "Q03／Q04：核对送样/测试流程"},
            {"action": "search", "target_gap": "G_WINDOW_UNKNOWN：/api/v1"},
            {"action": "search", "target_gap": "Q05 / Q06："},
        ]}))
        stage, = log.changes(running=False)
        self.assertEqual(stage.content.splitlines(), [
            "**拟采取的行动**", "", "- 核实采购窗口与成交原件", "- 核对送样/测试流程", "- /api/v1",
        ])

    def test_tools_group_and_deduplicate_hits_across_calls(self):
        log = ProgressLog()
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_papers"}, "first"))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "second"))
        paper = {"title": "索引记录", "url": "https://api.crossref.org/works/10.1234/paper",
                 "type": "paper", "access": "metadata"}
        fulltext = {"title": "论文 [标题]", "url": "https://example.org/paper",
                    "type": "paper", "doi": "10.1234/paper", "document": True, "access": "full_text"}
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [paper]}, "second"))
        before, = log.changes()
        self.assertIn("索引记录", before.content)
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [fulltext, fulltext]}, "first"))
        after, = log.changes()
        self.assertEqual(after.key, before.key)
        self.assertEqual(after.content, r"- [论文 \[标题\]](<https://example.org/paper>)")
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [paper]}, "first"))
        self.assertIsNone(log.changes())

    def test_search_and_later_read_keep_their_own_results(self):
        log = ProgressLog()
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "search"))
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [
            {"title": "资料候选", "url": "https://example.org/report.pdf"},
        ]}, "search"))
        log.on_event(event(EventType.OBSERVATION, task="search"))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "read_document"}, "read"))
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [
            {"title": "项目报告", "url": "https://example.org/report.pdf", "document": True, "access": "full_text"},
        ]}, "read"))
        search, read = log.changes()
        self.assertEqual(search.title, "搜索文献与资料")
        self.assertEqual(search.content, "- [资料候选](<https://example.org/report.pdf>) · PDF")
        self.assertEqual(read.content, "- [项目报告](<https://example.org/report.pdf>) · PDF")
        self.assertFalse(search.active)
        self.assertTrue(read.active)

    def test_running_status_does_not_create_waiting_or_model_stream_rows(self):
        log = ProgressLog()
        log.on_event(event(EventType.MODEL_CALL_STARTED))
        log.changes()
        log.on_event(event(EventType.MODEL_STREAM, {"reasoning_content": "原始模型内容"}))
        self.assertIsNone(log.changes())
        log.reporting()
        thinking, report = log.changes()
        self.assertEqual(thinking.content, "- 当前阶段未记录模型完成结果")
        self.assertNotIn("原始模型内容", thinking.content)
        self.assertTrue(report.active)
        self.assertFalse(any(stage.active for stage in log.changes(running=False)))

    def test_analysis_search_analysis_are_three_ordered_stages(self):
        log = ProgressLog()
        log.on_event(event(EventType.MODEL_CALL_STARTED))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"decision_summary": "先找论文。"}))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_papers"}, "paper"))
        log.on_event(event(EventType.MODEL_CALL_STARTED))
        log.on_event(event(EventType.TOOL_HITS_RETURNED, {"hits": [
            {"title": "论文标题", "url": "https://example.org/paper"},
        ]}, "paper"))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"decision_summary": "核对方法章节。"}))
        stages = log.changes()
        self.assertEqual([step.title for step in stages], ["模型分析", "搜索文献与资料", "模型分析中"])
        self.assertEqual(len({step.key for step in stages}), 3)
        self.assertIn("先找论文", stages[0].content)
        self.assertIn("论文标题", stages[1].content)
        self.assertIn("核对方法章节", stages[2].content)
        self.assertEqual(sum(step.active for step in stages), 1)

    def test_rate_limited_planning_shows_rule_plan_and_only_safe_error_details(self):
        log = ProgressLog()
        finish = {"kind": "planning", "actions": 1, "fallback": True,
                  "error": "HTTP 429 from https://example.org/private?token=private-value"}
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "planning"}))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, finish))
        log.on_event(event(EventType.LLM_FALLBACK, {**finish, "impact": "rules_planning"}))
        log.on_event(event(EventType.PLAN_PROPOSED, {"actions": [
            {"decision_summary": "", "target_gap": "根据 Q01 核对官方任职", "query": "内部检索词"},
            {"decision_summary": "", "target_gap": "核对实验与样品归属"},
        ], "context": {"documents": 2, "claims_accepted": 0}}))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_papers"}, "search"))
        thinking, _ = log.changes()
        self.assertIn("当前依据与判断**\n\n- 规划时已登记 2 份材料，累计有 0 条事实通过核验", thinking.content)
        self.assertLess(thinking.content.index("拟采取的行动"), thinking.content.index("运行状态"))
        self.assertIn("模型规划请求受限（HTTP 429） · 1 次", thinking.content)
        self.assertIn("已切换到规则规划", thinking.content)
        self.assertIn("规则规划列出 2 项任务", thinking.content)
        self.assertIn("核对官方任职", thinking.content)
        self.assertIn("核对实验与样品归属", thinking.content)
        for private in ("Q01", "内部检索词", "https://", "private-value"):
            self.assertNotIn(private, thinking.content)

    def test_concurrent_reading_failures_stay_in_their_original_stage(self):
        log = ProgressLog()
        for task in ("identity", "sample"):
            log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "reading"}, task))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "search"))
        for task, question in (("sample", "核对实物样品"), ("identity", "核对任职")):
            finish = {"kind": "reading", "actions": 0, "fallback": True, "impact": "rules_reading",
                      "error": "ConfigError: LLM HTTP/协议错误（HTTP 429）", "target_gap": question,
                      "document_refs": [f"D-ad5cba87 摘录 · {question}"]}
            log.on_event(event(EventType.MODEL_CALL_FINISHED, finish, task))
            log.on_event(event(EventType.LLM_FALLBACK, finish, task))
        reading, search = log.changes()
        self.assertEqual([reading.title, search.title], ["模型分析", "搜索文献与资料"])
        self.assertIn("模型回读请求受限（HTTP 429） · 2 次", reading.content)
        self.assertEqual(reading.content.count("已切换到规则回读"), 1)
        self.assertIn("规则回读给出 0 条候选证据", reading.content)
        self.assertIn("规则回读《摘录 · 核对实物样品》，未提取到能送交核验的候选证据", reading.content)
        self.assertIn("尚待核实**\n\n- 核对实物样品\n- 核对任职", reading.content)
        self.assertNotIn("D-ad5cba87", reading.content)

    def test_distinguishes_unavailable_summary_cancellation_and_rule_decision(self):
        log = ProgressLog()
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "reading"}, "empty"))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"kind": "reading", "target_gap": "确认样品信息"}, "empty"))
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "semantic_review"}, "cancelled"))
        log.on_event(event(EventType.MODEL_CALL_CANCELLED,
                           {"kind": "semantic_review", "reason": "不展示原始取消数据"}, "cancelled"))
        thinking, = log.changes(running=False)
        self.assertIn("模型回读完成，暂无可展示的摘要", thinking.content)
        self.assertIn("尚待核实**\n\n- 确认样品信息", thinking.content)
        self.assertIn("模型语义核验已取消", thinking.content)
        self.assertNotIn("不展示原始取消数据", thinking.content)

        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "next"))
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "evidence_decision"}))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {"kind": "evidence_decision", "error": "ConfigError"}))
        log.on_event(event(EventType.LLM_FALLBACK, {"kind": "evidence_decision", "impact": "rules_decision"}))
        log.on_event(event(EventType.EVIDENCE_DECISION, {"method": "rule", "reason": "根据已核原件补证"}))
        *_, decision = log.changes(running=False)
        self.assertIn("规则决策 · 根据已核原件补证", decision.content)
        self.assertIn("模型证据决策未完成", decision.content)
        self.assertIn("已切换到规则证据决策", decision.content)
        self.assertNotIn("HTTP", decision.content)

    def test_public_analysis_keeps_tail_and_renders_reading_without_prose(self):
        log = ProgressLog()
        summary = "原件记录了材料的制备过程。" * 25 + "末尾明确要求回查作者分工。"
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "reading"}, "paper"))
        log.on_event(event(EventType.MODEL_CALL_FINISHED,
                           {"kind": "reading", "decision_summary": summary}, "paper"))
        log.on_event(event(EventType.MODEL_CALL_FINISHED, {
            "kind": "reading", "actions": 2, "document_refs": ["D-afacdcfe 实验原件"],
        }, "method"))
        thinking, = log.changes(running=False)
        self.assertIn(summary, thinking.content)
        self.assertIn("回读《实验原件》，提取了 2 条候选证据，待核验。", thinking.content)
        self.assertNotIn("暂无可展示的摘要", thinking.content)

    def test_model_reason_and_saved_analysis_hide_incomplete_trailing_clause(self) -> None:
        fragment = "已有一条资料记录。接下来要核第二条记录所列的"
        log = ProgressLog()
        log.on_event(event(EventType.EVIDENCE_DECISION, {
            "method": "model", "reason": fragment, "expected_change": "核对具名负责人。",
        }))
        stage, = log.changes(running=False)
        self.assertIn("已有一条资料记录。", stage.content)
        self.assertIn("核对具名负责人。", stage.content)
        self.assertNotIn("第二条记录", stage.content)
        self.assertEqual(
            clean_saved_analysis_markdown(f"**当前依据**\n\n- {fragment}\n- /api/v1\n"),
            "**当前依据**\n\n- 已有一条资料记录。\n- /api/v1\n",
        )

    def test_gap_review_and_public_decision_follow_the_evidence_read(self):
        log = ProgressLog()
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "search"))
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "read_document"}, "read"))
        log.on_event(event(EventType.ROUND_PROGRESS, {
            "round_index": 1, "new_leads": 9, "accepted_delta": 0,
            "research_review": [{"question": "谁负责样品制备？", "attempts": [
                {"state": "candidate_only", "next_evidence": "挑选一份候选回读"},
                {"state": "original_without_matching_evidence", "next_evidence": "改查同实验的作者贡献原件"},
            ]}],
        }))
        log.on_event(event(EventType.MODEL_CALL_STARTED, {"kind": "evidence_decision"}))
        log.on_event(event(EventType.EVIDENCE_DECISION, {
            "method": "model", "reason": "方法章节写明了测试条件，作者贡献仍需核实",
            "question": "谁负责样品制备？", "expected_change": "查作者贡献声明确认制样分工",
        }))
        search, read, analysis = log.changes()
        self.assertEqual([search.title, read.title], ["搜索文献与资料", "回读与核验"])
        self.assertIn("第 2 轮新增 9 条候选线索，本轮新增入账事实 0 条", analysis.content)
        self.assertIn("方法章节写明了测试条件，作者贡献仍需核实", analysis.content)
        self.assertEqual(analysis.content.count("谁负责样品制备？"), 1)
        self.assertIn("改查同实验的作者贡献原件", analysis.content)
        self.assertIn("查作者贡献声明确认制样分工", analysis.content)
        self.assertNotIn("挑选一份候选回读", analysis.content)

    def test_report_failure_updates_only_its_stage_and_hides_raw_error(self):
        log = ProgressLog()
        log.on_event(event(EventType.TOOL_CALL_STARTED, {"tool": "search_records"}, "search"))
        log.reporting()
        _, pending = log.changes()
        self.assertTrue(pending.active)
        log.reporting_failed(RuntimeError("HTTP 429 at https://example.org/private?token=secret"))
        search, report = log.changes()
        self.assertEqual(report.key, pending.key)
        self.assertEqual(report.title, "生成报告")
        self.assertFalse(report.active)
        self.assertIn("HTTP 429", report.content)
        self.assertIn("评估账本已保存", report.content)
        self.assertNotIn("secret", report.content)
        self.assertEqual(search.content, "")

    def test_report_validation_stages_are_visible_without_raw_prompt_fields(self):
        for phase, label in (
                ("report_draft", "模型草稿的引用或格式未通过校验"),
                ("report_evidence", "冻结证据或评分未通过追溯校验"),
                ("report_publication", "导出校验未通过")):
            with self.subTest(phase=phase):
                log = ProgressLog()
                log.reporting()
                log.reporting_failed(ContractError("raw REF_123", detail={"phase": phase}))
                report, = log.changes()
                self.assertIn(label, report.content)
                self.assertIn("评估账本已保存", report.content)
                self.assertNotIn("REF_123", report.content)

