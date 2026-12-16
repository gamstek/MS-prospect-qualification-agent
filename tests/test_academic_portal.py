from __future__ import annotations

import ssl
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit

from mca_harness import util
from mca_harness.domain import (
    Dimension, Gap, ObservationItem, ObsStatus, QueryTask, RC, TaskStatus, ToolObservation, Track,
)
from mca_harness.errors import PolicyDenied
from mca_harness.runtime.q_coverage import coverage_blocker, coverage_cards
from mca_harness.runtime.runner import ResearchRunner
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

    def test_team_retry_recovers_a_named_profile_after_empty_directory(self):
        entity, opportunity = self.add_entity(
            name="乔宁", unit=self.university, attrs={"main_direction": "多孔材料"},
        )
        first = QueryTask("QT-FIRST", self.run.run_id, opportunity.opportunity_id, "Q01",
                          "核主页", "search_records", ("S33",), {"query": "乔宁 教师"})
        self.ledger.add_task(first)
        self.ledger.record_observation(ToolObservation(
            "OBS-FIRST", self.run.run_id, opportunity.opportunity_id, first.task_id,
            first.tool, status=ObsStatus.EMPTY, request_count=2,
        ))
        profile = f"{self.portal}/team/qiao"
        same_name = "https://medical-campus.edu.cn/profile/another"
        provider = Mock()
        provider.name = "test_public_search"
        provider.search.return_value = [
            SearchHit("乔宁-东川大学医学院", same_name),
            SearchHit("乔宁课题组-东川大学", profile),
        ]

        def transport(request):
            self.assertEqual(request.url, profile)
            return self.html(profile, "<title>乔宁课题组-东川大学</title><p>研究多孔材料。</p>")

        connector = InstitutionDirectoryConnector(provider=provider, transport=transport)
        registry = ToolRegistry(
            self.config, self.config.policy, self.ledger, {"directory": connector},
        )
        self.addCleanup(registry.close)
        retry = QueryTask(
            "QT-TEAM", self.run.run_id, opportunity.opportunity_id, "Q01", "核团队",
            "search_records", ("S33",), {
                "query": "乔宁 课题组",
                "academic_discovery": {"kind": "team_profile", "identifier": self.university,
                                       "origin_task_id": first.task_id},
                "filters": {"verified_profile_recovery_host": "medical-campus.edu.cn"},
            }, idempotency_key="same-campus-team",
        )
        self.ledger.record_observation(ToolObservation(
            "OBS-INSTITUTE", self.run.run_id, opportunity.opportunity_id,
            "QT-INDEX", "search_papers",
            actual_params={"filters": {"institution": self.university},
                           "discovery_routes": {"S03": {"institution_resolution": {
                               "state": "resolved", "homepage_host": "new-campus.edu.cn",
                           }}}},
        ))
        result = registry.execute(retry, opportunity, entity, now=NOW)
        self.assertEqual([item.url for item in result.observation.items], [profile])
        provider.search.assert_called_once_with(
            '"乔宁" "东川大学" 多孔材料 课题组', count=12, domain="new-campus.edu.cn",
        )
        self.assertEqual(result.observation.request_count, 2)

    def test_team_retry_accepts_an_explicit_leader_on_the_confirmed_campus(self) -> None:
        team_url = f"{self.portal}/team"
        home_url = "https://www.new-campus.edu.cn/"
        pages = {
            team_url: "<title>多孔材料课题组</title><p>课题组负责人：乔宁</p>",
            home_url: "<title>东川大学</title>",
        }
        provider = _Search([SearchHit("多孔材料课题组", team_url)])
        connector = InstitutionDirectoryConnector(
            transport=lambda request: self.html(request.url, pages[request.url]),
            provider=provider,
        )
        context = ConnectorContext(config=self.config, policy=self.config.policy)
        request = SearchRequest(
            '"乔宁" "东川大学" 多孔材料 课题组', card_id="Q01", track="academic",
            entity={"canonical_name": "乔宁", "primary_unit": self.university},
            filters={
                "academic_team_recovery": True,
                "verified_profile_recovery_host": "new-campus.edu.cn",
            },
        )
        result = connector.search(request, context)
        self.assertEqual([item.url for item in result.items], [team_url])
        pages[team_url] = pages[team_url].replace("乔宁", "乔宁宁")
        self.assertFalse(connector.search(request, context).items)

    def test_runner_prefers_indexed_campus_to_an_affiliate_directory(self):
        entity, opportunity = self.add_entity(name="乔宁", unit=self.university)
        affiliate = ObservationItem(
            "I-AFFILIATE", "东川大学医学院师资队伍", "https://medical-campus.edu.cn/teachers",
            publisher="东川大学医学院", source_id="S33",
        )
        first = QueryTask("QT-FIRST", self.run.run_id, opportunity.opportunity_id, "Q01",
                          "核主页", "search_records", ("S33",), {"query": "乔宁 教师"})
        self.ledger.add_task(first)
        self.ledger.record_observation(ToolObservation(
            "OBS-FIRST", self.run.run_id, opportunity.opportunity_id, first.task_id,
            first.tool, items=(affiliate,), request_count=2,
        ))
        self.ledger.record_observation(ToolObservation(
            "OBS-INSTITUTE", self.run.run_id, opportunity.opportunity_id,
            "QT-INDEX", "search_papers",
            actual_params={"filters": {"institution": self.university},
                           "discovery_routes": {"S03": {"institution_resolution": {
                               "state": "resolved", "homepage_host": "new-campus.edu.cn",
                           }}}},
        ))
        runner = ResearchRunner(config=self.config, store=self.ledger,
                                registry=SimpleNamespace(offline_only=False), clock=lambda: NOW)
        with patch.object(runner, "_execute_tasks", return_value=[]) as execute:
            runner._run_academic_discovery(self.run, opportunity, entity, 0, now=NOW, errors=[])
        retry, = execute.call_args_list[0].args[0]
        self.assertEqual(retry.sources, ("S33",))
        self.assertEqual(retry.params["academic_discovery"]["kind"], "team_profile")

    def test_open_gap_after_round_limit_reads_same_campus_team_original(self) -> None:
        entity, opportunity = self.add_entity(name="林华", unit=self.university)
        run_id, oid = self.run.run_id, opportunity.opportunity_id
        prior = QueryTask(
            "QT-EMPTY-TEAM", run_id, oid, "Q01", "核主页", "search_records", ("S33",),
            status=TaskStatus.DONE,
        )
        self.ledger.add_task(prior)
        self.ledger.record_observation(ToolObservation(
            "OBS-EMPTY-TEAM", run_id, oid, prior.task_id, prior.tool,
            status=ObsStatus.EMPTY, request_count=1,
        ))
        self.ledger.log_event(run_id, "executing", "upstream_request_started", {
            "request_id": prior.task_id, "resource": "external", "origin": "fixture.example",
        }, opportunity_id=oid, task_id=prior.task_id, now=NOW)
        # This fixture isolates campus recovery after the other applicable first probes.
        for card in coverage_cards(self.config, Track.ACADEMIC):
            if card.card_id == "Q01" or coverage_blocker(card, entity, opportunity, self.config):
                continue
            checked = QueryTask(f"QT-CHECKED-{card.card_id}", run_id, oid, card.card_id,
                                card.task, "search_records", status=TaskStatus.DONE,
                                idempotency_key=f"checked-{card.card_id}")
            self.ledger.add_task(checked)
            self.ledger.record_observation(ToolObservation(
                f"OBS-{checked.task_id}", run_id, oid, checked.task_id, checked.tool,
                status=ObsStatus.EMPTY, request_count=1,
            ))
            self.ledger.log_event(run_id, "executing", "upstream_request_started", {
                "request_id": checked.task_id, "resource": "external", "origin": "fixture.example",
            }, opportunity_id=oid, task_id=checked.task_id, now=NOW)
        self.ledger.record_observation(ToolObservation(
            "OBS-RESOLUTION", run_id, oid, "QT-INDEX", "search_papers",
            actual_params={"filters": {"institution": self.university},
                           "discovery_routes": {"S03": {"institution_resolution": {
                               "state": "resolved", "homepage_host": "new-campus.edu.cn",
                           }}}},
        ))
        self.ledger.record_observation(ToolObservation(
            "OBS-LIMIT", run_id, oid, "QT-FUND", "search_records", request_count=0,
            status=ObsStatus.BLOCKED, stop_reason="SEARCH_QUOTA_EXHAUSTED",
            per_source={"S29": {"status": "blocked"}},
        ))
        self.run.tool_capability_snapshot["runtime"] = {"sources": {
            "S29": {"provider": "bocha"}, "S33": {"provider": "bocha"},
        }}
        self.ledger.save_gaps([Gap(
            "G-TEAM", run_id, oid, "G_ACADEMIC_ASSOCIATION", "补团队和实验执行原件",
            Dimension.DIRECTION, suggested_cards=("Q01", "Q03"),
        )])
        home = "https://www.new-campus.edu.cn/"
        original = f"{home}teams/lin"
        quote = (
            "东川大学材料学院林华、白洋团队以掺杂陶瓷薄膜为研究对象，"
            "采用X射线衍射完成了相结构分析。"
        )
        provider = Mock()
        calls = []

        def transport(request):
            calls.append(request.url)
            path = urlsplit(request.url).path
            if path == "/search":
                self.assertEqual(parse_qs(urlsplit(request.url).query), {"q": ["林华"]})
                return self.html(request.url, (
                    "<title>东川大学站内搜索</title>"
                    '<a href="https://other-campus.edu.cn/faculty/lin">林华</a>'
                ))
            return self.html(request.url, {
                home: (
                    '<title>东川大学</title><form action="/search">'
                    '<input type="search" name="q" placeholder="站内搜索"></form>'
                    '<a href="/schools">院系设置</a>'
                ),
                f"{home}schools": (
                    '<title>东川大学院系设置</title><a href="/teams/lin">林华课题组</a>'
                ),
                original: (
                    '<title>林华课题组 - 东川大学</title>'
                    '<meta property="article:published_time" content="2026-05-12">'
                    f'<main><p>{quote}</p><p>东川大学材料学院</p></main>'
                ),
            }[request.url])

        directory = InstitutionDirectoryConnector(provider=provider, transport=transport)
        reader = DocumentReaderConnector(policy=self.config.policy, transport=transport)
        registry = ToolRegistry(self.config, self.config.policy, self.ledger,
                                {"directory": directory, "read_document": reader})
        self.addCleanup(registry.close)
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=registry,
                                max_rounds=1, clock=lambda: NOW)
        rounds, reason = runner._continue_gap_routes(
            self.run, opportunity, entity, 1, RC.S_MAX_ROUNDS, [],
        )
        self.assertEqual((rounds, reason), (1, RC.S_NO_VIABLE_EVIDENCE_ROUTE))
        self.assertEqual([urlsplit(url).path for url in calls],
                         ["/", "/search", "/schools", "/teams/lin"])
        provider.search.assert_not_called()
        claims = self.ledger.list_claims(oid, run_id, status="accepted")
        claim, = [claim for claim in claims if claim.judgment_key == "INT-PARTIAL"]
        self.assertEqual(claim.validated_anchor, 2)
        self.assertEqual(claim.quote, util.nfkc(quote))
        score, _, _ = self.evaluate(entity, opportunity)
        self.assertGreater(score.coverage, 0)
        team, = [t for t in self.ledger.list_tasks(oid, run_id)
                 if (t.params.get("academic_discovery") or {}).get("kind") == "team_campus"]
        team.params["academic_discovery"]["identifier"] = "other-campus.edu.cn"
        with self.assertRaises(PolicyDenied):
            registry._plan_search(team, opportunity, entity)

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
