from __future__ import annotations

import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from mca_harness.tools.base import ConnectorContext, HttpResponse, SearchRequest
from mca_harness.tools.connectors.company_site import CompanySiteConnector


class CompanySiteTests(unittest.TestCase):
    def setUp(self):
        companies = [
            {"name": "示例甲材料集团", "aliases": ["甲集团"],
             "search_url": "https://a.example/search", "article_path": "/articles/[0-9]+",
             "units": [
                 {"name": "滨海冶炼厂", "aliases": ["滨冶厂"], "keyword": "中试",
                  "scoped_keyword": "滨冶厂"},
                 {"name": "云山矿", "keyword": "云山矿", "scoped_keyword": "云山矿",
                  "extra_keywords": ["数智质控"]},
             ]},
            {"name": "示例乙材料公司", "aliases": ["乙材料"],
             "search_url": "https://b.example/find", "query_param": "q", "article_path": "/public/[0-9]+",
             "units": [{"name": "北区实验中心", "keyword": "实验中心", "scoped_keyword": "北区实验中心"}]},
        ]
        self.calls = []

        def transport(request):
            self.calls.append(request)
            parts = urlsplit(request.url)
            query = next(iter(parse_qs(parts.query).values()))[0]
            bodies = {
                "中试": '<a href="/articles/1">高温材料中试推进</a><a href="/articles/2">滨海冶炼厂中试项目</a>',
                "云山矿": '<a href="/articles/3">云山矿智能化质控</a>',
                "数智质控": '<a href="/articles/4">数智质控成果</a>',
                "滨冶厂": '<a href="/articles/5">滨冶厂制样中试进展</a>'
                         '<a href="/articles/6">滨冶厂、云山矿联合项目</a>'
                         '<a href="https://outside.example/articles/7">滨冶厂公开信息</a>',
                "实验中心": '<a href="/public/11">北区实验中心平台投运</a>',
            }
            return HttpResponse(200, bodies.get(query, "").encode(), url=request.url)

        self.connector = CompanySiteConnector(sources={"S36": SimpleNamespace(supports={"companies": companies})},
                                              transport=transport)

    def search(self, name="甲集团", execution_unit="", reserve_request=None):
        return self.connector.search(SearchRequest(
            name, track="industry", card_id="Q08", sources=("S36",),
            entity={"canonical_name": name}, opportunity={"execution_unit": execution_unit}),
            ConnectorContext(reserve_request=reserve_request))

    def test_group_round_robins_two_units_without_using_result_dates(self):
        reservations = []
        result = self.search(reserve_request=lambda: reservations.append(True) or True)
        self.assertEqual(result.request_count, 3)
        self.assertEqual(len(reservations), 2)
        self.assertEqual([item.url for item in result.items[:2]],
                         ["https://a.example/articles/2", "https://a.example/articles/3"])
        self.assertIsNone(result.items[0].publish_date)
        self.assertEqual(result.items[0].identifiers["execution_unit"], "滨海冶炼厂")
        ambiguous = next(item for item in result.items if item.url.endswith("/1"))
        self.assertEqual(ambiguous.identifiers["candidate_execution_unit"], "滨海冶炼厂")
        self.assertEqual(ambiguous.identifiers["candidate_execution_unit_mentions"], ["滨海冶炼厂", "滨冶厂"])
        self.assertNotIn("execution_unit", ambiguous.identifiers)

    def test_protected_budget_skips_further_site_requests(self):
        result = self.search(reserve_request=lambda: False)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(result.request["discovery_routes"]["S36"]["searches"][-1]["status"], "budget")

    def test_child_rejects_cross_unit_and_cross_domain_links(self):
        result = self.search(execution_unit="滨海冶炼厂")
        self.assertEqual(result.request_count, 1)
        self.assertEqual([item.url for item in result.items], ["https://a.example/articles/5"])
        self.assertEqual(result.items[0].identifiers["execution_unit_mention"], "滨冶厂")

    def test_second_company_uses_its_own_site_and_public_query_parameter(self):
        result = self.search(name="乙材料")
        self.assertEqual(result.request_count, 1)
        self.assertEqual([item.url for item in result.items], ["https://b.example/public/11"])
        self.assertIn("?q=", self.calls[0].url)

    def test_unregistered_company_falls_back_to_generic_web_discovery(self):
        class FakeProvider:
            def __init__(self):
                self.queries = []

            def is_configured(self):
                return True

            def search(self, query, count=10):
                self.queries.append((query, count))
                hit = SimpleNamespace(
                    title="星海新材研发中心中试线进展",
                    url="https://www.xinghai-materials.example/news/101",
                    site_name="星海新材官网",
                    published_at="2026-06-01",
                    snippet="新建材料表征实验平台",
                )
                return SimpleNamespace(status=ObsStatus.OK, hits=[hit], error=None)

        from mca_harness.domain import ObsStatus
        provider = FakeProvider()
        connector = CompanySiteConnector(
            sources={"S36": SimpleNamespace(supports={"companies": []})},
            provider=provider,
        )
        req = SearchRequest(
            "星海新材", track="industry", card_id="Q08", sources=("S36",),
            entity={"canonical_name": "星海新材股份有限公司"},
            opportunity={"execution_unit": "江苏研发基地"},
        )
        self.assertTrue(connector.supports_search(req))
        result = connector.search(req, ConnectorContext())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].url, "https://www.xinghai-materials.example/news/101")
        self.assertEqual(result.items[0].identifiers["discovery_route"], "company_site_web_discovery")
        self.assertIn("星海新材股份有限公司", provider.queries[0][0])


if __name__ == "__main__":
    unittest.main()
