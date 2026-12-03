"""Offline checks for the ordinary original-read ordering experiment."""

from dataclasses import replace
from types import SimpleNamespace

from mca_harness.domain import DocType, ObservationItem, QueryTask, ToolObservation, Track
from mca_harness.runtime.read_ranking import read_preference
from mca_harness.runtime.runner import ResearchRunner
from tests.test_acceptance import AcceptanceBase, NOW


class ReadRankingTests(AcceptanceBase):
    def test_same_lot_lifecycle_originals_precede_generic_or_out_of_scope_hits(self):
        entity, opportunity = self.add_entity(
            track=Track.INDUSTRY, name="砾星材料有限公司", unit="砾星材料有限公司", project_ref="LX-2026-001")
        opportunity = replace(opportunity, lot_ref="02")
        task = QueryTask("QT-order", self.run.run_id, opportunity.opportunity_id, "Q15", "核对更正、终止及结果公告",
                         "search_records")
        common = {"buyer": entity.canonical_name, "project_ref": "LX-2026-001", "lot_ref": "02"}
        solicitation = ObservationItem("old", "材料实验室采购公告", doc_type=DocType.PROCUREMENT_NOTICE,
                                       publish_date="2026-11-17", identifiers=common)
        correction = replace(solicitation, item_id="corrected", title="材料实验室采购更正公告")
        terminated = replace(solicitation, item_id="ended", title="材料实验室采购终止公告")
        another_lot = replace(terminated, item_id="other", identifiers={**common, "lot_ref": "03"})
        near_reference = replace(terminated, item_id="prefix", identifiers={**common, "project_ref": "LX-2026-0019"})
        future = replace(terminated, item_id="future", publish_date="2026-12-01")

        def assess(item):
            return read_preference(item, item.doc_type, task=task, entity=entity,
                                   opportunity=opportunity, cutoff=self.run.cutoff_date)

        for update in (correction, terminated):
            ranking = assess(update)
            self.assertEqual(ranking.reference_match, "same_project")
            self.assertTrue(ranking.lifecycle_update)
            self.assertLess(ranking.adjustment, assess(solicitation).adjustment)
        for wrong in (another_lot, near_reference):
            self.assertEqual(assess(wrong).reference_match, "other_project_or_lot")
            self.assertGreater(assess(wrong).adjustment, assess(solicitation).adjustment)
        self.assertEqual(assess(future).date_status, "after_cutoff")
        self.assertGreater(assess(future).adjustment, assess(solicitation).adjustment)

    def test_reorders_ordinary_reads_within_existing_caps_and_with_profile_pinned(self):
        profile_url = "https://baishi.edu.cn/faculty/lin.htm"
        other = ObservationItem("another", "林秋实课题组送样记录", url="https://qingshi.edu.cn/sample.htm", source_id="S29",
                                identifiers={"matched_institution": "青石大学"})
        unit_only = ObservationItem("general", "白石大学另一课题组送样通知", url="https://baishi.edu.cn/general.htm", source_id="S29")
        target = ObservationItem("target", "白石大学林秋实课题组高耐蚀涂层样品送样记录", url="https://baishi.edu.cn/lab.htm", source_id="S29",
                                 publish_date="2026-11-20")
        another_observation = ObservationItem("second", "院系公共通知", url="https://baishi.edu.cn/second.htm", source_id="S29")
        arms = {}
        for mode in ("baseline", "rules"):
            entity, opportunity = self.add_entity(name="林秋实", unit="白石大学", attrs={"profile_url": profile_url})
            runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), read_ranking=mode)
            runner.reads_per_observation = 2
            runner.reads_per_round = 3
            executions = []
            for index, items in enumerate(((other, unit_only, target), (another_observation,))):
                task = QueryTask(f"QT-{mode}-{index}", self.run.run_id, opportunity.opportunity_id,
                                 "Q04", "核对该课题组的实际送样记录", "search_records",
                                 idempotency_key=f"search-{mode}-{index}")
                self.ledger.add_task(task)
                observation = ToolObservation(f"TO-{mode}-{index}", self.run.run_id, opportunity.opportunity_id,
                                              task.task_id, task.tool, items=items)
                executions.append(SimpleNamespace(observation=observation, documents=()))
            reads = runner._auto_read_tasks(executions, self.run, opportunity, entity, now=NOW)
            arms[mode] = [task.params["url"] for task in reads]
            self.assertEqual(len(reads), runner.reads_per_round)
            self.assertEqual(arms[mode][0], profile_url)
            self.assertEqual(sum(task.params.get("search_task_id") == f"QT-{mode}-0" for task in reads), 2)
        self.assertEqual(arms["baseline"], [profile_url, other.url, unit_only.url])
        self.assertEqual(arms["rules"], [profile_url, target.url, unit_only.url])
        ranking = next(event["payload"]["read_ranking"] for event in self.ledger.list_events(self.run.run_id)
                       if event["payload"].get("url") == target.url)
        self.assertEqual(ranking["scope"], "named_target")
        self.assertEqual(ranking["card_id"], "Q04")
