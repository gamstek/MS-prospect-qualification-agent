import importlib.util
from datetime import datetime
from pathlib import Path
import tempfile
import unittest

from mca_harness.chainlit_conversation_index import SavedFollowup, load_conversation_index
from mca_harness.domain import Entity, Opportunity, Run, RunStatus, Track
from mca_harness.errors import InputError
from mca_harness.store import Store


class ConversationIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "runs"

    def make_assessment(self, run_id, name, *, unit="甲大学", aliases=(), track=Track.ACADEMIC,
                        created="2026-12-01T14:30:00+08:00", status=RunStatus.REPORTED, report=True):
        folder = self.root / run_id
        with Store(folder / "ledger.sqlite") as store:
            store.create_run(Run(run_id=run_id, cutoff_date="2026-11-30", status=status, created_at=created))
            store.add_entity(Entity(
                entity_id="entity", run_id=run_id, track=track, canonical_name=name, primary_unit=unit,
                aliases=aliases,
            ))
            store.add_opportunity(Opportunity(
                opportunity_id="opp", run_id=run_id, entity_id="entity", track=track,
                execution_unit=unit, experiment_stage="research",
            ))
        if report:
            reports = folder / "reports"
            reports.mkdir()
            (reports / "summary.md").write_text("# 保存的评估", encoding="utf-8")
        return folder

    def test_resolves_only_linked_runs_and_finds_moved_latest_version(self):
        self.make_assessment("old-a", "张三", aliases=("Z. Zhang",))
        latest = self.make_assessment("new-a", "张三", created="2026-12-02T10:00:00+08:00")
        archive = self.root / "archive"
        archive.mkdir()
        moved = latest.rename(archive / "改名后的历史目录")
        self.make_assessment("partial-a", "张三", created="2026-12-03T10:00:00+08:00", status=RunStatus.PARTIAL)
        self.make_assessment("unrelated", "旁人", unit="未关联大学")
        self.make_assessment("active", "尚在运行", status=RunStatus.RUNNING)
        self.make_assessment("empty", "无结果", report=False)
        ledger = moved / "ledger.sqlite"
        before = ledger.read_bytes(), ledger.stat().st_mtime_ns

        index = load_conversation_index(self.root, ["old-a", "new-a", "partial-a", "active", "empty", "missing"])

        self.assertEqual(index.available_targets, ("张三（甲大学）",))
        self.assertEqual(index.resolve("Z. Zhang").run_dir, moved)
        self.assertEqual(index.resolve("张三(甲大学)").run_id, "new-a")
        self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), before)
        with self.assertRaisesRegex(InputError, "张三（甲大学）"):
            index.resolve("旁人")

    def test_disambiguates_same_name_and_lists_industry_once(self):
        self.make_assessment("person-a", "王明")
        self.make_assessment("person-b", "王明", unit="乙大学")
        self.make_assessment("company", '"示例科技有限公司"', unit="示例科技有限公司", track=Track.INDUSTRY)
        index = load_conversation_index(self.root, ["person-a", "person-b", "company"])

        self.assertEqual(index.resolve("王明（乙大学）").run_id, "person-b")
        self.assertEqual(index.resolve("示例科技有限公司").display_name, "示例科技有限公司")
        with self.assertRaises(InputError) as error:
            index.resolve("王明")
        self.assertIn("王明（甲大学）", error.exception.message)
        self.assertIn("王明（乙大学）", error.exception.message)

    def test_report_may_become_available_after_index_scan(self):
        folder = self.make_assessment("only-report", "李四", report=False)
        self.assertEqual(load_conversation_index(self.root, ["only-report"]).available_targets, ())
        reports = folder / "reports"
        reports.mkdir()
        (reports / "summary.md").write_text("# 迟到的评估", encoding="utf-8")
        self.assertEqual(load_conversation_index(self.root, ["only-report"]).resolve("李四").run_id, "only-report")

    def test_natural_question_uses_an_explicit_name_or_recent_subject(self):
        self.make_assessment("person-a", "王明", unit="甲大学")
        self.make_assessment("person-b", "王明", unit="乙大学")
        index = load_conversation_index(self.root, ["person-a", "person-b"])
        self.assertEqual(index.resolve_question("王明（甲大学）为什么共建？", None).run_id, "person-a")
        with self.assertRaisesRegex(InputError, "需要指定对象"):
            index.resolve_question("王明为什么共建？", None)
        with self.assertRaisesRegex(InputError, "需要指定对象"):
            index.resolve_question("那项目预算呢？", None)
        previous = SavedFollowup("person-b", "王明（乙大学）的项目？", "之前的说明",
                                 datetime.fromisoformat("2026-12-02T12:00:00+08:00"))
        self.assertEqual(index.resolve_question("那项目预算呢？", previous).run_id, "person-b")
        self.assertIsNone(index.resolve_question("什么是项目预算？", previous))
        self.make_assessment("new-c", "林青", created="2026-12-03T10:00:00+08:00")
        updated = load_conversation_index(self.root, ["person-a", "person-b", "new-c"])
        with self.assertRaisesRegex(InputError, "需要指定对象"):
            updated.resolve_question("那项目预算呢？", previous)


@unittest.skipUnless(importlib.util.find_spec("chainlit"), "requires the Chainlit environment")
class ConversationLinkTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_links_survive_reopen_and_stay_with_thread_and_owner(self):
        from chainlit.user import User

        from mca_harness.chainlit_history_store import LocalHistoryDataLayer

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "chat.sqlite"
            store = LocalHistoryDataLayer(path)
            owner = await store.create_user(User(identifier="local"))
            other = await store.create_user(User(identifier="other"))
            await store.link_research_run("thread-a", owner.id, "first")
            await store.link_research_run("thread-a", owner.id, "second")
            await store.link_research_run("thread-b", owner.id, "third")
            await store.link_research_run("thread-c", other.id, "fourth")
            reopened = LocalHistoryDataLayer(path)

            self.assertEqual(await reopened.list_thread_research_run_ids("thread-a", owner.id), ["first", "second"])
            self.assertEqual(await reopened.list_thread_research_run_ids("thread-a", other.id), [])
            self.assertEqual(await reopened.list_thread_research_run_ids("thread-c", owner.id), [])
            await reopened.delete_thread("thread-a")
            self.assertEqual(await reopened.list_thread_research_run_ids("thread-a", owner.id), [])
            self.assertEqual(await reopened.known_research_run_ids(owner.id), {"first", "second", "third"})
