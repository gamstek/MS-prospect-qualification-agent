"""Public Guangdong trading index and original-document adapter tests."""

from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs, urlsplit

from mca_harness import util
from mca_harness.domain import AccessLevel, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.guangdong_trading import GuangdongPublicTradingConnector, PORTAL


REF = "E4401000002503414009"
TITLE = "星海南岭在线分析仪中试装置"
NODE = "2118174478289121999"
ORIGINAL_ID = "4fa65283-dbd6-4cf4-94ab-e19f41b88a99"
RESULT_ID = "115103ab-9ad9-4a81-824b-b35e6ff8df99"


def index_row(phase, notice_id, ref=REF, title=TITLE):
    return {"noticeTitle": title, "noticeId": notice_id, "projectCode": ref,
            "regionCode": "440200", "noticeSecondType": "A", "projectType": "A99",
            "edition": "v3", "tradingProcess": phase, "publishDate": "20250829090000"}


def public_link(notice_id=ORIGINAL_ID, phase="3C14"):
    return (f"{PORTAL}#/440200/new/jygg/v3/A?noticeId={notice_id}&projectCode={REF}"
            f"&bizCode={phase}&siteCode=440200&classify=A99")


class PublicTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def __call__(self, request):
        self.calls.append(request)
        status, data = next(self.responses)
        return HttpResponse(status, json.dumps(data).encode())


class GuangdongPublicTradingTests(unittest.TestCase):
    def test_reference_only_uses_one_public_lookup_and_returns_detail_node(self):
        transport = PublicTransport((200, {"errcode": 0, "data": [
            {"nodeId": NODE, "dsList": [{"3C52@结果公示": [RESULT_ID]}]},
        ]}))
        connector = GuangdongPublicTradingConnector(transport=transport)
        result = connector.search(SearchRequest(
            query=REF, card_id="Q15", track="industry", sources=("S37",),
            opportunity={"project_ref": REF}), ConnectorContext(now="2026-11-29"))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(transport.calls), 1)
        self.assertTrue(urlsplit(transport.calls[0].url).path.endswith("/new/nodeList"))
        self.assertEqual(parse_qs(urlsplit(transport.calls[0].url).query)["projectCode"], [REF])
        self.assertEqual(util.guangdong_trade_notice_url(result.items[0].url)["nodeId"], NODE)
        self.assertIsNone(result.items[0].publish_date)

    def test_regional_gate_skips_unrelated_non_guangdong_companies(self):
        from mca_harness.tools.connectors.procurement import ProcurementPublisherConnector

        gd_conn = GuangdongPublicTradingConnector()
        pub_conn = ProcurementPublisherConnector()
        non_gd = SearchRequest(
            query="江苏材料公司", card_id="Q14", track="industry",
            sources=("S09", "S10", "S37", "S34"),
            entity={"canonical_name": "江苏示例新材料股份有限公司"},
            opportunity={"execution_unit": "无锡研发中心", "title": "实验楼改造工程"},
        )
        self.assertFalse(gd_conn.supports_search(non_gd))
        self.assertFalse(pub_conn.supports_search(non_gd))

        gd_req = SearchRequest(
            query="深圳材料公司", card_id="Q14", track="industry",
            sources=("S09", "S10", "S37", "S34"),
            entity={"canonical_name": "深圳示例新材料股份有限公司"},
            opportunity={"execution_unit": "深圳研发中心"},
        )
        self.assertTrue(gd_conn.supports_search(gd_req))
        self.assertTrue(pub_conn.supports_search(gd_req))

    def test_followup_keeps_exact_reference_and_distinct_notice_ids(self):
        rows = [index_row("3C14", ORIGINAL_ID), index_row("3C52", RESULT_ID),
                index_row("3C52", "115103ab-9ad9-4a81-824b-b35e6ff8df96", ref=REF[:-1] + "1")]
        transport = PublicTransport((200, {"errcode": 0, "data": {"pageData": rows}}))
        connector = GuangdongPublicTradingConnector(transport=transport)
        result = connector.search(SearchRequest(
            query=REF, card_id="Q15", track="industry", sources=("S37",),
            opportunity={"project_ref": REF},
            filters={"procurement_notice_date": "2025-07-24",
                     "procurement_notice_title": f"较长的交易标题_{TITLE}招标公告（招标公告）"}),
            ConnectorContext(now="2026-11-29"))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 1)
        self.assertEqual([item.identifiers["notice_id"] for item in result.items], [RESULT_ID, ORIGINAL_ID])
        self.assertEqual(len({util.url_key(item.url) for item in result.items}), 2)
        self.assertEqual(util.url_key(result.items[0].url),
                         util.url_key(result.items[0].url + f"&nodeId={NODE}"))
        payload = json.loads(transport.calls[0].body)
        self.assertEqual((payload["keyword"], payload["publishStartTime"], payload["publishEndTime"]),
                         (TITLE, "20250723000000", "20251120235959"))

    def test_public_original_accounts_for_both_requests_and_masks_contacts(self):
        data = {"title": TITLE, "publishDate": "2025-08-29 09:00:00",
                "tradingNoticeColumnModelList": [
                    {"multiKeyValueTableList": [[
                        {"isShow": True, "key": "招标人名称", "value": "广东星海南岭工程技术有限公司"},
                        {"isShow": True, "key": "合同金额", "value": "4168223.00"},
                    ]]},
                    {"richtext": "<p>招标范围包括自动分析器和流量仪。</p>"
                                 "<p>联系人</p><p>示例专员</p><p>020-12345678</p>"},
                ]}
        transport = PublicTransport((200, {"errcode": 0, "data": NODE}), (200, {"errcode": 0, "data": data}))
        connector = GuangdongPublicTradingConnector(transport=transport)
        extra = []
        result = connector.read(ReadRequest(url=public_link(RESULT_ID, "3C61"), source_id="S37"),
                                ConnectorContext(reserve_request=lambda: extra.append(1) is None))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual((result.request_count, extra), (2, [1]))
        self.assertEqual(parse_qs(urlsplit(transport.calls[-1].url).query)["nodeId"], [NODE])
        original = result.documents[0]
        self.assertEqual(original.document.publish_date, "2025-08-29")
        self.assertIs(original.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertIn(f"项目编号：{REF}", original.text)
        self.assertIn("招标人名称：广东星海南岭工程技术有限公司", original.text)
        self.assertIn("合同金额：4168223.00", original.text)
        self.assertIn("招标范围包括自动分析器和流量仪", original.text)
        self.assertNotIn("示例专员", original.text)
        self.assertNotIn("12345678", original.text)

    def test_budget_and_offline_prevent_further_network_requests(self):
        transport = PublicTransport((200, {"errcode": 0, "data": NODE}))
        connector = GuangdongPublicTradingConnector(transport=transport)
        request = ReadRequest(url=public_link(), source_id="S37")
        blocked = connector.read(request, ConnectorContext(reserve_request=lambda: False))
        self.assertIs(blocked.status, ObsStatus.BLOCKED)
        self.assertEqual(blocked.request_count, 1)
        offline = connector.read(request, ConnectorContext(offline_only=True))
        self.assertIs(offline.status, ObsStatus.BLOCKED)
        self.assertEqual(offline.request_count, 0)
        self.assertEqual(len(transport.calls), 1)
