from __future__ import annotations

import ssl
from unittest.mock import Mock, patch
from urllib.error import URLError

from mca_harness.domain import ObsStatus, QueryTask, Track
from mca_harness.tools import build_registry
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest, TransportError
from mca_harness.tools.connectors.academic_portal import TLS_CERTIFICATE_UNVERIFIED
from mca_harness.tools.connectors.institution_directory import InstitutionDirectoryConnector
from mca_harness.tools.connectors.shared_instrument import SharedInstrumentConnector
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import SearchHit
from tests.test_acceptance import AcceptanceBase, NOW


class _Search:
    name = "test_public_search"

    def __init__(self, hits):
        self.hits = hits
        self.queries = []

    def search(self, query, **kwargs):
        self.queries.append(query)
        return list(self.hits)


class AcademicPortalTests(AcceptanceBase):
    university = "东川大学"
    portal = "https://lab.new-campus.edu.cn"

    def test_current_configuration_admits_an_unlisted_campus(self):
        entity, opportunity = self.add_entity(track=Track.ACADEMIC, name="乔宁", unit=self.university)
        for source_id in ("S08", "S33"):
            self.assertTrue(self.config.sources[source_id].supports.get("discover_official"))
            self.assertNotIn("directories", self.config.sources[source_id].supports)
        registry = build_registry(self.config, self.config.policy, self.ledger)
        self.addCleanup(registry.close)
        for card_id, source_id in (("Q01", "S33"), ("Q03", "S08")):
            task = QueryTask(f"QT-{card_id}", self.run.run_id, opportunity.opportunity_id, card_id, "定位原件",
                             "search_records", (source_id,), {"query": self.university}, idempotency_key=card_id)
            plan = registry._plan_search(task, opportunity, entity)
            self.assertIn(source_id, [sid for sid, _ in plan.calls])

    def test_s33_discovers_directory_and_follows_exact_name_on_a_new_campus(self):
        catalog = f"{self.portal}/team"
        wrong = "https://other-campus.edu.cn/teacher"
        profile = f"{self.portal}/faculty/qiao"
        provider = _Search([SearchHit("乔宁 东川大学", wrong), SearchHit("东川大学师资队伍", catalog)])
        calls = []
        pages = {wrong: "<title>乔宁-其他大学</title><p>其他大学</p>",
                 "https://www.other-campus.edu.cn/": "<title>其他大学</title>",
                 catalog: ("<title>东川大学师资队伍</title>"
                           '<a href="/faculty/other">乔宁宁</a><a href="/faculty/qiao">乔宁</a>'
                           '<a href="https://other-campus.edu.cn/teacher">乔宁</a>')}

        def transport(request):
            calls.append(request.url)
            return self.html(request.url, pages[request.url])

        context = ConnectorContext(config=self.config, policy=self.config.policy, reserve_request=lambda: True)
        connector = InstitutionDirectoryConnector(transport=transport, provider=provider)
        result = connector.search(SearchRequest("乔宁 教师", card_id="Q01", track="academic",
            entity={"canonical_name": "乔宁", "primary_unit": self.university}), context)
        self.assertIn(self.university, provider.queries[0])
        self.assertEqual([item.url for item in result.items], [profile])
        self.assertIsNone(result.items[0].publish_date)
        self.assertEqual(result.request_count, 1 + len(calls))

    def test_s33_uses_a_supplied_official_profile_without_search_provider(self):
        profile = f"{self.portal}/faculty/qiao"
        connector = InstitutionDirectoryConnector(
            transport=lambda request: self.html(request.url, "<title>乔宁 - 东川大学</title>"))
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        result = connector.search(SearchRequest("乔宁 教师", card_id="Q01", track="academic",
            entity={"canonical_name": "乔宁", "primary_unit": self.university, "attrs": {"profile_url": profile}}), context)
        self.assertEqual([item.url for item in result.items], [profile])
        self.assertEqual(result.request_count, 1)

    def test_direct_read_recovers_campus_certificate_failure_within_budget(self):
        entity, opp = self.add_entity(track=Track.ACADEMIC, name="乔宁", unit=self.university)
        primary = "https://www.lab.new-campus.edu.cn/faculty/qiao?year=2026"
        alternate = f"{self.portal}/faculty/qiao?year=2026"
        calls = []

        def transport(request):
            calls.append(request.url)
            if request.url == primary:
                error = ssl.SSLCertVerificationError(1, "unable to get local issuer certificate")
                raise TransportError("request failed") from URLError(error)
            self.assertEqual(request.url, alternate)
            self.assertTrue(request.redirect_allowed(alternate))
            self.assertFalse(request.redirect_allowed(alternate.replace("https:", "http:")))
            self.assertFalse(request.redirect_allowed("https://other-campus.edu.cn/faculty/qiao"))
            return self.html(alternate, "<title>乔宁 - 东川大学</title><p>乔宁副教授，研究多孔材料。</p>")

        reader = DocumentReaderConnector(policy=self.config.policy, transport=transport)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger, {"reader": reader})
        self.addCleanup(registry.close)
        task = QueryTask("QT-TLS-ALIAS", self.run.run_id, opp.opportunity_id, "READ", "回读学者原件",
                         "read_document", ("S29",), {"url": primary, "source_id": "S29"},
                         idempotency_key="campus-tls")
        result = registry.execute(task, opp, entity, now=NOW)
        self.assertEqual(calls, [primary, alternate])
        self.assertEqual(result.observation.status, ObsStatus.OK)
        self.assertEqual(result.observation.request_count, 2)
        self.assertEqual(result.observation.retry_count, 0)
        self.assertEqual(self.ledger.budget_used(self.run.run_id, opp.opportunity_id)["requests"], 2)
        self.assertEqual(result.documents[0].url, alternate)
        steps = result.observation.actual_params["discovery_routes"]["S29"]["steps"]
        self.assertEqual([step["url"] for step in steps], calls)
        self.assertEqual(steps[0]["reason"], TLS_CERTIFICATE_UNVERIFIED)

    def test_academic_http_candidate_is_read_over_same_host_https(self):
        legacy = "http://lab.new-campus.edu.cn/faculty/qiao"
        secure = legacy.replace("http:", "https:")

        def transport(request):
            self.assertEqual(request.url, secure)
            self.assertFalse(request.redirect_allowed(legacy))
            self.assertFalse(request.redirect_allowed("https://other-campus.edu.cn/faculty/qiao"))
            return self.html(secure, "<title>乔宁 -- 东川大学</title><p>乔宁教授从事多孔材料制备。</p>")

        reader = DocumentReaderConnector(policy=self.config.policy, transport=transport)
        result = reader.read(ReadRequest(url=legacy, source_id="S29"),
                             ConnectorContext(policy=self.config.policy))
        self.assertEqual((result.status, result.request_count), (ObsStatus.OK, 1))
        self.assertEqual(result.documents[0].document.url, secure)
        route = result.request["discovery_routes"]["S29"]["steps"][0]
        self.assertEqual((route["alternate_for"], route["reason"]), (legacy, "SAME_HOST_HTTPS"))

    def test_direct_read_does_not_replace_unverified_campus_certificate(self):
        primary = "https://www.lab.new-campus.edu.cn/faculty/qiao"
        transport = Mock(side_effect=ssl.SSLCertVerificationError(1, "certificate not trusted"))
        reader = DocumentReaderConnector(policy=self.config.policy, transport=transport)
        context = ConnectorContext(policy=self.config.policy, reserve_request=lambda: False)
        result = reader.read(ReadRequest(url=primary, source_id="S29"), context)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual(result.request_count, 1)
        self.assertFalse(result.retry_allowed)
        self.assertEqual(result.stop_reason, TLS_CERTIFICATE_UNVERIFIED)
        self.assertFalse(result.documents)

    def test_direct_read_rejects_a_different_campus_from_the_alternate(self):
        primary = "https://www.lab.new-campus.edu.cn/faculty/qiao"
        displaced = "https://other-campus.edu.cn/faculty/qiao"
        transport = Mock(side_effect=[ssl.SSLCertVerificationError(1, "certificate not trusted"),
                                      self.html(displaced, "<title>其他大学</title>")])
        reader = DocumentReaderConnector(policy=self.config.policy, transport=transport)
        result = reader.read(ReadRequest(url=primary, source_id="S29"),
                             ConnectorContext(policy=self.config.policy))
        self.assertEqual(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "P_POLICY_DENIED")
        self.assertEqual(result.request_count, 2)
        self.assertFalse(result.documents)

    def test_s33_follows_verified_campus_alias_after_certificate_failure(self):
        primary = "https://www.lab.new-campus.edu.cn/faculty/qiao"
        alternate = f"{self.portal}/faculty/qiao"
        calls = []

        def transport(request):
            calls.append(request.url)
            if request.url == primary:
                raise ssl.SSLCertVerificationError(1, "certificate not trusted")
            self.assertFalse(request.redirect_allowed("https://other-campus.edu.cn/faculty/qiao"))
            return self.html(alternate, "<title>乔宁 - 东川大学</title>")

        connector = InstitutionDirectoryConnector(transport=transport)
        reserve = Mock(return_value=True)
        context = ConnectorContext(config=self.config, policy=self.config.policy, reserve_request=reserve)
        result = connector.search(SearchRequest("乔宁 教师", card_id="Q01", track="academic",
            entity={"canonical_name": "乔宁", "primary_unit": self.university,
                    "attrs": {"profile_url": primary}}), context)
        self.assertEqual(calls, [primary, alternate])
        self.assertEqual([item.url for item in result.items], [alternate])
        self.assertEqual(result.request_count, 2)
        reserve.assert_called_once_with()

    def test_s33_finds_faculty_directory_when_name_search_misses(self):
        directory, index, next_page, profile = (f"{self.portal}/{path}" for path in ("team", "q", "q/2", "qiao"))
        provider = Mock(name="public_search")
        provider.name = "public_search"
        provider.search.side_effect = [[], [SearchHit("东川大学师资队伍", directory)]]
        pages = {directory: '<title>教师目录-东川大学</title><a href="/a">A</a><a href="/b">B</a><a href="/q">Q</a>',
                 index: '<title>Q-东川大学</title><a href="/a">A</a><a href="/b">B</a><a href="/c">C</a><a href="/q/2">下页</a>',
                 next_page: '<title>教师名录</title><a href="/qiao">乔宁</a>'}
        connector = InstitutionDirectoryConnector(
            transport=lambda request: self.html(request.url, pages[request.url]), provider=provider)
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        with patch("mca_harness.tools.academic_identity.discovery_pinyin_name", return_value="Ning Qiao"):
            result = connector.search(SearchRequest("乔宁 教师", card_id="Q01", track="academic",
                entity={"canonical_name": "乔宁", "primary_unit": self.university}), context)
        self.assertEqual([item.url for item in result.items], [profile])
        self.assertEqual(provider.search.call_count, 2)

    def test_s33_keeps_exact_project_leader_and_can_follow_public_menu(self):
        homepage = f"{self.portal}/home"
        projects = f"{self.portal}/projects"
        provider = _Search([SearchHit("东川大学科研首页", homepage)])
        pages = {homepage: '<title>东川大学</title><a href="/projects">科研项目</a>',
                 projects: ('<title>科研项目</title><table><tr><th>项目负责人</th><th>项目名称</th></tr>'
                            '<tr><td>乔宁宁</td><td>无关项目</td></tr><tr><td>乔宁</td><td>材料验证</td></tr></table>')}
        connector = InstitutionDirectoryConnector(
            transport=lambda request: self.html(request.url, pages[request.url]), provider=provider)
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        req = SearchRequest("乔宁 项目", card_id="Q05", track="academic",
                            entity={"canonical_name": "乔宁", "primary_unit": self.university})
        result = connector.search(req, context)
        self.assertEqual([item.url for item in result.items], [projects])
        self.assertEqual(result.request_count, 3)
        pages[projects] = pages[projects].replace("<td>乔宁</td>", "<td>乔宁宁</td>")
        self.assertEqual(connector.search(req, context).status, ObsStatus.EMPTY)

    def test_s08_reads_only_an_equipment_record_from_its_own_search_observation(self):
        entity, opportunity = self.add_entity(track=Track.ACADEMIC, name="乔宁", unit=self.university)
        catalog, detail = f"{self.portal}/platform", f"{self.portal}/instruments/xrd.html"
        provider = _Search([SearchHit("东川大学大型仪器共享平台", catalog)])
        pages = {catalog: ("<title>东川大学大型仪器共享平台</title>"
                           '<a href="/instruments/xrd.html">X射线衍射仪</a>'
                           '<a href="https://unrelated.edu.cn/equipment/1">X射线衍射仪</a>'),
                 detail: "<title>X射线衍射仪</title><h1>X射线衍射仪</h1><p>规格型号：D8</p><p>仪器编号：D888</p>"}
        def transport(request):
            return self.html(request.url, pages[request.url])

        connector = SharedInstrumentConnector(transport=transport, provider=provider)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger,
                                {"shared_instrument": connector,
                                 "reader": DocumentReaderConnector(policy=self.config.policy, transport=transport)})
        self.addCleanup(registry.close)
        run_id, opp_id = self.run.run_id, opportunity.opportunity_id
        search = QueryTask("QT-SEARCH", run_id, opp_id, "Q03", "查共享仪器", "search_records", ("S08",),
                           {"query": "东川大学 X射线衍射仪"}, idempotency_key="search-instruments")
        found = registry.execute(search, opportunity, entity, now=NOW)
        self.assertEqual([item.url for item in found.observation.items], [detail])
        self.ledger.record_observation(found.observation)
        read = QueryTask("QT-READ", run_id, opp_id, "READ", "回读设备详情", "read_document", ("S08",),
                         {"url": detail, "source_id": "S08"}, idempotency_key="read-instrument")
        document, = registry.execute(read, opportunity, entity, now=NOW).documents
        self.assertEqual(document.identifiers["facility_model"], "D8")
        self.assertEqual(document.identifiers["catalog_institution"], self.university)
        self.assertEqual(document.identifiers["facility_scope"], "shared_inventory")
        self.assertIsNone(document.publish_date)
        unrelated_entity, unrelated = self.add_entity(track=Track.ACADEMIC, name="何青", unit="另一所大学")
        forged = QueryTask("QT-FORGED", run_id, unrelated.opportunity_id, "READ", "回读设备详情", "read_document", ("S08",),
                           {"url": detail, "source_id": "S08", "inventory_scope": {"catalog_url": catalog}},
                           idempotency_key="unrelated-instrument")
        blocked = registry.execute(forged, unrelated, unrelated_entity, now=NOW)
        self.assertEqual(blocked.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(blocked.documents, ())

    def test_s08_uses_public_catalog_search_and_ignores_categories(self):
        catalog, detail = f"{self.portal}/platform", f"{self.portal}/equipment/37"
        provider = _Search([SearchHit("东川大学大型仪器共享平台", catalog)])
        calls = []

        def transport(request):
            calls.append(request.url)
            if request.url == catalog:
                content = ('<a href="?group=37">力学与航空航天学院(14)</a>'
                           '<a href="/groups/test">力学中心</a>'
                           '<form action="/open-search" method="get">'
                           '<input name="term" placeholder="搜索仪器"></form>')
            else:
                content = '<a href="/equipment/37">微纳力学测试系统</a>'
            return self.html(request.url, f"<title>东川大学大型仪器共享平台</title>{content}")

        connector = SharedInstrumentConnector(transport=transport, provider=provider)
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        result = connector.search(SearchRequest("力学", card_id="Q04", track="academic",
            entity={"primary_unit": self.university}), context)
        self.assertEqual([item.url for item in result.items], [detail])
        self.assertIn("/open-search?term=", calls[1])

    def test_s08_uses_a_catalog_handler_declared_by_the_public_page(self):
        catalog = f"{self.portal}/instruments/category/equipment"
        handler = f"{self.portal}/instruments/AJAX/Index/Equipment/getEquipments/0"
        detail = f"{self.portal}/instruments/ajax/Index/equipment/view/37"
        provider = _Search([SearchHit("东川大学大型仪器共享平台", catalog)])

        def transport(request):
            if request.url == catalog:
                page = ("<title>东川大学大型仪器共享平台</title>"
                        "<script>const path = 'AJAX/Index/Equipment/getEquipments/' + offset;</script>")
            else:
                self.assertEqual((request.url, request.method), (handler, "POST"))
                self.assertEqual(request.headers["Referer"], catalog)
                page = '<a href="gini-ajax:ajax/Index/equipment/view/37">X射线衍射仪</a>'
            return self.html(request.url, page)

        connector = SharedInstrumentConnector(transport=transport, provider=provider)
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        result = connector.search(SearchRequest("X射线衍射仪", card_id="Q04", track="academic",
            entity={"primary_unit": self.university}), context)
        self.assertEqual([item.url for item in result.items], [detail])
        self.assertEqual(result.items[0].identifiers["portal_adapter"], "genee_ajax")

    @staticmethod
    def html(url, body):
        return HttpResponse(200, f"<html>{body}</html>".encode("utf-8"),
                            headers={"content-type": "text/html; charset=utf-8"}, url=url)
