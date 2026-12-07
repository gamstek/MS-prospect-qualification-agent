import asyncio
from contextlib import closing
import importlib.util
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest


HAS_CHAINLIT = importlib.util.find_spec("chainlit") is not None
if HAS_CHAINLIT:
    from chainlit.context import context_var
    from chainlit.element import File
    from chainlit.types import Feedback, Pagination, ThreadFilter
    from chainlit.user import User

    from mca_harness.chainlit_history_store import LocalHistoryDataLayer
    from mca_harness.chainlit_history_titles import ResearchSubject


def step(thread, identifier, output, kind="assistant_message", date="2026-12-02T12:00:00+08:00"):
    return {"id": identifier, "threadId": thread, "output": output, "type": kind, "createdAt": date}


@unittest.skipUnless(HAS_CHAINLIT, "requires the Chainlit environment")
class LocalHistoryDataLayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "history" / "chat.sqlite"
        self.store = LocalHistoryDataLayer(self.path)
        self.user = await self.store.create_user(User(identifier="local", display_name="本地用户"))
        self.other = await self.store.create_user(User(identifier="other"))

    async def test_first_message_and_latest_step_survive_reopen(self):
        session = SimpleNamespace(user=self.user, thread_id="first", has_first_interaction=False, chat_profile="offline")
        context_token = context_var.set(SimpleNamespace(session=session))
        try:
            await self.store.update_thread("first", metadata={"chat_profile": "offline"})
            await self.store.create_step(step("first", "welcome", "可选的欢迎语"))
            self.assertIsNone(await self.store.get_thread("first"))

            session.has_first_interaction = True
            request = step("first", "prompt", "   顾问  |  材料团队   ", "user_message")
            reply = step("first", "reply", "研究完成", date="2026-12-02T12:00:01+08:00")
            await self.store.update_step(reply)
            await self.store.create_step(request)
            await self.store.create_step({**reply, "output": "旧进度"})
            await self.store.update_thread("first", metadata={"env": {"api_key": "secret"}})
            await self.store.update_thread("first", name="另一用户的内容", user_id=self.other.id)
        finally:
            context_var.reset(context_token)

        await self.store.close()
        reopened = LocalHistoryDataLayer(self.path)
        same_user = await reopened.create_user(User(identifier="local", display_name="本地用户"))
        self.assertEqual(same_user.id, self.user.id)
        self.assertEqual(await reopened.get_thread_author("first"), "local")
        thread = await reopened.get_thread("first")
        self.assertEqual(thread["name"], "顾问 | 材料团队")
        self.assertEqual(thread["metadata"], {"chat_profile": "offline"})
        self.assertEqual([item["output"] for item in thread["steps"]], [request["output"], "研究完成"])

    async def test_existing_research_search_step_uses_the_current_caption_on_resume(self):
        await self.store.update_thread("prior", user_id=self.user.id)
        await self.store.create_step({**step("prior", "run", "", "tool"), "name": "运行过程 · 材料团队"})
        await self.store.create_step({**step("prior", "search", "论文链接", "tool"),
                                      "name": "检索公开资料", "parentId": "run"})
        thread = await self.store.get_thread("prior")
        _, search = thread["steps"]
        self.assertEqual((search["id"], search["name"], search["output"]), ("search", "搜索文献与资料", "论文链接"))

    async def test_existing_analysis_hides_orphaned_labels_only_when_rendered(self):
        await self.store.update_thread("prior", user_id=self.user.id)
        await self.store.create_step({**step("prior", "run", "", "tool"), "name": "运行过程 · 材料团队"})
        old = ("**拟采取的行动**\n\n- / ：核实采购窗口\n- / / 核对实验任务\n- ：核对原文\n"
               "- /api/v1\n- 保留送样/测试\n- / ：\n")
        await self.store.create_step({**step("prior", "analysis", old, "tool"),
                                      "name": "模型分析", "parentId": "run"})
        await self.store.create_step(step("prior", "answer", old))
        thread = await self.store.get_thread("prior")
        _, analysis, answer = thread["steps"]
        self.assertEqual(analysis["output"], "**拟采取的行动**\n\n- 核实采购窗口\n- 核对实验任务\n"
                         "- 核对原文\n- /api/v1\n- 保留送样/测试\n\n")
        self.assertEqual(answer["output"], old)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT output FROM history_steps WHERE id='analysis'").fetchone(), (old,))

    async def test_followup_context_survives_reopen_and_is_scoped_to_the_owner(self):
        await self.store.update_thread("dialogue", user_id=self.user.id)
        await self.store.link_research_run("dialogue", self.user.id, "owned")
        await self.store.link_research_run("foreign", self.other.id, "other-run")
        for key, kind, run_id in (("owned", "assistant_message", "owned"),
                                  ("general", "assistant_message", None),
                                  ("foreign", "assistant_message", "other-run"),
                                  ("user", "user_message", "owned")):
            await self.store.create_step({
                **step("dialogue", key, f"{key} 的回答", kind),
                "metadata": {"mca_followup": {"run_id": run_id, "question": f"{key} 的问题"}},
            })
        reopened = LocalHistoryDataLayer(self.path)
        history = await reopened.list_thread_followups("dialogue", self.user.id)
        self.assertEqual([(row.run_id, row.question, row.answer) for row in history],
                         [(None, "general 的问题", "general 的回答"), ("owned", "owned 的问题", "owned 的回答")])
        self.assertEqual(await reopened.list_thread_followups("dialogue", self.other.id), [])

    async def test_owner_pagination_search_and_rename(self):
        for thread_id, owner, run_id in (
            ("older", self.user.id, "r1"), ("newer", self.user.id, "r2"), ("foreign", self.other.id, "r3"),
        ):
            date = "2026-12-02T04:00:00+00:00" if thread_id == "older" else "2026-12-03T04:00:00+00:00"
            await self.store.import_research_thread(owner, thread_id, run_id, thread_id, date, [], [], {})
        await self.store.update_thread("newer", name="改名后")
        await self.store.create_step(step("newer", "reply", "可在报告里搜索的材料"))

        filters = ThreadFilter(userId=self.user.id)
        first = await self.store.list_threads(Pagination(first=1), filters)
        self.assertTrue(first.pageInfo.hasNextPage)
        self.assertEqual(first.data[0]["name"], "改名后")
        second = await self.store.list_threads(Pagination(first=1, cursor=first.pageInfo.endCursor), filters)
        self.assertFalse(second.pageInfo.hasNextPage)
        self.assertEqual(second.data[0]["id"], "older")
        results = await self.store.list_threads(Pagination(first=10), ThreadFilter(userId=self.user.id, search="材料"))
        self.assertEqual([thread["id"] for thread in results.data], ["newer"])

    async def test_subject_title_updates_in_link_order_without_counting_repeat_evaluations(self):
        owner = self.user.id
        thread = "objects"
        await self.store.update_thread(thread, name="学术 | 李某 | 清华大学", user_id=owner)
        await self.store.create_step(step(thread, "first-prompt", "学术 | 李某 | 清华大学", "user_message"))
        for run in ("first", "second", "repeat", "third"):
            await self.store.link_research_run(thread, owner, run)
        await self.store.link_research_run("private", self.other.id, "not-owned")
        self.assertEqual(await self.store.list_unlabeled_research_runs(owner), [
            (thread, "first"), (thread, "second"), (thread, "repeat"), (thread, "third"),
        ])
        scholar = ResearchSubject("李某", "academic", "清华大学")
        self.assertFalse(await self.store.record_research_subject(thread, self.other.id, "first", scholar))
        self.assertTrue(await self.store.record_research_subject(
            thread, owner, "first", scholar, legacy_title="12-02 22:47 · 李某（清华大学）",
        ))
        self.assertEqual(await self.store.get_thread_labels(owner, [thread, "private"]), {
            thread: {"title": "李某 · 清华大学", "subtitle": ""},
        })
        self.assertFalse(await self.store.record_research_subject(thread, owner, "first", scholar))
        await self.store.record_research_subject(thread, owner, "repeat", ResearchSubject("“李某”", "academic", "清华大学"))
        await self.store.record_research_subject(thread, owner, "third", ResearchSubject("李某", "academic", "乙大学"))
        await self.store.record_research_subject(thread, owner, "second", ResearchSubject("材料科技有限公司", "industry", "工厂"))
        label, = (await self.store.get_thread_labels(owner, [thread])).values()
        self.assertEqual(label, {"title": "李某、材料科技有限公司（3 个对象）", "subtitle": "学术 2 · 产业 1"})
        self.assertEqual(await self.store.list_unlabeled_research_runs(owner), [])
        self.assertEqual((await self.store.get_thread(thread))["name"], label["title"])
        results = await self.store.list_threads(Pagination(first=10), ThreadFilter(userId=owner, search="乙大学"))
        self.assertEqual([row["id"] for row in results.data], [thread])

    async def test_subject_registration_and_late_native_events_keep_manual_title(self):
        owner = self.user.id
        thread = "manual"
        await self.store.update_thread(thread, name="首条提问", user_id=owner)
        await self.store.create_step(step(thread, "prompt", "首条提问", "user_message"))
        await self.store.link_research_run(thread, owner, "r1")
        await asyncio.gather(
            self.store.update_thread(thread, name="人工跟进名单"),
            self.store.record_research_subject(thread, owner, "r1", ResearchSubject("候选学者", "academic", "单位")),
        )
        await self.store.update_thread(thread, name="迟到的首条提问", user_id=owner)

        reopened = LocalHistoryDataLayer(self.path)
        await reopened.link_research_run(thread, owner, "r2")
        await reopened.record_research_subject(thread, owner, "r2", ResearchSubject("材料公司", "industry"))
        self.assertEqual((await reopened.get_thread(thread))["name"], "人工跟进名单")
        self.assertEqual((await reopened.get_thread_labels(owner, [thread]))[thread], {
            "title": "人工跟进名单", "subtitle": "学术 1 · 产业 1",
        })

    async def test_legacy_archive_titles_keep_date_and_recognize_manual_names(self):
        owner = self.user.id
        subject = ResearchSubject("某学者", "academic", "某大学")
        time = "2026-12-02T14:47:00+00:00"
        baseline = "12-02 22:47 · 某学者（某大学）"
        for thread, name, initial_subject in (
            ("new-archive", baseline, subject),
            ("old-archive", baseline, None),
            ("old-custom", "人工历史标题", None),
        ):
            await self.store.import_research_thread(
                owner, thread, f"run-{thread}", name, time, [], [], {"archivedResearchRun": True},
                subject=initial_subject,
            )
        for thread in ("old-archive", "old-custom"):
            self.assertTrue(await self.store.record_research_subject(
                thread, owner, f"run-{thread}", subject, legacy_title=baseline,
            ))

        old_native = "old-custom-native"
        await self.store.update_thread(old_native, name="旧会话人工标题", user_id=owner)
        await self.store.create_step(step(old_native, "old-prompt", "原始任务描述", "user_message"))
        await self.store.link_research_run(old_native, owner, "native-run")
        await self.store.record_research_subject(old_native, owner, "native-run", subject, legacy_title=baseline)
        self.assertEqual(await self.store.get_thread_labels(owner, ("new-archive", "old-archive", "old-custom", old_native)), {
            "new-archive": {"title": "某学者 · 某大学", "subtitle": "12-02 22:47"},
            "old-archive": {"title": "某学者 · 某大学", "subtitle": "12-02 22:47"},
            "old-custom": {"title": "人工历史标题", "subtitle": "12-02 22:47"},
            old_native: {"title": "旧会话人工标题", "subtitle": ""},
        })
        searches = await self.store.list_threads(Pagination(first=10), ThreadFilter(userId=owner, search="12-02 22:47"))
        self.assertEqual({row["id"] for row in searches.data}, {"new-archive", "old-archive", "old-custom"})
        await self.store.delete_thread("old-archive")
        self.assertFalse(await self.store.record_research_subject("old-archive", owner, "run-old-archive", subject))
        self.assertEqual(await self.store.get_thread_labels(owner, ["old-archive"]), {})

    async def test_attachment_is_durable_after_local_source_is_gone(self):
        await self.store.update_thread("thread", name="带报告的对话", user_id=self.user.id)
        await self.store.create_step(step("thread", "report", "报告"))
        source = self.path.parent / "report.md"
        report = "# 详细报告".encode()
        source.write_bytes(report)
        await self.store.create_element(File(
            id="attachment", thread_id="thread", for_id="report", name="报告.md", path=str(source),
            mime="text/markdown",
        ))
        source.unlink()

        reopened = LocalHistoryDataLayer(self.path)
        element = (await reopened.get_thread("thread"))["elements"][0]
        self.assertEqual(element["url"], "/mca-history/file/thread/attachment")
        self.assertNotIn("path", element)
        self.assertEqual(await reopened.get_attachment("thread", "attachment"), (report, "text/markdown", "报告.md"))
        self.assertIsNone(await reopened.get_attachment("different-thread", "attachment"))
        await reopened.delete_step("report")
        self.assertIsNone(await reopened.get_element("thread", "attachment"))

    async def test_deleting_an_archive_or_native_conversation_does_not_reimport_it(self):
        parameters = {
            "user_id": self.user.id, "thread_id": "imported", "run_id": "archived-run", "title": "运行档案",
            "created_at": "2026-12-02T12:00:00+08:00",
            "steps": [step("imported", "notice", "历史评估"), step("imported", "brief", "摘要")],
            "elements": [{"id": "preview", "forId": "brief", "name": "正文", "type": "text", "content": "详细"}],
            "metadata": {"source": "run-ledger"},
        }
        self.assertTrue(await self.store.import_research_thread(**parameters))
        self.assertFalse(await self.store.import_research_thread(**parameters))
        thread = await self.store.get_thread("imported")
        self.assertEqual([item["id"] for item in thread["steps"]], ["notice", "brief"])
        await self.store.delete_thread("imported")
        self.assertIsNone(await self.store.get_thread("imported"))
        self.assertIsNone(await self.store.get_attachment("imported", "preview"))
        self.assertFalse(await self.store.import_research_thread(**parameters))

        await self.store.update_thread("native", name="真正的首条问题", user_id=self.user.id)
        await self.store.delete_thread("native")
        await self.store.link_research_run("native", self.user.id, "active-run")
        await self.store.update_thread("native", name="断线后的迟到消息", user_id=self.user.id)
        self.assertIsNone(await self.store.get_thread("native"))
        self.assertEqual(await self.store.known_research_run_ids(self.user.id), {"archived-run", "active-run"})

    async def test_feedback_and_favorite_keep_working_after_resume(self):
        await self.store.update_thread("thread", name="反馈测试", user_id=self.user.id)
        response = step("thread", "reply", "结果")
        await self.store.create_step(response)
        await self.store.set_step_favorite(response, True)
        feedback_id = await self.store.upsert_feedback(Feedback(forId="reply", threadId="thread", value=1))
        reopened = LocalHistoryDataLayer(self.path)
        self.assertEqual((await reopened.get_favorite_steps(self.user.id))[0]["id"], "reply")
        self.assertEqual((await reopened.get_thread("thread"))["steps"][0]["feedback"]["id"], feedback_id)
        self.assertTrue(await reopened.delete_feedback(feedback_id))
        self.assertFalse(await reopened.delete_feedback(feedback_id))
