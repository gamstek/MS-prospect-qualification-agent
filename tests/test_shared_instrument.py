from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit

from mca_harness.domain import AccessLevel, DocType, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.shared_instrument import SharedInstrumentConnector


CATALOG_AJAX = "https://alpha.example/genee/category/instrument"
CATALOG_HTML = "https://beta.example/dlut/category/equipment"
DETAIL_AJAX = "https://alpha.example/genee/ajax/campus/equipment/view/100"
DETAIL_HTML = "https://beta.example/dlut/equipment/218"


def _html(text: str, *, url: str = "") -> HttpResponse:
    return HttpResponse(200, text.encode(), headers={"content-type": "text/html; charset=utf-8"}, url=url)


class SharedInstrumentTests(unittest.TestCase):
    def setUp(self):
        rules = {"directories": [
            {"units": ["示例大学"], "catalog": CATALOG_AJAX, "adapter": "genee_ajax"},
            {"units": ["测试大学"], "catalog": CATALOG_HTML, "adapter": "genee_html"},
        ]}
        self.ctx = ConnectorContext(
            config=SimpleNamespace(sources={"S08": SimpleNamespace(supports=rules)}),
            policy=SimpleNamespace(domain_allowed=lambda url: urlsplit(url).hostname in {"alpha.example", "beta.example"}),
            run_id="R-FIXTURE", now="2026-11-29T04:00:00Z")

    def test_catalog_uses_public_ajax_with_bounded_second_term(self):
        calls = []
        charges = []

        def transport(request):
            calls.append(request)
            if len(calls) == 1:
                return _html('<div data-more="-1"></div>')
            return _html('''<a href="gini-ajax:ajax/campus/equipment/view/100">力学测试系统</a>
                <a href="gini-ajax:ajax/campus/equipment/view/100">重复</a>
                <a href="gini-ajax:ajax/campus/equipment/sample/100">送样</a>
                <a href="https://outside.example/genee/ajax/campus/equipment/view/200">外域</a>''')

        self.ctx.reserve_request = lambda: charges.append(1) or True
        tool = SharedInstrumentConnector(transport=transport)
        result = tool.search(SearchRequest(query="示例大学 力学", track="academic", card_id="Q04",
                                           entity={"primary_unit": "示例大学"},
                                           filters={"instrument_terms": ["热膨胀", "力学"]}), self.ctx)
        self.assertEqual(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 2)
        self.assertEqual(charges, [1])
        self.assertEqual([(call.method, parse_qs(call.body.decode())["ajax_form[keywords]"][0]) for call in calls],
                         [("POST", "热膨胀"), ("POST", "力学")])
        item, = result.items
        self.assertEqual(item.url, DETAIL_AJAX)
        self.assertEqual(item.identifiers["facility_record_id"], "100")
        self.assertEqual(item.identifiers["catalog_institution"], "示例大学")

    def test_read_title_comes_from_device_section_and_does_not_impute_dates(self):
        body = '''<html><title>大型仪器设备共享管理系统</title><nav>
            <div class="title">通知公告</div><p>通知公告</p><p>通知公告</p></nav>
            <div class="equipment_basic_info"><div class="title">X射线衍射仪（布鲁克）</div>
            <div>联系电话</div><div>01000000000</div><div>型号</div><div>D8</div>
            <div>仪器编号</div><div>XX22</div><div>购置日期</div><div>2014-02-28</div>
            <div>入网日期</div><div>2019-03-19</div></div></html>'''
        tool = SharedInstrumentConnector(transport=lambda _: _html(body))
        result = tool.read(ReadRequest(DETAIL_HTML, source_id="S08"), self.ctx)
        self.assertEqual(result.status, ObsStatus.OK)
        archived, = result.documents
        self.assertEqual(archived.document.title, "X射线衍射仪(布鲁克)")
        self.assertEqual(archived.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertEqual(archived.document.doc_type, DocType.FACILITY_NOTICE)
        self.assertIsNone(archived.document.publish_date)
        self.assertEqual(archived.document.fetched_at, self.ctx.now)
        self.assertEqual(archived.document.identifiers["facility_model"], "D8")
        self.assertTrue(archived.text.startswith("设备名称：X射线衍射仪(布鲁克)\n规格型号：D8\n设备编号：XX22"))
        self.assertIn("2019-03-19", archived.text)
        self.assertNotIn("01000000000", archived.text)

    def test_html_catalog_is_get_and_labeled_shared_inventory(self):
        calls = []

        def transport(request):
            calls.append(request)
            return _html('<a href="https://beta.example/dlut/equipment/218">X射线衍射仪</a>')

        tool = SharedInstrumentConnector(transport=transport)
        result = tool.search(SearchRequest(query="测试大学 X射线衍射仪", track="academic", card_id="Q03",
                                           entity={"primary_unit": "测试大学"}), self.ctx)
        self.assertEqual(result.status, ObsStatus.OK)
        self.assertEqual(calls[0].method, "GET")
        self.assertEqual(parse_qs(urlsplit(calls[0].url).query)["keywords"], ["X射线衍射仪"])
        self.assertEqual(result.items[0].identifiers["facility_scope"], "shared_inventory")

    def test_non_record_and_wrong_redirect_are_blocked(self):
        rejected = SharedInstrumentConnector(transport=lambda _: self.fail("provider must not be contacted"))
        for url in (CATALOG_HTML, DETAIL_AJAX.replace("/view/", "/sample/"), DETAIL_AJAX + "?token=value"):
            result = rejected.read(ReadRequest(url, source_id="S08"), self.ctx)
            self.assertEqual(result.status, ObsStatus.BLOCKED)
            self.assertEqual(result.request_count, 0)
        redirected = SharedInstrumentConnector(transport=lambda _: _html("other", url=DETAIL_AJAX.replace("100", "101")))
        result = redirected.read(ReadRequest(DETAIL_AJAX, source_id="S08"), self.ctx)
        self.assertEqual(result.status, ObsStatus.BLOCKED)
