"""Regression coverage for the Beijing commission's public grant directory."""

from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs

from mca_harness.domain import AccessLevel, DocType, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, SearchRequest, TransportError
from mca_harness.tools.connectors.grant_directory import GrantDirectoryConnector, SEARCH_URL


class GrantDirectoryConnectorTests(unittest.TestCase):
    def setUp(self):
        self.request = SearchRequest(
            query="另一个宽泛查询", sources=("S38",), max_results=4,
            filters={"project_title": "合成样品随机测试技术", "grant_program": "北京市科技计划项目",
                     "award_year": "2024", "author_name": "某研究人员", "institution": "某大学",
                     "origin_document_id": "D-SCHOOL-TABLE"},
        )
        self.ctx = ConnectorContext()

    def test_returns_a_first_party_notice_candidate_without_indexed_money(self):
        notice = "https://kw.beijing.gov.cn/zwgk/tzgg/202501/t20250111_1234567.html"
        rows = [
            {"titleO": "项目立项公开清单", "url": notice, "myValues": {"content_text": "金额不入索引"}},
            {"title": "项目立项公开清单", "url": notice + "?from=search"},
            {"title": "项目立项公开清单", "url": notice.replace("kw.beijing.gov.cn", "elsewhere.example")},
            {"title": "日常课程预告", "url": notice.replace("1234567", "2345678")},
        ]
        calls = []

        def transport(request):
            calls.append(request)
            return HttpResponse(200, json.dumps({"ok": True, "code": 200,
                "data": {"reranker": {"docs": rows}}}).encode())

        result = GrantDirectoryConnector(transport=transport).search(self.request, self.ctx)

        self.assertEqual(result.status, ObsStatus.OK)
        self.assertEqual(len(calls), 1)
        self.assertEqual((calls[0].method, calls[0].url), ("POST", SEARCH_URL))
        self.assertEqual(parse_qs(calls[0].body.decode())["qt"], ["合成样品随机测试技术"])
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(result.items), 1)
        item = result.items[0]
        self.assertEqual(item.url, notice)
        self.assertEqual(item.doc_type, DocType.PROJECT_RECORD)
        self.assertEqual(item.access_level, AccessLevel.METADATA)
        self.assertEqual(item.identifiers["origin_document_id"], "D-SCHOOL-TABLE")
        self.assertNotIn("金额不入索引", json.dumps(item.to_dict(), ensure_ascii=False))

    def test_unrelated_program_does_not_make_a_request(self):
        self.request.filters["grant_program"] = "国家自然科学基金联合重点项目"
        connector = GrantDirectoryConnector(transport=lambda _: self.fail("outside directory scope"))

        result = connector.search(self.request, self.ctx)

        self.assertEqual(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.request_count, 0)

    def test_distinguishes_an_empty_index_from_transport_or_payload_failure(self):
        empty = HttpResponse(200, b'{"ok":true,"data":{"reranker":{"docs":[]}}}')
        malformed = HttpResponse(200, b'{"ok":true,"data":{}}')
        restricted = HttpResponse(403, b'{}')

        def failed_transport(_request):
            raise TransportError("timeout")

        for mocked, expected in ((lambda _r: empty, ObsStatus.EMPTY),
                                 (lambda _r: malformed, ObsStatus.DEGRADED),
                                 (lambda _r: restricted, ObsStatus.BLOCKED),
                                 (failed_transport, ObsStatus.DEGRADED)):
            with self.subTest(expected=expected):
                result = GrantDirectoryConnector(transport=mocked).search(self.request, self.ctx)
                self.assertEqual(result.status, expected)
                self.assertEqual(result.request_count, 1)
