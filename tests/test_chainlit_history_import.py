import os
from pathlib import Path
import tempfile
import unittest

from mca_harness.chainlit_history_import import import_run_history
from mca_harness.domain import Entity, Opportunity, Run, RunStatus, Track
from mca_harness.store import Store


class ImportRecorder:
    def __init__(self):
        self.saved = {}

    async def known_research_run_ids(self, user_id):
        return {run_id for owner, run_id in self.saved if owner == user_id}

    async def import_research_thread(self, **entry):
        key = entry["user_id"], entry["run_id"]
        if key in self.saved:
            return False
        self.saved[key] = entry
        return True


class HistoryImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "runs"
        self.root.mkdir()
        self.layer = ImportRecorder()

    def make_ledger(self, relative_folder, run_id, *, status=RunStatus.REPORTED, entities=1,
                    track=Track.ACADEMIC, name="历史对象", unit="测试大学",
                    created_at="2026-12-01T14:30:00+08:00"):
        folder = self.root / relative_folder
        with Store(folder / "ledger.sqlite") as store:
            store.create_run(Run(run_id=run_id, cutoff_date="2026-11-30", status=status,
                                 created_at=created_at))
            for index in range(entities):
                entity = Entity(entity_id=f"test-{index}", run_id=run_id, track=track,
                                canonical_name=name, primary_unit=unit)
                store.add_entity(entity)
                store.add_opportunity(Opportunity(
                    opportunity_id=f"opportunity-{index}", run_id=run_id, entity_id=entity.entity_id,
                    track=entity.track, execution_unit=unit, experiment_stage="research",
                ))
        return folder

    async def test_restores_original_reports_without_fabricating_a_prompt_or_modifying_run(self):
        folder = self.make_ledger("archive/old-one", "older")
        report_dir = folder / "reports"
        report_dir.mkdir()
        originals = {
            "summary.md": '# 简洁评估\n\n证据摘要。\n\n## 详细报告\n\n[查看详细版](report.md)\n',
            "report.md": "# 保存的详细报告\n\n[原文定位](analysis.json)\n\n可复核的原有判断。",
            "analysis.json": '{"evidence": []}',
        }
        for name, content in originals.items():
            (report_dir / name).write_text(content, encoding="utf-8")
        ledger = folder / "ledger.sqlite"
        existing_files = sorted(path.relative_to(folder) for path in folder.rglob("*"))
        ledger_before = ledger.read_bytes(), ledger.stat().st_mtime_ns

        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 1)
        record = self.layer.saved["local", "older"]
        self.assertEqual(record["title"], "12-01 14:30 · 历史对象（测试大学）")
        self.assertEqual(record["created_at"], "2026-12-01T14:30:00+08:00")
        self.assertTrue(record["metadata"]["archivedResearchRun"])
        self.assertEqual((record["subject"].name, record["subject"].track, record["subject"].unit),
                         ("历史对象", "academic", "测试大学"))
        self.assertEqual([step["type"] for step in record["steps"]], ["assistant_message"] * 3)
        intro, summary, detail = (step["output"] for step in record["steps"])
        self.assertIn("原始提问未保存在账本中", intro)
        self.assertIn("2026-12-01 14:30:00（北京时间）", intro)
        self.assertIn("证据摘要", summary)
        self.assertNotIn("(report.md)", summary)
        self.assertIn("阅读详细报告正文", detail)
        preview, = [e for e in record["elements"] if e["type"] == "text"]
        self.assertIn("可复核的原有判断", preview["content"])
        attachments = {e["name"]: e["content"] for e in record["elements"] if e["type"] == "file"}
        self.assertEqual(attachments, {
            "简洁版评估.md": (report_dir / "summary.md").read_bytes(),
            "详细评估.md": (report_dir / "report.md").read_bytes(),
            "评分与证据记录.json": (report_dir / "analysis.json").read_bytes(),
        })

        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 0)
        self.assertEqual(await import_run_history(self.layer, self.root, "another"), 1)
        self.assertNotEqual(self.layer.saved["another", "older"]["thread_id"], record["thread_id"])
        self.assertEqual((ledger.read_bytes(), ledger.stat().st_mtime_ns), ledger_before)
        self.assertEqual(sorted(path.relative_to(folder) for path in folder.rglob("*")), existing_files)

    async def test_identical_company_labels_show_distinct_local_run_times(self):
        for run_id, created_at in (
            ("old", "2026-12-01T16:02:04Z"), ("new", "2026-12-01T17:41:22+00:00"),
        ):
            self.make_ledger(
                f"archive/{run_id}", run_id, track=Track.INDUSTRY, name="样本股份有限公司",
                unit="样本股份有限公司 ", created_at=created_at,
            )
        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 2)
        self.assertEqual(self.layer.saved["local", "old"]["title"], "12-02 00:02 · 样本股份有限公司")
        self.assertEqual(self.layer.saved["local", "new"]["title"], "12-02 01:41 · 样本股份有限公司")
        intro = self.layer.saved["local", "new"]["steps"][0]["output"]
        self.assertIn("样本股份有限公司（产业轨迹）", intro)
        self.assertIn("2026-12-02 01:41:22（北京时间）", intro)

    async def test_restores_radar_at_the_same_position_in_each_report_preview(self):
        report_dir = self.make_ledger("archive/charted", "charted") / "reports"
        report_dir.mkdir()
        chart = "q-radar-0123456789abcdef.png"
        missing = "q-radar-0000000000000000.png"
        invalid = "q-radar-ffffffffffffffff.png"
        chart_data = b"\x89PNG\r\n\x1a\nfixture"
        (report_dir / chart).write_bytes(chart_data)
        (report_dir / invalid).write_bytes(b"not PNG")
        markdown = (
            f"# 评估\n\n![七维 Q 卡核验雷达图]({chart})\n\n"
            f"![七维 Q 卡核验雷达图]({missing})\n\n"
            f"![七维 Q 卡核验雷达图]({invalid})\n\n## 评估结论\n"
        )
        for name in ("summary.md", "report.md"):
            (report_dir / name).write_text(markdown, encoding="utf-8")

        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 1)
        record = self.layer.saved["local", "charted"]
        _, summary_step, detail_step = record["steps"]
        reader, = (item for item in record["elements"] if item["type"] == "text")
        images = {item["forId"]: item for item in record["elements"] if item["mime"] == "image/png"}
        self.assertEqual(set(images), {summary_step["id"], detail_step["id"]})
        contents = (summary_step["output"], reader["content"])
        for step, content in zip((summary_step, detail_step), contents):
            image = images[step["id"]]
            url = f"/mca-history/file/{record['thread_id']}/{image['id']}?inline=true"
            self.assertEqual(image["content"], chart_data)
            self.assertTrue(content.startswith(f"# 评估\n\n![七维 Q 卡核验雷达图]({url})"))
            self.assertNotIn(missing, content)
            self.assertNotIn(invalid, content)
        markdown_file, = (
            item for item in record["elements"] if item["name"] == "详细评估.md"
        )
        self.assertEqual(markdown_file["content"], (report_dir / "report.md").read_bytes())

    async def test_skips_active_multiobject_corrupt_and_uncheckpointed_ledgers(self):
        self.make_ledger("working", "working", status=RunStatus.RUNNING)
        self.make_ledger("archive/batch", "batch", entities=2)
        self.make_ledger("empty-failure", "failed", status=RunStatus.FAILED)
        unclear = self.make_ledger("pending-wal", "pending-wal")
        (unclear / "ledger.sqlite-wal").write_bytes(b"uncheckpointed")
        corrupt = self.root / "corrupt"
        corrupt.mkdir()
        (corrupt / "ledger.sqlite").write_bytes(b"not sqlite")
        self.make_ledger("archive/single", "done")
        self.make_ledger("duplicate", "done")

        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 1)
        self.assertEqual(set(self.layer.saved), {("local", "done")})

    async def test_keeps_report_paths_inside_their_run(self):
        folder = self.make_ledger("archive/single", "done")
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "report.md").write_text("该文件不属于当前任务。", encoding="utf-8")
        link = folder / "reports"
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(outside), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(outside, target_is_directory=True)

        self.assertEqual(await import_run_history(self.layer, self.root, "local"), 1)
        entry = self.layer.saved["local", "done"]
        self.assertEqual(entry["elements"], [])
        self.assertIn("暂无可恢复的报告文件", entry["steps"][0]["output"])
