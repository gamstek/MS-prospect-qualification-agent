import json
import unittest

from mca_harness.domain import DocType, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.cnbm_procurement import API_URL, PORTAL_URL, CnbmProcurementConnector


BUYER = "示例复合材料西部分公司"
TITLE = "在线表面质量检测系统"
NOTICE = "N123456"
PROJECT = "EXAMPLE20260901"
LOT = f"{PROJECT}001001"
NOTICE_URL = f"{PORTAL_URL}#/procurementDetail?noticeCode={NOTICE}"


def _json(data):
    return HttpResponse(200, json.dumps({"code": 200, "success": True, "data": data}).encode())


def _listing(**overrides):
    return {"businessCode": NOTICE, "businessTitle": TITLE, "tenderName": BUYER,
            "companyCode": "111222333", "releaseTime": "2026-09-11 10:00:00",
            "projectCode": PROJECT, "bidCode": LOT, **overrides}


def _detail():
    return {"noticeTitle": TITLE, "tenderName": BUYER, "createTime": "2026-09-12 09:22:00",
            "projectCode": PROJECT, "bidCode": LOT, "selfType": "PROCUREMENT_ANNOUNCEMENT",
            "quoteStopTime": "2026-09-15 15:00:00",
            "contentText": "<p>采购需求:在线表面质量检测系统一套。</p><p>递交截止时间:2026年09月16日 15时00分(北京时间)</p>",
            "relCountList": [{"type": "RESULT_ANNOUNCEMENT", "count": "0"}]}


class CnbmProcurementTests(unittest.TestCase):
    def test_queries_only_exact_legal_entity_and_marks_scope(self):
        calls = []
        issuer = "示例复合材料股份有限公司"

        def transport(request):
            calls.append(json.loads(request.body))
            if len(calls) == 1:
                return _json({"records": [_listing(businessTitle="办公设备"),
                                          _listing(businessCode="N123459", tenderName=issuer, companyCode="111222000")]})
            return _json({"records": [_listing(), _listing(businessCode="N123457", tenderName="其他复合材料西部分公司"),
                                      _listing(businessCode="N123458", businessTitle="一期新材料扩能建设工程检测") ]})

        connector = CnbmProcurementConnector(transport=transport)
        result = connector.search(SearchRequest(
            "检测设备", track="industry", entity={"canonical_name": issuer}, opportunity={"buyer": issuer},
            filters={"verified_project_scope": {"issuer": issuer, "subject": BUYER,
                "subject_relation_quote": f"一期新材料扩能建设工程由{BUYER}实施",
                "title": "一期新材料扩能建设工程", "equipment_keywords": ["检测设备"]}}),
            ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: True))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 2)
        self.assertEqual(calls[0]["keyword"], BUYER)
        self.assertEqual((calls[1]["keyword"], calls[1]["companyCode"]), ("检测", "111222333"))
        self.assertEqual([hit.identifiers["match_scope"] for hit in result.items], ["project_exact", "buyer"])

    def test_publication_comes_from_exact_public_index_and_retains_deadline_conflict(self):
        calls = []
        def transport(request):
            calls.append(request.url)
            if len(calls) == 1:
                return _json(_detail())
            return _json({"records": [_listing(), _listing(businessCode="N123457", releaseTime="2026-09-10")]})

        result = CnbmProcurementConnector(transport=transport).read(
            ReadRequest(url=NOTICE_URL), ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: True))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertTrue(all(url.startswith(API_URL) for url in calls))
        self.assertEqual(result.request_count, 2)
        (original,) = result.documents
        self.assertIs(original.document.doc_type, DocType.PROCUREMENT_NOTICE)
        self.assertEqual(original.document.publish_date, "2026-09-11")
        self.assertEqual(original.document.identifiers["project_ref"], LOT)
        self.assertEqual(original.document.identifiers["parent_project_ref"], PROJECT)
        self.assertTrue(original.document.identifiers["deadline_conflict"])
        self.assertEqual(original.document.identifiers["public_phase_counts"], {"RESULT_ANNOUNCEMENT": 0})
        self.assertIn("递交截止时间", original.text)

    def test_verified_capacity_lookup_is_bounded_and_is_only_a_project_clue(self):
        keywords = []
        def transport(request):
            query = json.loads(request.body)
            keywords.append(query["keyword"])
            if query["keyword"] == BUYER:
                return _json({"records": [_listing(businessTitle="办公设备")]})
            if query["keyword"] == "14000吨":
                return _json({"records": [_listing(businessTitle="西部开展年产14000吨职业病危害现状评价工作")]})
            return _json({"records": []})

        connector = CnbmProcurementConnector(transport=transport)
        request = SearchRequest("已核建设工程", track="industry", filters={"verified_project_scope": {
            "subject": BUYER, "title": "西部年产1.4万吨复合材料建设项目"}})
        result = connector.search(request, ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: True))
        self.assertEqual(result.request_count, 3)
        self.assertEqual(keywords, [BUYER, "检测", "14000吨"])
        self.assertEqual([hit.identifiers["match_scope"] for hit in result.items], ["project_capacity"])

    def test_unverified_url_blocks_and_lot_mismatch_does_not_create_an_original(self):
        calls = []
        def transport(request):
            calls.append(request.url)
            return _json(_detail() if len(calls) == 1 else {"records": [_listing(bidCode="OTHERLOT")]})

        connector = CnbmProcurementConnector(transport=transport)
        context = ConnectorContext(now="2026-11-29T04:30:00Z")
        blocked = connector.read(ReadRequest(url=NOTICE_URL.replace("c.cnbm.com.cn", "offsite.example")), context)
        self.assertIs(blocked.status, ObsStatus.BLOCKED)
        self.assertEqual(calls, [])
        result = connector.read(ReadRequest(url=NOTICE_URL), context)
        self.assertIs(result.status, ObsStatus.UNKNOWN_EMPTY)
        self.assertFalse(result.documents)

    def test_limited_budget_preserves_verified_buyer_results(self):
        calls = []
        def transport(request):
            calls.append(request.url)
            return _json({"records": [_listing()]})

        result = CnbmProcurementConnector(transport=transport).search(
            SearchRequest("设备", track="industry", entity={"canonical_name": BUYER}),
            ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: False))
        self.assertIs(result.status, ObsStatus.PARTIAL)
        self.assertEqual(result.stop_reason, "P_BUDGET_EXHAUSTED")
        self.assertEqual([hit.title for hit in result.items], [TITLE])
        self.assertEqual(len(calls), 1)

    def test_exact_result_and_later_same_buyer_procurement_stay_in_separate_lots(self):
        calls = []
        earlier_project = "EXAMPLE20260501"
        later_project = "EXAMPLE20261101"
        sibling = f"{PROJECT}002001"
        spec = {"buyer": BUYER, "origin_date": "2026-09-11", "title": f"西部-车间-{TITLE}",
                "notice_id": NOTICE, "project_ref": LOT, "parent_project_ref": PROJECT}
        exact_result = _listing(businessCode="N223456", releaseTime="2026-09-15", polymerizeTypeName="结果公告")
        earlier_notice = _listing(businessCode="N323450", releaseTime="2026-05-01", projectCode=earlier_project,
                                  bidCode=f"{earlier_project}001001", polymerizeTypeName="采购公告")
        earlier_award = {**earlier_notice, "businessCode": "N323451", "releaseTime": "2026-10-20",
                         "polymerizeTypeName": "结果公告"}
        new_notice = _listing(businessCode="N423456", releaseTime="2026-11-01", projectCode=later_project,
                              bidCode=f"{later_project}001001", polymerizeTypeName="采购公告")
        unrelated = _listing(businessCode="N523456", releaseTime="2026-11-01", bidCode=sibling,
                             businessTitle="在线压力检测系统", polymerizeTypeName="结果公告")
        wrong_buyer = {**new_notice, "businessCode": "N623456", "tenderName": "其他复合材料分公司"}

        def transport(request):
            calls.append(request.url)
            if request.body is None:
                if "RESULT_ANNOUNCEMENT" in request.url:
                    detail = {**_detail(), "selfType": "RESULT_ANNOUNCEMENT"}
                    return _json([detail, {**detail, "bidCode": sibling}])
                return _json([])
            params = json.loads(request.body)
            if params["keyword"] == LOT:
                return _json({"records": [_listing(), exact_result]})
            if params["keyword"] == PROJECT:
                return _json({"records": [exact_result, unrelated]})
            self.assertEqual(params["keyword"], "在线表面质量")
            self.assertEqual(params["releaseDateStart"], "2025-11-29")
            return _json({"records": [_listing(), earlier_notice, earlier_award, new_notice, wrong_buyer]})

        request = SearchRequest("复核标包", track="industry", filters={"verified_lot_scope": spec})
        result = CnbmProcurementConnector(transport=transport).search(
            request, ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: True))
        self.assertEqual(result.request_count, 5)
        self.assertEqual([(item.identifiers["notice_id"], item.identifiers["match_scope"]) for item in result.items],
                         [("N223456", "lot_exact"), ("N423456", "same_buyer_new"), ("N323451", "same_buyer_historical")])
        phase = result.request["discovery_routes"]["S42"]["phase_checks"]["RESULT_ANNOUNCEMENT"]
        self.assertEqual(phase, {"index_records": 2, "same_buyer_and_lot": 1})

    def test_verified_lot_budget_exhaustion_preserves_candidates(self):
        exact = _listing(businessCode="N323456", polymerizeTypeName="变更公告")
        request = SearchRequest("复核标包", track="industry", filters={"verified_lot_scope": {
            "buyer": BUYER, "origin_date": "2026-09-11", "title": TITLE, "notice_id": NOTICE,
            "project_ref": LOT, "parent_project_ref": PROJECT}})
        result = CnbmProcurementConnector(transport=lambda _: _json({"records": [exact]})).search(
            request, ConnectorContext(now="2026-11-29T04:30:00Z", reserve_request=lambda: False))
        self.assertIs(result.status, ObsStatus.PARTIAL)
        self.assertEqual((result.request_count, result.stop_reason), (1, "P_BUDGET_EXHAUSTED"))
        self.assertEqual(result.items[0].identifiers["notice_id"], "N323456")

    def test_only_explicit_same_publisher_files_are_eligible_for_readback(self):
        content = (f'{_detail()["contentText"]}<a href="/published/tech.pdf">技术参数</a>'
                   '<a href="https://example.com/other.pdf">同名技术参数</a>')
        detail = {**_detail(), "contentText": content,
                  "sourceUrl": "https://zc.cnbm.com.cn/epoint-sso/default/codelogin"}
        connector = CnbmProcurementConnector(transport=lambda request: _json(
            detail if request.body is None else {"records": [_listing()]}))
        result = connector.read(ReadRequest(url=NOTICE_URL), ConnectorContext(now="2026-11-29T04:30:00Z"))
        ident = result.documents[0].document.identifiers
        self.assertEqual(ident["procurement_file_access"], "publisher_login")
        self.assertEqual([item["url"] for item in ident["procurement_attachments"]],
                         ["https://c.cnbm.com.cn/published/tech.pdf"])
