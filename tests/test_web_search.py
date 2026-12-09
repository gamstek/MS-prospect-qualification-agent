"""Offline tests for the controlled Bocha web-search adapter."""

from __future__ import annotations

import json
import os
import unittest
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from types import SimpleNamespace

from mca_harness import app, domain, util
from mca_harness.evidence.verifier import VerifyContext, verify_claim
from mca_harness.reporting.comprehensive import _rejected_rows
from mca_harness.tools import build_registry
from mca_harness.tools.base import ConnectorContext, ReadRequest, SearchRequest, dedupe_items
from mca_harness.tools.connectors.base import HttpResponse
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.cninfo import CninfoConnector
from mca_harness.tools.connectors.institution_directory import InstitutionDirectoryConnector
from mca_harness.tools.connectors.procurement import (
    ChengezhaoProcurementConnector, ProcurementPublisherConnector, notice_anchor,
)
from mca_harness.tools.reader import DocumentReader
from mca_harness.tools.securities_identity import securities_discovery_candidate, verified_securities_alias
from mca_harness.tools.web_search import (
    BochaSearchProvider,
    SearchAuthError,
    SearchQuotaExhaustedError,
    SearchUnavailableError,
    make_provider,
)


class _FakeTransport:
    def __init__(self, response: HttpResponse) -> None:
        self.response = response
        self.calls = []

    def __call__(self, request):
        self.calls.append(request)
        return self.response


class OfficialGrantRouteTests(unittest.TestCase):
    def setUp(self):
        self.config = app.load_rules()
        self.request = SearchRequest(query='"22322203" 立项', sources=("S29",), track="academic", card_id="Q05",
                                     filters={"verified_grant_reference": "22322203",
                                              "verified_grant_publisher": "nsfc.gov.cn"})

    def search(self, outcomes, reserve):
        from mca_harness.tools.web_search import SearchHit

        calls = []
        reservations = []
        pending = iter(outcomes)

        class Provider:
            name = "bocha-stub"

            def search(self, query, *, count, domain):
                calls.append((query, domain))
                urls = next(pending)
                if isinstance(urls, Exception):
                    raise urls
                return [SearchHit("资助清单", url, "项目编号：22322203") for url in urls]

        def reserve_request():
            reservations.append(True)
            return reserve

        ctx = ConnectorContext(config=self.config, policy=self.config.policy, reserve_request=reserve_request)
        return BochaSearchConnector(provider=Provider()).search(self.request, ctx), calls, reservations

    def test_official_exact_match_avoids_extra_request(self):
        result, calls, reservations = self.search([["https://nsfc.gov.cn/notice"]], True)
        self.assertEqual(calls, [(self.request.query, "nsfc.gov.cn")])
        self.assertFalse(reservations)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(result.items[0].identifiers["grant_publisher_route"], "nsfc.gov.cn")

    def test_only_official_miss_may_fall_back_within_budget(self):
        outside = "https://www.pku.edu.cn/award"
        result, calls, reservations = self.search([[outside], [outside]], True)
        self.assertEqual([domain for _, domain in calls], ["nsfc.gov.cn", ""])
        self.assertEqual(len(reservations), 1)
        self.assertEqual(result.request_count, 2)
        self.assertEqual([item.url for item in result.items], [outside])
        audit = result.request["discovery_routes"]["S29"]["grant_attempts"]
        self.assertEqual([leg["status"] for leg in audit], ["empty", "ok"])
        stopped, calls, _ = self.search([[]], False)
        self.assertEqual(stopped.request_count, 1)
        self.assertEqual(stopped.stop_reason, "P_BUDGET_EXHAUSTED")
        self.assertEqual(len(calls), 1)

    def test_quota_and_provider_errors_do_not_repeat_same_provider(self):
        for failure in (SearchQuotaExhaustedError("额度不足", status=403),
                        SearchUnavailableError("搜索服务暂不可用")):
            with self.subTest(failure=failure):
                result, calls, reservations = self.search([failure], True)
                self.assertEqual(result.request_count, 1)
                self.assertEqual(len(calls), 1)
                self.assertFalse(reservations)
                self.assertFalse(result.retry_allowed)


class AcademicProcurementDiscoveryTests(unittest.TestCase):
    def test_q14_keeps_equipment_and_finds_an_institution_notice_without_a_scholar(self):
        config = app.load_rules()
        buyer = "中国科学院上海硅酸盐研究所"
        scholar = "示例研究员"
        equipment = "高精度激光加热基座晶体生长炉"
        url = "https://www.ccgp.gov.cn/cggg/zygg/gkzb/202612/t20261202_123456.htm"
        transport = _FakeTransport(_response({"data": {"webPages": {"value": [
            {"name": f"{buyer}{equipment}公开招标公告", "url": url},
            {"name": f"另一研究所{equipment}采购公告", "url": "https://www.ccgp.gov.cn/other.htm"},
            {"name": f"{buyer}{equipment}采购公告", "url": "https://mirror.example.com/copy.htm"},
            {"name": f"{buyer}研究团队", "url": "https://www.ccgp.gov.cn/team.htm"},
        ]}}}))
        entity = domain.Entity("E-PROC", "R-PROC", domain.Track.ACADEMIC, scholar, primary_unit=buyer)
        opportunity = domain.Opportunity("O-PROC", "R-PROC", "E-PROC", domain.Track.ACADEMIC, buyer, "晶体研究")
        for proposed_sources, source_id, stage in (
            (("S09",), "S09", "采购意向"),
            (("S10",), "S10", "招标公告"),
            (("S34", "S35", "S37"), "S29", "招标公告"),
        ):
            with self.subTest(sources=proposed_sources), patch.dict(os.environ, {"BOCHA_API_KEY": "fixture-key"}):
                registry = build_registry(config, config.policy, None, transport=transport)
                task = domain.QueryTask(
                    f"T-{source_id}", "R-PROC", "O-PROC", "Q14", "单位采购", "search_records",
                    sources=proposed_sources, params={"query": f"“{scholar}” “{buyer}” {equipment} 采购意向 公告"},
                    idempotency_key=source_id,
                )
                result = registry.execute(task, opportunity, entity)
                observation = result.observation
                self.assertEqual(observation.status, domain.ObsStatus.OK)
                self.assertEqual(observation.request_count, 1)
                self.assertEqual([item.url for item in observation.items], [url])
                self.assertFalse(result.documents)
                item = observation.items[0]
                self.assertEqual(item.source_id, source_id)
                self.assertEqual(item.doc_type, domain.DocType.PROCUREMENT_NOTICE)
                self.assertEqual(item.access_level, domain.AccessLevel.METADATA)
                self.assertEqual(item.identifiers["candidate_scope"], "institution_lead")
                query = json.loads(transport.calls[-1].body)["query"]
                self.assertEqual(query, f'"{buyer}" {equipment} {stage}')
                route = observation.actual_params["discovery_routes"][source_id]
                self.assertEqual(route["mode"], "academic_procurement_discovery")
                self.assertEqual(route["query"], query)

    def test_institution_notice_without_reference_cannot_score_the_scholars_willingness(self):
        config = app.load_rules()
        buyer = "示例材料研究所"
        entity = domain.Entity("E-PROC", "R-PROC", domain.Track.ACADEMIC, "示例研究员", primary_unit=buyer)
        opportunity = domain.Opportunity("O-PROC", "R-PROC", "E-PROC", domain.Track.ACADEMIC, buyer, "晶体研究")
        document = domain.DocumentVersion(
            "D-PROC", "R-PROC", "S10", "https://www.ccgp.gov.cn/cggg/zygg/gkzb/202612/example.htm",
            title=f"{buyer}晶体生长炉采购公告", doc_type=domain.DocType.PROCUREMENT_NOTICE,
            publish_date="2026-12-02", access_level=domain.AccessLevel.ARTICLE_TEXT,
            identifiers={"candidate_scope": "institution_lead"},
        )
        quote = (f"采购人：{buyer}\n本单位启动晶体生长炉采购。\n"
                 "项目采购预算为人民币212万元，提交截止时间为2026年12月23日。")
        context = VerifyContext("R-PROC", date(2026, 12, 3), config, None, opportunity, entity,
                                {document.document_id: document}, {document.document_id: quote})
        proposal = domain.ClaimProposal(
            "WIL-FORMAL", domain.Dimension.WILLINGNESS, "本单位启动晶体生长炉采购。", quote, "正文",
            document.document_id, "S10", applicable_unit=buyer, fact_class="willingness.formal_active",
        )
        decision = verify_claim(proposal, context, now="2026-12-03T10:00:00Z")
        self.assertTrue(decision.needs_review)
        self.assertEqual(decision.reason_code, domain.RC.R_REVIEW_REQUIRED)
        self.assertIsNone(decision.claim.validated_anchor)


class ProcurementPublisherTests(unittest.TestCase):
    def test_native_search_keeps_target_original_links_and_prioritizes_results(self):
        transport = _FakeTransport(HttpResponse(200, """
            <a href="display.php?id=10">星海南岭金属电机车招标公告</a>
            <a href="display.php?id=11">星海南岭金属实验室仪器招标公告<span>正在报名</span></a>
            <a href="display.php?id=12">星海南岭金属设备中标候选人公示</a>
            <a href="//other.example/display.php?id=13">星海南岭新材料质检中标公告</a>
            <a href="/display.php?id=14">另一企业质检采购招标公告</a>
        """.encode("utf-8"), url="https://gdzbcg.com.cn/list.php"))
        connector = ProcurementPublisherConnector(transport=transport)
        result = connector.search(SearchRequest(
            query="年度公司背景", card_id="Q14", track="industry", sources=("S34",),
            entity={"canonical_name": "深圳市星海南岭金属股份有限公司"}), ConnectorContext())
        self.assertIs(result.status, domain.ObsStatus.OK)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(parse_qs(urlsplit(transport.calls[0].url).query)["search"],
                         ["星海南岭金属"])
        self.assertEqual([urlsplit(item.url).query for item in result.items],
                         ["id=11", "id=12", "id=10"])
        self.assertEqual(len(dedupe_items(result.items)), 3)
        self.assertEqual(util.url_key(result.items[0].url + "&tracking=ignored"),
                         result.items[0].url)
        self.assertTrue(all(item.publish_date is None for item in result.items))
        self.assertNotIn("正在报名", result.items[0].title)

    def test_anchor_reads_named_buyer_and_reference_from_same_original(self):
        entity = domain.Entity("E-PROC", "R-PROC", domain.Track.INDUSTRY,
                               "深圳市星海南岭金属股份有限公司")
        opportunity = domain.Opportunity("O-PROC", "R-PROC", "E-PROC",
                                         domain.Track.INDUSTRY, entity.canonical_name, "")
        document = SimpleNamespace(
            url="https://gdzbcg.com.cn/display.php?id=12",
            title="星海南岭金属设备中标候选人公示_广东招标采购网",
            doc_type=domain.DocType.PROCUREMENT_NOTICE, publish_date="2026-10-10")
        text = ("星海南岭金属设备(项目编号:示例(招)字2026106号)的评标工作结束。"
                "\n异议受理部门(招标人):广东星海南岭工程技术有限公司")
        anchor = notice_anchor(document, text, entity=entity, opportunity=opportunity)
        self.assertEqual((anchor.buyer, anchor.project_ref),
                         ("广东星海南岭工程技术有限公司", "示例(招)字2026106号"))
        self.assertIsNone(notice_anchor(document, text + "\n项目编号:另有编号202699号",
                                        entity=entity, opportunity=opportunity))

    def test_public_index_follows_same_package_and_only_returns_original_metadata(self):
        post = "https://www.chengezhao.com/cms/post/1/a/"
        original_title = "星海南岭实验室平台升级项目招标公告"
        records = [
            {"permalink": post + "100001/", "title": original_title},
            {"permalink": post + "100002/", "title": "星海南岭实验室平台升级项目中标公告",
             "body": "private original document text"},
            {"permalink": post + "100003/", "title": "星海南岭实验室一期项目中标公告"},
            {"permalink": post + "100004/", "title": "另一企业实验室平台升级中标公告"},
            {"permalink": "//other.example/cms/post/1/a/100005/",
             "title": "星海南岭实验室平台升级项目中标公告"},
        ]
        transport = _FakeTransport(HttpResponse(200, json.dumps(records).encode()))
        connector = ChengezhaoProcurementConnector(transport=transport)
        request = SearchRequest(query="2026117", track="industry", card_id="Q15", sources=("S35",),
                                entity={"canonical_name": "深圳市星海南岭股份有限公司"},
                                opportunity={"buyer": "深圳市星海南岭股份有限公司", "project_ref": "2026117"},
                                filters={"procurement_notice_title": original_title})
        response = connector.search(request, ConnectorContext())
        self.assertEqual(response.request_count, 1)
        self.assertEqual([item.url for item in response.items], [post + "100002/", post + "100001/"])
        self.assertEqual(response.documents, [])
        self.assertEqual(transport.calls[0].method, "GET")


def _response(payload: dict, status: int = 200) -> HttpResponse:
    return HttpResponse(status=status, body=json.dumps(payload).encode("utf-8"))


class BochaSearchTests(unittest.TestCase):
    def test_parses_web_pages_and_sends_bearer(self):
        transport = _FakeTransport(_response({
            "code": 0,
            "data": {"webPages": {"value": [{
                "name": "湖南省科技厅拟立项公示",
                "url": "https://kjt.hunan.gov.cn/example.html",
                "summary": "项目编号 2025JK2013",
                "datePublished": "2026-01-01",
                "siteName": "湖南省科学技术厅",
            }]}},
        }))
        provider = BochaSearchProvider(api_key="test-key", transport=transport)
        hits = provider.search("湖南 科技厅 立项", count=5)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].title, "湖南省科技厅拟立项公示")
        self.assertEqual(hits[0].url, "https://kjt.hunan.gov.cn/example.html")
        self.assertEqual(hits[0].published_at, "2026-01-01")
        self.assertEqual(hits[0].provider, "bocha")
        request = transport.calls[0]
        self.assertIn("api.bocha.cn", request.url)
        self.assertEqual(request.method, "POST")
        self.assertIn("Bearer test-key", request.headers.get("Authorization", ""))
        body = json.loads(request.body.decode("utf-8"))
        self.assertEqual(body["query"], "湖南 科技厅 立项")
        self.assertEqual(body["count"], 5)
        self.assertTrue(body["summary"])

    def test_missing_key_is_auth_error(self):
        provider = BochaSearchProvider(api_key="", transport=_FakeTransport(_response({})))
        with self.assertRaises(SearchAuthError):
            provider.search("x")

    def test_401_is_auth_error(self):
        transport = _FakeTransport(_response({"error": "bad key"}, status=401))
        provider = BochaSearchProvider(api_key="bad", transport=transport)
        with self.assertRaises(SearchAuthError):
            provider.search("x")

    def test_403_with_bocha_quota_message_has_a_distinct_safe_error(self):
        transport = _FakeTransport(_response({
            "code": "403",
            "message": "You do not have enough money or package quota",
            "extra": "fixture-confidential-data",
        }, status=403))
        provider = BochaSearchProvider(api_key="fixture-key", transport=transport)
        with self.assertRaises(SearchQuotaExhaustedError) as error:
            provider.search("x")
        self.assertEqual(error.exception.status, 403)
        self.assertIn("账户余额或套餐额度不足", str(error.exception))
        self.assertNotIn("fixture-confidential-data", str(error.exception))

    def test_other_403_keeps_auth_category_without_returning_response_body(self):
        transport = _FakeTransport(_response({"message": "fixture-confidential-data"}, status=403))
        provider = BochaSearchProvider(api_key="fixture-key", transport=transport)
        with self.assertRaises(SearchAuthError) as error:
            provider.search("x")
        self.assertNotIn("fixture-confidential-data", str(error.exception))

    def test_429_is_rate_limit(self):
        from mca_harness.tools.web_search import SearchRateLimitError
        transport = _FakeTransport(_response({"error": "rate"}, status=429))
        provider = BochaSearchProvider(api_key="k", transport=transport)
        with self.assertRaises(SearchRateLimitError):
            provider.search("x")

    def test_malformed_response_is_unavailable(self):
        transport = _FakeTransport(_response({"unexpected": True}))
        provider = BochaSearchProvider(api_key="k", transport=transport)
        with self.assertRaises(SearchUnavailableError):
            provider.search("x")


class ProviderFactoryTests(unittest.TestCase):
    def test_factory_and_unknown(self):
        self.assertIsInstance(make_provider("bocha", api_key="k"), BochaSearchProvider)
        with self.assertRaises(ValueError):
            make_provider("nope", api_key="k")

    def test_application_uses_bocha_and_zhipu_probe_needs_its_search_key(self):
        transport = _FakeTransport(_response({"search_result": [
            {"title": "研究对象项目公示", "link": "https://www.nsfc.gov.cn/record"},
            {"title": "研究对象项目公示", "link": "https://nsfc.gov.cn.example.org/copy"},
        ]}))
        environment = {"MCA_LLM_BASE_URL": "https://open.bigmodel.cn/api/paas/v4",
                       "MCA_LLM_API_KEY": "test"}
        with patch.dict(os.environ, environment, clear=True):
            self.assertEqual(make_provider("auto", transport=transport).name, "bocha")
            self.assertFalse(make_provider("zhipu", transport=transport).api_key)
            cfg = app.load_rules()
            registry = build_registry(cfg, cfg.policy, None, transport=transport)
            capabilities = registry.capability_snapshot()
            snapshot = json.loads(json.dumps(capabilities))["sources"]
        self.assertEqual(snapshot["S05"]["connector"], "web_discovery")
        self.assertEqual(snapshot["S05"]["scope_domain"], "nsfc.gov.cn")
        self.assertEqual(snapshot["S01"]["connector"], "web_discovery")
        self.assertEqual(snapshot["S01"]["scope_domain"], "orcid.org")
        self.assertEqual(snapshot["S19"]["connector"], "web_discovery")
        self.assertNotIn("S06", snapshot)
        self.assertEqual(snapshot["S29"]["provider"], "bocha")
        self.assertFalse(snapshot["S29"]["credential_configured"])
        with patch.dict(os.environ, {"MCA_GLM_WEB_API_KEY": "probe"}, clear=True):
            provider = make_provider("zhipu", transport=transport)
        connector = BochaSearchConnector(source_ids=("S05",), provider=provider,
                                         scopes={"S05": "nsfc.gov.cn"})
        result = connector.search(SearchRequest(
            query="研究对象 项目 " + "材料" * 50, sources=("S05",),
            entity={"canonical_name": "研究对象"}), ConnectorContext())
        self.assertEqual([item.url for item in result.items], ["https://www.nsfc.gov.cn/record"])
        payload = json.loads(transport.calls[0].body)
        self.assertEqual(len(payload["search_query"]), 70)
        self.assertEqual(payload["search_domain_filter"], "nsfc.gov.cn")
        self.assertFalse(transport.calls[0].redirect_allowed("https://other.example.org/"))
        with patch.dict(os.environ, {**environment, "MCA_LLM_BASE_URL": "https://example.org/v1"}, clear=True):
            self.assertFalse(make_provider("zhipu", transport=transport).api_key)


class SecuritiesAliasDiscoveryTests(unittest.TestCase):
    company = "江苏星辰材料科技股份有限公司"
    entity = {"canonical_name": company, "attrs": {"stock_code": "688123.SH"}}
    proof_url = "https://static.cninfo.com.cn/finalpage/2026-04-22/123456.PDF"
    original_url = "https://static.cninfo.com.cn/finalpage/2026-08-27/223456.PDF"
    media_url = "https://news.example.org/article/1"

    def observation(self, *, url=None, code="688123", publisher="星辰材料", source="S11"):
        item = domain.ObservationItem("I1", "年度报告", url=url or self.proof_url,
                                      publisher=publisher, source_id=source,
                                      identifiers={"provider": "cninfo", "stock_code": code})
        return domain.ToolObservation("OBS", "RUN", "OPP", "TASK", "search_records", items=(item,))

    def test_alias_requires_unambiguous_same_ticker_official_metadata(self):
        result = verified_securities_alias(self.entity, [self.observation()])
        self.assertEqual((result.short_name, result.stock_code, result.proof_url),
                         ("星辰材料", "688123", self.proof_url))
        for observation in (self.observation(code="688124"), self.observation(source="S29"),
                            self.observation(url=self.proof_url.replace(".cn/", ".cn.example.org/")),
                            self.observation(publisher="其他材料")):
            self.assertIsNone(verified_securities_alias(self.entity, [observation]))
        self.assertIsNone(verified_securities_alias(
            self.entity, [self.observation(), self.observation(publisher="辰材料")]))

    def test_alias_never_converts_media_or_conflicting_issuer_to_evidence(self):
        alias = verified_securities_alias(self.entity, [self.observation()])
        self.assertEqual(securities_discovery_candidate(
            alias, self.original_url, "星辰材料：调研活动记录", "证券代码：688123").kind, "official_original")
        self.assertEqual(securities_discovery_candidate(
            alias, self.original_url, "星辰材料：调研活动记录").kind, "navigation_only")
        media = securities_discovery_candidate(alias, self.media_url, "星辰材料:送样检测及优化 | 示例媒体")
        self.assertEqual(media.kind, "navigation_only")
        self.assertIn("星辰材料 688123 送样检测及优化", media.official_query)
        self.assertIsNone(securities_discovery_candidate(
            alias, self.original_url, "星辰材料：调研活动记录", "证券代码：688124"))
        self.assertIsNone(securities_discovery_candidate(alias, self.original_url, "新星辰材料：调研活动记录"))
        self.assertIsNone(securities_discovery_candidate(alias, self.original_url, "星辰材料(688124)：记录"))
        fake_url = self.original_url.replace(".cn/", ".cn.example.org/")
        self.assertEqual(securities_discovery_candidate(alias, fake_url, "星辰材料：调研活动记录").kind,
                         "navigation_only")

    def test_connector_adds_official_alias_candidate_without_request_or_scope_escalation(self):
        transport = _FakeTransport(_response({"data": {"webPages": {"value": [
            {"name": "星辰材料：送样检测及优化", "url": self.media_url},
            {"name": "星辰材料：调研活动记录", "url": self.original_url, "summary": "证券代码：688123"},
        ]}}}))
        store = SimpleNamespace(list_observations=lambda run, opp: [self.observation()])
        ctx = ConnectorContext(store=store, run_id="RUN")
        connector = BochaSearchConnector(provider=BochaSearchProvider(api_key="test", transport=transport))
        scope = {"opportunity_id": "OPP", "opportunity_type": "research_task",
                 "execution_unit": self.company, "buyer": self.company}
        request = SearchRequest(query=f"{self.company} 样品检测", track="industry", sources=("S29",),
                                card_id="Q26", entity=self.entity, opportunity=scope)
        result = connector.search(request, ctx)
        self.assertEqual((len(transport.calls), result.request_count), (1, 1))
        self.assertEqual([item.url for item in result.items], [self.original_url])
        self.assertEqual(result.items[0].identifiers["discovery_route"], "verified_securities_alias")
        self.assertEqual(result.items[0].access_level, domain.AccessLevel.METADATA)
        self.assertNotIn("candidate_scope", result.items[0].identifiers)
        self.assertEqual(result.request["relevance_rejected"][0]["reason"], "issuer_alias_navigation_only")
        self.assertIn("688123", json.loads(transport.calls[0].body)["query"])

        scope.update(opportunity_type="site_research", parent_opportunity_id="PARENT")
        child = connector.search(request, ctx)
        self.assertEqual(child.status, domain.ObsStatus.EMPTY)
        self.assertTrue(all(row["reason"] == "target_name_missing"
                            for row in child.request["relevance_rejected"]))


class CninfoSearchTests(unittest.TestCase):
    def test_interim_report_query_is_not_rewritten_to_last_years_annual_report(self):
        record = {"secCode": "688123", "announcementTitle": "2026年半年度报告",
                  "adjunctUrl": "finalpage/2026-08-27/123456.PDF"}
        transport = _FakeTransport(_response({"totalAnnouncement": 1, "announcements": [record]}))
        result = CninfoConnector(transport=transport).search(SearchRequest(
            query="星辰材料 半年度报告", sources=("S41",),
            entity={"canonical_name": "星辰材料股份有限公司", "attrs": {"stock_code": "688123"}}),
            ConnectorContext(now="2026-11-28T00:00:00Z"))
        payload = parse_qs(transport.calls[0].body.decode())
        self.assertEqual(payload["searchkey"], ["星辰材料 半年度报告"])
        self.assertNotIn("category", payload)
        self.assertEqual([item.title for item in result.items], ["2026年半年度报告"])

    def test_annual_report_uses_stock_code_and_keeps_only_issuer_full_report(self):
        records = [
            {"secCode": "000060", "announcementTitle": "2025年年度报告",
             "adjunctUrl": "finalpage/2026-04-22/123456.PDF"},
            {"secCode": "000060", "announcementTitle": "2025年年度报告摘要",
             "adjunctUrl": "finalpage/2026-04-22/123457.PDF"},
            {"secCode": "000061", "announcementTitle": "2025年年度报告",
             "adjunctUrl": "finalpage/2026-04-22/123458.PDF"},
        ]
        transport = _FakeTransport(_response({"totalAnnouncement": 3, "announcements": records}))
        result = CninfoConnector(transport=transport).search(SearchRequest(
            query="中金岭南 2025年年度报告", sources=("S11",),
            entity={"canonical_name": "深圳市中金岭南有色金属股份有限公司",
                    "attrs": {"stock_code": "000060.SZ"}}),
            ConnectorContext(now="2026-11-28T00:00:00Z"))

        query = parse_qs(transport.calls[0].body.decode())["searchkey"]
        self.assertEqual(query, ["000060 2025年年度报告"])
        self.assertEqual([item.identifiers["stock_code"] for item in result.items], ["000060"])
        self.assertEqual([item.url.rsplit("/", 1)[-1] for item in result.items], ["123456.PDF"])

    def test_annual_report_falls_back_to_full_name_and_keeps_code_year_and_cutoff_gates(self):
        calls = []
        charged = []
        records = [
            {"secCode": "688123", "announcementTitle": "2025年年度报告", "adjunctUrl": path}
            for path in ("finalpage/2026-04-22/123456.PDF", "finalpage/2026-11-29/456789.PDF")
        ]
        records.extend([
            {"secCode": "688124", "announcementTitle": "2025年年度报告", "adjunctUrl": "finalpage/2026-04-22/123457.PDF"},
            {"secCode": "688123", "announcementTitle": "2025年年度报告摘要", "adjunctUrl": "finalpage/2026-04-22/123458.PDF"},
            {"secCode": "688123", "announcementTitle": "2024年年度报告", "adjunctUrl": "finalpage/2026-04-22/123459.PDF"},
        ])

        def transport(request):
            calls.append(parse_qs(request.body.decode())["searchkey"][0])
            if len(calls) == 1:
                return _response({"totalAnnouncement": 0, "announcements": None})
            return _response({"totalAnnouncement": len(records), "announcements": records})

        result = CninfoConnector(transport=transport).search(SearchRequest(
            query="星辰材料 年度报告", sources=("S11",),
            entity={"canonical_name": "星辰材料股份有限公司", "attrs": {"stock_code": "688123"}}),
            ConnectorContext(now="2026-11-28T00:00:00Z", reserve_request=lambda: charged.append(1) or True))
        self.assertEqual(calls, ["688123 2025年年度报告", "星辰材料股份有限公司 2025年年度报告"])
        self.assertEqual(charged, [1])
        self.assertEqual(result.request_count, 2)
        self.assertEqual([item.url.rsplit("/", 1)[-1] for item in result.items], ["123456.PDF"])

    def test_annual_report_name_fallback_respects_request_budget(self):
        transport = _FakeTransport(_response({"totalAnnouncement": 0, "announcements": []}))
        result = CninfoConnector(transport=transport).search(SearchRequest(
            query="星辰材料 年度报告", sources=("S11",),
            entity={"canonical_name": "星辰材料股份有限公司", "attrs": {"stock_code": "688123"}}),
            ConnectorContext(now="2026-11-28T00:00:00Z", reserve_request=lambda: False))
        self.assertEqual(result.stop_reason, "P_BUDGET_EXHAUSTED")
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(transport.calls), 1)


class InstitutionDirectoryTests(unittest.TestCase):
    def setUp(self):
        from dataclasses import replace

        config = app.load_rules()
        source = config.sources["S33"]
        legacy = {"directories": [
            {"units": ["北京大学"], "faculty": "https://mech.pku.edu.cn/jzyg/szdw/index.htm",
             "projects": "https://mech.pku.edu.cn/kxyj/projects.htm"},
            {"units": ["太原理工大学"], "projects": "https://www.tyut.edu.cn/aop_component/search",
             "project_index": {"provider": "webber", "owner": "1796696457"}},
        ]}
        config = replace(config, sources={**config.sources, "S33": replace(source, supports=legacy)})
        self.ctx = ConnectorContext(config=config, policy=config.policy)

    def search(self, card, body, *, unit="北京大学"):
        transport = _FakeTransport(HttpResponse(
            status=200, body=body.encode(), headers={"Content-Type": "text/html; charset=utf-8"}))
        connector = InstitutionDirectoryConnector(transport=transport)
        result = connector.search(SearchRequest(
            "张力", track="academic", card_id=card, sources=("S33",),
            entity={"canonical_name": "张力", "primary_unit": unit}), self.ctx)
        return result, transport.calls

    def test_exact_named_official_profile_lead_has_no_directory_publish_date(self):
        result, calls = self.search("Q01", """
            <html><head><meta name="PubDate" content="2026-10-01"></head><body>
            <a href="https://external.example/profile">张力</a>
            <a href="P/other.htm">张力量</a>
            <a href="P/faculty.htm#bio"><span>张</span><span>力</span></a>
            </body></html>""")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.request_count, 1)
        self.assertFalse(calls[0].redirect_allowed("https://external.example/faculty.htm"))
        self.assertEqual(result.items[0].url, "https://mech.pku.edu.cn/jzyg/szdw/P/faculty.htm")
        self.assertEqual(len(result.items), 1)
        self.assertIsNone(result.items[0].publish_date)
        self.assertEqual(result.items[0].identifiers["discovery_route"], "official_faculty_directory")

    def test_faculty_card_heading_binds_one_distinct_link(self):
        from mca_harness.tools.connectors.institution_directory import _FacultyLinks

        parser = _FacultyLinks({"姓名"})
        parser.feed('<li><a href="/faculty/1"><img></a><h3>姓　名</h3><h4>教授</h4>'
                    '<a href="/faculty/1">详情</a></li>'
                    '<li><a href="/faculty/2"></a><h3>姓名</h3><a href="/other/3"></a></li>'
                    '<li><a href="/faculty/4"></a><h3>其他人</h3></li>')
        self.assertEqual([href for href, _ in parser.matches], ["/faculty/1"])

    def test_projects_match_the_named_leader_in_the_same_row(self):
        result, calls = self.search("Q05", """
            <html><head><title>重要科研项目</title></head><body><table>
            <tr><th>项目负责人</th><th>项目名称</th></tr>
            <tr><td>张力量</td><td>其他基金项目</td></tr>
            <tr><td>张力</td><td>目标材料研究项目</td></tr>
            </table></body></html>""")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.request_count, 1)
        self.assertEqual([item.url for item in result.items], [calls[0].url])
        self.assertIn("目标材料研究项目", result.items[0].snippet)
        self.assertNotIn("其他基金项目", result.items[0].snippet)
        self.assertIsNone(result.items[0].publish_date)

    def test_unregistered_institution_does_not_make_a_request(self):
        result, calls = self.search("Q01", "", unit="其他大学")
        self.assertEqual(calls, [])
        self.assertEqual(result.request_count, 0)
        self.assertEqual(result.stop_reason, "DIRECTORY_NOT_CONFIGURED")

    def test_registered_university_project_index_filters_results_and_keeps_dates_unconfirmed(self):
        records = [
            {"title": "林毅主持获批科研项目", "url": "/info/1028/1.htm"},
            {"title": "张<span>力</span>主持获批科研项目", "url": "//elsewhere.edu.cn/info/1028/2.htm"},
            {"title": "张<span>力</span>主持获批科研项目", "url": "/info/1028/3.htm#project",
             "createDate": "2025-09-02 10:00:00"},
            {"title": "张力研究进展", "content": "该校基金项目取得进展", "url": "/info/1029/4.htm",
             "createDate": "2026-08-04 10:00:00"},
        ]
        transport = _FakeTransport(_response({"code": "0000", "data": {"page": {"records": records}}}))
        connector = InstitutionDirectoryConnector(transport=transport)
        result = connector.search(SearchRequest(
            "张力 项目", track="academic", card_id="Q05", sources=("S33",),
            entity={"canonical_name": "张力", "primary_unit": "太原理工大学"}), self.ctx)

        self.assertEqual(result.request_count, 1)
        self.assertEqual(transport.calls[0].method, "POST")
        self.assertEqual(json.loads(transport.calls[0].body)["keyWord"], "张力")
        self.assertFalse(transport.calls[0].redirect_allowed("https://elsewhere.edu.cn/info/1028/2.htm"))
        self.assertEqual([item.url for item in result.items], [
            "https://www.tyut.edu.cn/info/1028/3.htm", "https://www.tyut.edu.cn/info/1029/4.htm"])
        self.assertTrue(all(item.publish_date is None for item in result.items))
        self.assertTrue(all(item.identifiers["discovery_route"] == "official_project_directory"
                            for item in result.items))

    def test_registry_uses_registered_directory_when_model_only_proposes_bocha(self):
        config = self.ctx.config
        registry = build_registry(config, config.policy, None)
        self.addCleanup(registry.close)
        opportunity = SimpleNamespace(track="academic", execution_unit="北京大学")
        entity = SimpleNamespace(canonical_name="张力", primary_unit="北京大学")
        for card_id in ("Q01", "Q05"):
            task = domain.QueryTask(
                "QT-DIRECTORY", "R-DIRECTORY", "O-DIRECTORY", card_id, "定位原件",
                "search_records", ("S29",), {"query": "张力"}, idempotency_key=card_id)
            plan = registry._plan_search(task, opportunity, entity)
            expected_sources = ("S33", "S29") if card_id == "Q01" else ("S33", "S29", "S05", "S43")
            self.assertEqual(plan.request.sources, expected_sources)
        opportunity.execution_unit = entity.primary_unit = "其他大学"
        plan = registry._plan_search(task, opportunity, entity)
        self.assertEqual(plan.request.sources, ("S29", "S05", "S43"))

    def test_registered_university_index_can_find_equipment_without_search_provider(self):
        records = [
            {"title": "张力科研项目", "url": "/info/1028/1.htm"},
            {"title": "仪器共享预约", "content": "张力课题组公布预约规则", "url": "/info/1028/2.htm"},
            {"title": "设备费预算明细", "content": "负责人张力", "url": "/info/1028/3.htm"},
            {"title": "实验设备采购意向", "content": "张力课题组", "url": "/info/1028/4.htm"},
        ]
        transport = _FakeTransport(_response({"code": "0000", "data": {"page": {"records": records}}}))
        result = InstitutionDirectoryConnector(transport=transport).search(SearchRequest(
            "张力 设备", track="academic", card_id="Q04", sources=("S33",),
            entity={"canonical_name": "张力", "primary_unit": "太原理工大学"}), self.ctx)

        self.assertEqual(result.request_count, 1)
        self.assertEqual([item.identifiers["evidence_topic"] for item in result.items],
                         ["shared_instrument", "equipment_budget", "equipment_procurement"])
        self.assertTrue(all(item.doc_type == domain.DocType.FACILITY_NOTICE for item in result.items))
        self.assertTrue(all(item.publish_date is None for item in result.items))


if __name__ == "__main__":
    unittest.main()


class BochaConnectorTests(unittest.TestCase):
    def test_annual_budget_appendix_survives_truncation_with_physical_page(self):
        cfg = app.load_rules()
        url = "https://static.cninfo.com.cn/finalpage/2026-04-22/123456.PDF"
        transport = _FakeTransport(HttpResponse(200, b"%PDF-fixture", {"Content-Type": "application/pdf"}, url))
        budget = "重要在建工程项目本年变动情况\n项目名称 预算数\n选矿厂试验改造 1,000,000.00"
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=["公司年报" * 130, "目录" * 60, budget]):
            result = DocumentReader(transport=transport, policy=cfg.policy).read(ReadRequest(
                url=url, source_id="S11", max_chars=360, expected_type="annual_report"),
                ConnectorContext(config=cfg, policy=cfg.policy))
        document, stored = result.documents[0].document, result.documents[0].text
        self.assertEqual(document.identifiers["pdf_budget_pages"], [3])
        start, end = document.identifiers["pdf_page_ranges"][2]
        self.assertEqual(stored[start:end], budget)
        self.assertLessEqual(len(stored), 360)

    def test_registered_company_publisher_preserves_original_page_date_and_level(self):
        cfg = app.load_rules()
        url = "https://www.nonfemet.com/info/5198"
        html = ('<h1>凡口矿工程公告</h1><span class="datetime"><i class="ion"></i>'
                ' 2026-08-06 </span><p>原件公开了凡口矿工程实际情况。</p>')
        transport = _FakeTransport(HttpResponse(200, html.encode(),
                                               {"Content-Type": "text/html; charset=utf-8"}, url))
        result = DocumentReader(transport=transport, policy=cfg.policy).read(
            ReadRequest(url=url, source_id="S29"), ConnectorContext(config=cfg, policy=cfg.policy))
        document = result.documents[0].document
        self.assertEqual(document.publish_date, "2026-08-06")
        self.assertEqual(document.access_level, domain.AccessLevel.ARTICLE_TEXT)

    def test_procurement_login_placeholder_is_blocked_even_with_http_200(self):
        cfg = app.load_rules()
        url = "https://gdzbcg.com.cn/display.php?id=15462"
        html = "<h1>项目公告</h1><p>权限不足，无法查看信息，请重新登录。</p>"
        transport = _FakeTransport(HttpResponse(200, html.encode(),
                                               {"Content-Type": "text/html; charset=utf-8"}, url))
        result = DocumentReader(transport=transport, policy=cfg.policy).read(
            ReadRequest(url=url, source_id="S29"), ConnectorContext(config=cfg, policy=cfg.policy))
        self.assertIs(result.status, domain.ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "ACCESS_DENIED")
        self.assertEqual(result.documents, [])

    def test_procurement_agent_header_supplies_original_publication_date(self):
        cfg = app.load_rules()
        url = "https://www.chengezhao.com/cms/post/1/4/1491955/"
        html = ('<div class="cez-business-details-main__middle-header"><h1>采购公告</h1>'
                '<p><span>2026-10-12</span></p></div><p>本公告发布了可公开的采购原件正文。</p>')
        transport = _FakeTransport(HttpResponse(200, html.encode(),
                                               {"Content-Type": "text/html; charset=utf-8"}, url))
        result = DocumentReader(transport=transport, policy=cfg.policy).read(
            ReadRequest(url=url, source_id="S29", expected_type="procurement"),
            ConnectorContext(config=cfg, policy=cfg.policy))
        self.assertEqual(result.documents[0].document.publish_date, "2026-10-12")

    def test_academic_identity_discovers_a_personal_page_on_an_official_domain(self):
        transport = _FakeTransport(_response({
            "data": {"webPages": {"value": [
                {"name": "张三 — 测试大学", "url": "https://directory.example.org/people/3"},
                {"name": "测试大学实验室", "summary": "团队成员张三",
                 "url": "https://test.edu.cn/lab"},
                {"name": "张三 — 测试大学", "url": "https://test.edu.cn/faculty/3"},
            ]}},
        }))
        connector = BochaSearchConnector(api_key="k", transport=transport)
        result = connector.search(SearchRequest(
            query="张三 任职 更名", sources=("S29",), track="academic", card_id="Q01",
            entity={"canonical_name": "张三", "primary_unit": "测试大学"}), ConnectorContext())
        self.assertEqual([item.url for item in result.items],
                         ["https://test.edu.cn/faculty/3", "https://test.edu.cn/lab"])
        effective_query = json.loads(transport.calls[0].body)["query"]
        self.assertEqual(effective_query, "张三 测试大学 教师 研究方向")
        self.assertEqual(result.request["discovery_routes"]["S29"]["query"], effective_query)

    def test_connector_returns_normalized_hits_and_official_first(self):
        transport = _FakeTransport(_response({
            "data": {"webPages": {"value": [
                {"name": "新闻转载", "url": "https://news.example.com/a",
                 "summary": "金刚石铜", "siteName": "新闻"},
                {"name": "省科技厅公告", "url": "https://kjt.hunan.gov.cn/a",
                 "summary": "金刚石铜 项目", "siteName": "湖南省科技厅"},
                {"name": "同一公告", "url": "https://kjt.hunan.gov.cn/a",
                 "summary": "重复", "siteName": "湖南省科技厅"},
            ]}},
        }))
        connector = BochaSearchConnector(api_key="k", transport=transport,
                                         source_ids=("S29",))
        result = connector.search(SearchRequest(
            query="湖南 金刚石铜 立项", sources=("S29",), max_results=5),
            ConnectorContext())
        self.assertEqual(result.status.value, "ok")
        self.assertEqual(len(result.items), 2)  # duplicate URL removed
        self.assertEqual(result.items[0].url, "https://kjt.hunan.gov.cn/a")
        self.assertEqual(result.items[0].source_id, "S29")


    def test_relevance_gate_rejects_official_but_unrelated_pages(self):
        transport = _FakeTransport(_response({
            "data": {"webPages": {"value": [
                {"name": "中国科学技术大学科研项目经费管理办法",
                 "url": "https://finance.ustc.edu.cn/a",
                 "summary": "项目经费管理", "siteName": "中国科学技术大学"},
                {"name": "封东来 国家自然科学基金项目公示",
                 "url": "https://kjt.hunan.gov.cn/b",
                 "summary": "封东来 中国科学技术大学 项目", "siteName": "湖南省科技厅"},
                {"name": "北京化工大学团队成员",
                 "url": "https://cist.buct.edu.cn/c",
                 "summary": "团队成员", "siteName": "北京化工大学"},
            ]}},
        }))
        connector = BochaSearchConnector(api_key="k", transport=transport,
                                         source_ids=("S29",))
        result = connector.search(SearchRequest(
            query="封东来 中国科学技术大学 国家自然科学基金 项目",
            sources=("S29",), max_results=5,
            entity={"canonical_name": "封东来",
                    "primary_unit": "中国科学技术大学"}), ConnectorContext())
        self.assertEqual(result.status.value, "ok")
        self.assertEqual(len(result.items), 1)
        self.assertIn("封东来", result.items[0].title)
        self.assertEqual(result.request.get("relevance_filtered"), 2)
        rejected = result.request.get("relevance_rejected") or []
        self.assertEqual(len(rejected), 2)
        self.assertTrue(all("reason" in item and "url" in item for item in rejected))

    def test_registered_campus_accepts_a_name_only_title_for_readback(self):
        cfg = app.load_rules()
        hits = [
            {"name": "样本学者", "url": "https://kyxy.tyut.edu.cn/info/1115/1.htm"},
            {"name": "样本学者", "url": "https://kyxy.tyut.edu.cn/info/1115/2.htm"},
            {"name": "样本学者", "url": "https://example.edu.cn/ambiguous"},
            {"name": "样本学者 太原理工大学", "url": "https://unregistered.example.com/profile"},
        ]
        connector = BochaSearchConnector(api_key="k", transport=_FakeTransport(
            _response({"data": {"webPages": {"value": hits}}})))
        result = connector.search(SearchRequest(query="样本学者", sources=("S29",), card_id="Q01",
            track="academic", entity={"canonical_name": "样本学者", "primary_unit": "太原理工大学",
                                      "attrs": {"profile_url": "https://kyxy.tyut.edu.cn/profiles/sample.htm"}}),
            ConnectorContext(config=cfg, policy=cfg.policy))
        self.assertEqual([item.url for item in result.items], [hits[0]["url"]])
        self.assertEqual(result.items[0].identifiers["discovery_route"], "registered_campus_profile")

    def test_confirmed_industry_unit_alias_is_a_discovery_name(self):
        cfg = app.load_rules()
        official = "https://www.nonfemet.com/info/999"
        restricted = "https://unregistered.example.com/report"
        hits = [{"name": "样本冶炼厂改造工程公开验收", "url": official},
                {"name": "样本冶炼厂项目进度", "url": restricted}]
        for origin in ("D-1", ""):
            with self.subTest(origin=origin):
                connector = BochaSearchConnector(api_key="k", transport=_FakeTransport(
                    _response({"data": {"webPages": {"value": hits}}})))
                result = connector.search(SearchRequest(query="项目验收", sources=("S29",), card_id="Q26",
                    track="industry", entity={"canonical_name": "样本产业公司"},
                    opportunity={"execution_unit": "样本冶炼基地", "unit_aliases": ["样本冶炼厂"],
                                 "opportunity_type": "site_research", "origin_document_id": origin}),
                    ConnectorContext(config=cfg, policy=cfg.policy))
                self.assertEqual([item.url for item in result.items], [official, restricted] if origin else [])
                if origin:
                    self.assertEqual(result.items[1].identifiers["read_access"], "domain_restricted")

    def test_connector_without_key_is_blocked(self):
        connector = BochaSearchConnector(api_key="", transport=_FakeTransport(_response({})),
                                         source_ids=("S29",))
        result = connector.search(SearchRequest(query="x", sources=("S29",)),
                                  ConnectorContext())
        self.assertEqual(result.status.value, "blocked")
        self.assertEqual(result.stop_reason, "SEARCH_AUTH_REQUIRED")
        self.assertEqual(result.request_count, 0)

    def test_connector_logs_the_bocha_quota_block_without_retry(self):
        transport = _FakeTransport(_response({
            "code": "403",
            "message": "You do not have enough money or package quota",
        }, status=403))
        connector = BochaSearchConnector(api_key="fixture-key", transport=transport,
                                         source_ids=("S29",))
        result = connector.search(SearchRequest(query="x", sources=("S29",)), ConnectorContext())
        self.assertEqual(result.status, domain.ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "SEARCH_QUOTA_EXHAUSTED")
        self.assertTrue(result.per_source["S29"].limited)
        self.assertEqual(result.request_count, 1)
        self.assertFalse(result.retry_allowed)
        self.assertEqual(len(transport.calls), 1)

    def test_rejection_diagnostics_survive_registry_and_are_reportable(self):
        cfg = app.load_rules()
        provider = BochaSearchConnector(api_key="test", transport=_FakeTransport(_response({
            "data": {"webPages": {"value": [
                {"name": "其他单位公示", "url": "https://sample.edu.cn/unrelated?token=fixture-value"},
            ]}},
        })))
        registry = build_registry(cfg, cfg.policy, None, extra_connectors={"bocha": provider})
        entity = domain.Entity("E-BOCHA", "R-BOCHA", domain.Track.ACADEMIC, "样本研究人员")
        opportunity = domain.Opportunity("O-BOCHA", "R-BOCHA", "E-BOCHA", domain.Track.ACADEMIC,
                                         "样本大学", "研究")
        task = domain.QueryTask("T-BOCHA", "R-BOCHA", "O-BOCHA", "Q05", "项目", "search_records",
                                sources=("S29",), params={"query": "样本研究人员 项目"},
                                idempotency_key="IDEM-BOCHA")
        observation = registry.execute(task, opportunity, entity).observation
        self.assertEqual(observation.actual_params["relevance_filtered"], 1)
        self.assertEqual(_rejected_rows([observation.to_dict()]), [
            ("T-BOCHA", "其他单位公示", "https://sample.edu.cn/unrelated", "target_name_missing"),
        ])

    def test_original_document_uses_actual_access_level(self):
        cfg = app.load_rules()
        url = "https://sample.edu.cn/notice"
        quote = "The project is funded for materials instrument development."
        html = (f'<html><head><meta property="article:published_time" content="2026-10-08T09:00:00+08:00">'
                f'</head><body><p>{quote}</p></body></html>').encode()
        fixtures = (
            (html, "text/html", domain.AccessLevel.ARTICLE_TEXT, "2026-10-08"),
            (f"<p>发布时间：2026年10月8日</p><p>{quote}</p>".encode(),
             "text/html", domain.AccessLevel.ARTICLE_TEXT, "2026-10-08"),
            (b'%PDF-fixture', "application/octet-stream", domain.AccessLevel.FULL_TEXT, None),
            (b'{"snippet": "result only"}', "application/json", domain.AccessLevel.METADATA, None),
        )
        for body, content_type, level, published in fixtures:
            with self.subTest(content_type=content_type), patch(
                    "mca_harness.tools.reader._extract_pdf_pages", return_value=[quote]):
                reader = DocumentReader(cfg.policy, transport=_FakeTransport(HttpResponse(
                    200, body, {"Content-Type": content_type}, url)))
                result = reader.read(ReadRequest(url=url, source_id="S29"),
                                     ConnectorContext(config=cfg, policy=cfg.policy, run_id="R-BOCHA"))
                original = result.documents[0]
                self.assertIs(original.document.access_level, level)
                self.assertEqual(original.document.publish_date or None, published)
                if level is not domain.AccessLevel.METADATA:
                    self.assertIn(quote, original.text)

    def test_pdf_without_text_stays_metadata_and_disallowed_redirect_is_blocked(self):
        cfg = app.load_rules()
        url = "https://sample.edu.cn/notice.pdf"
        ctx = ConnectorContext(config=cfg, policy=cfg.policy, run_id="R-BOCHA")
        transport = _FakeTransport(HttpResponse(200, b'%PDF-fixture', {"Content-Type": "application/pdf"}, url))
        reader = DocumentReader(cfg.policy, transport=transport)
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=None):
            result = reader.read(ReadRequest(url=url, source_id="S29"), ctx)
        self.assertIs(result.documents[0].document.access_level, domain.AccessLevel.METADATA)
        transport.response = HttpResponse(200, b"<p>external</p>", {"Content-Type": "text/html"},
                                         "https://unapproved.example.org/elsewhere")
        redirected = reader.read(ReadRequest(url=url, source_id="S29"), ctx)
        self.assertIs(redirected.status, domain.ObsStatus.BLOCKED)
        self.assertFalse(redirected.documents)

    def test_connector_read_is_not_a_reader(self):
        connector = BochaSearchConnector(api_key="k", source_ids=("S29",))
        from mca_harness.tools.connectors.base import ReadRequest
        result = connector.read(ReadRequest(url="https://example.com"), ConnectorContext())
        self.assertEqual(result.status.value, "blocked")
        self.assertEqual(result.stop_reason, "READ_NOT_SUPPORTED")

    def test_error_page_with_http_200_is_not_a_document(self):
        cfg = app.load_rules()
        url = "https://sample.edu.cn/notice"
        reader = DocumentReader(cfg.policy, transport=_FakeTransport(HttpResponse(
            200, b"<head><title>error</title></head><p>Missing resource.</p>",
            {"Content-Type": "text/html"}, url)))
        result = reader.read(ReadRequest(url=url, source_id="S29"))
        self.assertEqual(result.stop_reason, "DOCUMENT_NOT_FOUND")
        self.assertFalse(result.documents)

class OpenDiscoveryTests(unittest.TestCase):
    """公开入口一律走自动发现：来源模板 + 官方域替代线索。"""

    def test_source_template_and_official_substitute(self):
        cfg = app.load_rules()
        transport = _FakeTransport(_response({
            "data": {"webPages": {"value": [
                {"name": "裴永茂-北京大学工学院 ORCID 0000-0002-1825-0097",
                 "url": "https://www.coe.pku.edu.cn/faculty/1",
                 "summary": "裴永茂 北京大学 工学院 ORCID 0000-0002-1825-0097"},
                {"name": "裴永茂 - X-MOL",
                 "url": "https://www.x-mol.com/faculty/1",
                 "summary": "裴永茂 北京大学 ORCID"},
            ]}},
        }))
        connector = BochaSearchConnector(
            api_key="k", transport=transport, source_ids=("S01",),
            scopes={"S01": "orcid.org"},
            settings={"S01": {"search_mode": "open", "query_hints": ["ORCID"],
                              "query_template": "{name} {unit} ORCID"}})
        result = connector.search(SearchRequest(
            query="任职 更名", sources=("S01",), card_id="Q01", track="academic",
            entity={"canonical_name": "裴永茂", "primary_unit": "北京大学"}),
            ConnectorContext(config=cfg, policy=cfg.policy))
        self.assertEqual(result.status.value, "ok")
        self.assertEqual([item.url for item in result.items],
                         ["https://www.coe.pku.edu.cn/faculty/1"])
        self.assertEqual(result.items[0].identifiers.get("substitute"), "open_web")
        payload = json.loads(transport.calls[0].body)
        self.assertEqual(payload["query"], "裴永茂 北京大学 ORCID")
        self.assertNotIn("domain", payload["query"])
