"""Regression coverage for acquiring and attributing academic procurement records."""

from dataclasses import replace
from unittest.mock import patch

from mca_harness.domain import (
    AccessLevel,
    DocType,
    ObservationItem,
    QueryTask,
    ToolObservation,
    WindowStatus,
)
from mca_harness.errors import PolicyDenied
from mca_harness.evidence.gap import G_WINDOW_UNKNOWN, build_gaps
from mca_harness.evidence.procurement import academic_procurement_followup_stages
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.connectors.bocha import (
    BochaSearchConnector,
    academic_work_matches,
    academic_work_source,
)
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import NOW, AcceptanceBase
from tests.test_scoring import make_claim, make_doc


class AcademicWindowFollowupTests(AcceptanceBase):
    title = "高耐蚀涂层服役与评价"
    host = "shanhai.edu.cn"

    def setUp(self):
        super().setUp()
        self.entity, self.opp = self.add_entity(name="林秋实", unit="山海大学")
        self.queries = []
        calls = self.queries
        self.search_hits = []
        search_hits = self.search_hits

        class EmptyProvider:
            name = "frozen"

            def search(self, query, *, count, domain):
                calls.append((query, domain))
                return search_hits if "采购意向" in query else []

        connector = BochaSearchConnector(provider=EmptyProvider())
        self.registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"public": connector})
        self.runner = ResearchRunner(config=self.config, store=self.ledger, registry=self.registry)

    def read_original(self, label, document, text, *, read=True):
        observation = ToolObservation(f"TO-{label}", self.run.run_id, self.opp.opportunity_id, f"QT-{label}",
                                      "read_document" if read else "search_records",
                                      document_ids=(document.document_id,), created_at=NOW)
        self.ledger.record_observation(observation, [document], {document.document_id: text})

    def record_faculty(self):
        profile = make_doc("D-profile", run_id=self.run.run_id, url=f"https://faculty.{self.host}/szdw/lin.htm",
                           title="材料学院", publisher=f"faculty.{self.host}", source_id="S33",
                           doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT, publish_date="2025-05-01")
        self.ledger.record_observation(ToolObservation(
            "TO-directory", self.run.run_id, self.opp.opportunity_id, "QT-directory", "search_records", items=(
                ObservationItem("I-profile", "林秋实 · 山海大学", profile.url, publisher="山海大学", source_id="S33",
                                identifiers={"discovery_route": "official_faculty_directory"}),),
            created_at=NOW))
        self.read_original("profile", profile, "师资队伍\n林秋实\n材料科学研究。")
        return profile

    def record_award(self):
        grant = make_doc("D-grant", run_id=self.run.run_id, url=f"https://materials.{self.host}/funding.htm",
                         title="材料学院", publisher=f"materials.{self.host}", source_id="S29",
                         doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT, publish_date="2026-05-08")
        text = f'2026年我院公布获批项目。其中，林秋实教授牵头申报的“{self.title}”项目获得资助。'
        self.read_original("grant", grant, text)
        self.read_original("other", replace(grant, document_id="D-other", url="https://other.edu.cn/funding.htm"),
                           '2026年我院公布获批项目。其中，林秋实教授牵头申报的“同名研究人员的另外一个项目”获资助。')
        return grant

    def test_verified_campus_reaches_both_window_routes_under_normal_budget(self):
        grant = self.record_award()
        observations = lambda: self.ledger.list_observations(self.run.run_id, self.opp.opportunity_id)
        specs = lambda: list(self.runner._evidence_followup_specs(self.run, self.opp, self.entity, observations()))
        self.assertFalse(any(spec[4]["kind"] == "project_procurement" for spec in specs()))
        profile = self.record_faculty()
        scoped = [spec[4] for spec in specs() if spec[4]["kind"] == "project_procurement"]
        self.assertEqual([item["stage"] for item in scoped], ["title", "team"])
        self.assertTrue(all(item["origin_document_id"] == grant.document_id
                            and item["campus_evidence_ids"] == [profile.document_id] for item in scoped))
        gaps = build_gaps(self.opp, None, [], self.config, run_id=self.run.run_id)
        self.assertIn("Q14", next(gap for gap in gaps if gap.reason_code == G_WINDOW_UNKNOWN).suggested_cards)
        title = "山海大学耐蚀涂层服役测试设备采购合同"
        self.search_hits.extend([
            SearchHit(title + "-转引平台", "https://mirror.example.com/notices/12345", ""),
            SearchHit("山海大学普通教学设备采购公告", "https://mirror.example.com/notices/22222", ""),
            SearchHit("另一个大学耐蚀涂层服役测试设备采购合同", "https://mirror.example.com/notices/33333", ""),
        ])
        for round_index in (1, 2, 3):
            self.runner._run_evidence_followups(self.run, self.opp, self.entity, round_index, now=NOW, errors=[])
        tasks = sorted((task for task in self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
                        if task.params.get("evidence_followup", {}).get("kind") == "project_procurement"),
                       key=lambda task: task.params["evidence_followup"]["round_index"])
        self.assertEqual([task.params["evidence_followup"]["stage"] for task in tasks], ["title", "team"])
        self.assertEqual([task.card_id for task in tasks], ["Q14", "Q14"])
        self.assertTrue(any(f'"{self.title}"' in q and "采购意向" in q for q, _ in self.queries))
        self.assertTrue(any('"林秋实"' in q and "使用单位" in q for q, _ in self.queries))
        scope = self.registry._plan_search(tasks[0], self.opp, self.entity).request.filters["verified_academic_work"]
        self.assertTrue(academic_work_source(f"https://purchase.{self.host}/notice.htm", scope,
                                             self.config.policy, self.config))
        self.assertFalse(academic_work_source("https://other.edu.cn/notice.htm", scope,
                                              self.config.policy, self.config))
        recovery, = [task for task in self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
                     if task.params.get("evidence_followup", {}).get("kind") == "procurement_original"]
        recovery_plan = self.registry._plan_search(recovery, self.opp, self.entity)
        self.assertIn(title, recovery_plan.request.query)
        self.assertEqual(recovery_plan.source_queries, {})
        self.assertNotIn("mirror.example.com", recovery_plan.request.query)
        scope = recovery_plan.request.filters["verified_academic_work"]
        self.assertEqual(scope["notice_title"], title)
        with self.assertRaises(PolicyDenied):
            self.registry._plan_search(replace(recovery, params={**recovery.params, "evidence_followup": {
                **recovery.params["evidence_followup"], "reference_observation_id": "TO-forged",
            }}), self.opp, self.entity)

    def test_second_window_lookup_is_visible_to_round_end_before_stopping(self):
        self.record_award()
        self.record_faculty()
        self.search_hits.append(SearchHit("山海大学耐蚀涂层服役测试设备采购合同", "https://mirror.example.com/notices/12345", ""))
        for index in (1, 2):
            with patch.object(self.runner.planner, "propose_actions", return_value=[]), \
                    patch.object(self.runner, "_run_academic_discovery", return_value=False):
                self.assertEqual(self.runner._round(self.run, self.opp, self.entity, index, now=NOW, errors=[]), "")
        routes = sorted((proof["round_index"], proof["stage"])
                        for task in self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
                        if (proof := task.params.get("evidence_followup", {})).get("kind") == "project_procurement")
        self.assertEqual(routes, [(1, "title"), (2, "team")])

    def test_measured_paper_uses_verified_campus_and_excludes_unrelated_procurement(self):
        profile = make_doc(
            "D-combined", run_id=self.run.run_id, url=f"https://faculty.{self.host}/lin.htm",
            title="山海大学 林秋实--中文主页--首页", publisher=f"faculty.{self.host}", source_id="S29",
            doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT,
        )
        self.read_original("combined-header", profile, "林秋实\n材料科学研究。")
        paper = make_doc("D-method", run_id=self.run.run_id, source_id="S39", doc_type=DocType.PAPER,
                         access_level=AccessLevel.FULL_TEXT, publish_date="2026-05-18",
                         title="An archival title with markup")
        quote = ("Samples were characterized using a Hitachi 7800\n"
                 "electron microscope operated at 80 kV.")
        self.read_original("method", paper, "Supporting information\n\n" + quote)
        self.ledger.add_claim(make_claim(
            "C-method", "direction.material_method_task", 3, judgment_key="DIR-PARTIAL",
            document_id=paper.document_id, run_id=self.run.run_id, opportunity_id=self.opp.opportunity_id,
            entity_id=self.entity.entity_id,
        ))
        observed = self.ledger.list_observations(self.run.run_id, self.opp.opportunity_id)
        specs = self.runner._evidence_followup_specs(self.run, self.opp, self.entity, observed)
        card, source, goal, query, proof, params = next(row for row in specs if row[4]["kind"] == "paper_procurement")
        self.assertEqual((card, source, proof["quotes"]), ("Q14", "S29", [quote]))
        self.assertIn('"山海大学" "电子显微镜"', query)
        self.assertNotIn("林秋实", query)
        task = QueryTask("QT-probe", self.run.run_id, self.opp.opportunity_id, card, goal,
                         "search_records", (source,), dict(params, query=query, evidence_followup=proof))
        scope = self.registry._plan_search(task, self.opp, self.entity).request.filters["verified_academic_work"]
        self.assertEqual(scope["campus_roots"], [self.host])
        self.assertTrue(academic_work_matches("山海大学透射电镜采购公告", scope))
        self.assertFalse(academic_work_matches("山海大学实验动物中心清洗设备中标公告", scope))
        self.assertFalse(academic_work_matches("其他大学透射电镜采购公告", scope))
        forged = replace(task, params=dict(task.params, evidence_followup={**proof, "quotes": ["不存在的引文"]}))
        with self.assertRaises(PolicyDenied):
            self.registry._plan_search(forged, self.opp, self.entity)
        self.runner._run_evidence_followups(self.run, self.opp, self.entity, 1, now=NOW, errors=[])
        dispatched = {task.card_id: task.params["evidence_followup"]["kind"]
                      for task in self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
                      if task.tool == "search_records" and "evidence_followup" in task.params}
        self.assertEqual(dispatched, {"Q04": "paper_instrument_topic", "Q14": "paper_procurement"})

    def test_historical_campus_tender_requires_a_named_role_for_followup(self):
        title = "山海大学全光谱成像系统公开招标公告"
        text = "采购人：山海大学\n项目编号：SH-2024-0958\n"
        self.assertEqual(academic_procurement_followup_stages(title, text, self.entity), ("outcome", "fulfillment"))
        self.assertFalse(academic_procurement_followup_stages(
            title, text, self.entity, within_priority_window=False,
        ))
        self.assertEqual(academic_procurement_followup_stages(
            title, text + "使用课题组：林秋实团队\n", self.entity, within_priority_window=False,
        ), ("outcome", "fulfillment"))

    def test_only_attributed_official_purchase_registers_a_lot_window(self):
        title = "高温腐蚀测试设备采购公告"
        self.entity = replace(self.entity, group_name="功能陶瓷实验室")
        text = (f"{title}\n采购人：山海大学\n项目编号：SH-2026-0958\n包号：01\n"
                "采购内容：高温腐蚀测试设备\n使用课题组：功能陶瓷实验室\n"
                "提交投标文件截止时间：2026年12月02日 09:30\n")
        notice = make_doc("D-notice", run_id=self.run.run_id, title=title,
                          url=f"https://purchase.{self.host}/notice.htm", source_id="S29",
                          doc_type=DocType.PROCUREMENT_NOTICE, publish_date="2026-11-20",
                          identifiers={"academic_work_followup": {"kind": "project_procurement",
                                                                 "campus_roots": [self.host]}})
        wrong = replace(notice, document_id="D-wrong", url=f"https://purchase.{self.host}/other.htm")
        other_lot = replace(notice, document_id="D-lot-2", url=f"https://purchase.{self.host}/lot2.htm")
        self.read_original("wrong", wrong, text.replace("功能陶瓷实验室", "其他实验室"))
        self.runner._bind_procurement_lots(self.run, self.opp, self.entity, now=NOW)
        self.assertEqual(len(self.ledger.list_opportunities(self.run.run_id)), 1)
        self.read_original("notice", notice, text)
        self.read_original("lot-2", other_lot, text.replace("包号：01", "包号：02"))
        self.runner._bind_procurement_lots(self.run, self.opp, self.entity, now=NOW)
        parent, *lots = self.ledger.list_opportunities(self.run.run_id)
        first, second = sorted(lots, key=lambda lot: lot.lot_ref)
        self.assertEqual(parent.window_status, WindowStatus.UNKNOWN)
        self.assertEqual([(lot.lot_ref, lot.window_status, lot.window_deadline) for lot in (first, second)], [
            ("01", WindowStatus.OPEN_SOLICITATION, "2026-12-02"),
            ("02", WindowStatus.OPEN_SOLICITATION, "2026-12-02"),
        ])
        claim, = self.ledger.list_claims(first.opportunity_id, self.run.run_id)
        self.assertIsNone(claim.validated_anchor)
        self.assertFalse(self.runner._window_claim_matches(second, claim))

    def test_campus_can_be_learned_from_an_ordinary_faculty_original(self):
        self.entity, self.opp = self.add_entity(name="邵文清", unit="远洲理工大学")
        profile = make_doc("D-other-profile", run_id=self.run.run_id, url="https://chem.yuanzhou.edu.cn/people/s.htm",
                           title="远洲理工大学化学学院", publisher="远洲理工大学", source_id="S29",
                           doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT, publish_date="2025-05-01")
        grant = replace(profile, document_id="D-other-grant", title="学院新闻",
                        url="https://news.yuanzhou.edu.cn/award.htm", publisher="news.yuanzhou.edu.cn")
        self.read_original("new-grant", grant, "邵文清教授主持的《固态电解质界面退化实验》项目获得资助。")
        self.read_original("only-hit", profile, "邵文清\n教授\n固态电解质", read=False)
        def eligible():
            observations = self.ledger.list_observations(self.run.run_id, self.opp.opportunity_id)
            return [item[4] for item in self.runner._evidence_followup_specs(
                self.run, self.opp, self.entity, observations) if item[4]["kind"] == "project_procurement"]

        self.assertEqual(eligible(), [])
        self.read_original("verified-profile", profile, "邵文清\n教授\n固态电解质")
        self.assertEqual([(item["identifier"], item["campus_evidence_ids"]) for item in eligible()], [
            ("固态电解质界面退化实验", ["D-other-profile"]),
            ("固态电解质界面退化实验", ["D-other-profile"]),
        ])
