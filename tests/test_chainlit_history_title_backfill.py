from pathlib import Path
import tempfile
import unittest

from mca_harness.chainlit_history_title_backfill import backfill_research_subjects, read_research_subject
from mca_harness.domain import Entity, Opportunity, OpportunityScore, Run, RunStatus, Track
from mca_harness.store import Store


class _LinkRecorder:
    def __init__(self, links):
        self.links = list(links)
        self.subjects = {}

    async def list_unlabeled_research_runs(self, user_id):
        return [(thread_id, run_id) for owner, thread_id, run_id in self.links
                if owner == user_id and (thread_id, run_id) not in self.subjects]

    async def record_research_subject(self, thread_id, user_id, run_id, subject, *, legacy_title):
        key = (thread_id, run_id)
        if (user_id, *key) not in self.links or key in self.subjects:
            return False
        self.subjects[key] = (subject, legacy_title)
        return True


class HistoryTitleBackfillTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary).resolve() / "runs"
        self.root.mkdir()

    def make_ledger(self, folder, run_id, *, name="测试对象", unit="测试大学",
                    track=Track.ACADEMIC, status=RunStatus.REPORTED, entities=1):
        ledger = self.root / folder / "ledger.sqlite"
        with Store(ledger) as store:
            store.create_run(Run(run_id=run_id, cutoff_date="2026-11-30", status=status,
                                 created_at="2026-12-01T16:02:04Z"))
            for number in range(entities):
                entity = Entity(f"entity-{number}", run_id, track, name, primary_unit=unit)
                store.add_entity(entity)
                store.add_opportunity(Opportunity(
                    opportunity_id=f"opportunity-{number}", run_id=run_id, entity_id=entity.entity_id,
                    track=track, execution_unit=unit, experiment_stage="research",
                ))
        return ledger

    async def test_backfills_owned_links_in_order_without_writing_originals(self):
        scholar = self.make_ledger("archive/archived-scholar", "r1", name="测试学者")
        company = self.make_ledger("current-company", "r2", name="测试公司", unit="测试公司", track=Track.INDUSTRY)
        foreign = self.make_ledger("foreign-run", "r3")
        originals = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (scholar, company, foreign)}
        layer = _LinkRecorder([("local", "mixed", "r1"), ("local", "mixed", "missing"),
                               ("local", "mixed", "r2"), ("other", "other", "r3")])

        self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 2)
        self.assertEqual(list(layer.subjects), [("mixed", "r1"), ("mixed", "r2")])
        researcher, researcher_title = layer.subjects[("mixed", "r1")]
        enterprise, enterprise_title = layer.subjects[("mixed", "r2")]
        self.assertEqual((researcher.name, researcher.unit, researcher.track), ("测试学者", "测试大学", "academic"))
        self.assertEqual((enterprise.name, enterprise.track), ("测试公司", "industry"))
        self.assertEqual(researcher_title, "12-02 00:02 · 测试学者（测试大学）")
        self.assertEqual(enterprise_title, "12-02 00:02 · 测试公司")
        self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 0)
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in originals}, originals)

    async def test_skips_active_uncheckpointed_and_multiobject_runs_then_retries(self):
        active = self.make_ledger("unsettled", "active", status=RunStatus.RUNNING)
        pending = self.make_ledger("archive/pending", "pending")
        batch = self.make_ledger("archive/batch", "batch", entities=2)
        wal = pending.with_name("ledger.sqlite-wal")
        wal.write_bytes(b"uncheckpointed")
        layer = _LinkRecorder([("local", "conversation", run_id) for run_id in ("active", "pending", "batch")])

        self.assertIsNone(read_research_subject(active.parent, "active"))
        self.assertIsNone(read_research_subject(batch.parent, "batch"))
        self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 0)
        self.assertEqual(wal.read_bytes(), b"uncheckpointed")
        wal.unlink()

        self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 1)
        self.assertEqual(list(layer.subjects), [("conversation", "pending")])
        self.assertIsNone(read_research_subject(pending.parent, "wrong-id"))
        self.assertEqual(read_research_subject(pending.parent, "pending").name, "测试对象")

    async def test_recovers_scored_partial_run_before_report_publication(self):
        partial = self.make_ledger("partial", "partial", status=RunStatus.PARTIAL)
        self.assertIsNone(read_research_subject(partial.parent, "partial"))
        with Store(partial) as store:
            store.save_score(OpportunityScore("score-1", "partial", "opportunity-0", Track.ACADEMIC))

        self.assertEqual(read_research_subject(partial.parent, "partial").name, "测试对象")
        layer = _LinkRecorder([("local", "conversation", "partial")])
        self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 1)

    async def test_indexes_linked_scored_run_with_committed_wal(self):
        ledger = self.make_ledger("live", "r1", status=RunStatus.RUNNING)
        layer = _LinkRecorder([("local", "conversation", "r1")])
        with Store(ledger) as writer:
            writer.conn.execute("PRAGMA wal_autocheckpoint=0")
            writer.save_score(OpportunityScore("score-1", "r1", "opportunity-0", Track.ACADEMIC))
            self.assertIsNone(read_research_subject(ledger.parent, "r1"))
            run = writer.get_run("r1")
            run.status = RunStatus.PARTIAL
            writer.update_run(run)
            wal = ledger.with_name("ledger.sqlite-wal")
            committed = wal.read_bytes()
            self.assertTrue(committed)
            self.assertEqual(read_research_subject(ledger.parent, "r1").name, "测试对象")
            self.assertEqual(await backfill_research_subjects(layer, self.root, "local"), 1)
            self.assertEqual(wal.read_bytes(), committed)
