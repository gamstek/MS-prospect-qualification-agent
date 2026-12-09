"""Keep original attachments linked to the exact officially named procurement scope."""

from __future__ import annotations

import io
import json
import unittest
import zipfile
from types import SimpleNamespace

from mca_harness.domain import AccessLevel, DocType, ObsStatus, Track
from mca_harness.runtime.context import ReadingContext
from mca_harness.runtime.context_budget import pack_reading_context
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, build_document
from mca_harness.tools.connectors.guangdong_trading import GuangdongPublicTradingConnector
from mca_harness.tools.connectors.procurement import procurement_attachment_binding
from mca_harness.tools.procurement_attachments import (
    GD_DOWNLOAD, guangdong_procurement_attachments, html_procurement_attachments,
)
from mca_harness.tools.reader import DocumentReader, _procurement_excerpt_ranges
from tests.test_guangdong_trading import NODE, REF, RESULT_ID, public_link


BUYER = "广东星海南岭工程技术有限公司"
FILE_ID = "ab88cd6d-ff7b-4848-b21d-393ca8117fe0"
FILE = f"{GD_DOWNLOAD}/v3/{FILE_ID}?1234"
PARENT_URL = public_link(RESULT_ID, "3C51") + f"&nodeId={NODE}"
PARENT_TEXT = f"项目编号：{REF}\n异议受理部门：{BUYER}"
SCOPE_TEXT = f"项目编号：{REF}\n招标人名称：{BUYER}"


def make_docx() -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as file:
        file.writestr("word/document.xml", """<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
        <w:body><w:p><w:r><w:t>最高投标限价：人民币123.45万元</w:t></w:r></w:p>
        <w:p><w:r><w:t>采购清单</w:t></w:r><w:r><w:t>：温度传感器</w:t></w:r></w:p></w:body></w:document>""")
    return archive.getvalue()


def notice(url: str, text: str, *, attachments=()):
    return build_document(run_id="TEST", source_id="S37", url=url, text=text,
                          doc_type=DocType.PROCUREMENT_NOTICE, access_level=AccessLevel.ARTICLE_TEXT,
                          publish_date="2025-08-29", identifiers={"procurement_attachments": list(attachments)})


class ProcurementAttachmentsTests(unittest.TestCase):
    def test_does_not_treat_foreign_or_login_link_as_an_original_attachment(self):
        rows = html_procurement_attachments("https://www.chengezhao.com/cms/post/a/b/deadbeef/", """
            <a href="/files/one.pdf">技术规格书.pdf</a>
            <a href="//news.example/files/foreign.pdf">外站文件.pdf</a>
            <a href="/user/login">登录后下载招标附件</a>
            <a href="/files/id.pdf">招标人授权代表证明.pdf</a>
            <a href="/files/data.exe">伪装成技术规格.pdf</a>""")
        self.assertEqual([row["url"] for row in rows], ["https://www.chengezhao.com/files/one.pdf"])
        self.assertEqual(rows[0]["attachment_role"], "tender_specification")

    def test_publisher_list_carries_real_wire_format_and_excludes_unrelated_files(self):
        model = [{"noticeFileBOList": [
            {"fileName": "招标人授权代表证明书.PDF", "rowGuid": FILE_ID, "flowId": "1234"},
            {"fileName": "评标报告（公示）.docx", "rowGuid": FILE_ID, "flowId": "1234"},
            {"fileName": "其他项目招标文件.pdf", "url": "https://news.example/files/bad.pdf"},
        ]}]
        payload = {"errcode": 0, "data": {"title": "岑工仪器项目", "publishDate": "2025-08-19 12:00:00",
                   "tradingNoticeColumnModelList": [{"richtext": f"<p>{PARENT_TEXT}</p>"}, *model]}}
        reader = GuangdongPublicTradingConnector(
            transport=lambda _: HttpResponse(200, json.dumps(payload).encode()))
        result = reader.read(ReadRequest(url=PARENT_URL, source_id="S37"), ConnectorContext(run_id="TEST"))
        self.assertIs(result.status, ObsStatus.OK)
        attachments = result.documents[0].document.identifiers["procurement_attachments"]
        self.assertEqual([row["url"] for row in attachments], [FILE])
        self.assertEqual(attachments[0]["expected_type"], "docx")
        self.assertEqual(attachments[0]["attachment_role"], "evaluation")

    def test_binding_needs_same_trade_site_and_reference(self):
        candidate = notice(PARENT_URL, PARENT_TEXT)
        other_ref_url = public_link().replace(REF, REF[:-2] + "77")
        unrelated = notice(other_ref_url, SCOPE_TEXT)
        self.assertIsNone(procurement_attachment_binding(
            candidate, PARENT_TEXT, documents=[unrelated], text_for=lambda _: SCOPE_TEXT))
        scope = notice(public_link(), SCOPE_TEXT)
        self.assertEqual(procurement_attachment_binding(
            candidate, PARENT_TEXT, documents=[scope], text_for=lambda _: SCOPE_TEXT),
            (BUYER, REF, scope.document_id))
        self.assertIsNone(procurement_attachment_binding(
            candidate, PARENT_TEXT + "\n招标人：广东甲有限公司\n招标人：广东乙有限公司",
            documents=[scope], text_for=lambda _: SCOPE_TEXT))

    def _read_fixture(self, grant: dict, *, reserve=True, url=FILE):
        entries = guangdong_procurement_attachments(PARENT_URL, [{"noticeFileBOList": [
            {"fileName": "评标报告（公示）.docx", "rowGuid": FILE_ID, "flowId": "1234"},
        ]}])
        parent = notice(PARENT_URL, PARENT_TEXT, attachments=entries)
        sibling = notice(public_link(), SCOPE_TEXT)
        store = SimpleNamespace(
            find_document=lambda doc_id: parent if doc_id == parent.document_id else None,
            list_documents=lambda _: [sibling, parent],
            get_document_text=lambda doc_id: PARENT_TEXT if doc_id == parent.document_id else SCOPE_TEXT)
        calls = []

        def transport(request):
            calls.append(request)
            if "precheck/" in request.url:
                return HttpResponse(200, json.dumps({"errcode": 0, "data": grant}).encode())
            return HttpResponse(200, make_docx(), url=request.url)

        context = ConnectorContext(run_id="TEST", store=store, reserve_request=lambda: reserve)
        request = ReadRequest(url=url, source_id="S37", expected_type="docx",
                              attachment_parent_id=parent.document_id)
        return DocumentReader(None, transport=transport).read(request, context), calls, parent, sibling

    def test_bounded_download_preserves_linked_date_but_has_no_event_date(self):
        result, calls, parent, scope = self._read_fixture({"allow": True, "needCaptcha": False})
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(calls), result.request_count)
        self.assertTrue(calls[0].url.endswith("/precheck/" + FILE_ID))
        self.assertEqual(calls[1].url, FILE)
        original, = result.documents
        self.assertEqual(original.document.parent_document_id, parent.document_id)
        self.assertEqual(original.document.identifiers["attachment_scope_notice_id"], scope.document_id)
        self.assertEqual(original.document.identifiers["project_ref"], REF)
        self.assertEqual(original.document.identifiers["buyer"], BUYER)
        self.assertEqual(original.document.publish_date, parent.publish_date)
        self.assertIsNone(original.document.event_date)
        self.assertIn("最高投标限价:人民币123.45万元", original.text)
        self.assertNotIn(BUYER, original.text)

    def test_refuses_unlisted_url_and_respects_captcha_or_budget(self):
        for kwargs, expected, count in (
            ({"grant": {"allow": True, "needCaptcha": True}}, "CAPTCHA_CHALLENGE", 1),
            ({"grant": {"allow": True, "needCaptcha": False}, "reserve": False}, "P_BUDGET_EXHAUSTED", 1),
            ({"grant": {}, "url": FILE + "5"}, "PROCUREMENT_ATTACHMENT_UNBOUND", 0),
        ):
            with self.subTest(expected):
                result, calls, _, _ = self._read_fixture(**kwargs)
                self.assertIs(result.status, ObsStatus.BLOCKED)
                self.assertEqual(result.stop_reason, expected)
                self.assertEqual((len(calls), result.request_count), (count, count))

    def test_generic_reader_cannot_download_the_official_binary_without_parent(self):
        result = DocumentReader(None, transport=lambda _: self.fail("unexpected request")).read(
            ReadRequest(url=FILE, source_id="S37"), ConnectorContext(run_id="TEST"))
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "PROCUREMENT_ATTACHMENT_UNBOUND")
        self.assertEqual(result.request_count, 0)

    def test_reading_context_preserves_an_exact_technical_line_from_late_attachment_text(self):
        supply = "2、设备供应:提供满足技术规格要求的全新仪器仪表含自动分析器,压力变送器。"
        limits = "1、性能参数:量程、精度、重复性、响应时间等核心指标须满足施工图。"
        text = "阅标说明\n" * 1000 + "2、预算金额/最高投标限价:¥4,259,970.00元\n" + supply + "\n" + limits
        doc = notice(PARENT_URL, text)
        doc.identifiers["procurement_excerpt_ranges"] = _procurement_excerpt_ranges(text)
        context = ReadingContext(
            documents={doc.document_id: doc}, items=(), texts={doc.document_id: text},
            observation=None, run=SimpleNamespace(run_id="TEST", cutoff_date="2026-11-29"),
            entity=SimpleNamespace(canonical_name=BUYER, primary_unit="", material_direction="仪器仪表"),
            opportunity=SimpleNamespace(opportunity_id="O-TEST", execution_unit=BUYER, site=BUYER,
                                       origin_document_id="", unit_aliases=(), buyer=BUYER,
                                       project_ref=REF, track=Track.INDUSTRY))
        payload = pack_reading_context(context)["documents"][0]
        self.assertNotIn(supply, payload["text"])
        excerpts = payload["procurement_attachment_excerpts"]
        self.assertTrue(any(supply in entry["text"] for entry in excerpts))
        self.assertTrue(any(limits in entry["text"] for entry in excerpts))
