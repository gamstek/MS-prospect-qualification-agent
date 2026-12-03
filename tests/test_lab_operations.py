import io
import unittest
import zipfile

from mca_harness.app import load_rules
from mca_harness.domain import AccessLevel, DocType, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.lab_operations import LabOperationsConnector, public_lab_links
from mca_harness.tools.reader import DocumentReader, extract_document_text
from mca_harness.tools.web_search import SearchHit, SearchQuotaExhaustedError


class LabOperationsTests(unittest.TestCase):
    def setUp(self):
        self.policy = load_rules().policy
        self.url = "https://lab.example.edu.cn/info/procedure.htm"
        self.context = ConnectorContext(run_id="R-LAB-TEST", now="2026-11-29T01:00:00Z", policy=self.policy)

    def test_follows_same_publisher_labelled_public_forms_only(self):
        html = '''<a href="samples.docx">样品交接送样单</a>
        <a href="https://different.edu.cn/sample.docx">送样单</a>
        <a href="admin.jsp">后台登录</a><a href="/unrelated.pdf">首页下载</a>'''
        links = public_lab_links(html, self.url, self.policy)
        self.assertEqual([link["url"] for link in links], ["https://lab.example.edu.cn/info/samples.docx"])
        page = f'<title>示例大学实验室送样须知</title><p>发布日期：2026-10-01</p>{html}'
        reader = DocumentReader(self.policy, transport=lambda request: HttpResponse(
            200, page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}, url=request.url))
        result = reader.read(ReadRequest(url=self.url, source_id="S40", expected_type="facility_notice"), self.context)
        document = result.documents[0].document
        self.assertIs(document.doc_type, DocType.FACILITY_NOTICE)
        self.assertEqual(document.identifiers["lab_links"], links)

    def test_article_links_exclude_menus_and_keep_operational_material(self):
        page = '''<title>分析仪器购置结果公告</title>
        <div class="nav"><a href="/guide/workflow.htm">工作流程</a>
        <a href="/guide/menu-test.htm">测试流程</a></div>
        <nav><a href="/guide/menu-sample.htm">送样流程</a></nav>
        <a href="/guide/workflow.htm">工作流程</a>
        <div class="v_news_content"><p>本公告记载公开采购结果及中标仪器设备明细，设备规格详见下方公告。</p>
        <a href="/info/testing.htm">实验室测试流程</a></div>
        <a href="/files/workflow.pdf">流程</a>'''
        reader = DocumentReader(self.policy, transport=lambda request: HttpResponse(
            200, page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}, url=request.url))
        result = reader.read(ReadRequest(url=self.url, source_id="S40", expected_type="facility_notice"), self.context)
        item = result.documents[0]
        self.assertEqual(item.document.identifiers["html_body_scope"], "class=v_news_content")
        self.assertEqual([link["url"] for link in item.document.identifiers["lab_links"]],
                         ["https://lab.example.edu.cn/info/testing.htm", "https://lab.example.edu.cn/files/workflow.pdf"])
        self.assertNotIn("工作流程", item.text)

    def test_dated_campus_list_is_an_index_without_lab_followups(self):
        url = "https://lab.example.edu.cn/cgzn/gzlc.htm"
        page = '''<title>工作流程-采购信息网</title>
        <div class="nav"><a href="gzlc.htm">工作流程</a></div>
        <ul><li id="line_u14_0"><a href="../info/1068/19400.htm">采购服务指南</a><span>2024-12-30</span></li>
        <li id="line_u14_1"><a href="../info/1068/9586.htm">实验室送样流程</a><span>2023-10-23</span></li>
        <li id="line_u14_2"><a href="https://other.edu.cn/info/1068/9586.htm">外校操作手册</a><span>2023-10-23</span></li>
        </ul><footer>版权所有</footer>'''
        reader = DocumentReader(self.policy, transport=lambda request: HttpResponse(
            200, page.encode("utf-8"), headers={"Content-Type": "text/html; charset=utf-8"}, url=request.url))
        for source in ("S40", "S29"):
            with self.subTest(source=source):
                result = reader.read(ReadRequest(url=url, source_id=source, expected_type="facility_notice"),
                                     self.context)
                self.assertIs(result.status, ObsStatus.OK)
                item = result.documents[0]
                self.assertIs(item.document.access_level, AccessLevel.INDEX)
                self.assertIs(item.document.doc_type, DocType.OTHER)
                self.assertIsNone(item.document.publish_date)
                self.assertEqual(item.text, "采购服务指南 2024-12-30\n实验室送样流程 2023-10-23")
                self.assertEqual(item.document.identifiers["html_index_entries"], [
                    {"title": "采购服务指南", "url": "https://lab.example.edu.cn/info/1068/19400.htm",
                     "publish_date": "2024-12-30"},
                    {"title": "实验室送样流程", "url": "https://lab.example.edu.cn/info/1068/9586.htm",
                     "publish_date": "2023-10-23"},
                ])
                self.assertNotIn("lab_links", item.document.identifiers)
                self.assertNotIn("html_body_scope", item.document.identifiers)
                self.assertNotIn("html_body_fallback", item.document.identifiers)

    def test_institution_lookup_uses_one_bounded_fallback_and_rejects_wrong_scope(self):
        calls = []

        class Provider:
            name = "bocha"

            def search(self, query, **kwargs):
                calls.append(query)
                if len(calls) == 1:
                    return []
                return [SearchHit("示例大学送样要求", "https://noise.example.com/sample.htm"),
                        SearchHit("外校实验室的送样要求", "https://other.edu.cn/sample.htm"),
                        SearchHit("示例大学分析中心送样要求", "https://lab.example.edu.cn/sample.htm")]

        self.context.reserve_request = lambda: True
        result = LabOperationsConnector(provider=Provider()).search(SearchRequest(
            query="示例", track="academic", sources=("S40",),
            entity={"canonical_name": "李甲乙", "primary_unit": "示例大学"}), self.context)
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 2)
        self.assertIn("李甲乙", calls[0])
        self.assertNotIn("李甲乙", calls[1])
        self.assertEqual([item.title for item in result.items], ["示例大学分析中心送样要求"])

    def test_reads_published_docx_template_as_text_without_a_publication_date(self):
        binary = io.BytesIO()
        with zipfile.ZipFile(binary, "w") as archive:
            archive.writestr("word/document.xml", '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>样品交接确认表</w:t></w:r></w:p></w:body></w:document>')
        extracted = extract_document_text(binary.getvalue(), "application/octet-stream", "facility_notice")
        self.assertEqual(extracted["text"], "样品交接确认表")
        self.assertFalse(extracted["publication_dates"])

    def test_named_equipment_topics_keep_a_separate_bounded_query_and_candidate_scope(self):
        queries = []
        hits = [
            [SearchHit("李甲乙课题组开放预约共享设备", "https://lab.example.edu.cn/info/01.htm")],
            [SearchHit("示例大学设备费预算明细", "https://lab.example.edu.cn/info/02.htm")],
            [SearchHit("李甲乙科研宣传", "https://lab.example.edu.cn/info/03.htm"),
             SearchHit("示例大学仪器设备采购意向", "https://www.ccgp.gov.cn/info/04.htm")],
        ]

        class Provider:
            name = "bocha"

            def search(self, query, **kwargs):
                queries.append(query)
                return hits[len(queries) - 1]

        self.context.reserve_request = lambda: True
        result = LabOperationsConnector(provider=Provider()).search(SearchRequest(
            query="示例", card_id="Q04", track="academic", sources=("S40",),
            entity={"canonical_name": "李甲乙", "primary_unit": "示例大学"}), self.context)
        self.assertEqual(result.request_count, 3)
        self.assertTrue(all("李甲乙" in query and "示例大学" in query for query in queries))
        self.assertEqual([item.identifiers["evidence_topic"] for item in result.items],
                         ["shared_instrument", "equipment_budget", "equipment_procurement"])
        self.assertEqual([item.identifiers["candidate_scope"] for item in result.items],
                         ["named_group_lead", "institution_lead", "institution_lead"])

    def test_quota_failure_on_group_search_stops_same_provider_fanout(self):
        calls = []

        class Provider:
            name = "bocha"

            def search(self, query, **kwargs):
                calls.append(query)
                raise SearchQuotaExhaustedError("额度用尽", status=403)

        result = LabOperationsConnector(provider=Provider()).search(SearchRequest(
            query="示例", card_id="Q04", track="academic", sources=("S40",),
            entity={"canonical_name": "李甲乙", "primary_unit": "示例大学"}), self.context)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(result.stop_reason, "SEARCH_QUOTA_EXHAUSTED")
