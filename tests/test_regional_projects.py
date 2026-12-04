"""Q05 regional discovery and claim boundaries, with no external requests."""

from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from mca_harness.domain import AccessLevel, ClaimStatus, Dimension, DocType, Support
from mca_harness.evidence.verifier import verify_claim
from mca_harness.tools.base import ConnectorContext, SearchRequest
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.regional_projects import RegionalProjectsConnector, authority_catalog_item
from mca_harness.tools.web_search import SearchHit
from tests.test_verifier import CFG, RUN_ID, make_ctx, make_doc, make_proposal


class NamedAcademicGrantDiscoveryTest(TestCase):
    def test_institute_team_page_is_only_a_navigation_lead(self):
        unit = "中国科学院上海硅酸盐研究所"
        profile_url = "https://www.sic.cas.cn/kybm/rgjt/ktz/slb/kytd/"
        announcement_url = "https://www.sic.cas.cn/xwzx/kydt/202308/t20230803_6854622.html"
        hits = [
            SearchHit(title=f"研究团队--{unit}", url=profile_url, site=unit,
                      snippet="苏良碧主持国家自然科学基金重点项目 61635012"),
            SearchHit(title=f"研究团队--{unit}", url="https://www.example.com/kytd/", site=unit,
                      snippet="苏良碧主持国家自然科学基金重点项目 61635012"),
            SearchHit(title="大尺寸激光晶体国家重点研发计划项目实施论证会", url=announcement_url, site=unit,
                      snippet="苏良碧是项目负责人"),
        ]
        calls = []

        class Provider:
            name = "bocha"

            @staticmethod
            def search(query, *, count, domain):
                calls.append((query, domain))
                return hits

        ctx = ConnectorContext(config=CFG, policy=CFG.policy, run_id=RUN_ID)
        connector = BochaSearchConnector(provider=Provider())
        request = SearchRequest(query="苏良碧 立项", track="academic", sources=("S29",), card_id="Q05",
                                filters={"academic_named_grants": True,
                                         "verified_grant_discovery_hosts": ("sic.cas.cn",)},
                                entity={"canonical_name": "苏良碧", "primary_unit": unit})
        result = connector.search(request, ctx)
        self.assertEqual(calls, [(f"苏良碧 {unit} 国家重点研发计划 项目负责人 立项", "sic.cas.cn")])
        self.assertEqual([item.url for item in result.items], [announcement_url, profile_url])
        profile = result.items[1]
        self.assertEqual(profile.identifiers["discovery_route"], "academic_grant_profile_navigation")
        self.assertEqual(profile.access_level, AccessLevel.METADATA)
        self.assertEqual(profile.doc_type, DocType.NEWS)
        self.assertEqual(profile.identifiers["candidate_scope"], "named_group_lead")

        fund_only = replace(request, sources=("S05",), filters={"academic_named_grants": True})
        result = connector.search(fund_only, ctx)
        self.assertEqual(calls[-1], (f"苏良碧 {unit} 国家自然科学基金 项目 资助", ""))
        self.assertEqual([item.url for item in result.items], [profile_url])


class RegionalDiscoveryTest(TestCase):
    def test_registered_catalog_is_a_lead_and_leaves_other_projects_on_search(self):
        registered = authority_catalog_item(CFG.policy, "approval", "明月湖实验室", "重庆大学", "潘复生")
        self.assertIn("fzggw.cq.gov.cn", registered.url)
        self.assertIsNone(authority_catalog_item(CFG.policy, "approval", "另一材料实验室", "重庆大学", "测试学者"))

    def test_same_topics_run_for_a_platform_and_an_individual_in_other_regions(self):
        for project, person, university, official in (
                ("滨海先进复合材料联合实验室", "测试学者甲", "浙江大学", "www.zj.gov.cn"),
                ("", "测试学者乙", "湖南大学", "www.hunan.gov.cn")):
            with self.subTest(project=project, university=university):
                subject = project or f"{university}{person}"
                queries = []

                class Provider:
                    name = "bocha"

                    @staticmethod
                    def search(query, **kwargs):
                        queries.append(query)
                        term = ("联合建设" if "联合创建" in query else "获批立项" if "重点项目 立项" in query
                                else "明确专项预算" if "专项资金" in query else "测试设备采购")
                        return [SearchHit(url=f"https://{official}/{len(queries)}.html", title=f"{subject}{term}",
                                          snippet=f"{subject}{term}", provider="bocha"),
                                SearchHit(url=f"https://{official}/other.html", title=f"另一个人{term}",
                                          snippet="介绍另外一个单位", provider="bocha")]

                connector = RegionalProjectsConnector(provider=Provider())
                request = SearchRequest(query=subject, track="academic", sources=("S43",), card_id="Q05",
                                        filters={"regional_project": project},
                                        entity={"canonical_name": person, "primary_unit": university})
                used = []
                ctx = ConnectorContext(config=CFG, policy=CFG.policy, run_id=RUN_ID,
                                       reserve_request=lambda: used.append(1) or True)
                result = connector.search(request, ctx)
                self.assertEqual(result.request_count, 4)
                self.assertEqual(len(used), 3)
                self.assertEqual({item.identifiers["evidence_topic"] for item in result.items},
                                 {"regional_partnership", "regional_approval", "regional_funding", "regional_procurement"})
                self.assertTrue(all("other" not in item.url for item in result.items))

    def test_unknown_local_project_has_bounded_publisher_navigation(self):
        unit = "中国科学院上海硅酸盐研究所"
        calls = []

        class Provider:
            name = "bocha"

            @staticmethod
            def search(query, **kwargs):
                calls.append(query)
                rows = "立项结果" if len(calls) == 1 else "地方匹配资金名单"
                return [
                    SearchHit(title=f"关于公布上海市科技计划项目{rows}的通知",
                              url=f"https://stcsm.sh.gov.cn/projects-{len(calls)}.pdf", site="上海市科学技术委员会"),
                    SearchHit(title=f"关于公布北京市科技计划项目{rows}的通知",
                              url="https://www.beijing.gov.cn/other.html", site="北京市科学技术委员会"),
                    SearchHit(title=f"上海市科技计划项目{rows}", url="https://www.example.com/copy.html",
                              snippet=f"{unit} 苏良碧"),
                ]

        reserved = []
        result = RegionalProjectsConnector(provider=Provider()).search(
            SearchRequest(query="苏良碧 科研经费", track="academic", sources=("S43",), card_id="Q05",
                          filters={"academic_regional_grant_discovery": True},
                          entity={"canonical_name": "苏良碧", "primary_unit": unit}),
            ConnectorContext(config=CFG, policy=CFG.policy, run_id=RUN_ID,
                             reserve_request=lambda: reserved.append(1) or True))
        self.assertEqual(result.request_count, 2)
        self.assertEqual(len(reserved), 1)
        self.assertTrue(all(f'"{unit}" "苏良碧" 上海 ' in query for query in calls))
        self.assertEqual([item.url for item in result.items], [
            "https://stcsm.sh.gov.cn/projects-1.pdf", "https://stcsm.sh.gov.cn/projects-2.pdf"])
        self.assertTrue(all(item.identifiers["discovery_route"] == "regional_q05_navigation"
                            and not item.identifiers["regional_names"] and item.access_level == AccessLevel.METADATA
                            for item in result.items))


class RegionalVerificationTest(TestCase):
    PROJECT = "滨海先进复合材料联合实验室"

    def context(self, text, topic="regional_funding", title="地区科研项目公告"):
        doc = make_doc(source_id="S43", doc_type=DocType.PROJECT_RECORD, title=title,
                       identifiers={"regional_evidence": {"titles": (self.PROJECT,), "bound": True, "topic": topic}})
        return make_ctx(documents={"D-1": doc}, texts={"D-1": text})

    def test_aggregate_and_named_project_amounts_stay_separate(self):
        quote = f"全市安排科技资金9.5亿元，支持推进{self.PROJECT}建设。"
        claim = make_proposal(judgment_key="PUR-PROJECT-FUND", fact_class="", dimension=Dimension.PURCHASING_POWER,
                              fact=f"{self.PROJECT}获得项目经费9.5亿元。", quote=quote)
        self.assertIn("总额", " ".join(verify_claim(claim, self.context(quote)).reasons))
        unnamed = replace(claim, support=Support.BACKGROUND)
        self.assertIs(verify_claim(unnamed, self.context(quote)).status, ClaimStatus.REJECTED)
        self.assertTrue(verify_claim(replace(unnamed, fact=quote), self.context(quote)).accepted)
        named = f"市科技局下达{self.PROJECT}项目经费{Decimal('120.00')}万元，用于约定的制样设备购置。"
        self.assertTrue(verify_claim(replace(claim, fact=named, quote=named), self.context(named)).accepted)
        nearby = f"{named}另一家实验室的项目经费为260万元。"
        wrong = f"{self.PROJECT}获得项目经费260万元。"
        self.assertIn("同一项目", " ".join(verify_claim(replace(claim, fact=wrong, quote=nearby),
                                                     self.context(nearby)).reasons))

    def test_draft_approval_and_expired_window_cannot_be_promoted(self):
        draft = f"拟立项项目公示：{self.PROJECT}。"
        claim = make_proposal(fact=f"{self.PROJECT}已正式立项。", quote=draft, support=Support.BACKGROUND)
        self.assertIs(verify_claim(claim, self.context(draft, "regional_approval")).status, ClaimStatus.REJECTED)
        quote = f"{self.PROJECT}公开采购制样设备，响应文件提交截止时间为2025年8月15日9时。"
        stale = make_proposal(judgment_key="WIL-PROC-OPEN", fact_class="", fact=quote, quote=quote, proposed_anchor=None)
        self.assertIn("截止日期", " ".join(verify_claim(stale, self.context(quote, "regional_procurement")).reasons))
