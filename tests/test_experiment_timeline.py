"""Frozen observations that differentiate discovery, partial records and conflicts."""

from dataclasses import replace
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from mca_harness.domain import AccessLevel, DocType, ObservationItem, QueryTask, TaskStatus, ToolObservation, Track
from mca_harness.errors import PolicyDenied
from mca_harness.experiment_review import ExperimentFocus, experiment_review, new_timeline_stages
from mca_harness.reporting.reader import _ReaderReport
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import ConnectorContext, HttpResponse
from mca_harness.tools.connectors.lab_operations import public_lab_links
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_scoring import CFG, make_doc, make_entity, make_opp


class ExperimentTimelineTests(unittest.TestCase):
    cutoff = "2025-05-01"
    campus = "https://materials.example.edu.cn"
    original = (
        "【正文节：Preparation of the TiO2 thin film】\nWe grew TiO2 thin films by epitaxial growth.\n"
        "【正文节：Characterization methods】\nThe surface was measured using an atomic force microscope (AFM).\n"
        "【正文节：Acknowledgements】\nThe Materials Experiment Center assisted with XPS analyses."
    )
    register = (
        "【工作表：实际检测记录】\n"
        "第 1 行 | 批次编号 | 委托组 | 样品 | 交样时间 | 上机时间 | 结果回传时间\n"
        "第 2 行 | TF-03 | 张海林团队 | TiO2 薄膜 | 2025-04-11 09:20:00 | 2025-04-12 10:30:00 | 待回传"
    )

    def setUp(self):
        self.entity = make_entity(track=Track.ACADEMIC, primary_unit="材料大学", canonical_name="张海林",
                                  group_name="薄膜实验组", attrs={})
        self.opp = make_opp(track=Track.ACADEMIC, execution_unit="薄膜实验组")
        self.run = SimpleNamespace(run_id=self.opp.run_id, cutoff_date=self.cutoff, tracks=(Track.ACADEMIC,))
        self.paper = make_doc("D-paper", title="Preparation of TiO2 thin films", doc_type=DocType.PAPER,
                              access_level=AccessLevel.ARTICLE_TEXT, publish_date="2025-03-01",
                              identifiers={"doi": "10.1234/film"})
        self.paper_read = self.observation("paper", "read_document", document_ids=(self.paper.document_id,), items=(
            ObservationItem("paper", self.paper.title, doc_type=DocType.PAPER, identifiers={
                "doi": "10.1234/film", "author_affiliation_status": "matched"}),
        ))
        self.focus = ExperimentFocus(self.paper.document_id, "10.1234/film", "TiO2", "薄膜", "XPS",
                                     "制备原文", "测量原文", ())
        self.search = QueryTask("probe", self.opp.run_id, self.opp.opportunity_id, "Q28", "核查",
                                "search_records", ("S40",),
                                {"experiment_probe": {"phase": "measurement", "document_id": self.paper.document_id}},
                                status=TaskStatus.DONE)
        self.parent = make_doc("D-bulletin", title="关于近期工作事项的通知", source_id="S40",
                               url=f"{self.campus}/bulletin.html", publish_date="2025-04-13")
        self.attachment = make_doc("D-register", title="附件1", source_id="S40",
                                   url=f"{self.campus}/register.xlsx", publish_date=None)
        self.found = self.observation("probe", "search_records", items=(
            ObservationItem("bulletin", self.parent.title, self.parent.url, source_id="S40",
                            snippet="材料大学通知，详见附件。"),
        ))
        self.parent_task = self.read_task("parent", search_task_id=self.search.task_id)
        self.file_task = self.read_task("file", lab_parent_id=self.parent.document_id)
        self.parent_obs = self.observation("parent", "read_document", document_ids=(self.parent.document_id,))
        self.file_obs = self.observation("file", "read_document", document_ids=(self.attachment.document_id,))

    def observation(self, task, tool, **kwargs):
        return ToolObservation(f"TO-{task}", self.opp.run_id, self.opp.opportunity_id, task, tool, **kwargs)

    def read_task(self, identity, **params):
        return QueryTask(identity, self.opp.run_id, self.opp.opportunity_id, "READ", "核对原件",
                         "read_document", ("S40",), params, status=TaskStatus.DONE)

    def review(self, original, *, file_read=True):
        docs = {doc.document_id: doc for doc in (self.paper, self.parent, self.attachment)}
        texts = {self.paper.document_id: self.original, self.parent.document_id: "附件1",
                 self.attachment.document_id: original}
        observations = [self.paper_read, self.found, self.parent_obs]
        if file_read:
            observations.append(self.file_obs)
        return experiment_review(self.focus, observations, [self.search, self.parent_task, self.file_task],
                                 docs, [], names=("张海林",), unit="材料大学", cutoff=self.cutoff, read_text=texts.get)

    def test_actual_attachment_dates_change_the_next_search(self):
        before = self.review(self.register, file_read=False)
        after = self.review(self.register)
        self.assertEqual(before["timeline"], {})
        self.assertEqual(after["observations"][0]["state"], "attachment_lead")
        self.assertIn(self.attachment.document_id, after["observations"][0]["read_document_ids"])
        self.assertEqual(new_timeline_stages(before, after), ["handover", "start"])
        self.assertEqual(new_timeline_stages(after, self.review(self.register)), [])
        self.assertEqual(after["verified_claim_ids"], [])
        self.assertEqual(after["next_gap"], "result_return")
        self.assertEqual(after["timeline"]["known"]["start"], {
            "value": "2025-04-12 10:30", "document_id": self.attachment.document_id, "line": 3})
        views = {
            "entities": [self.entity], "opportunities": [self.opp], "scores": {}, "claims": [],
            "conflicts": [], "receipt": {}, "documents": {doc.document_id: doc for doc in
                                                       (self.paper, self.parent, self.attachment)},
            "observations": [self.paper_read, self.found, self.parent_obs, self.file_obs],
            "tasks": [self.search, self.parent_task, self.file_task],
        }
        texts = {self.paper.document_id: self.original, self.parent.document_id: "附件1",
                 self.attachment.document_id: self.register}
        renderer = _ReaderReport(self.run, CFG, views, Track.ACADEMIC, set(), texts.get)
        report = "\n".join(renderer.experiment_probe_paragraphs(self.opp.opportunity_id))
        self.assertIn("何时回传可用数据", report)
        self.assertIn("D-register 第 3 行", report)
        self.assertIn(self.attachment.url, report)
        enforcer = Mock()
        enforcer.check_action.return_value = []
        store = SimpleNamespace(list_observations=lambda *_: [self.paper_read], find_document=lambda _: self.paper,
                                get_document_text=lambda _: self.original, get_run=lambda _: self.run)
        registry = ToolRegistry(CFG, CFG.policy, store, {})
        runner = ResearchRunner(config=CFG, store=store, registry=registry, enforcer=enforcer,
                                max_rounds=2, max_workers=1)
        action = runner._experiment_probe_action(self.focus, after, self.run, self.opp, self.entity, "gap_check", {"Q28": 1})
        task = QueryTask("next", self.opp.run_id, self.opp.opportunity_id, "Q28", action.target_gap,
                         action.tool, tuple(action.params["sources"]), action.params)
        plan = registry._plan_search(task, self.opp, self.entity)
        self.assertEqual(plan.request.sources, ("S29",))
        self.assertIn("TF-03", plan.request.query)
        self.assertIn("数据回传", plan.request.query)
        self.assertIn("由谁接收", action.target_gap)
        self.assertNotIn("预约", plan.request.query)
        enforcer.check_action.return_value = ["budget"]
        self.assertIsNone(runner._experiment_probe_action(
            self.focus, after, self.run, self.opp, self.entity, "gap_check", {"Q28": 2}))

    def test_different_form_wrong_team_plans_and_other_batches_do_not_fill_gap(self):
        other_rows = (
            "\n第 3 行 | TF-03 | 张海林团队 | TiO2 单晶 | | | 2025-04-14"
            "\n第 4 行 | TF-03 | 别的实验组 | TiO2 薄膜 | | | 2025-04-14"
            "\n第 5 行 | TF-04 | 张海林团队 | TiO2 薄膜 | | | 2025-04-15"
            "\n张海林团队 TiO2 薄膜，批次编号 TF-03，预计 结果回传 2025-04-16"
            "\n张海林团队 TiO2 薄膜，批次编号 TF-03，结果回传 2025-05-02"
            "\n张海林团队 TiO2 薄膜，批次编号 TF-03、批次编号 TF-04，结果回传 2025-04-20"
        )
        review = self.review(self.register + other_rows)
        self.assertEqual(review["timeline"]["batch"], "TF-03")
        self.assertEqual(set(review["timeline"]["known"]), {"handover", "start"})
        self.assertEqual(review["next_gap"], "result_return")
        conflict = self.review(self.register + "\n张海林团队 TiO2 薄膜，批次编号 TF-03，上机 2025-04-14")
        self.assertEqual(conflict["next_gap"], "time_conflict")
        self.assertEqual(set(conflict["timeline"]["known"]), {"handover"})
        self.assertEqual(len(conflict["timeline"]["conflicts"]["start"]), 2)
        self.assertEqual(new_timeline_stages(review, conflict), [])

    def test_bland_official_hit_gets_one_scoped_attachment_read(self):
        unrelated = ObservationItem("job", "材料大学招聘公告", f"{self.campus}/job.html",
                                    source_id="S40", snippet="详见附件，TiO2 薄膜 XPS 上机。")
        similar = replace(self.found.items[0], item_id="other", url=f"{self.campus}/other.html")
        untrusted = replace(self.found.items[0], item_id="external", url="https://example.org/files/")
        store = Mock()
        store.list_tasks.return_value = [self.search]
        store.find_document.return_value = self.paper
        store.list_documents.return_value = [self.paper]
        store.list_observations.return_value = [self.paper_read]
        store.get_document_text.return_value = self.original
        store.get_task.return_value = self.search
        store.find_task_by_key.return_value = None
        store.budget_used.return_value = {}
        body = ('<html><head><title>关于近期工作事项的通知</title></head><body><article>'
                '<p>材料大学实验平台通知，原件附件与公开运行记录见下列链接。材料测试人员可查询已公开的批次运行信息，'
                '附件记录供核查交样日期、设备运行及实验结果发布的工作环节。</p>'
                '<a href="/register.xlsx">附件1</a><a href="/unneeded.xlsx">附件2</a>'
                '<a href="https://other.edu.cn/register.xlsx">附件3</a></article></body></html>')
        reader = DocumentReaderConnector(policy=CFG.policy, transport=lambda req: HttpResponse(
            200, body.encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"}, req.url))
        registry = ToolRegistry(CFG, CFG.policy, store, {"reader": reader})
        runner = ResearchRunner(config=CFG, store=store, registry=registry)
        result = SimpleNamespace(observation=replace(
            self.found, items=(unrelated, self.found.items[0], similar, untrusted)), documents=[])
        tasks = runner._auto_read_tasks([result], self.run, self.opp, self.entity, now="2025-05-01T00:00:00Z")
        self.assertEqual([task.params["url"] for task in tasks], [self.parent.url])
        self.assertTrue(tasks[0].params["experiment_attachment_exploration"])
        self.assertEqual(public_lab_links(body, self.parent.url, CFG.policy), [])
        self.assertEqual([item["url"] for item in public_lab_links(
            body, self.parent.url, CFG.policy, allow_generic_file=True)], [self.attachment.url])
        plan = registry._plan_read(tasks[0], self.opp, self.entity)
        self.assertTrue(plan.request.lab_attachment_hints)
        outcome = reader.read(plan.request, ConnectorContext(config=CFG, policy=CFG.policy, run_id=self.opp.run_id))
        self.assertTrue(outcome.status.usable, outcome.error)
        parent = outcome.documents[0].document
        self.assertEqual([item["url"] for item in parent.identifiers["lab_links"]], [self.attachment.url])
        store.list_tasks.return_value = [self.search, tasks[0]]
        store.list_observations.return_value.append(self.observation(
            tasks[0].task_id, "read_document", document_ids=(parent.document_id,)))
        linked = runner._linked_read_tasks(self.run, self.opp, now="2025-05-01T00:00:00Z", documents=[parent])
        self.assertEqual([task.params["url"] for task in linked], [self.attachment.url])
        self.assertEqual(linked[0].params["search_task_id"], self.search.task_id)
        store.find_document.return_value = parent
        store.get_run.return_value = self.run
        self.assertEqual(registry._plan_read(linked[0], self.opp, self.entity).request.url, self.attachment.url)
        with self.assertRaises(PolicyDenied):
            registry._plan_read(replace(linked[0], params={**linked[0].params, "url": similar.url}),
                                self.opp, self.entity)
