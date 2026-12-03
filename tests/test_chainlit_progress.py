import unittest

from mca_harness.chainlit_progress import ProgressLog
from mca_harness.events import Event, EventType


def event(kind, payload=None, task=None):
    return Event("", "batch", "", kind, payload or {}, task_id=task)


class ChainlitProgressTests(unittest.TestCase):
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
        self.assertEqual(thinking.content, "")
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

