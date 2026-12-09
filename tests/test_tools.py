"""工具层测试（全离线）。

覆盖 ``docs/CONTRACTS.md`` §4：状态映射、offline 夹具匹配、HTML 抽取、
OpenAlex/Crossref 状态映射（注入传输桩，不访问网络）、manual/MCP 连接器、
注册表的策略/域白名单、幂等去重、预算、有界重试、per_source 合并与观察生成、
``build_registry`` 的离线路由。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mca_harness import util  # noqa: E402
from mca_harness.config import Card, Config, Policy, Source, Thresholds  # noqa: E402
from mca_harness.domain import (  # noqa: E402
    DocType,
    Entity,
    ObsStatus,
    Opportunity,
    QueryTask,
    RC,
    Run,
    ToolObservation,
    Track,
)
from mca_harness.store import Store  # noqa: E402
from mca_harness.events import EventBus, EventType  # noqa: E402
from mca_harness.tools import base  # noqa: E402
from mca_harness.tools.base import (  # noqa: E402
    ConnectorContext,
    HttpRequest,
    HttpResponse,
    ReadRequest,
    SearchRequest,
    SourceStatus,
    ToolResult,
    TransportError,
    build_document,
    build_item,
    classify_http_status,
    combine_status,
    fingerprint_text,
    make_result,
    source_status,
)
from mca_harness.tools.connectors import (  # noqa: E402
    CrossrefConnector,
    DocumentReader,
    DocumentReaderConnector,
    HttpHtmlConnector,
    ManualConnector,
    OfflineConnector,
    OpenAlexConnector,
    PaperMcpConnector,
    parse_mcp_command,
)
from mca_harness.tools.mcp_client import McpCallResult  # noqa: E402
from mca_harness.tools.reader import html_to_text  # noqa: E402
from mca_harness.tools.registry import ToolRegistry  # noqa: E402
from mca_harness.tools import build_registry  # noqa: E402

FIXTURE_ROOT = REPO_ROOT / "fixtures" / "mcp" / "public_events"
NOW = "2026-11-25T00:00:00Z"
RUN_ID = "R-TEST"
OPP_ID = "O-ACA-00001-01"
ENTITY_ID = "E-ACA-00001"

DEFAULT_DOMAINS = [
    "api.openalex.org",
    "openalex.org",
    "api.crossref.org",
    "crossref.org",
    "doi.org",
    "gxpt.dlut.edu.cn",
    "btbu.edu.cn",
    "www.btbu.edu.cn",
    "cninfo.com.cn",
    "static.cninfo.com.cn",
    "ggzy.gov.cn",
    "www.ggzy.gov.cn",
    "orcid.org",
    "ror.org",
    "gsxt.gov.cn",
    "www.gsxt.gov.cn",
    # 测试桩用的保留域名（blocked.example 故意不在名单内）
    "example.invalid",
    "news.example",
    "forbidden.example",
    "limited.example",
    "timeout.example",
    "blank.example",
    "captcha.example",
    "pdf.example",
    "long.example",
    "api.example",
]


# --------------------------------------------------------------------------- #
# builders
# --------------------------------------------------------------------------- #
def make_sources() -> dict[str, Source]:
    raw = [
        {
            "source_id": "S01", "name": "ORCID", "url": "https://orcid.org/",
            "connector": "manual", "access": "public_web", "access_level": "metadata",
            "supports": {"entities": ["person"]}, "doc_types": ["paper"],
            "enabled_by_default": True,
        },
        {
            "source_id": "S02", "name": "ROR 机构注册表", "url": "https://ror.org/registry",
            "connector": "manual", "access": "public_web", "access_level": "metadata",
            "supports": {"entities": ["institution"]}, "doc_types": ["other"],
            "enabled_by_default": True,
        },
        {
            "source_id": "S03", "name": "OpenAlex", "url": "https://api.openalex.org/works",
            "connector": "openalex", "access": "api", "access_level": "abstract",
            "supports": {"entities": ["work"], "per_source_limit": 100},
            "doc_types": ["paper"], "enabled_by_default": True,
        },
        {
            "source_id": "S04", "name": "Crossref REST", "url": "https://api.crossref.org/works",
            "connector": "crossref", "access": "api", "access_level": "metadata",
            "supports": {"entities": ["work"], "per_source_limit": 100},
            "doc_types": ["paper"], "enabled_by_default": True,
        },
        {
            "source_id": "S08", "name": "共享仪器平台", "url": "https://gxpt.dlut.edu.cn/",
            "connector": "offline", "access": "public_web", "access_level": "full_text",
            "supports": {"entities": ["facility"], "per_source_limit": 10},
            "doc_types": ["facility_notice"], "enabled_by_default": True,
        },
        {
            "source_id": "S10", "name": "全国公共资源交易平台",
            "url": "https://www.ggzy.gov.cn/", "connector": "offline",
            "access": "public_web", "access_level": "full_text",
            "supports": {"entities": ["buyer", "project"], "per_source_limit": 10},
            "doc_types": ["procurement_notice"], "enabled_by_default": True,
        },
        {
            "source_id": "S11", "name": "巨潮资讯", "url": "https://www.cninfo.com.cn/",
            "connector": "manual", "access": "public_web", "access_level": "metadata",
            "supports": {"entities": ["issuer"]}, "doc_types": ["annual_report"],
            "enabled_by_default": True,
        },
        {
            "source_id": "S12", "name": "国家企业信用信息公示系统",
            "url": "https://www.gsxt.gov.cn/", "connector": "manual",
            "access": "manual", "access_level": "metadata",
            "supports": {"entities": ["legal_entity"]}, "doc_types": ["other"],
            "enabled_by_default": True,
        },
        {
            "source_id": "S27", "name": "SiLA 官方标准", "url": "https://sila-standard.com/",
            "connector": "manual", "access": "public_web", "access_level": "metadata",
            "supports": {"entities": ["interface"]}, "doc_types": ["standard"],
            "enabled_by_default": True,
        },
    ]
    return {item["source_id"]: Source.from_dict(item) for item in raw}


def make_cards() -> dict[str, Card]:
    raw = [
        {
            "card_id": "Q02", "task": "机制与实物边界", "track": "both",
            "source_ids": ["S03", "S04"],
            "query_templates": {
                "zh": "“{name}” {material} 高通量／组合材料",
                "en": "{author} + {material} + high-throughput",
            },
            "expected_facts": ["实际实验承担方"], "misjudgments": ["模拟"],
            "judgment_keys": ["DIR-PARTIAL"], "stages": ["planning", "executing"],
            "priority": 2, "max_results": 5, "target_gap": "方向与实物边界",
            "stop_conditions": [], "requires_fields": ["entity.canonical_name"],
        },
        {
            "card_id": "Q04", "task": "共享仪器与排期", "track": "both",
            "source_ids": ["S08"],
            "query_templates": {"zh": "“{unit}” {instrument} 预约／送样"},
            "expected_facts": ["实际周转"], "misjudgments": ["预约规则"],
            "judgment_keys": ["PAIN-RULE-ONLY"], "stages": ["executing"],
            "priority": 2, "max_results": 5, "target_gap": "使用周转",
            "stop_conditions": [], "requires_fields": [],
        },
        {
            "card_id": "Q14", "task": "采购意向", "track": "industry",
            "source_ids": ["S11"],
            "query_templates": {"zh": "“{buyer}” {instrument} 采购意向"},
            "expected_facts": ["采购窗口"], "misjudgments": ["集团口径"],
            "judgment_keys": ["WIL-TASK"], "stages": ["executing"],
            "priority": 3, "max_results": 5, "target_gap": "采购窗口",
            "stop_conditions": [], "requires_fields": [],
        },
    ]
    return {item["card_id"]: Card.from_dict(item) for item in raw}


def make_config(*, policy_raw: dict | None = None,
                budgets: dict | None = None) -> Config:
    policy_data = {
        "permissions": {"public_search": True, "internal_docs_read": False},
        "tool_allowlist": ["search_papers", "search_records", "read_document"],
        "allowed_domains": list(DEFAULT_DOMAINS),
    }
    if policy_raw:
        policy_data.update(policy_raw)
    return Config(
        root=Path("."),
        manifest={},
        cards=make_cards(),
        sources=make_sources(),
        rubric=None,
        thresholds=Thresholds(
            version="test",
            raw={"budgets": budgets or {"requests_per_opportunity": 12,
                                        "requests_per_run": 600}},
        ),
        policy=Policy(version="test", raw=policy_data),
        playbooks={},
        scenarios={},
        report_map={},
        device_table=None,
        digest="test-digest",
        versions={"config": "test"},
        raw={},
    )


def make_entity() -> Entity:
    return Entity(
        entity_id=ENTITY_ID,
        run_id=RUN_ID,
        track=Track.ACADEMIC,
        canonical_name="张三",
        primary_unit="北京工商大学",
        material_direction="电池材料",
    )


def make_opportunity() -> Opportunity:
    return Opportunity(
        opportunity_id=OPP_ID,
        run_id=RUN_ID,
        entity_id=ENTITY_ID,
        track=Track.ACADEMIC,
        execution_unit="北京工商大学大型仪器设备共享中心",
        experiment_stage="待定位",
    )


def make_task(**overrides) -> QueryTask:
    data = {
        "task_id": "T-0001",
        "run_id": RUN_ID,
        "opportunity_id": OPP_ID,
        "card_id": "Q02",
        "target_gap": "方向与实物边界",
        "tool": "search_papers",
        "sources": ("S03",),
        "params": {"query": "北京工商大学 XRD 共享中心 试运行"},
        "budget_requests": 1,
        "query_version": 1,
        "idempotency_key": "IDEM-0001",
    }
    data.update(overrides)
    return QueryTask(**data)


class ToolLayerTestCase(unittest.TestCase):
    """公共夹具：临时账本 + 固定 config/policy/now。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="mca-tools-test-",
                                               ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "ledger.sqlite").connect()
        self.addCleanup(self.store.close)
        self.run = Run(run_id=RUN_ID, cutoff_date="2026-11-25",
                       created_at="2026-11-25T00:00:00Z")
        self.store.create_run(self.run)
        self.config = make_config()
        self.policy = self.config.policy
        self.entity = make_entity()
        self.opportunity = make_opportunity()
        self.sleeps: list[float] = []

    # -- helpers ---------------------------------------------------------- #
    def ctx(self, *, offline_only: bool = False, run_id: str = RUN_ID,
            config: Config | None = None) -> ConnectorContext:
        config = config or self.config
        return ConnectorContext(
            config=config, policy=config.policy, store=self.store,
            now=NOW, run_id=run_id, offline_only=offline_only,
        )

    def registry(self, connectors=None, *, offline_only: bool = False,
                 config: Config | None = None) -> ToolRegistry:
        config = config or self.config
        registry = ToolRegistry(
            config, config.policy, self.store, connectors or {},
            offline_only=offline_only, sleep=self.sleeps.append)
        self.addCleanup(registry.close)
        return registry

    def search_ok(self, source_id: str = "S03", *, title: str = "XRD 试运行通知",
                  url: str = "https://www.btbu.edu.cn/mock/xrd.html",
                  with_document: bool = False,
                  tool: str = "search_papers") -> ToolResult:
        item = build_item(
            title=title, url=url, publisher="北京工商大学", source_id=source_id,
            source_family="btbu:facility-center:xrd", publish_date="2025-01-10",
            doc_type="facility_notice", access_level="full_text",
            snippet="送样请至少提前3天预约", rank=1,
        )
        documents = []
        if with_document:
            document = build_document(
                run_id=RUN_ID, source_id=source_id, url=url,
                text="学校大型仪器设备共享中心XRD开放试运行，送样请至少提前3天预约。",
                publisher="北京工商大学", title=title, doc_type="facility_notice",
                source_family="btbu:facility-center:xrd", publish_date="2025-01-10",
                access_level="full_text",
            )
            documents = [base.ToolDocument(document=document, text=(
                "学校大型仪器设备共享中心XRD开放试运行，送样请至少提前3天预约。"))]
        return make_result(
            tool, ObsStatus.OK, items=[item],
            per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
            documents=documents,
        )

    def degraded(self, source_id: str = "S03", error: str = "timeout") -> ToolResult:
        return make_result(
            "search_papers", ObsStatus.DEGRADED,
            per_source={source_id: source_status(source_id, ObsStatus.DEGRADED,
                                                 error=error)},
            error=error, stop_reason=RC.S_TOOL_FAILED,
        )

    def empty(self, source_id: str = "S03") -> ToolResult:
        return make_result(
            "search_papers", ObsStatus.EMPTY,
            per_source={source_id: source_status(source_id, ObsStatus.EMPTY, count=0)},
        )


class ScriptedConnector:
    """按脚本返回结果/抛异常的假连接器（测试分派、重试、预算用）。"""

    def __init__(self, *, name: str = "search_papers", source_ids=("S03",),
                 outcomes=None, connector_type: str = "scripted") -> None:
        self.name = name
        self.source_ids = tuple(source_ids)
        self.connector_type = connector_type
        self.outcomes = list(outcomes or [])
        self.search_calls: list[SearchRequest] = []
        self.read_calls: list[ReadRequest] = []

    def capability(self) -> dict:
        return {"tool": self.name, "connector": self.connector_type,
                "source_ids": list(self.source_ids)}

    def _next(self, calls: list, outcome):
        calls.append(outcome)
        if not self.outcomes:
            raise AssertionError("ScriptedConnector 没有更多脚本结果")
        result = self.outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        self.search_calls.append(request)
        if not self.outcomes:
            raise AssertionError("ScriptedConnector 没有更多脚本结果")
        result = self.outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        self.read_calls.append(request)
        if not self.outcomes:
            raise AssertionError("ScriptedConnector 没有更多脚本结果")
        result = self.outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class FakeTransport:
    """注入的 HTTP 传输：按 URL 子串返回 HttpResponse 或抛异常。"""

    def __init__(self, routes) -> None:
        self.routes = list(routes)
        self.calls: list[HttpRequest] = []

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request)
        for needle, outcome in self.routes:
            if needle in request.url:
                if isinstance(outcome, Exception):
                    raise outcome
                if callable(outcome):
                    return outcome(request)
                return outcome
        raise AssertionError(f"FakeTransport 未匹配 URL: {request.url}")

    def json_response(self, payload, status: int = 200) -> HttpResponse:
        return HttpResponse(
            status=status,
            body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"content-type": "application/json; charset=utf-8"},
            url="https://example.invalid",
        )


def json_http(payload, status: int = 200) -> HttpResponse:
    return HttpResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"content-type": "application/json; charset=utf-8"},
    )


def html_http(html: str, status: int = 200,
              content_type: str = "text/html; charset=utf-8") -> HttpResponse:
    return HttpResponse(status=status, body=html.encode("utf-8"),
                        headers={"content-type": content_type})


# --------------------------------------------------------------------------- #
# 1. 数据结构 / 状态映射
# --------------------------------------------------------------------------- #
class HttpTransportTest(unittest.TestCase):
    def test_raw_unicode_attachment_encodes_the_request_and_preserves_original_url(self) -> None:
        raw = (
            "https://example.invalid/UploadFiles/ArticleAttachments/【NEW】分析测试委托单.doc"
            "?response-content-type=application/octet-stream&filter[]=中文&path=a%2Fb&plus=x+y"
        )

        def open_wire_request(request: Request, *, timeout: float) -> mock.MagicMock:
            parts = urlsplit(request.full_url)
            self.assertIn("/%E3%80%90NEW%E3%80%91", parts.path)
            self.assertIn("path=a%2Fb", parts.query)
            self.assertIn("filter[]=%E4%B8%AD%E6%96%87", parts.query)
            self.assertEqual(parse_qs(parts.query)["plus"], ["x y"])
            connection = HTTPConnection(parts.hostname, timeout=timeout)
            try:
                # putrequest encodes the actual request line and does not connect.
                connection.putrequest(request.get_method(), request.selector)
            finally:
                connection.close()
            result = mock.MagicMock()
            result.__enter__.return_value = result
            result.status, result.headers = 200, {}
            result.read.return_value, result.geturl.return_value = b"fixture", request.full_url
            return result

        with mock.patch("urllib.request.urlopen", side_effect=open_wire_request) as opener:
            result = base.urllib_transport(HttpRequest(raw))
        self.assertEqual(opener.call_count, 1)
        self.assertEqual((result.status, result.body, result.url), (200, b"fixture", raw))


class StatusMappingTest(unittest.TestCase):
    def per_source(self, *statuses):
        return {f"S{i:02d}": SourceStatus(source_id=f"S{i:02d}", status=str(value))
                for i, value in enumerate(statuses, start=1)}

    def test_all_healthy_with_items_is_ok(self):
        result = combine_status(self.per_source("ok", "empty"), item_count=2)
        self.assertIs(result, ObsStatus.OK)

    def test_all_healthy_without_items_and_claimed_ok_is_ok(self):
        # 连接器明确声明 ok（成功）时即使 0 条也按成功来源聚合
        result = combine_status(self.per_source("ok", "empty"), item_count=0)
        self.assertIs(result, ObsStatus.OK)

    def test_all_healthy_without_items_is_empty(self):
        result = combine_status(self.per_source("empty", "empty"), item_count=0)
        self.assertIs(result, ObsStatus.EMPTY)

    def test_healthy_plus_failed_with_items_is_partial(self):
        result = combine_status(self.per_source("ok", "blocked"), item_count=1)
        self.assertIs(result, ObsStatus.PARTIAL)

    def test_healthy_claimed_ok_plus_failed_without_items_is_partial(self):
        result = combine_status(self.per_source("ok", "blocked"), item_count=0)
        self.assertIs(result, ObsStatus.PARTIAL)

    def test_healthy_plus_failed_without_items_is_unknown_empty(self):
        result = combine_status(self.per_source("empty", "degraded"), item_count=0)
        self.assertIs(result, ObsStatus.UNKNOWN_EMPTY)

    def test_all_blocked_is_blocked(self):
        self.assertIs(combine_status(self.per_source("blocked", "blocked"), item_count=0),
                      ObsStatus.BLOCKED)

    def test_all_degraded_is_degraded(self):
        self.assertIs(combine_status(self.per_source("degraded", "degraded"), item_count=0),
                      ObsStatus.DEGRADED)

    def test_blocked_and_degraded_is_blocked(self):
        self.assertIs(combine_status(self.per_source("degraded", "blocked"), item_count=0),
                      ObsStatus.BLOCKED)

    def test_no_sources_is_blocked_not_empty(self):
        self.assertIs(combine_status({}, item_count=0), ObsStatus.BLOCKED)

    def test_unknown_status_string_is_not_empty(self):
        result = combine_status({"S01": SourceStatus(source_id="S01", status="weird")},
                                item_count=0)
        self.assertIs(result, ObsStatus.DEGRADED)

    def test_classify_http_status(self):
        self.assertIs(classify_http_status(200), ObsStatus.OK)
        self.assertIs(classify_http_status(204), ObsStatus.OK)
        self.assertIs(classify_http_status(403), ObsStatus.BLOCKED)
        self.assertIs(classify_http_status(401), ObsStatus.BLOCKED)
        self.assertIs(classify_http_status(404), ObsStatus.BLOCKED)
        self.assertIs(classify_http_status(429), ObsStatus.DEGRADED)
        self.assertIs(classify_http_status(500), ObsStatus.DEGRADED)
        self.assertIs(classify_http_status(503), ObsStatus.DEGRADED)

    def test_retryable_only_for_degraded(self):
        self.assertTrue(base.retryable(make_result("t", ObsStatus.DEGRADED)))
        for status in (ObsStatus.OK, ObsStatus.EMPTY, ObsStatus.UNKNOWN_EMPTY,
                       ObsStatus.PARTIAL, ObsStatus.BLOCKED):
            self.assertFalse(base.retryable(make_result("t", status)))

    def test_aggregate_keeps_failure_instead_of_folding_to_empty(self):
        ok = make_result("search_papers", ObsStatus.OK,
                         items=[build_item(title="命中", url="https://a.example/1")],
                         per_source={"S03": source_status("S03", ObsStatus.OK, count=1)})
        failed = make_result("search_papers", ObsStatus.DEGRADED,
                             per_source={"S04": source_status(
                                 "S04", ObsStatus.DEGRADED, error="429")},
                             error="429", stop_reason=RC.S_TOOL_FAILED)
        merged = base.aggregate_results("search_papers", [ok, failed])
        self.assertIs(merged.status, ObsStatus.PARTIAL)
        self.assertEqual(len(merged.items), 1)
        self.assertEqual(merged.per_source["S04"].status, "degraded")
        self.assertIn("429", merged.error or "")

    def test_content_addressed_document_id(self):
        doc_a = build_document(run_id="R", source_id="S03",
                               url="https://a.example/1", text="同一段正文")
        doc_b = build_document(run_id="R", source_id="S04",
                               url="https://b.example/2", text="同一段正文")
        self.assertEqual(doc_a.document_id, doc_b.document_id)
        self.assertEqual(doc_a.content_fingerprint, fingerprint_text("同一段正文"))
        doc_c = build_document(run_id="R", source_id="S03",
                               url="https://a.example/1", text="另一段正文")
        self.assertNotEqual(doc_a.document_id, doc_c.document_id)
        self.assertEqual(fingerprint_text(" A  B "), fingerprint_text("A B"))


# --------------------------------------------------------------------------- #
# 2. offline 连接器
# --------------------------------------------------------------------------- #
class OfflineConnectorTest(ToolLayerTestCase):
    def connector(self) -> OfflineConnector:
        return OfflineConnector(fixture_root=FIXTURE_ROOT)

    def test_search_matches_keywords_and_returns_document(self):
        connector = self.connector()
        result = connector.search(SearchRequest(
            query="北京工商大学 XRD 共享中心 试运行", sources=("S08",), max_results=5,
            entity={"canonical_name": "北京工商大学"},
            opportunity={"execution_unit": "北京工商大学大型仪器设备共享中心"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(result.items), 1)
        item = result.items[0]
        self.assertEqual(item.source_id, "S08")
        self.assertEqual(item.title, "大型仪器设备共享中心XRD试运行通知")
        self.assertEqual(item.url, "https://www.btbu.edu.cn/mock/xrd-notice.html")
        self.assertEqual(item.doc_type, "facility_notice")
        self.assertEqual(item.access_level, "full_text")
        self.assertEqual(item.publish_date, "2025-01-10")
        self.assertEqual(item.event_date, "2025-01-15")
        # claims 夹具（对象包装）必须完整放进 raw["claims"]
        self.assertEqual(len(item.raw.get("claims") or []), 2)
        self.assertEqual(item.raw["claims"][0]["judgment_key"], "PAIN-RULE-ONLY")
        # 文档：内容寻址 + meta 字段
        self.assertEqual(len(result.documents), 1)
        tool_document = result.documents[0]
        document = tool_document.document
        self.assertIn("X射线衍射仪", tool_document.text)
        self.assertEqual(document.run_id, RUN_ID)
        self.assertEqual(document.source_id, "S08")
        self.assertEqual(document.publisher, "北京工商大学")
        self.assertEqual(document.publish_date, "2025-01-10")
        self.assertEqual(document.event_date, "2025-01-15")
        self.assertEqual(document.access_level.value, "full_text")
        self.assertEqual(document.source_family, "btbu:facility-center:xrd-trial")
        self.assertEqual(document.fetched_at, "2026-11-25T07:00:00Z")
        self.assertEqual(document.content_fingerprint, fingerprint_text(tool_document.text))
        self.assertEqual(document.document_id,
                         util.make_id("D", RUN_ID, document.content_fingerprint))
        self.assertEqual(item.raw["document_id"], document.document_id)
        self.assertEqual(result.per_source["S08"].status, "ok")

    def test_search_matches_english_and_claims_wrapper(self):
        result = self.connector().search(
            SearchRequest(query="万华化学 高通量 自动化平台", sources=("S11",),
                          entity={"canonical_name": "万华化学集团股份有限公司"}),
            self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.items[0].source_id, "S11")
        document = result.documents[0].document
        self.assertEqual(document.related_document_ids, ("PE-MOCK-WANHUA-FOLLOWUP",))
        self.assertEqual(len(result.items[0].raw["claims"]), 1)
        self.assertEqual(result.items[0].raw["claims"][0]["claim_scope"], "group")

    def test_search_no_match_is_explicitly_empty(self):
        result = self.connector().search(
            SearchRequest(query="完全无关的量子计算低温制冷机", sources=("S08",),
                          entity={"canonical_name": "完全不存在的主体"}),
            self.ctx())
        self.assertIs(result.status, ObsStatus.EMPTY)
        self.assertEqual(result.items, [])
        self.assertEqual(result.per_source["S08"].status, "empty")

    def test_subject_gate_entity_name_only(self):
        connector = self.connector()
        btbu = connector.search(SearchRequest(
            query="高通量 XRD 共享中心 试运行", sources=("S08",),
            entity={"canonical_name": "北京工商大学"},
            opportunity={"execution_unit": "北京工商大学大型仪器设备共享中心"},
        ), self.ctx())
        self.assertEqual([item.source_id for item in btbu.items], ["S08"])
        wanhua = connector.search(SearchRequest(
            query="高通量 XRD 共享中心 试运行", sources=("S11",),
            entity={"canonical_name": "万华化学集团股份有限公司"},
            opportunity={"execution_unit": "万华化学集团股份有限公司"},
        ), self.ctx())
        self.assertEqual([item.source_id for item in wanhua.items], ["S11"])
        cas = connector.search(SearchRequest(
            query="高通量 XRD 自动化 采购", sources=("S10",),
            entity={"canonical_name": "中国科学院物理研究所"},
        ), self.ctx())
        self.assertEqual([item.source_id for item in cas.items], ["S10"])

    def test_subject_gate_project_number_has_priority(self):
        connector = self.connector()
        result = connector.search(SearchRequest(
            query="高通量 自动化 XRD 更正公告", sources=("S10",),
            entity={},
            opportunity={"project_ref": "OITC-G260571611"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(result.items), 1)
        self.assertEqual(result.items[0].source_id, "S10")
        self.assertEqual(result.items[0].raw["claims"][0]["judgment_key"],
                         "WIL-WINDOW-CLOSED")
        self.assertEqual(result.per_source["S10"].count, 1)

    def test_subject_gate_falls_back_to_keywords_without_subject(self):
        result = self.connector().search(
            SearchRequest(query="万华化学 高通量", sources=("S11",)), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertIn("S11", [item.source_id for item in result.items])

    def test_missing_fixture_root_is_degraded_not_empty(self):
        connector = OfflineConnector(fixture_root=Path(self.tmp.name) / "nope")
        result = connector.search(SearchRequest(query="XRD", sources=("S08",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertIn("夹具", result.error or "")
        self.assertEqual(result.stop_reason, "FIXTURES_MISSING")

    def test_unreadable_fixture_meta_is_degraded(self):
        root = Path(self.tmp.name) / "events"
        bad = root / "PE-BAD"
        bad.mkdir(parents=True)
        (bad / "meta.json").write_text("{not json", encoding="utf-8")
        connector = OfflineConnector(fixture_root=root)
        result = connector.search(SearchRequest(query="XRD", sources=("S08",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.stop_reason, "FIXTURES_INVALID")

    def test_partially_unreadable_fixtures_still_return_hits(self):
        root = Path(self.tmp.name) / "events"
        good = root / "PE-GOOD"
        good.mkdir(parents=True)
        (good / "meta.json").write_text(json.dumps({
            "event_id": "PE-GOOD", "source_id": "S08", "url": "https://gxpt.dlut.edu.cn/x",
            "publisher": "DUT", "title": "XRD 共享中心送样通知",
            "doc_type": "facility_notice", "access_level": "full_text",
            "keywords": ["XRD", "共享中心"], "entities": [], "related_event_ids": [],
        }), encoding="utf-8")
        (good / "text.txt").write_text("XRD 共享中心开放送样预约。", encoding="utf-8")
        bad = root / "PE-BAD"
        bad.mkdir()
        (bad / "meta.json").write_text("{", encoding="utf-8")
        connector = OfflineConnector(fixture_root=root)
        result = connector.search(SearchRequest(query="XRD 共享中心"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(result.items), 1)
        self.assertTrue(result.error)

    def test_search_respects_max_results(self):
        result = self.connector().search(
            SearchRequest(query="高通量 自动化 共享中心 XRD 万华", max_results=1),
            self.ctx())
        self.assertEqual(len(result.items), 1)

    # -- 卡片—来源一致性（Lead 集成修 4）--------------------------------- #
    def test_requested_identity_sources_do_not_return_annual_report(self):
        """Q01（S01/S02/S12 身份类来源）不得命中 S11 万华年报夹具。"""
        result = self.connector().search(SearchRequest(
            query="万华化学 高通量 自动化 年报 研发投入",
            sources=("S01", "S02", "S12"),
            entity={"canonical_name": "万华化学集团股份有限公司"},
            opportunity={"execution_unit": "万华化学集团股份有限公司"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.EMPTY)
        self.assertEqual(result.items, [])
        self.assertEqual(result.documents, [])
        self.assertEqual(set(result.per_source), {"S01", "S02", "S12"})
        self.assertTrue(all(entry.status == "empty" for entry in result.per_source.values()))

    def test_paper_sources_do_not_return_annual_report(self):
        """Q02（S03/S04 论文类来源）只返回论文类夹具，不返回 S11 年报。"""
        result = self.connector().search(SearchRequest(
            query="modular robotic autonomous materials screening",
            sources=("S03", "S04"),
            entity={"canonical_name": "University of Liverpool"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        item_sources = {item.source_id for item in result.items}
        self.assertTrue(item_sources <= {"S03", "S04"})
        event_ids = {item.raw.get("event_id") for item in result.items}
        self.assertNotIn("PE-MOCK-WANHUA-2026-03-20", event_ids)
        self.assertIn("PE-MOCK-PAPER-2026-01-20", event_ids)
        self.assertNotIn("S11", result.per_source)
        self.assertFalse(any(doc.document.source_id == "S11"
                             for doc in result.documents))

    def test_annual_report_source_returns_annual_report_fixture(self):
        """Q08（S11/S12…）可以返回 S11 年报，但没有夹具的 S12 记 empty。"""
        result = self.connector().search(SearchRequest(
            query="高通量 自动化平台 研发投入",
            sources=("S11", "S12"),
            entity={"canonical_name": "万华化学集团股份有限公司"},
            opportunity={"execution_unit": "万华化学集团股份有限公司"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in result.items], ["S11"])
        self.assertEqual(result.per_source["S11"].status, "ok")
        self.assertEqual(result.per_source["S12"].status, "empty")

    def test_procurement_source_requires_subject_or_project_match(self):
        """Q15（S09/S10/S21/S23）只在采购主体/项目号命中时返回 ccgp 夹具。"""
        matched = self.connector().search(SearchRequest(
            query="高通量 自动化 XRD 更正公告",
            sources=("S09", "S10", "S21", "S23"),
            entity={"canonical_name": "中国科学院物理研究所"},
            opportunity={"project_ref": "OITC-G260571611"},
        ), self.ctx())
        self.assertIs(matched.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in matched.items], ["S10"])
        unmatched = self.connector().search(SearchRequest(
            query="高通量 自动化 XRD 更正公告",
            sources=("S09", "S10", "S21", "S23"),
            entity={"canonical_name": "完全无关的采购单位"},
        ), self.ctx())
        self.assertIs(unmatched.status, ObsStatus.EMPTY)
        self.assertEqual(unmatched.items, [])

    def test_empty_sources_falls_back_to_all_matched_fixtures(self):
        result = self.connector().search(SearchRequest(
            query="万华化学 高通量 自动化",
            entity={"canonical_name": "万华化学集团股份有限公司"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in result.items], ["S11"])

    def test_read_by_fixture_id_and_url(self):
        connector = self.connector()
        by_id = connector.read(ReadRequest(fixture_id="PE-MOCK-BTBU-XRD-2025-01-10"),
                               self.ctx())
        self.assertIs(by_id.status, ObsStatus.OK)
        self.assertEqual(len(by_id.documents), 1)
        by_url = connector.read(ReadRequest(
            url="https://www.btbu.edu.cn/mock/xrd-notice.html"), self.ctx())
        self.assertIs(by_url.status, ObsStatus.OK)
        self.assertEqual(by_url.documents[0].document.document_id,
                         by_id.documents[0].document.document_id)
        missing = connector.read(ReadRequest(fixture_id="PE-NOT-EXIST"), self.ctx())
        self.assertIs(missing.status, ObsStatus.EMPTY)
        unknown_url = connector.read(
            ReadRequest(url="https://unknown.example/page"), self.ctx())
        self.assertIs(unknown_url.status, ObsStatus.BLOCKED)
        self.assertEqual(unknown_url.stop_reason, "OFFLINE_ONLY")

    def test_env_var_overrides_fixture_root(self):
        with mock.patch.dict(os.environ, {"MCA_FIXTURES_DIR": str(FIXTURE_ROOT)}):
            connector = OfflineConnector()
            result = connector.search(SearchRequest(query="XRD 北京工商大学"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)

    def test_capability_reports_fixture_counts(self):
        capability = self.connector().capability()
        self.assertTrue(capability["offline"])
        self.assertEqual(capability["fixture_root"], str(FIXTURE_ROOT))
        self.assertEqual(capability["events"], 4)


# --------------------------------------------------------------------------- #
# 3. HTML / 读原件
# --------------------------------------------------------------------------- #
class DocumentReaderTest(ToolLayerTestCase):
    def reader(self, transport, *, offline_only: bool = False,
               config: Config | None = None) -> DocumentReader:
        config = config or self.config
        return DocumentReader(config.policy, offline_only=offline_only,
                              fixture_root=FIXTURE_ROOT, transport=transport)

    def test_html_extraction_drops_script_and_keeps_paragraphs(self):
        html = """<html><head><title>共享中心通知</title>
        <style>.hidden{display:none}</style></head>
        <body><script>alert('should not appear')</script>
        <h1>关于 XRD 试运行的通知</h1>
        <p>第一段：送样请至少提前3天预约。</p>
        <div>第二段：XRD &amp; 共享平台开放。</div>
        </body></html>"""
        transport = FakeTransport([("example.invalid", html_http(html))])
        result = self.reader(transport).read(
            ReadRequest(url="https://example.invalid/notice", source_id="S08",
                        expected_type="html"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        text = result.documents[0].text
        self.assertNotIn("alert", text)
        self.assertNotIn("display:none", text)
        self.assertIn("第一段", text)
        self.assertIn("XRD & 共享平台", text)
        self.assertEqual(result.documents[0].document.title, "共享中心通知")
        self.assertEqual(result.documents[0].document.locator_kind, "paragraph")
        self.assertEqual(result.documents[0].document.content_fingerprint,
                         fingerprint_text(text))

    def test_html_parser_keeps_title_and_strips_scripts(self):
        title, text = html_to_text(
            "<html><title>T</title><script>x()</script><p>正文 A</p><p>正文 B</p></html>")
        self.assertEqual(title, "T")
        self.assertIn("正文 A", text)
        self.assertIn("正文 B", text)
        self.assertNotIn("x()", text)

    def test_explicit_article_is_extracted_before_the_storage_limit(self):
        page = ("<html><head><title>网站新闻</title>"
                "<meta property='article:published_time' content='2025-10-09'></head><body>"
                "<nav><a>站内导航</a></nav>" + "<div>无关菜单</div>" * 1800
                + "<main><article><h1>仪器开放通知</h1><p>共享平台向课题组开放金属样品热膨胀与力学测试。</p>"
                "<aside>相关文章</aside><footer>返回首页</footer></article></main></body></html>")
        result = self.reader(FakeTransport([("example.invalid", html_http(page))])).read(
            ReadRequest(url="https://example.invalid/notice", source_id="S08", max_chars=80), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        found = result.documents[0]
        self.assertEqual(found.document.title, "仪器开放通知")
        self.assertEqual(found.document.publish_date, "2025-10-09")
        self.assertEqual(found.document.identifiers["html_body_scope"], "article")
        self.assertIn("热膨胀与力学测试", found.text)
        for text in ("无关菜单", "相关文章", "返回首页"):
            self.assertNotIn(text, found.text)
        self.assertIn("无关菜单", html_to_text(page)[1])

    def test_ambiguous_article_page_retains_both_candidates(self):
        page = ("<title>公告目录</title><main>"
                "<article><h1>第一项</h1><p>第一项设备的范围由项目承担单位确认。</p></article>"
                "<article><h1>第二项</h1><p>第二项设备的范围由采购实施单位确认。</p></article></main>")
        result = self.reader(FakeTransport([("example.invalid", html_http(page))])).read(
            ReadRequest(url="https://example.invalid/notices", source_id="S08"), self.ctx())
        found = result.documents[0]
        self.assertEqual(found.document.title, "公告目录")
        self.assertIn("第一项设备", found.text)
        self.assertIn("第二项设备", found.text)
        self.assertNotIn("html_body_scope", found.document.identifiers)
        self.assertEqual(found.document.identifiers["html_body_fallback"], "full_page")
        self.assertIn("整页文本回退", found.document.notes)

    def test_campus_content_ids_extract_only_the_profile_body(self):
        paragraphs = ("示例教师为材料学院教授和博士生导师，负责材料表征实验平台。",
                      "2024年9月1日参与建设开放平台并负责仪器校准与样品制备。")
        expected = "\n".join(paragraphs).replace("，", ",")
        for identifier in ("vsb_content", "vsb_content_4"):
            with self.subTest(identifier=identifier):
                page = ("<title>领军人才</title><div class='nav'>" + "学院站点导航" * 60 + "</div>"
                        "<div class='article'><div id='vsb_content_4_1789_u131'>"
                        f"<div id='{identifier}'><p><img src='/profile.jpg'></p>"
                        f"<p>{paragraphs[0]}</p><p>{paragraphs[1]}</p></div>"
                        "<span id='vsb_content_4_1789_u13'>站点辅助提示</span></div></div>"
                        "<div class='footer'>友情链接</div>")
                result = self.reader(FakeTransport([("example.invalid", html_http(page))])).read(
                    ReadRequest(url="https://example.invalid/profile.htm", source_id="S08", max_chars=len(expected)),
                    self.ctx())
                self.assertIs(result.status, ObsStatus.OK)
                found = result.documents[0]
                self.assertEqual(found.text, expected)
                self.assertEqual(found.document.identifiers["html_body_scope"], f"id={identifier}")
                self.assertNotIn("html_body_fallback", found.document.identifiers)
                self.assertIsNone(found.document.publish_date)

    def test_campus_body_keeps_independent_table_via_full_page_fallback(self):
        page = ("<title>教师主页</title><table><tr><th>学位职称</th><td>博士及教授</td></tr></table>"
                "<div id='vsb_content'><p>长期研究材料表征及矿山岩层控制，承担共享仪器预约管理。</p></div>")
        result = self.reader(FakeTransport([("example.invalid", html_http(page))])).read(
            ReadRequest(url="https://example.invalid/profile.htm", source_id="S08"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        found = result.documents[0]
        self.assertIn("博士及教授", found.text)
        self.assertIn("承担共享仪器预约管理", found.text)
        self.assertNotIn("html_body_scope", found.document.identifiers)
        self.assertEqual(found.document.identifiers["html_body_fallback"], "full_page")

    def test_cms_body_keeps_associated_table_and_raw_attachment(self):
        url = "https://www.chengezhao.com/cms/post/a/b/deadbeef/"
        page = ("<title>公开采购</title><main><div id='vsb_content'><div class='v_news_content'>"
                "<h1>采购公开文件及资助项目清单</h1><p>本页面公布采购需求、资助事项和项目承担单位。</p>"
                "<table><tr><th>项目名称</th><th>项目负责人</th></tr>"
                "<tr><td>材料表征项目</td><td>测试学者</td></tr></table></div></div>"
                "<p><a href='/files/one.pdf'>技术规格书.pdf</a></p></main>")
        policy = Policy(version="test", raw={"allowed_domains": ["chengezhao.com"],
                                             "first_party_publishers": ["chengezhao.com"]})
        reader = DocumentReader(policy, transport=FakeTransport([("chengezhao.com", html_http(page))]))
        result = reader.read(
            ReadRequest(url=url, source_id="S29", expected_type="procurement"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        found = result.documents[0]
        self.assertEqual(found.document.identifiers["html_body_scope"], "class=v_news_content")
        self.assertEqual(found.document.identifiers["project_rows"],
                         [{"title": "材料表征项目", "leader": "测试学者"}])
        self.assertEqual(found.document.identifiers["procurement_attachments"][0]["url"],
                         "https://www.chengezhao.com/files/one.pdf")
        self.assertNotIn("技术规格书.pdf", found.text)

    def test_json_body_is_serialised(self):
        payload = {"count": 2, "items": [{"doi": "10.1/x"}]}
        transport = FakeTransport([("api.example", json_http(payload))])
        result = self.reader(transport).read(
            ReadRequest(url="https://api.example/works", expected_type="json"),
            self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        parsed = json.loads(result.documents[0].text)
        self.assertEqual(parsed["count"], 2)

    def test_403_is_blocked(self):
        transport = FakeTransport([("forbidden.example", html_http("denied", 403))])
        result = self.reader(transport).read(
            ReadRequest(url="https://forbidden.example/x"), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "ACCESS_DENIED")

    def test_429_and_5xx_are_degraded(self):
        for code in (429, 500, 503):
            transport = FakeTransport([("limited.example", html_http("slow", code))])
            result = self.reader(transport).read(
                ReadRequest(url="https://limited.example/x"), self.ctx())
            self.assertIs(result.status, ObsStatus.DEGRADED, code)
            self.assertEqual(result.per_source[result.per_source and next(iter(
                result.per_source))].status, "degraded")

    def test_transport_exception_is_degraded(self):
        transport = FakeTransport([("timeout.example", TransportError("timed out"))])
        result = self.reader(transport).read(
            ReadRequest(url="https://timeout.example/x"), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertIn("timed out", result.error or "")

    def test_200_without_text_is_unknown_empty(self):
        transport = FakeTransport([("blank.example", html_http("<html></html>"))])
        result = self.reader(transport).read(
            ReadRequest(url="https://blank.example/x"), self.ctx())
        self.assertIs(result.status, ObsStatus.UNKNOWN_EMPTY)

    def test_challenge_page_is_blocked(self):
        transport = FakeTransport([("captcha.example", html_http(
            "<html><title>Just a moment</title><p>请完成人机验证</p></html>"))])
        result = self.reader(transport).read(
            ReadRequest(url="https://captcha.example/x"), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "CAPTCHA_CHALLENGE")

    def test_domain_not_allowed_is_blocked_without_request(self):
        transport = FakeTransport([])
        # 默认策略没有 blocked.example 域
        result = self.reader(transport).read(
            ReadRequest(url="https://blocked.example/x"), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "P_POLICY_DENIED")
        self.assertEqual(transport.calls, [])

    def test_offline_only_refuses_url(self):
        transport = FakeTransport([])
        result = self.reader(transport, offline_only=True).read(
            ReadRequest(url="https://www.btbu.edu.cn/x"), self.ctx(offline_only=True))
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "OFFLINE_ONLY")
        self.assertEqual(transport.calls, [])

    def test_fixture_read(self):
        transport = FakeTransport([])
        result = self.reader(transport).read(
            ReadRequest(fixture_id="PE-MOCK-WANHUA-2026-03-20", source_id="S11"),
            self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 0)
        self.assertIn("高通量自动化平台", result.documents[0].text)

    def test_document_ref_reads_ledger_text(self):
        document = build_document(run_id=RUN_ID, source_id="S03",
                                  url="https://api.openalex.org/works/W1",
                                  text="已登记的原件正文，可用于核验引文。")
        self.store.upsert_document(document, text="已登记的原件正文，可用于核验引文。")
        result = DocumentReader(self.policy).read(
            ReadRequest(document_ref=document.document_id), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.documents[0].text, "已登记的原件正文，可用于核验引文。")
        missing = DocumentReader(self.policy).read(
            ReadRequest(document_ref="D-missing"), self.ctx())
        self.assertIs(missing.status, ObsStatus.BLOCKED)
        self.assertEqual(missing.stop_reason, "DOCUMENT_NOT_FOUND")

    def test_pdf_without_extractor_keeps_metadata_level(self):
        transport = FakeTransport([("pdf.example", HttpResponse(
            status=200, body=b"%PDF-1.4 not really a pdf",
            headers={"content-type": "application/pdf"}))])
        with mock.patch("mca_harness.tools.reader.importlib.util.find_spec", return_value=None), \
                mock.patch("mca_harness.tools.reader.shutil.which", return_value=None):
            result = self.reader(transport).read(
                ReadRequest(url="https://pdf.example/paper.pdf", expected_type="pdf"), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.stop_reason, "PDF_PARSE_FAILED")
        self.assertFalse(result.retry_allowed)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(transport.calls), 1)
        document = result.documents[0].document
        self.assertEqual(document.access_level.value, "metadata")
        self.assertEqual(document.identifiers["pdf_extraction"], {
            "status": "parser_unavailable", "attempted": [], "recovery_action": "install_local_pdf_parser",
        })
        self.assertIn("pypdf", document.notes)
        self.assertEqual(document.locator_kind, "page")

    def test_pdf_tries_other_local_parsers_on_the_downloaded_bytes_and_preserves_page_numbers(self):
        body = b"%PDF-1.7 fixture"
        third_page = "在建工程预算\n检测设备 120.00 万元"
        output = f"封面\f\f{third_page}\f".encode()
        transport = FakeTransport([("pdf.example", HttpResponse(
            status=200, body=body, headers={"content-type": "application/pdf"}))])
        with mock.patch("mca_harness.tools.reader.importlib.util.find_spec", return_value=object()), \
                mock.patch("mca_harness.tools.reader.shutil.which", return_value="pdftotext"), \
                mock.patch("mca_harness.tools.reader._read_pypdf_pages", side_effect=ValueError) as pypdf, \
                mock.patch("mca_harness.tools.reader._read_pymupdf_pages", return_value=[""]) as pymupdf, \
                mock.patch("mca_harness.tools.reader.subprocess.run", return_value=mock.Mock(stdout=output)) as poppler:
            result = self.reader(transport).read(
                ReadRequest(url="https://pdf.example/paper.pdf", expected_type="pdf"), self.ctx())

        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(len(transport.calls), 1)
        pypdf.assert_called_once_with(body)
        pymupdf.assert_called_once_with(body)
        poppler.assert_called_once()
        self.assertIs(poppler.call_args.kwargs["input"], body)
        document = result.documents[0]
        metadata = document.document.identifiers
        self.assertEqual(metadata["pdf_extraction"], {
            "status": "parsed", "parser": "pdftotext", "page_count": 3,
            "attempted": [{"parser": "pypdf", "status": "failed"},
                          {"parser": "pymupdf", "status": "no_text"},
                          {"parser": "pdftotext", "status": "parsed"}],
        })
        first, blank, third = metadata["pdf_page_ranges"]
        self.assertEqual(document.text[slice(*first)], "封面")
        self.assertEqual(blank[0], blank[1])
        self.assertEqual(document.text[slice(*third)], third_page)

    def test_max_chars_truncates_text(self):
        transport = FakeTransport([("long.example", html_http(
            "<html><body><p>" + "很长正文" * 100 + "</p></body></html>"))])
        result = self.reader(transport).read(
            ReadRequest(url="https://long.example/x", max_chars=20), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertLessEqual(len(result.documents[0].text), 20)

    def test_reader_connector_search_is_blocked(self):
        connector = DocumentReaderConnector(DocumentReader(self.policy))
        result = connector.search(SearchRequest(query="x"), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "SEARCH_NOT_SUPPORTED")

    def test_http_html_connector_wraps_reader(self):
        transport = FakeTransport([("news.example", html_http(
            "<html><title>新闻</title><p>公开报道正文。</p></html>"))])
        connector = HttpHtmlConnector(policy=self.config.policy, transport=transport)
        self.assertEqual(connector.name, "read_document")
        search_result = connector.search(SearchRequest(query="x"), self.ctx())
        self.assertEqual(search_result.stop_reason, "SEARCH_NOT_SUPPORTED")
        read_result = connector.read(
            ReadRequest(url="https://news.example/a"), self.ctx())
        self.assertIs(read_result.status, ObsStatus.OK)
        self.assertIn("公开报道正文", read_result.documents[0].text)


# --------------------------------------------------------------------------- #
# 4. manual 连接器
# --------------------------------------------------------------------------- #
class ManualConnectorTest(ToolLayerTestCase):
    def test_manual_sources_are_blocked_with_guidance(self):
        connector = ManualConnector(source_ids=("S11", "S27"))
        result = connector.search(SearchRequest(query="采购意向", sources=("S11",)),
                                  self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "MANUAL_ONLY")
        self.assertIn("S11 巨潮资讯", result.error or "")
        self.assertNotIn("人工", result.error or "")
        self.assertIn("缺口", result.error or "")
        self.assertEqual(result.per_source["S11"].status, "blocked")
        self.assertTrue(result.per_source["S11"].limited)
        self.assertEqual(result.request_count, 0)

    def test_manual_read_blocked(self):
        connector = ManualConnector(source_ids=("S11",))
        result = connector.read(ReadRequest(source_id="S11"), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "MANUAL_ONLY")


# --------------------------------------------------------------------------- #
# 5. OpenAlex / Crossref（注入传输桩，不访问网络）
# --------------------------------------------------------------------------- #
OPENALEX_PAYLOAD = {
    "meta": {"count": 2},
    "results": [
        {
            "id": "https://openalex.org/W123456789",
            "doi": "https://doi.org/10.1038/s41586-024-08173-7",
            "display_name": "Autonomous mobile robots for exploratory synthetic chemistry",
            "publication_date": "2024-11-06",
            "type": "article",
            "language": "en",
            "abstract_inverted_index": {
                "Modular": [0], "robotic": [1], "workflow": [2],
                "couples": [3], "synthesis": [4], "and": [5], "analysis": [6],
            },
            "authorships": [{
                "author": {"display_name": "A. Researcher"},
                "institutions": [{"display_name": "University of Liverpool"}],
            }],
            "primary_location": {"source": {"display_name": "Nature"}},
            "cited_by_count": 12,
        },
        {
            "id": "https://openalex.org/W223456789",
            "doi": "",
            "display_name": "High-throughput screening of solid electrolytes",
            "publication_date": "2025-01-15",
            "type": "preprint",
            "language": "en",
            "abstract_inverted_index": None,
            "authorships": [],
            "primary_location": {"source": {"display_name": "ChemRxiv"}},
        },
    ],
}

CROSSREF_PAYLOAD = {
    "status": "ok",
    "message-type": "work-list",
    "message": {
        "total-results": 1,
        "items": [{
            "DOI": "10.1016/j.example.2025.01.001",
            "title": ["High-throughput screening <jats:italic>of</jats:italic> electrolytes"],
            "author": [{"given": "B", "family": "Researcher"}],
            "container-title": ["Journal of Example Materials"],
            "publisher": "Elsevier",
            "issued": {"date-parts": [[2025, 1, 15]]},
            "type": "journal-article",
            "URL": "https://doi.org/10.1016/j.example.2025.01.001",
            "abstract": "<jats:p>We screen 96 electrolyte formulations.</jats:p>",
            "is-referenced-by-count": 3,
        }],
    },
}


class OpenAlexConnectorTest(ToolLayerTestCase):
    def test_search_parses_works_and_rebuilds_abstract(self):
        transport = FakeTransport([("api.openalex.org", json_http(OPENALEX_PAYLOAD))])
        connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
        result = connector.search(SearchRequest(
            query="robotic chemistry", sources=("S03",), max_results=5,
            year="2024"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(result.items), 2)
        first = result.items[0]
        self.assertEqual(first.identifiers["doi"], "10.1038/s41586-024-08173-7")
        self.assertEqual(first.publish_date, "2024-11-06")
        self.assertEqual(first.source_family, "doi:10.1038/s41586-024-08173-7")
        self.assertIn("Modular robotic workflow", first.snippet)
        self.assertEqual(first.raw["institutions"], ["University of Liverpool"])
        self.assertEqual(result.per_source["S03"].count, 2)
        # 请求参数：search / per_page / 日期过滤 / UA
        called = transport.calls[0]
        self.assertIn("search=robotic", called.url)
        self.assertIn("per_page=5", called.url)
        self.assertIn("filter=from_publication_date%3A2024-01-01", called.url)
        self.assertIn("mca-harness", called.headers.get("User-Agent", ""))

    def test_empty_results_is_empty(self):
        transport = FakeTransport([("api.openalex.org", json_http({"results": []}))])
        connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
        result = connector.search(SearchRequest(query="nothing", sources=("S03",)),
                                  self.ctx())
        self.assertIs(result.status, ObsStatus.EMPTY)

    def test_author_search_resolves_a_bilingual_institution_and_checks_the_same_authorship(self):
        campus = {"id": "https://openalex.org/I123456", "display_name": "Test University",
                  "display_name_alternatives": ["示例大学"]}
        hospital = {"id": "https://openalex.org/I654321", "display_name": "Example Hospital",
                    "display_name_alternatives": ["示例大学附属医院"]}
        author = {"display_name": "Ming Li"}
        other = {"display_name": "Hua Wang"}
        good = {"title": "A materials paper", "open_access": {"is_oa": True},
                "authorships": [{"author": author, "institutions": [campus]}]}
        wrong = {"title": "A paper with a different author affiliation",
                 "authorships": [{"author": author, "institutions": [hospital]},
                                 {"author": other, "institutions": [campus]}]}
        for topic in ("", " 材料研究"):
            with self.subTest(topic=topic):
                responses = [("/institutions?", json_http({"results": [hospital, campus]}))]
                if topic:
                    responses.append(("&search=", json_http({"results": [wrong]})))
                responses.append(("/works?", json_http({"results": [wrong, good]})))
                transport = FakeTransport(responses)
                context = self.ctx()
                context.reserve_request = mock.Mock(return_value=True)
                result = OpenAlexConnector(transport=transport).search(SearchRequest(
                    query=f"“李明” “示例大学”{topic}", sources=("S03",),
                    filters={"author_name": "Ming Li"}, card_id="Q02",
                    entity={"canonical_name": "李明", "primary_unit": "示例大学"}), context)
                self.assertEqual(result.status, ObsStatus.OK)
                self.assertEqual(result.request_count, len(responses))
                self.assertEqual([item.title for item in result.items], [good["title"]])
                self.assertEqual(result.items[0].identifiers["author_affiliation_status"], "matched")
                self.assertTrue(result.items[0].identifiers["is_oa"])
                self.assertEqual(context.reserve_request.call_count, len(responses) - 1)
                if topic:
                    self.assertEqual(parse_qs(urlsplit(transport.calls[1].url).query)["search"], [topic.strip()])
                    self.assertIn("discovery_routes", result.request)
                query = parse_qs(urlsplit(transport.calls[-1].url).query)
                self.assertNotIn("search", query)
                self.assertIn("institutions.id:I123456", query["filter"][0])
                self.assertIn("raw_author_name.search:Ming Li", query["filter"][0])

    def test_author_search_distinguishes_institution_ambiguity_and_budget(self):
        records = [{"id": f"https://openalex.org/I{n}", "display_name": "Test University"} for n in (123, 456)]
        for candidates, expected in ((records, "OPENALEX_INSTITUTION_UNRESOLVED"),
                                     (records[:1], "P_BUDGET_EXHAUSTED")):
            with self.subTest(expected=expected):
                transport = FakeTransport([("/institutions?", json_http({"results": candidates}))])
                context = self.ctx()
                context.reserve_request = mock.Mock(return_value=False)
                result = OpenAlexConnector(transport=transport).search(SearchRequest(
                    query="Ming Li Test University", sources=("S03",),
                    filters={"author_name": "Ming Li", "institution": "Test University"}), context)
                self.assertEqual(result.stop_reason, expected)
                self.assertEqual(len(transport.calls), 1)

    def test_affiliated_author_query_strips_official_english_institution_and_sorts_recently(self):
        campus = {"id": "https://openalex.org/I123456", "display_name": "Example University",
                  "display_name_alternatives": ["示例大学"]}
        transport = FakeTransport([("/institutions?", json_http({"results": [campus]})),
                                   ("/works?", json_http({"results": []}))])
        context = self.ctx()
        context.reserve_request = mock.Mock(side_effect=[True, False])
        result = OpenAlexConnector(transport=transport).search(SearchRequest(
            query="Ming Li Example University 作者 论文", card_id="Q02", track="academic", sources=("S03",),
            filters={"author_name": "Ming Li", "institution": "示例大学"}), context)
        self.assertEqual(result.request_count, 2)
        query = parse_qs(urlsplit(transport.calls[-1].url).query)
        self.assertNotIn("search", query)
        self.assertEqual(query["sort"], ["publication_date:desc"])
        self.assertIn("from_publication_date:", query["filter"][0])
        self.assertIn("to_publication_date:", query["filter"][0])

    def test_scoped_author_id_fallback_keeps_dates_and_verifies_one_authorship(self):
        campus = {"id": "https://openalex.org/I123456", "display_name": "Example University"}
        outside = {"id": "https://openalex.org/I654321", "display_name": "Another University"}
        profiles = [
            {"id": "https://openalex.org/A201", "display_name": "Ming Li",
             "last_known_institutions": [outside]},
            {"id": "https://openalex.org/A202", "display_name": "M. Li",
             "display_name_alternatives": ["Li Ming"], "last_known_institutions": [campus]},
            {"id": "https://openalex.org/A203", "display_name": "Ning Li",
             "last_known_institutions": [campus]},
            {"id": "https://openalex.org/A204", "display_name": "Li Ming",
             "last_known_institutions": [campus]},
        ]

        def row(identifier: int, name: str, unit: dict) -> dict:
            return {"author": {"id": f"https://openalex.org/A{identifier}", "display_name": name},
                    "institutions": [unit]}

        papers = [
            {"title": "Correct author and institution", "id": "https://openalex.org/W501",
             "authorships": [row(202, "Li Ming", campus)]},
            {"title": "Same name and affiliation, another ID", "id": "https://openalex.org/W502",
             "authorships": [row(999, "Ming Li", campus)]},
            {"title": "Another name with the indexed ID", "id": "https://openalex.org/W503",
             "authorships": [row(202, "Hua Wang", campus)]},
            {"title": "Target university belongs to a coauthor", "id": "https://openalex.org/W504",
             "authorships": [row(202, "Ming Li", outside), row(999, "Hua Wang", campus)]},
        ]

        def works(request: HttpRequest) -> HttpResponse:
            filters = parse_qs(urlsplit(request.url).query)["filter"][0]
            return json_http({"results": papers if "author.id:" in filters else []})

        transport = FakeTransport([("/institutions?", json_http({"results": [campus]})),
                                   ("/authors?", json_http({"results": profiles})), ("/works?", works)])
        context = self.ctx()
        context.reserve_request = mock.Mock(return_value=True)
        result = OpenAlexConnector(transport=transport).search(SearchRequest(
            query="Ming Li Example University 作者", card_id="Q02", track="academic", sources=("S03",),
            filters={"author_name": "Ming Li", "institution": "Example University",
                     "from_publication_date": "2024-01-01", "to_publication_date": "2026-11-25"}), context)
        self.assertEqual([urlsplit(call.url).path for call in transport.calls],
                         ["/institutions", "/works", "/authors", "/works"])
        self.assertEqual(result.request_count, 4)
        self.assertEqual(context.reserve_request.call_count, 3)
        self.assertEqual(parse_qs(urlsplit(transport.calls[2].url).query)["search"], ["Ming Li"])
        initial = parse_qs(urlsplit(transport.calls[1].url).query)["filter"][0].split(",")
        fallback = parse_qs(urlsplit(transport.calls[3].url).query)["filter"][0].split(",")
        self.assertIn("raw_author_name.search:Ming Li", initial)
        self.assertNotIn("raw_author_name.search:Ming Li", fallback)
        author_filter = next(value for value in fallback if value.startswith("author.id:"))
        self.assertEqual(author_filter, "author.id:A202")
        self.assertEqual([value for value in initial if not value.startswith("raw_author_name.search:")],
                         [value for value in fallback if not value.startswith("author.id:")])
        self.assertIn("institutions.id:I123456", fallback)
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual([item.title for item in result.items], [papers[0]["title"]])
        self.assertEqual(result.items[0].identifiers["author_affiliation_status"], "matched")

    def test_multiple_work_authors_use_top_candidate_without_another_lookup(self) -> None:
        campus = {"id": "https://openalex.org/I123456", "display_name": "Example University"}
        outside = {"id": "https://openalex.org/I654321", "display_name": "Another University"}

        def work(number: int, author_id: int, unit: dict, name: str = "Ming Li") -> dict:
            return {"id": f"https://openalex.org/W{number}", "title": f"Research work {number}",
                    "authorships": [{"author": {"id": f"https://openalex.org/A{author_id}",
                                                "display_name": name}, "institutions": [unit]}]}

        papers = [work(501, 301, campus), work(502, 302, campus), work(503, 302, campus),
                  work(504, 302, outside), work(505, 303, campus, "Hua Wang")]
        papers[0]["title"] += " on thin films"
        for institution, direction, matches, chosen in (
            ("Example University", "", (502, 503), "A302"),
            ("Example University", "thin films", (501,), "A301"),
            ("", "", (502, 503, 504), "A302"),
        ):
            with self.subTest(institution=institution, direction=direction):
                transport = FakeTransport([
                    ("/institutions?", json_http({"results": [campus]})),
                    ("/works?", json_http({"results": papers})),
                ])
                context = self.ctx()
                context.reserve_request = mock.Mock(return_value=True)
                result = OpenAlexConnector(transport=transport).search(SearchRequest(
                    query="Ming Li Example University 作者", card_id="Q02", sources=("S03",),
                    filters={"author_name": "Ming Li", "institution": institution},
                    entity={"material_direction": direction},
                ), context)
                self.assertEqual([item.title for item in result.items],
                                 [papers[number - 501]["title"] for number in matches])
                self.assertEqual(result.request["discovery_routes"]["S03"]["selected_author_id"], chosen)
                self.assertEqual(result.request_count, 1 + bool(institution))
                self.assertEqual(len(transport.calls), 1 + bool(institution))

    def test_author_id_fallback_respects_budget_before_each_extra_request(self):
        campus = {"id": "https://openalex.org/I123456", "display_name": "Example University"}
        profile = {"id": "https://openalex.org/A202", "display_name": "Ming Li",
                   "last_known_institutions": [campus]}
        for reserve, paths in (([True, False], ["/institutions", "/works"]),
                               ([True, True, False], ["/institutions", "/works", "/authors"])):
            with self.subTest(paths=paths):
                transport = FakeTransport([("/institutions?", json_http({"results": [campus]})),
                                           ("/authors?", json_http({"results": [profile]})),
                                           ("/works?", json_http({"results": []}))])
                context = self.ctx()
                context.reserve_request = mock.Mock(side_effect=reserve)
                result = OpenAlexConnector(transport=transport).search(SearchRequest(
                    query="Ming Li Example University", card_id="Q02", track="academic", sources=("S03",),
                    filters={"author_name": "Ming Li", "institution": "Example University"}), context)
                self.assertEqual([urlsplit(call.url).path for call in transport.calls], paths)
                self.assertEqual(result.request_count, len(paths))
                self.assertEqual(context.reserve_request.call_count, len(reserve))
                self.assertEqual(result.items, [])

    def test_read_documents_each_author_with_their_own_affiliation(self):
        work = {**OPENALEX_PAYLOAD["results"][0], "authorships": [
            {"author": {"display_name": "Ming Li"}, "institutions": [{"display_name": "Example University"}]},
            {"author": {"display_name": "Hua Wang"}, "institutions": [{"display_name": "Another University"}]},
        ]}
        connector = OpenAlexConnector(transport=FakeTransport([("api.openalex.org", json_http(work))]))
        result = connector.read(ReadRequest(url="https://doi.org/10.1038/s41586-024-08173-7", source_id="S03"),
                                self.ctx())
        self.assertIn("署名：Ming Li | 作者单位：Example University", result.documents[0].text)
        self.assertIn("署名：Hua Wang | 作者单位：Another University", result.documents[0].text)

    def test_http_status_mapping(self):
        cases = [(429, ObsStatus.DEGRADED), (500, ObsStatus.DEGRADED),
                 (503, ObsStatus.DEGRADED), (403, ObsStatus.BLOCKED)]
        for code, expected in cases:
            transport = FakeTransport([("api.openalex.org",
                                        HttpResponse(status=code, body=b"err"))])
            connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
            result = connector.search(SearchRequest(query="q", sources=("S03",)),
                                      self.ctx())
            self.assertIs(result.status, expected, code)
            self.assertEqual(result.per_source["S03"].status, expected.value)

    def test_timeout_is_degraded(self):
        transport = FakeTransport([("api.openalex.org", TransportError("timed out"))])
        connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertIn("timed out", result.error or "")

    def test_malformed_payload_is_degraded(self):
        transport = FakeTransport([("api.openalex.org", HttpResponse(
            status=200, body=b'{"oops": true}',
            headers={"content-type": "application/json"}))])
        connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertIn("无法解析", result.error or "")

    def test_offline_only_makes_no_request(self):
        transport = FakeTransport([])
        connector = OpenAlexConnector(source_ids=("S03",), transport=transport)
        result = connector.search(SearchRequest(query="q", sources=("S03",)),
                                  self.ctx(offline_only=True))
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "OFFLINE_ONLY")
        self.assertEqual(transport.calls, [])


class CrossrefConnectorTest(ToolLayerTestCase):
    def test_read_preserves_affiliation_of_each_author(self):
        work = {**CROSSREF_PAYLOAD["message"]["items"][0], "author": [
            {"given": "Ming", "family": "Li", "affiliation": [{"name": "Example University"}]},
            {"given": "Hua", "family": "Wang"},
        ]}
        connector = CrossrefConnector(transport=FakeTransport([
            ("api.crossref.org", json_http({"message": work})),
        ]))
        result = connector.read(ReadRequest(url="https://doi.org/10.1016/j.example.2025.01.001", source_id="S04"),
                                self.ctx())
        authors = result.documents[0].document.raw["authorships"]
        self.assertEqual(authors, [{"name": "Ming Li", "institutions": ["Example University"]},
                                   {"name": "Hua Wang", "institutions": []}])
        self.assertIn("署名：Ming Li | 作者单位：Example University", result.documents[0].text)

    def test_bilingual_author_name_requires_a_paired_label_and_known_institution(self):
        from mca_harness.tools.academic_identity import extract_bilingual_author_name

        source = "Peking University\nYongmao Pei 裴永茂\n裴永茂（Yongmao Pei）"
        names = ("北京大学", "Peking University")
        self.assertEqual(extract_bilingual_author_name(source, "裴永茂", names), "Yongmao Pei")
        self.assertIsNone(extract_bilingual_author_name(source, "裴永茂", ("测试大学",)))
        self.assertIsNone(extract_bilingual_author_name(source + "\n裴永茂（Mao Pei）",
                                                        "裴永茂", names))
        self.assertIsNone(extract_bilingual_author_name("北京大学\n裴永茂\nYongmao Pei",
                                                        "裴永茂", names))

    def test_structured_author_matches_both_orders_and_checks_their_affiliation(self):
        work = CROSSREF_PAYLOAD["message"]["items"][0]
        authors = [
            {"given": "Yongmao", "family": "Pei", "affiliation": [
                {"name": "School of Mechanics and Engineering Science, Peking University"}]},
            {"given": "Xiaoyongmao", "family": "Pei", "affiliation": [
                {"name": "Peking University"}]},
            {"given": "Yongmao", "family": "Pei", "affiliation": [
                {"name": "Another University"}]},
            {"given": "Yongmao", "family": "Pei", "affiliation": [
                {"name": "北京大学"}]},
            {"given": "Yongmao", "family": "Pei"},
        ]
        payload = {"message": {"items": [
            {**work, "DOI": f"10.1021/author-test-{i}", "author": [item]}
            for i, item in enumerate(authors)
        ]}}
        for name in ("Pei Yongmao", "Yongmao Pei"):
            with self.subTest(name=name):
                connector = CrossrefConnector(transport=FakeTransport([
                    ("api.crossref.org", json_http(payload)),
                ]))
                result = connector.search(SearchRequest(
                    query=name, sources=("S04",),
                    filters={"author_name": name, "institution": "Peking University"},
                ), self.ctx())
                self.assertEqual([item.rank for item in result.items], [1, 4, 5])
                self.assertEqual([item.identifiers["author_affiliation_status"]
                                  for item in result.items], ["matched", "unverified", "unverified"])

    def test_search_parses_works(self):
        transport = FakeTransport([("api.crossref.org", json_http(CROSSREF_PAYLOAD))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(
            query="solid electrolytes", sources=("S04",), year="2024"), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        item = result.items[0]
        self.assertEqual(item.identifiers["doi"], "10.1016/j.example.2025.01.001")
        self.assertEqual(item.publish_date, "2025-01-15")
        self.assertEqual(item.publisher, "Elsevier")
        self.assertEqual(item.identifiers["container_title"],
                         "Journal of Example Materials")
        self.assertEqual(item.source_family, "doi:10.1016/j.example.2025.01.001")
        self.assertIn("96 electrolyte", item.snippet)
        self.assertNotIn("<jats:", item.snippet)
        called = transport.calls[0]
        self.assertIn("query=solid+electrolytes", called.url)
        self.assertIn("from-pub-date%3A2024-01-01", called.url)

    def test_author_and_affiliation_use_crossref_field_queries(self):
        payload = json.loads(json.dumps(CROSSREF_PAYLOAD))
        payload["message"]["items"][0]["author"] = [
            {"given": "Donglai 东来", "family": "Feng 封"}]
        transport = FakeTransport([("api.crossref.org", json_http(payload))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(
            query='"封东来" 中国科学技术大学 凝聚态物理 高温超导',
            sources=("S04",),
            filters={"author_name": "封东来", "institution": "中国科学技术大学"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        called = transport.calls[0].url
        self.assertIn("query.author=", called)
        self.assertIn("query=", called)
        self.assertNotIn("query.affiliation=", called)  # CJK affiliation is not strict-filtered

    def test_entity_context_supplies_author_and_affiliation(self):
        payload = json.loads(json.dumps(CROSSREF_PAYLOAD))
        payload["message"]["items"][0]["author"] = [
            {"given": "Donglai 东来", "family": "Feng 封"}]
        transport = FakeTransport([("api.crossref.org", json_http(payload))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(
            query="GaoTongLiang automation", sources=("S04",),
            entity={"canonical_name": "封东来", "primary_unit": "中国科学技术大学"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        called = transport.calls[0].url
        self.assertIn("query.author=", called)
        self.assertIn("query=", called)

    def test_english_affiliation_uses_crossref_affiliation_field(self):
        payload = json.loads(json.dumps(CROSSREF_PAYLOAD))
        payload["message"]["items"][0]["author"] = [
            {"given": "Donglai", "family": "Feng"}]
        transport = FakeTransport([("api.crossref.org", json_http(payload))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(
            query="condensed matter", sources=("S04",),
            filters={"author_name": "Donglai Feng",
                     "institution": "University of Science and Technology of China"},
        ), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        called = transport.calls[0].url
        self.assertIn("query.affiliation=", called)

    def test_empty_items_is_empty(self):
        transport = FakeTransport([("api.crossref.org", json_http(
            {"status": "ok", "message": {"items": [], "total-results": 0}}))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(query="q", sources=("S04",)), self.ctx())
        self.assertIs(result.status, ObsStatus.EMPTY)

    def test_http_status_mapping(self):
        for code, expected in ((403, ObsStatus.BLOCKED), (429, ObsStatus.DEGRADED),
                               (502, ObsStatus.DEGRADED)):
            transport = FakeTransport([("api.crossref.org",
                                        HttpResponse(status=code, body=b"err"))])
            connector = CrossrefConnector(source_ids=("S04",), transport=transport)
            result = connector.search(SearchRequest(query="q", sources=("S04",)),
                                      self.ctx())
            self.assertIs(result.status, expected, code)

    def test_malformed_payload_is_degraded(self):
        transport = FakeTransport([("api.crossref.org", HttpResponse(
            status=200, body=b'{"message": {}}',
            headers={"content-type": "application/json"}))])
        connector = CrossrefConnector(source_ids=("S04",), transport=transport)
        result = connector.search(SearchRequest(query="q", sources=("S04",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)


# --------------------------------------------------------------------------- #
# 6. paper_mcp 连接器
# --------------------------------------------------------------------------- #
class FakeMcpClient:
    def __init__(self, result: McpCallResult | None = None, *,
                 tools=("search_papers",), fail_initialize: Exception | None = None,
                 result_factory=None) -> None:
        self.result = result
        self.result_factory = result_factory
        self.tools = [type("ToolInfo", (), {"name": name})() for name in tools]
        self.fail_initialize = fail_initialize
        self.calls: list[tuple[str, dict]] = []
        self.closed = False

    def start(self) -> None:
        pass

    def initialize(self) -> dict:
        if self.fail_initialize:
            raise self.fail_initialize
        return {"protocolVersion": "2025-11-25"}

    def list_tools(self):
        return list(self.tools)

    def call_tool(self, name: str, arguments: dict) -> McpCallResult:
        self.calls.append((name, arguments))
        if self.result_factory is not None:
            return self.result_factory(name, arguments)
        return self.result

    def close(self) -> None:
        self.closed = True


class PaperMcpConnectorTest(ToolLayerTestCase):
    def test_scholar_uses_dedicated_tool_and_timeout_does_not_block_arxiv(self):
        from mca_harness.tools.base import retryable

        def response(name, arguments):
            if name == "search_google_scholar":
                return McpCallResult(ok=False, error="Google Scholar search timed out after 20s",
                                     error_layer="tool")
            return McpCallResult(ok=True, payload={"papers": [{"title": "Materials experiment",
                "source": "arxiv", "url": "https://arxiv.org/abs/2608.12345"}]})

        client = FakeMcpClient(tools=("search_papers", "search_google_scholar"), result_factory=response)
        connector = PaperMcpConnector(source_ids=("S31", "S32"), client=client)
        request = SearchRequest(query="materials", sources=("S31",), max_results=15)
        result = connector.search(request, self.ctx())

        self.assertEqual(client.calls[0], ("search_google_scholar", {"query": "materials", "max_results": 10}))
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.per_source["S31"].status, "degraded")
        self.assertEqual(result.stop_reason, "MCP_SCHOLAR_TIMEOUT")
        self.assertEqual(result.request["discovery_routes"]["S31"]["tool"], "search_google_scholar")
        self.assertFalse(retryable(result))

        arxiv = connector.search(request.for_source("S32"), self.ctx())
        self.assertEqual(arxiv.per_source["S32"].status, "ok")
        self.assertEqual(arxiv.items[0].source_id, "S32")

    def test_dedicated_scholar_positive_is_attributed_to_scholar(self):
        client = FakeMcpClient(McpCallResult(ok=True, payload={"items": [{"title": "Expected paper",
                               "doi": "10.1234/test", "source": "google_scholar"}]}),
                               tools=("search_google_scholar",))
        connector = PaperMcpConnector(source_ids=("S31",), client=client)

        result = connector.search(SearchRequest(query="Expected paper", sources=("S31",)), self.ctx())

        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.items[0].source_id, "S31")
        self.assertEqual(result.items[0].identifiers["doi"], "10.1234/test")

    def test_scholar_zero_and_arxiv_hits_remain_distinct(self):
        payload = {"papers": [{"title": "Materials experiment", "source": "arxiv",
                               "url": "http://arxiv.org/abs/2608.12345"}],
                   "source_results": {"google_scholar": 0, "arxiv": 1}, "errors": {}}
        client = FakeMcpClient(McpCallResult(ok=True, payload=payload))
        connector = PaperMcpConnector(source_ids=("S31", "S32"), client=client)
        result = connector.search(SearchRequest(query="materials", sources=("S31", "S32")), self.ctx())
        self.assertEqual(client.calls[0][1]["sources"], "google_scholar,arxiv")
        self.assertEqual(result.per_source["S31"].status, "unknown_empty")
        self.assertEqual(result.per_source["S32"].status, "ok")
        self.assertEqual(result.items[0].url, "https://arxiv.org/abs/2608.12345")
        self.assertEqual(result.request["discovery_routes"]["S31"]["platform"], "google_scholar")

    def test_arxiv_uses_author_query_and_frozen_window_when_available(self):
        client = FakeMcpClient(McpCallResult(ok=True, payload={"papers": []}))
        connector = PaperMcpConnector(source_ids=("S32",), client=client)
        request = SearchRequest(query="Ada Person university materials microscopy",
                                sources=("S32",), filters={"author_name": "Ada Person"})
        result = connector.search(request, self.ctx())
        query = client.calls[0][1]["query"]
        self.assertIn('au:"Ada Person" AND submittedDate:', query)
        self.assertEqual(result.request["discovery_routes"]["S32"]["query"], query)

    def test_not_configured_is_blocked(self):
        connector = PaperMcpConnector(source_ids=("S03",))
        self.assertFalse(connector.configured)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "MCP_NOT_CONFIGURED")
        self.assertEqual(result.per_source["S03"].status, "blocked")

    def test_configured_client_returns_items(self):
        payload = {
            "papers": [
                {"title": "Autonomous mobile robots", "doi": "10.1038/x1",
                 "url": "https://doi.org/10.1038/x1", "source": "openalex",
                 "publisher": "Nature", "published_date": "2024-11-06",
                 "abstract": "Modular robotic workflow."},
                {"title": "Solid electrolyte screening", "doi": "",
                 "source": "crossref", "year": 2025, "abstract": "96 wells."},
            ],
            "source_results": {"openalex": 1, "crossref": 1},
            "errors": {},
        }
        client = FakeMcpClient(McpCallResult(ok=True, payload=payload))
        connector = PaperMcpConnector(source_ids=("S03", "S04"), client=client)
        result = connector.search(SearchRequest(
            query="robotic", sources=("S03", "S04"), max_results=5), self.ctx())
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(len(result.items), 2)
        self.assertEqual(result.items[0].identifiers["doi"], "10.1038/x1")
        self.assertEqual(result.items[0].publish_date, "2024-11-06")
        self.assertEqual(result.items[1].source_id, "S04")
        self.assertEqual(client.calls[0][0], "search_papers")
        self.assertEqual(client.calls[0][1]["query"], "robotic")
        self.assertEqual(result.per_source["S03"].count, 1)

    def test_tool_error_layer_is_blocked(self):
        client = FakeMcpClient(McpCallResult(ok=False, error="Missing required argument: query",
                                             error_layer="tool"))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "MCP_TOOL_ERROR")
        self.assertIn("Missing required", result.error or "")

    def test_jsonrpc_layer_is_blocked(self):
        client = FakeMcpClient(McpCallResult(ok=False, error="code=-32602", error_layer="jsonrpc"))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "MCP_JSONRPC_ERROR")

    def test_transport_layer_is_degraded(self):
        client = FakeMcpClient(McpCallResult(ok=False, error="timeout", error_layer="transport"))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.stop_reason, "MCP_TRANSPORT")

    def test_handshake_failure_is_degraded(self):
        client = FakeMcpClient(McpCallResult(ok=True, payload={}),
                               fail_initialize=RuntimeError("boom"))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.stop_reason, "MCP_TRANSPORT")

    def test_business_errors_without_hits_is_degraded(self):
        payload = {"papers": [], "errors": {"openalex": "source timeout"},
                   "source_results": {"openalex": 0}}
        client = FakeMcpClient(McpCallResult(ok=True, payload=payload,
                                             error="openalex: source timeout",
                                             error_layer="business"))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)), self.ctx())
        self.assertIs(result.status, ObsStatus.DEGRADED)
        self.assertEqual(result.stop_reason, "MCP_BUSINESS_ERROR")

    def test_offline_only_refuses_mcp(self):
        client = FakeMcpClient(McpCallResult(ok=True, payload={}))
        connector = PaperMcpConnector(source_ids=("S03",), client=client)
        result = connector.search(SearchRequest(query="q", sources=("S03",)),
                                  self.ctx(offline_only=True))
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.stop_reason, "OFFLINE_ONLY")
        self.assertEqual(client.calls, [])

    def test_parse_mcp_command(self):
        self.assertEqual(parse_mcp_command('["python", "-m", "x"]'),
                         ["python", "-m", "x"])
        self.assertEqual(parse_mcp_command("python -m x"), ["python", "-m", "x"])
        self.assertIsNone(parse_mcp_command(""))
        self.assertIsNone(parse_mcp_command(None))


# --------------------------------------------------------------------------- #
# 7. 注册表：分派/策略/幂等/预算/重试/观察
# --------------------------------------------------------------------------- #
class RegistryExecutionTest(ToolLayerTestCase):
    def test_scholar_session_redirect_is_a_distinct_failure_with_one_fallback(self):
        from mca_harness.app import load_rules

        error = "Google Scholar redirect ended at a session-sync page (SCHOLAR_SESSION_REDIRECT)."
        client = FakeMcpClient(McpCallResult(ok=False, error=error, error_layer="tool"),
                               tools=("search_google_scholar",))
        scholar = PaperMcpConnector(source_ids=("S31",), client=client)
        openalex = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")],
                                     connector_type="openalex")
        registry = self.registry({"paper_mcp": scholar, "openalex": openalex}, config=load_rules())

        result = registry.execute(make_task(sources=("S31",)), self.opportunity, self.entity, now=NOW).observation

        self.assertEqual(result.stop_reason, "MCP_SCHOLAR_SESSION_REDIRECT")
        self.assertEqual(result.per_source["S31"]["status"], "degraded")
        self.assertEqual(result.items[0].source_id, "S03")
        self.assertEqual(result.actual_params["discovery_routes"]["S31"]["fallback"],
                         {"source_id": "S03", "status": "ok", "reused": False})
        self.assertEqual(result.request_count, 2)
        self.assertEqual(len(client.calls), 1)

    def test_bocha_quota_falls_back_with_original_provider_status(self):
        from mca_harness.app import load_rules

        failure = make_result("search_records", ObsStatus.BLOCKED, error="Bocha quota exhausted",
                              stop_reason="SEARCH_QUOTA_EXHAUSTED")
        bocha = ScriptedConnector(source_ids=("S29",), outcomes=[failure, self.search_ok("S29")],
                                  name="search_records", connector_type="bocha")
        openalex = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")],
                                     connector_type="openalex")
        registry = self.registry({"bocha": bocha, "openalex": openalex}, config=load_rules())
        task = make_task(card_id="Q06", tool="search_records", sources=("S29",))

        recovered = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual(recovered.per_source["S29"]["status"], "blocked")
        self.assertEqual(recovered.items[0].source_id, "S03")
        fallback = recovered.actual_params["discovery_routes"]["S29"]["fallback"]
        self.assertEqual(fallback, {"source_id": "S03", "status": "ok", "reused": False})
        self.assertEqual(recovered.request_count, 2)
        self.assertEqual(openalex.search_calls[0].query, bocha.search_calls[0].query)

        restored = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual({item.source_id for item in restored.items}, {"S29"})
        self.assertEqual(restored.request_count, 1)
        self.assertEqual(len(openalex.search_calls), 1)

    def test_scholar_fallback_reuses_openalex_and_respects_request_limit(self):
        from mca_harness.app import load_rules

        client = FakeMcpClient(McpCallResult(ok=False, error="Scholar timed out after 20s", error_layer="tool"),
                               tools=("search_google_scholar",))
        scholar = PaperMcpConnector(source_ids=("S31",), client=client)
        openalex = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")],
                                     connector_type="openalex")
        registry = self.registry({"paper_mcp": scholar, "openalex": openalex}, config=load_rules())
        task = make_task(sources=("S31", "S03"))

        recovered = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual(recovered.per_source["S31"]["status"], "degraded")
        fallback = recovered.actual_params["discovery_routes"]["S31"]["fallback"]
        self.assertEqual(fallback, {"source_id": "S03", "status": "ok", "reused": True})
        self.assertEqual(recovered.request_count, 2)

        run = self.store.get_run(RUN_ID)
        run.budget = {"requests_per_opportunity": 3}
        self.store.update_run(run)
        constrained = registry.execute(make_task(sources=("S31",)), self.opportunity,
                                       self.entity, now=NOW).observation
        fallback = constrained.actual_params["discovery_routes"]["S31"]["fallback"]
        self.assertEqual(fallback["status"], RC.P_BUDGET_EXHAUSTED)
        self.assertEqual(constrained.request_count, 1)
        self.assertEqual(len(openalex.search_calls), 1)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID)["requests"], 3)

    def test_procurement_followup_requires_buyer_and_project_reference(self):
        from mca_harness.app import load_rules

        connector = ScriptedConnector(name="search_records", source_ids=("S09",),
                                      outcomes=[self.search_ok("S09", tool="search_records")])
        registry = self.registry({"procurement": connector}, config=load_rules())
        task = make_task(card_id="Q15", tool="search_records", sources=("S09",))
        self.opportunity.project_ref = "LOT-1"
        self.opportunity.buyer = None
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
        self.assertEqual(connector.search_calls, [])
        self.opportunity.buyer = "测试采购人"
        registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIn('"测试采购人"', connector.search_calls[0].query)
        self.assertIn('"LOT-1"', connector.search_calls[0].query)

    def test_procurement_followup_uses_only_original_linked_to_current_opportunity(self):
        from mca_harness.app import load_rules

        self.entity.canonical_name = "深圳市星海南岭金属股份有限公司"
        connector = ScriptedConnector(name="search_records", source_ids=("S34",),
                                      outcomes=[self.search_ok("S34", tool="search_records")])
        registry = self.registry({"procurement": connector}, config=load_rules())
        quote = ("星海南岭金属(项目编号:示例(招)字2026106号)的评标工作已经结束。"
                 "\n异议受理部门(招标人):广东星海南岭工程技术有限公司")
        document = build_document(
            run_id=RUN_ID, source_id="S34", title="星海南岭金属设备中标候选人公示",
            url="https://gdzbcg.com.cn/display.php?id=12", text=quote,
            publish_date="2026-10-10", doc_type="procurement_notice")
        self.store.record_observation(ToolObservation(
            "TO-OTHER", RUN_ID, "O-OTHER", "T-OTHER", "read_document",
            document_ids=(document.document_id,), created_at=NOW),
            [document], {document.document_id: quote})
        task = make_task(card_id="Q15", tool="search_records", sources=("S34",),
                         params={"query": "模型猜测的项目", "procurement_document_id": document.document_id})
        broken = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertEqual(broken.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
        self.assertEqual(connector.search_calls, [])
        self.store.record_observation(ToolObservation(
            "TO-READ", RUN_ID, OPP_ID, "T-READ", "read_document",
            document_ids=(document.document_id,), created_at=NOW))
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        query, = connector.search_calls
        self.assertIn("示例(招)字2026106号", query.query)
        self.assertIn("广东星海南岭工程技术有限公司", query.query)
        self.assertNotIn("模型猜测", query.query)
        self.assertIsNone(self.opportunity.project_ref)

    def test_institution_procurement_followup_binds_project_and_lot_on_read(self):
        from mca_harness.app import load_rules

        self.entity.primary_unit = "太原理工大学"
        self.opportunity.execution_unit = "太原理工大学矿业工程学院"
        host = "https://cgzb.tyut.edu.cn"
        ref = "1499002026AGK04108"
        other = "1499002026AGK03617"

        def original(path, *, number=ref, lot="1", kind="news"):
            text = f"太原理工大学招标采购中心\n采购项目编号：{number}\n包号：{lot}\n1.采购人信息\n名 称：太原理工大学"
            return base.ToolDocument(build_document(
                run_id=RUN_ID, source_id="S29", title="设备采购更正公告", url=f"{host}/{path}",
                text=text, publish_date="2026-11-24", doc_type=kind, access_level="article_text",
            ), text)

        seed = original("correction")
        self.store.record_observation(ToolObservation(
            "TO-SEED", RUN_ID, OPP_ID, "T-SEED", "read_document",
            document_ids=(seed.document.document_id,), created_at=NOW),
            [seed.document], {seed.document.document_id: seed.text})
        hits = [build_item(title="太原理工大学设备采购公告", url=f"{host}/{path}", source_id="S29", snippet=snippet)
                for path, snippet in (("match", f"项目编号：{ref}\n包号：1"),
                                      ("another-lot", f"项目编号：{ref}\n包号：2"),
                                      ("another-project", f"项目编号：{other}\n包号：1"),
                                      ("ambiguous", "采购验收记录"))]
        search = ScriptedConnector(name="search_records", source_ids=("S29",), outcomes=[make_result(
            "search_records", ObsStatus.OK, items=hits,
            per_source={"S29": source_status("S29", ObsStatus.OK, count=len(hits))})])
        reader = ScriptedConnector(name="read_document", source_ids=(), outcomes=[make_result(
            "read_document", ObsStatus.OK, documents=[doc]) for doc in
            (original("match"), original("ambiguous", number=other))])
        registry = self.registry({"search": search, "reader": reader}, config=load_rules())
        task = make_task(card_id="Q15", tool="search_records", sources=("S29",), params={
            "query": "模型泛搜", "procurement_scope": "institution", "procurement_stage": "outcome",
            "procurement_document_id": seed.document.document_id,
        })
        self.store.add_task(task)
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIn(f'"{ref}" "太原理工大学" "1"', search.search_calls[0].query)
        self.assertEqual({item.url for item in result.observation.items}, {f"{host}/match", f"{host}/ambiguous"})
        self.assertEqual({item["reason"] for item in result.observation.actual_params["relevance_rejected"]},
                         {"procurement_lot_ref_mismatch", "procurement_project_ref_mismatch"})
        self.store.record_observation(result.observation)

        def read(path):
            return registry.execute(make_task(
                task_id=f"T-{path}", idempotency_key=f"IDEM-{path}", card_id="READ",
                tool="read_document", sources=("S29",), params={
                    "url": f"{host}/{path}", "institution_procurement_search_task_id": task.task_id,
                }), self.opportunity, self.entity, now=NOW)

        matched, = read("match").documents
        self.assertIs(matched.doc_type, DocType.PROCUREMENT_NOTICE)
        self.assertEqual(matched.identifiers["candidate_scope"], "institution_lead")
        self.assertEqual(matched.identifiers["institution_procurement"]["project_ref"], ref)
        failed = read("ambiguous")
        self.assertEqual(failed.documents, ())
        self.assertEqual(failed.observation.stop_reason, RC.P_DEPENDENCY_UNMET)

    def test_paper_grant_followup_discovers_official_exact_reference_without_name(self):
        from mca_harness.app import load_rules
        from mca_harness.tools.connectors.bocha import BochaSearchConnector
        from mca_harness.tools.web_search import SearchHit

        ref = "52474159"
        quote = f"This work was supported by the National Natural Science Foundation under grant {ref}."
        source = build_document(run_id=RUN_ID, source_id="S39", url="https://doi.org/10.3390/fixture",
                                title="Paper", text=quote, publish_date="2026-05-01",
                                doc_type="paper", access_level="full_text")
        self.store.record_observation(ToolObservation(
            "TO-SEED", RUN_ID, OPP_ID, "T-SEED", "read_document",
            document_ids=(source.document_id,), created_at=NOW), [source], {source.document_id: quote})
        calls = []
        host = "https://www.nsfc.gov.cn"

        class GrantProvider:
            name = "bocha-stub"

            def search(self, query, *, count, domain):
                calls.append(query)
                values = (ref, ref, "52474000", f"X{ref}", f"{ref}0")
                hits = [SearchHit("项目拨款清单", f"{host}/{index}", f"批准号：{value}")
                        for index, value in enumerate(values, start=1)]
                hits.append(SearchHit("项目清单转载", "https://www.cninfo.com.cn/3p", f"批准号：{ref}"))
                return hits

        def read_result(index, value):
            text = f"公开项目清单，批准号：{value}"
            document = build_document(run_id=RUN_ID, source_id="S29", url=f"{host}/{index}",
                                      title="项目拨款清单", text=text, publish_date="2026-11-01",
                                      doc_type="news", access_level="article_text")
            return make_result("read_document", ObsStatus.OK, documents=[base.ToolDocument(document, text)])

        connector = BochaSearchConnector(provider=GrantProvider())
        reader = ScriptedConnector(name="read_document", source_ids=(), outcomes=[
            read_result(1, ref), read_result(2, "52474000")])
        registry = self.registry({"search": connector, "reader": reader}, config=load_rules())
        params = {"query": "专项拨款 设备采购", "evidence_followup": {
            "kind": "project_number", "origin_document_id": source.document_id,
            "identifier": ref, "quotes": [quote],
        }}
        task = make_task(card_id="Q05", tool="search_records", sources=("S29",), params=params)
        self.store.add_task(task)
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertEqual([item.url for item in result.observation.items], [f"{host}/1", f"{host}/2"])
        self.assertEqual(result.observation.items[0].identifiers["discovery_route"], "verified_grant_number")
        self.assertEqual(calls, [f'"{ref}" 专项拨款 设备采购'])
        self.assertEqual({item["reason"] for item in result.observation.actual_params["relevance_rejected"]},
                         {"grant_reference_unconfirmed", "grant_publisher_not_official"})
        self.store.record_observation(result.observation)

        def read(index):
            return registry.execute(make_task(
                task_id=f"T-READ-{index}", idempotency_key=f"IDEM-READ-{index}", card_id="READ",
                tool="read_document", sources=("S29",), params={
                    "url": f"{host}/{index}", "evidence_followup_search_task_id": task.task_id,
                }), self.opportunity, self.entity, now=NOW)

        exact, = read(1).documents
        self.assertEqual(exact.identifiers["grant_followup_reference"], ref)
        other = read(2)
        self.assertEqual(other.documents, ())
        self.assertEqual(other.observation.stop_reason, RC.P_DEPENDENCY_UNMET)

        forged = make_task(card_id="Q05", tool="search_records", sources=("S29",), params={
            **params, "evidence_followup": {**params["evidence_followup"], "identifier": "52474000"},
        })
        rejected = registry.execute(forged, self.opportunity, self.entity, now=NOW)
        self.assertEqual(rejected.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
        self.assertEqual(len(calls), 1)

    def test_paper_grant_publisher_comes_from_original_and_fallback_is_budgeted(self):
        from dataclasses import replace

        from mca_harness.app import load_rules
        from mca_harness.runtime.academic_seeds import paper_funding_seeds
        from mca_harness.tools.connectors.bocha import BochaSearchConnector
        from mca_harness.tools.web_search import SearchHit

        ref = "22322203"
        text = f"Acknowledgments\nThis work was funded by the National Natural Science Foundation of China (No. {ref})."
        paper = build_document(run_id=RUN_ID, source_id="S39", url="https://doi.org/10.3390/fixture",
                               title="Paper", text=text, publish_date="2026-05-01",
                               doc_type="paper", access_level="full_text")
        seed, = paper_funding_seeds(paper, text)
        self.store.record_observation(ToolObservation(
            "TO-SEED", RUN_ID, OPP_ID, "T-SEED", "read_document",
            document_ids=(paper.document_id,), created_at=NOW), [paper], {paper.document_id: text})
        campus_result = "https://www.btbu.edu.cn/project/grants.htm"
        domains = []

        class GrantProvider:
            name = "search-stub"

            def search(self, query, *, count, domain):
                domains.append(domain)
                return [SearchHit("项目批准号清单", campus_result, f"批准号：{ref}")]

        config = load_rules()
        config.thresholds = replace(config.thresholds, raw={**config.thresholds.raw, "qualification": {
            **config.thresholds.raw["qualification"], "official_grant_routing": True,
        }})
        connector = BochaSearchConnector(provider=GrantProvider())
        registry = self.registry({"search": connector}, config=config)
        task = make_task(card_id="Q05", tool="search_records", sources=("S29",), params={
            "query": "专项拨款 设备采购", "filters": {"verified_grant_publisher": "beijing.gov.cn"},
            "evidence_followup": {"kind": "project_number", "origin_document_id": paper.document_id,
                                  "identifier": ref, "quotes": [seed.quote], "funding_acknowledgment": True},
        })
        self.store.add_task(task)
        observation = registry.execute(task, self.opportunity, self.entity, now=NOW).observation

        self.assertEqual(domains, ["nsfc.gov.cn", ""])
        self.assertEqual([item.url for item in observation.items], [campus_result])
        self.assertEqual(observation.request_count, 2)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID)["requests"], 2)
        attempts = observation.actual_params["discovery_routes"]["S29"]["grant_attempts"]
        self.assertEqual([(entry["mode"], entry["items"]) for entry in attempts], [
            ("official_publisher", 0), ("open_official", 1),
        ])

    def test_index_funding_requires_a_retained_exact_field_and_linked_read(self):
        from dataclasses import replace

        from mca_harness.app import load_rules
        from mca_harness.domain import AccessLevel
        from mca_harness.runtime.academic_seeds import paper_funding_seeds
        from mca_harness.tools.connectors.bocha import BochaSearchConnector
        from mca_harness.tools.web_search import SearchHit

        funder = "National Natural Science Foundation of China"
        reference = "52474159"
        openalex = {
            **OPENALEX_PAYLOAD["results"][0],
            "awards": [{"funder_display_name": funder, "funder_award_id": reference},
                       {"funder_display_name": funder, "funder_award_id": "2026"}],
        }
        crossref = {
            **CROSSREF_PAYLOAD["message"]["items"][0],
            "funder": [{"name": funder, "award": [reference, reference, None]},
                       {"name": "Other foundation", "award": "not-an-array"}],
        }
        routes = (
            ("S03", openalex['doi'], OpenAlexConnector, "api.openalex.org", openalex),
            ("S04", f"https://doi.org/{crossref['DOI']}", CrossrefConnector,
             "api.crossref.org", {"message": crossref}),
        )
        funding_calls = []

        class GrantProvider:
            name = "search-stub"

            def search(self, query, *, count, domain):
                funding_calls.append(query)
                return [SearchHit("资助项目批准清单", "https://www.nsfc.gov.cn/projects/2026.html",
                                  f"批准号：{reference}")]

        registry = self.registry({"search": BochaSearchConnector(provider=GrantProvider())},
                                 config=load_rules())
        for source, url, connector, host, response in routes:
            with self.subTest(source=source):
                result = connector(transport=FakeTransport([(host, json_http(response))])).read(
                    ReadRequest(url=url, source_id=source), self.ctx())
                retained, = result.documents
                document, text = retained.document, retained.text
                self.assertEqual(document.identifiers["index_funding_records"], [
                    {"funder": funder, "identifier": reference},
                ])
                self.assertIn(document.access_level, (AccessLevel.ABSTRACT, AccessLevel.METADATA))
                lead, = paper_funding_seeds(document, text)
                self.assertEqual((lead.identifier, lead.issuer_context, lead.recipient_hint),
                                 (reference, funder, ""))
                self.assertEqual(lead.quote, text.splitlines()[lead.line - 1])
                changed_text = text.replace(reference, "52474158")
                self.assertEqual(paper_funding_seeds(document, changed_text), ())
                self.assertEqual(paper_funding_seeds(replace(document, identifiers={}), text), ())
                self.assertEqual(paper_funding_seeds(replace(document, source_id="S29"), text), ())
                self.store.record_observation(ToolObservation(
                    f"TO-{source}", RUN_ID, OPP_ID, f"T-{source}", "read_document",
                    document_ids=(document.document_id,), created_at=NOW), [document],
                    {document.document_id: text})

                proof = {"origin_document_id": document.document_id, "kind": "project_number",
                         "identifier": reference, "quotes": [lead.quote],
                         "funding_acknowledgment": True}
                for forged in ({"quotes": [lead.quote.replace(funder, "Other foundation")]},
                               {"identifier": "52474158"}, {"funding_acknowledgment": False}):
                    task = make_task(
                        card_id="Q05", tool="search_records", sources=("S29",),
                        params={"query": "找项目", "evidence_followup": {**proof, **forged}},
                    )
                    blocked = registry.execute(task, self.opportunity, self.entity, now=NOW)
                    self.assertEqual(blocked.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
                task = make_task(card_id="Q05", tool="search_records", sources=("S29",),
                                 params={"query": "找项目", "evidence_followup": proof})
                looked_up = registry.execute(task, self.opportunity, self.entity, now=NOW)
                self.assertEqual(looked_up.observation.items[0].identifiers["grant_reference"],
                                 reference)
        self.assertEqual(len(funding_calls), 2)

    def test_grant_equipment_budget_stays_bound_to_the_award_and_named_pi(self):
        from mca_harness.app import load_rules
        from mca_harness.tools.connectors.lab_operations import LabOperationsConnector
        from mca_harness.tools.web_search import SearchHit

        ref = "Region-KJ-202603-01"
        quote = f"项目编号：{ref}，依托单位：北京工商大学，项目负责人：张三。"
        origin = build_document(run_id=RUN_ID, source_id="S29", url="https://www.gov.cn/award-1",
                                title="正式立项公告", text=quote, publish_date="2026-09-05",
                                doc_type="project_record", access_level="article_text",
                                identifiers={"grant_followup_reference": ref})
        self.store.record_observation(ToolObservation(
            "TO-GRANT-PI", RUN_ID, OPP_ID, "T-GRANT-PI", "read_document",
            document_ids=(origin.document_id,), created_at=NOW), [origin], {origin.document_id: quote})

        host = "https://www.gov.cn"

        class EquipmentProvider:
            name = "fixed-tests"

            def search(self, query, *, count, domain):
                return [SearchHit("项目设备费清单", f"{host}/equipment-{index}", f"项目编号：{value}")
                        for index, value in enumerate((ref, ref, ref + "9"))]

        def original(index, number):
            text = f"北京工商大学张三项目的设备费预算，批准号：{number}。"
            doc = build_document(run_id=RUN_ID, source_id="S40", url=f"{host}/equipment-{index}",
                                 title="项目设备费", text=text, publish_date="2026-10-01",
                                 doc_type="facility_notice", access_level="article_text")
            return base.ToolDocument(doc, text)

        lab = LabOperationsConnector(provider=EquipmentProvider())
        reader = ScriptedConnector(name="read_document", source_ids=(), outcomes=[make_result(
            "read_document", ObsStatus.OK, documents=[doc]) for doc in (original(0, ref), original(1, ref + "9"))])
        registry = self.registry({"lab": lab, "reader": reader}, config=load_rules())
        params = {"query": "张三 设备费 预算明细", "evidence_followup": {
            "kind": "grant_equipment_budget", "origin_document_id": origin.document_id,
            "identifier": ref, "quotes": [quote],
        }}
        task = make_task(card_id="Q04", tool="search_records", sources=("S40",), params=params)
        self.store.add_task(task)
        observation = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual([item.url for item in observation.items], [f"{host}/equipment-0", f"{host}/equipment-1"])
        self.store.record_observation(observation)

        def read(index):
            return registry.execute(make_task(
                task_id=f"T-BUDGET-{index}", idempotency_key=f"IDEM-BUDGET-{index}", card_id="READ",
                tool="read_document", sources=("S40",), params={"url": f"{host}/equipment-{index}",
                    "evidence_followup_search_task_id": task.task_id, "expected_type": "facility_notice"}),
                self.opportunity, self.entity, now=NOW)

        checked, = read(0).documents
        self.assertEqual(checked.identifiers["grant_followup_reference"], ref)
        self.assertEqual(read(1).observation.stop_reason, RC.P_DEPENDENCY_UNMET)
        forged = make_task(task_id="T-FALSIFIED", idempotency_key="IDEM-FALSIFIED", card_id="Q04",
                           tool="search_records", sources=("S40",), params={**params, "evidence_followup": {
                               **params["evidence_followup"], "quotes": [quote.replace("张三", "他人")]}})
        self.assertEqual(registry.execute(forged, self.opportunity, self.entity, now=NOW).observation.stop_reason,
                         RC.P_DEPENDENCY_UNMET)

    def test_official_project_and_field_trial_keep_original_anchors_through_search_and_read(self):
        from mca_harness.app import load_rules
        from mca_harness.tools.connectors.bocha import BochaSearchConnector
        from mca_harness.tools.web_search import SearchHit

        cases = (
            ("Q05", "official_project", "废旧电池材料的低温回收", "",
             "北京工商大学张三教授主持的项目《废旧电池材料的低温回收》获批北京市重点研发计划立项。",
             "废旧电池材料的低温回收项目拨款清单", "废旧电池材料预处理项目拨款清单"),
            ("Q03", "field_trial", "A12-2工作面", "南山煤矿",
             "北京工商大学张三教授带队赴南山煤矿，选定A12-2工作面开展了工业性试验。",
             "南山煤矿A12-2 工作面试验报告", "南山煤矿XA12-2工作面试验报告"),
        )
        for card, kind, identifier, site, quote, matched, mismatch in cases:
            with self.subTest(kind=kind):
                origin = build_document(
                    run_id=RUN_ID, source_id="S29", url=f"https://www.gov.cn/{card}-announcement", title="原件",
                    text=quote, publish_date="2025-05-01", doc_type="news", access_level="article_text")
                self.store.record_observation(ToolObservation(
                    f"TO-{card}-ORIGIN", RUN_ID, OPP_ID, f"T-{card}-ORIGIN", "read_document",
                    document_ids=(origin.document_id,), created_at=NOW), [origin], {origin.document_id: quote})
                base_url = f"https://www.gov.cn/{card}-"
                search_out = [SearchHit(matched, f"{base_url}1"), SearchHit(matched, f"{base_url}2"),
                              SearchHit(mismatch, f"{base_url}3")]
                queries = []

                class Provider:
                    name = "bocha-stub"

                    def search(self, query, *, count, domain):
                        queries.append(query)
                        return search_out

                documents = [build_document(
                    run_id=RUN_ID, source_id="S29", url=f"{base_url}{index}", title="试点记录", text=body,
                    publish_date="2025-06-01", doc_type="news", access_level="article_text")
                    for index, body in enumerate((matched, mismatch), start=1)]
                reader = ScriptedConnector(name="read_document", source_ids=(), outcomes=[
                    make_result("read_document", ObsStatus.OK, documents=[base.ToolDocument(doc, body)])
                    for doc, body in zip(documents, (matched, mismatch))])
                registry = self.registry({"bocha": BochaSearchConnector(provider=Provider()), "reader": reader},
                                         config=load_rules())
                followup = {"kind": kind, "origin_document_id": origin.document_id, "identifier": identifier,
                            "site": site, "quotes": [quote]}
                task = make_task(task_id=f"T-{card}", idempotency_key=f"IDEM-{card}", card_id=card,
                                 tool="search_records", sources=("S29",),
                                 params={"query": "正式原件", "evidence_followup": followup})
                self.store.add_task(task)
                observation = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
                self.assertEqual([item.url for item in observation.items], [f"{base_url}1", f"{base_url}2"])
                self.assertEqual(observation.items[0].identifiers["academic_work_followup"]["identifier"], identifier)
                self.assertIn(f'"{identifier}"', queries[0])
                if site:
                    self.assertIn(f'"{site}"', queries[0])
                self.store.record_observation(observation)

                for index in (1, 2):
                    result = registry.execute(make_task(
                        task_id=f"T-{card}-READ-{index}", idempotency_key=f"IDEM-{card}-READ-{index}", card_id="READ",
                        tool="read_document", sources=("S29",), params={
                            "url": f"{base_url}{index}", "evidence_followup_search_task_id": task.task_id,
                        }), self.opportunity, self.entity, now=NOW)
                    if index == 1:
                        exact, = result.documents
                        self.assertEqual(exact.identifiers["academic_work_followup"]["origin_document_id"], origin.document_id)
                    else:
                        self.assertEqual(result.documents, ())
                        self.assertEqual(result.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
                forged = make_task(task_id=f"T-{card}-FORGED", idempotency_key=f"IDEM-{card}-FORGED", card_id=card,
                                   tool="search_records", sources=("S29",), params={
                                       "query": "正式原件", "evidence_followup": {**followup, "quotes": [mismatch]},
                                   })
                result = registry.execute(forged, self.opportunity, self.entity, now=NOW)
                self.assertEqual(result.observation.stop_reason, RC.P_DEPENDENCY_UNMET)
                self.assertEqual(len(queries), 1)

    def test_explicit_q30_query_preserves_named_laboratory_at_provider(self):
        from mca_harness.app import load_rules
        from mca_harness.tools.connectors.bocha import BochaSearchConnector

        calls = []

        class Provider:
            name = "bocha-stub"

            def search(self, query, *, count, domain):
                calls.append(query)
                return []

        connector = BochaSearchConnector(provider=Provider(), source_ids=("S29", "S10"), settings={
            "S29": {"query_template": "{unit} 实验室 使用单位"},
            "S10": {"query_template": "{name} 中标", "query_hints": ["采购公告"]},
        })
        registry = self.registry({"bocha": connector}, config=load_rules())
        explicit_query = "北京工商大学 纳米表征联合实验室 试点预算 归口职责"
        task = make_task(card_id="Q30", tool="search_records", sources=("S29", "S10"),
                         params={"query": explicit_query})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertEqual(calls, [explicit_query, explicit_query + " 采购公告"])
        self.assertNotIn("source_queries", result.observation.actual_params)

    def test_execute_search_produces_observation_documents_and_budget(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            self.search_ok("S03", with_document=True)])
        registry = self.registry({"papers": connector})
        task = make_task()
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        observation = result.observation
        self.assertIs(observation.status, ObsStatus.OK)
        self.assertEqual(observation.tool, "search_papers")
        self.assertTrue(observation.observation_id.startswith("TO-"))
        self.assertEqual(observation.observation_id,
                         util.make_id("TO", RUN_ID, "T-0001", 1))
        self.assertEqual(observation.run_id, RUN_ID)
        self.assertEqual(observation.task_id, "T-0001")
        self.assertEqual(observation.opportunity_id, OPP_ID)
        self.assertEqual(len(observation.items), 1)
        self.assertEqual(observation.request_count, 1)
        self.assertEqual(observation.retry_count, 0)
        self.assertEqual(observation.created_at, NOW)
        self.assertEqual(observation.per_source["S03"]["status"], "ok")
        # documents 与 texts 可直接交给 store.record_observation
        self.assertEqual(len(result.documents), 1)
        document = result.documents[0]
        self.assertIn(document.document_id, result.texts)
        self.assertEqual(document.run_id, RUN_ID)
        self.assertEqual(observation.document_ids, (document.document_id,))
        # 每次实际请求计入预算
        self.assertEqual(
            self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 1)

    def test_multi_source_fanout_and_per_source(self):
        connectors = {
            "papers": ScriptedConnector(source_ids=("S03",), outcomes=[
                self.search_ok("S03")]),
            "crossref": ScriptedConnector(source_ids=("S04",), outcomes=[
                self.search_ok("S04", title="High-throughput electrolytes",
                               url="https://doi.org/10.1/abc")]),
        }
        registry = self.registry(connectors)
        task = make_task(sources=("S03", "S04"))
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(len(result.observation.items), 2)
        self.assertEqual(result.observation.per_source["S03"]["count"], 1)
        self.assertEqual(result.observation.per_source["S04"]["count"], 1)
        self.assertEqual(result.observation.request_count, 2)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 2)

    def test_first_source_hit_is_visible_before_second_source_finishes(self):
        bus = EventBus()
        self.store.set_event_bus(bus)
        hits = []
        bus.subscribe(lambda event: hits.append(event) if event.event_type is EventType.TOOL_HITS_RETURNED else None)
        seen_during_second_search = []
        first_result = self.search_ok("S03", title="已返回的资料", with_document=True)
        first_result.items[0].source_family = "doi:10.1234/example"
        first = ScriptedConnector(source_ids=("S03",), outcomes=[first_result])
        second = ScriptedConnector(source_ids=("S04",), outcomes=[
            self.search_ok("S04", title="晚返回的资料", url="https://doi.org/10.1/later")])
        original = second.search

        def second_search(request, ctx):
            seen_during_second_search.extend(hits)
            return original(request, ctx)

        task = make_task(sources=("S03", "S04"))
        registry = self.registry({"papers": first, "crossref": second})
        with mock.patch.object(second, "search", side_effect=second_search):
            result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertEqual(len(result.observation.items), 2)
        self.assertEqual(len(seen_during_second_search), 1)
        self.assertEqual(seen_during_second_search[0].task_id, task.task_id)
        self.assertEqual(seen_during_second_search[0].payload["hits"][0]["title"], "已返回的资料")
        self.assertEqual(seen_during_second_search[0].payload["hits"][0]["doi"], "doi:10.1234/example")
        self.assertTrue(seen_during_second_search[0].payload["hits"][1]["document"])

    def test_resolve_tool(self):
        registry = self.registry({})
        self.assertEqual(registry.resolve_tool("Q02", ("S03",)), "search_papers")
        self.assertEqual(registry.resolve_tool("Q02", ("S04",)), "search_papers")
        self.assertEqual(registry.resolve_tool("Q04", ("S08",)), "search_records")
        self.assertEqual(registry.resolve_tool("Q04", ()), "search_records")
        self.assertEqual(registry.resolve_tool("Q02", ()), "search_papers")

    def test_tool_whitelist_blocks_unknown_tool(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok()])
        registry = self.registry({"papers": connector})
        task = make_task(tool="drop_tables")
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_TOOL_NOT_ALLOWED)
        self.assertEqual(connector.search_calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID), {})

    def test_unknown_card_is_blocked(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok()])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(card_id="Q99"), self.opportunity,
                                  self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_ACTION_INVALID)

    def test_domain_whitelist_blocks_source_without_request(self):
        config = make_config(policy_raw={"allowed_domains": ["example.com"]})
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok()])
        registry = self.registry({"papers": connector}, config=config)
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_POLICY_DENIED)
        self.assertEqual(result.observation.per_source["S03"]["limited"], True)
        self.assertEqual(connector.search_calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID), {})

    def test_idempotency_dedupes_without_budget(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            self.search_ok("S03"), self.search_ok("S03")])
        registry = self.registry({"papers": connector})
        task = make_task()
        # 运行时先登记任务；账本已知该幂等键后，重复投递才去重
        self.store.add_task(task)
        first = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(first.observation.status, ObsStatus.OK)
        second = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(second.observation.status, ObsStatus.EMPTY)
        self.assertEqual(second.observation.stop_reason, RC.P_DUPLICATE_TASK)
        self.assertEqual(second.observation.request_count, 0)
        self.assertEqual(len(connector.search_calls), 1)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 1)

    def test_resume_persists_real_observation_after_legacy_zero_request_duplicate(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")])
        registry = self.registry({"papers": connector})
        task = make_task()
        self.store.add_task(task)
        self.store.claim_idempotency(RUN_ID, task.idempotency_key, "tool_call", ref=task.task_id)
        legacy = registry.execute(task, self.opportunity, self.entity, now=NOW).observation
        self.assertEqual(legacy.stop_reason, RC.P_DUPLICATE_TASK)
        self.store.record_observation(legacy)
        recovered, = self.store.recover_tool_work(RUN_ID, OPP_ID, now=NOW)
        self.assertEqual(recovered["action"], "retry_without_saved_result")

        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.store.record_observation(result.observation, result.documents, result.texts)
        after = self.store.list_observations(RUN_ID, OPP_ID)
        self.assertEqual([row.request_count for row in after], [0, 1])
        self.assertNotEqual(after[0].observation_id, after[1].observation_id)
        self.assertTrue(after[1].items)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID)["requests"], 1)

    def test_budget_precheck_blocks_before_any_request_and_is_resumable(self):
        run = self.store.get_run(RUN_ID)
        run.budget = {"requests_per_opportunity": 1}
        self.store.update_run(run)
        connectors = {
            "papers": ScriptedConnector(source_ids=("S03",), outcomes=[self.empty("S03")]),
            "crossref": ScriptedConnector(source_ids=("S04",), outcomes=[self.search_ok("S04")]),
        }
        registry = self.registry(connectors)
        task = make_task(sources=("S03", "S04"))
        blocked = registry.execute(task, self.opportunity, self.entity, now=NOW)
        # 预算预检：剩余 1 < 计划 2 → 受阻观察，零请求、零预算占用
        self.assertIs(blocked.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(blocked.observation.stop_reason, RC.P_BUDGET_EXHAUSTED)
        self.assertEqual(blocked.observation.request_count, 0)
        self.assertEqual(connectors["papers"].search_calls, [])
        self.assertEqual(connectors["crossref"].search_calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID), {})
        # 幂等键未被占用：预算恢复后同一任务可重新执行（可恢复）
        run = self.store.get_run(RUN_ID)
        run.budget = {"requests_per_opportunity": 12}
        self.store.update_run(run)
        resumed = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(resumed.observation.status, ObsStatus.OK)
        self.assertEqual(len(connectors["papers"].search_calls), 1)
        self.assertEqual(len(connectors["crossref"].search_calls), 1)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 2)

    def test_successful_observation_has_no_budget_stop_reason(self):
        connector = ScriptedConnector(source_ids=("S03",),
                                      outcomes=[self.search_ok("S03")])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertIsNone(result.observation.stop_reason)

    def test_read_budget_precheck_blocks_when_remaining_zero(self):
        connector = ScriptedConnector(source_ids=("S03",),
                                      outcomes=[self.search_ok("S03")])
        reader = DocumentReaderConnector(DocumentReader(self.policy,
                                                        offline_only=True))
        registry = self.registry({"papers": connector, "read_document": reader})
        # 先消耗掉唯一预算
        run = self.store.get_run(RUN_ID)
        run.budget = {"requests_per_opportunity": 1}
        self.store.update_run(run)
        first = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(first.observation.status, ObsStatus.OK)
        read_task = make_task(task_id="T-0002", tool="read_document", card_id="",
                              params={"fixture_id": "PE-MOCK-WANHUA-2026-03-20"},
                              idempotency_key="IDEM-READ-1")
        blocked = registry.execute(read_task, self.opportunity, self.entity, now=NOW)
        self.assertIs(blocked.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(blocked.observation.stop_reason, RC.P_BUDGET_EXHAUSTED)
        self.assertEqual(blocked.observation.request_count, 0)

    def test_offline_per_source_counts_match_items(self):
        offline = OfflineConnector(fixture_root=FIXTURE_ROOT)
        registry = self.registry({"offline": offline}, offline_only=True)
        entity = Entity(entity_id="E-IND-00001", run_id=RUN_ID, track=Track.INDUSTRY,
                        canonical_name="万华化学集团股份有限公司",
                        primary_unit="万华化学集团股份有限公司")
        opportunity = Opportunity(
            opportunity_id="O-IND-00001-01", run_id=RUN_ID, entity_id="E-IND-00001",
            track=Track.INDUSTRY, execution_unit="万华化学集团股份有限公司",
            experiment_stage="待定位")
        task = make_task(tool="search_records", card_id="Q02",
                         sources=("S11",),
                         params={"query": "高通量 自动化 研发投入 共享中心"},
                         idempotency_key="IDEM-OFFLINE-1")
        result = registry.execute(task, opportunity, entity, now=NOW)
        observation = result.observation
        self.assertIs(observation.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in observation.items], ["S11"])
        # per_source 与 items 一致：items 来自 S11 就计入 S11，不出现 ok 但 count=0 的条目
        self.assertEqual(set(observation.per_source), {"S11"})
        self.assertEqual(observation.per_source["S11"]["count"], 1)
        self.assertEqual(
            sum(int(entry["count"]) for entry in observation.per_source.values()),
            len(observation.items))
        self.assertFalse(any(entry["status"] == "ok" and int(entry["count"]) == 0
                             for entry in observation.per_source.values()))

    def test_offline_subject_gate_via_registry(self):
        offline = OfflineConnector(fixture_root=FIXTURE_ROOT)
        registry = self.registry({"offline": offline}, offline_only=True)
        cas_entity = Entity(entity_id="E-ACA-00002", run_id=RUN_ID, track=Track.ACADEMIC,
                            canonical_name="中国科学院物理研究所",
                            primary_unit="中国科学院物理研究所")
        cas_opportunity = Opportunity(
            opportunity_id="O-ACA-00002-01", run_id=RUN_ID, entity_id="E-ACA-00002",
            track=Track.ACADEMIC, execution_unit="中国科学院物理研究所",
            experiment_stage="待定位", project_ref="OITC-G260571611")
        task = make_task(task_id="T-0003", tool="search_records", card_id="Q02",
                         sources=("S10",),
                         params={"query": "高通量 自动化 XRD 共享中心 采购"},
                         idempotency_key="IDEM-CAS-1")
        result = registry.execute(task, cas_opportunity, cas_entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in result.observation.items], ["S10"])
        self.assertEqual(result.observation.per_source["S10"]["count"], 1)

    # -- 卡片—来源一致性（Lead 集成修 4）--------------------------------- #
    def _offline_registry(self) -> ToolRegistry:
        return self.registry({"offline": OfflineConnector(fixture_root=FIXTURE_ROOT)},
                             offline_only=True)

    @staticmethod
    def _industry_wanhua():
        entity = Entity(entity_id="E-IND-00001", run_id=RUN_ID, track=Track.INDUSTRY,
                        canonical_name="万华化学集团股份有限公司",
                        primary_unit="万华化学集团股份有限公司")
        opportunity = Opportunity(
            opportunity_id=OPP_ID, run_id=RUN_ID, entity_id="E-IND-00001",
            track=Track.INDUSTRY, execution_unit="万华化学集团股份有限公司",
            experiment_stage="待定位")
        return entity, opportunity

    def test_q01_identity_sources_do_not_return_annual_report(self):
        registry = self._offline_registry()
        entity, opportunity = self._industry_wanhua()
        task = make_task(task_id="T-Q01", tool="search_records", card_id="Q02",
                         sources=("S01", "S02", "S12"),
                         params={"query": "万华化学 高通量 自动化 研发投入"},
                         idempotency_key="IDEM-Q01")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.EMPTY)
        self.assertEqual(result.observation.items, ())
        self.assertEqual(result.documents, ())
        self.assertEqual(set(result.observation.per_source), {"S01", "S02", "S12"})
        self.assertTrue(all(entry["status"] == "empty"
                            for entry in result.observation.per_source.values()))

    def test_q02_paper_sources_do_not_return_annual_report(self):
        registry = self._offline_registry()
        entity = Entity(entity_id="E-ACA-00005", run_id=RUN_ID, track=Track.ACADEMIC,
                        canonical_name="University of Liverpool",
                        primary_unit="University of Liverpool")
        opportunity = Opportunity(
            opportunity_id=OPP_ID, run_id=RUN_ID, entity_id="E-ACA-00005",
            track=Track.ACADEMIC, execution_unit="University of Liverpool",
            experiment_stage="待定位")
        task = make_task(task_id="T-Q02", tool="search_records", card_id="Q02",
                         sources=("S03", "S04"),
                         params={"query": "modular robotic autonomous materials"},
                         idempotency_key="IDEM-Q02")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertTrue({item.source_id for item in result.observation.items}
                        <= {"S03", "S04"})
        event_ids = {item.raw.get("event_id") for item in result.observation.items}
        self.assertNotIn("PE-MOCK-WANHUA-2026-03-20", event_ids)
        self.assertNotIn("S11", result.observation.per_source)
        self.assertFalse(any(doc.source_id == "S11" for doc in result.documents))

    def test_q08_annual_source_returns_annual_fixture(self):
        registry = self._offline_registry()
        entity, opportunity = self._industry_wanhua()
        task = make_task(task_id="T-Q08", tool="search_records", card_id="Q02",
                         sources=("S11", "S12"),
                         params={"query": "高通量 自动化平台 研发投入"},
                         idempotency_key="IDEM-Q08")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in result.observation.items], ["S11"])
        self.assertEqual(result.observation.per_source["S11"]["count"], 1)
        self.assertEqual(result.observation.per_source["S12"]["status"], "empty")

    def test_q15_procurement_source_requires_subject_match(self):
        registry = self._offline_registry()
        cas_entity = Entity(entity_id="E-ACA-00006", run_id=RUN_ID,
                            track=Track.ACADEMIC,
                            canonical_name="中国科学院物理研究所",
                            primary_unit="中国科学院物理研究所")
        cas_opportunity = Opportunity(
            opportunity_id=OPP_ID, run_id=RUN_ID, entity_id="E-ACA-00006",
            track=Track.ACADEMIC, execution_unit="中国科学院物理研究所",
            experiment_stage="待定位", project_ref="OITC-G260571611")
        matched = registry.execute(make_task(
            task_id="T-Q15A", tool="search_records", card_id="Q02",
            sources=("S10",), params={"query": "高通量 XRD 更正公告"},
            idempotency_key="IDEM-Q15A"), cas_opportunity, cas_entity, now=NOW)
        self.assertIs(matched.observation.status, ObsStatus.OK)
        self.assertEqual([item.source_id for item in matched.observation.items], ["S10"])
        unrelated = Entity(entity_id="E-ACA-00007", run_id=RUN_ID,
                           track=Track.ACADEMIC, canonical_name="完全无关的单位",
                           primary_unit="完全无关的单位")
        unrelated_opportunity = Opportunity(
            opportunity_id=OPP_ID, run_id=RUN_ID, entity_id="E-ACA-00007",
            track=Track.ACADEMIC, execution_unit="完全无关的单位",
            experiment_stage="待定位")
        unmatched = registry.execute(make_task(
            task_id="T-Q15B", tool="search_records", card_id="Q02",
            sources=("S10",), params={"query": "高通量 XRD 更正公告"},
            idempotency_key="IDEM-Q15B"), unrelated_opportunity, unrelated, now=NOW)
        self.assertIs(unmatched.observation.status, ObsStatus.EMPTY)
        self.assertEqual(unmatched.observation.items, ())

    def test_reconcile_per_source_fills_item_sources(self):
        # 连接器误把 items 记在别处时，注册表按 items 真实来源补齐计数
        item = build_item(title="某命中", url="https://www.btbu.edu.cn/mock/x",
                          source_id="S99")
        mislabeled = make_result(
            "search_papers", ObsStatus.OK, items=[item],
            per_source={"S03": source_status("S03", ObsStatus.EMPTY, count=0)})
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[mislabeled])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        per_source = result.observation.per_source
        self.assertEqual(per_source["S99"]["count"], 1)
        self.assertEqual(per_source["S99"]["status"], "ok")
        self.assertEqual(sum(int(entry["count"]) for entry in per_source.values()),
                         len(result.observation.items))

    def test_offline_only_never_calls_live_connector(self):
        live = ScriptedConnector(source_ids=("S03",), connector_type="openalex",
                                 outcomes=[self.search_ok("S03")])
        registry = self.registry({"live": live}, offline_only=True)
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        # 无 offline 连接器时不能退化为 live 调用：只能 blocked
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(live.search_calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID), {})

    def test_degraded_retried_once_then_ok(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            self.degraded("S03", "timeout"),
            self.search_ok("S03"),
        ])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(result.observation.retry_count, 1)
        self.assertEqual(result.observation.request_count, 2)
        self.assertEqual(len(connector.search_calls), 2)
        self.assertEqual(len(self.sleeps), 1)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 2)

    def test_retry_is_bounded_to_one(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            self.degraded("S03"), self.degraded("S03"), self.search_ok("S03")])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.DEGRADED)
        self.assertEqual(result.observation.retry_count, 1)
        self.assertEqual(len(connector.search_calls), 2)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 2)

    def test_connector_exception_becomes_degraded_not_empty(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            TimeoutError("timed out"), TimeoutError("timed out again")])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.DEGRADED)
        self.assertEqual(result.observation.stop_reason, RC.S_TOOL_FAILED)
        self.assertIn("连接器异常", result.observation.error or "")
        self.assertEqual(result.observation.items, ())
        self.assertEqual(result.documents, ())

    def test_connector_invalid_return_type_is_degraded(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=["not a tool result",
                                                                     "still not"])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.DEGRADED)
        self.assertIn("契约", result.observation.error or "")

    def test_manual_source_in_online_mode_is_blocked_observation(self):
        manual = ManualConnector(source_ids=("S11",))
        registry = self.registry({"manual": manual})
        task = make_task(card_id="Q14", tool="search_records", sources=("S11",),
                         params={"query": "采购意向"})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, "MANUAL_ONLY")
        self.assertEqual(result.observation.per_source["S11"]["status"], "blocked")
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 1)

    def test_offline_only_routes_all_sources_to_offline_connector(self):
        live = ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")])
        offline = OfflineConnector(fixture_root=FIXTURE_ROOT)
        registry = self.registry({"papers": live, "offline": offline},
                                 offline_only=True)
        entity = Entity(entity_id="E-ACA-00003", run_id=RUN_ID,
                        track=Track.ACADEMIC,
                        canonical_name="University of Liverpool",
                        primary_unit="University of Liverpool")
        opportunity = Opportunity(
            opportunity_id="O-ACA-00003-01", run_id=RUN_ID,
            entity_id="E-ACA-00003", track=Track.ACADEMIC,
            execution_unit="University of Liverpool", experiment_stage="待定位")
        task = make_task(task_id="T-OFFLINE-1", sources=("S03",), params={
            "query": "modular robotic autonomous materials screening"},
            idempotency_key="IDEM-OFFLINE-ROUTE")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(result.observation.items[0].source_id, "S03")
        self.assertEqual(live.search_calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 1)

    def test_offline_only_reads_fixture_not_network(self):
        offline = OfflineConnector(fixture_root=FIXTURE_ROOT)
        transport = FakeTransport([])
        reader = DocumentReaderConnector(DocumentReader(self.policy,
                                                        offline_only=True,
                                                        transport=transport))
        registry = self.registry({"offline": offline, "read_document": reader},
                                 offline_only=True)
        task = make_task(tool="read_document", card_id="", params={
            "fixture_id": "PE-MOCK-BTBU-XRD-2025-01-10", "source_id": "S08"})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(len(result.documents), 1)
        self.assertIn("X射线衍射仪", list(result.texts.values())[0])
        self.assertEqual(transport.calls, [])

    def test_read_url_goes_through_reader_and_policy(self):
        transport = FakeTransport([("news.example", html_http(
            "<html><title>新闻</title><p>公开报道正文。</p></html>"))])
        reader = DocumentReaderConnector(DocumentReader(
            self.policy, transport=transport))
        registry = self.registry({"read_document": reader})
        task = make_task(tool="read_document", card_id="", params={
            "url": "https://news.example/a", "expected_type": "html"})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 1)

    def test_read_degrades_and_retries(self):
        degraded_doc = make_result(
            "read_document", ObsStatus.DEGRADED,
            per_source={"S03": source_status("S03", ObsStatus.DEGRADED,
                                             error="timeout")},
            error="timeout")
        good_doc = make_result(
            "read_document", ObsStatus.OK,
            per_source={"S03": source_status("S03", ObsStatus.OK, count=1)},
            documents=[base.ToolDocument(
                document=build_document(run_id=RUN_ID, source_id="S03",
                                        url="https://api.openalex.org/works/W1",
                                        text="摘要正文"),
                text="摘要正文")])
        reader = ScriptedConnector(name="read_document", source_ids=("S03",),
                                   outcomes=[degraded_doc, good_doc])
        registry = self.registry({"read_document": reader})
        task = make_task(tool="read_document", card_id="",
                         params={"url": "https://api.openalex.org/works/W1",
                                 "source_id": "S03"})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(result.observation.retry_count, 1)
        self.assertEqual(len(reader.read_calls), 2)

    def test_read_without_target_is_blocked(self):
        reader = DocumentReaderConnector(DocumentReader(self.policy,
                                                        offline_only=True))
        registry = self.registry({"read_document": reader})
        task = make_task(tool="read_document", card_id="", params={})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_ACTION_INVALID)

    def test_empty_search_is_empty_observation(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[self.empty("S03")])
        registry = self.registry({"papers": connector})
        result = registry.execute(make_task(), self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.EMPTY)
        self.assertEqual(result.observation.items, ())

    def test_partial_when_one_source_denied_by_domain(self):
        config = make_config(policy_raw={
            "allowed_domains": ["api.openalex.org", "openalex.org"]})
        connectors = {
            "papers": ScriptedConnector(source_ids=("S03",), outcomes=[self.search_ok("S03")]),
            "crossref": ScriptedConnector(source_ids=("S04",), outcomes=[self.search_ok("S04")]),
        }
        registry = self.registry(connectors, config=config)
        result = registry.execute(make_task(sources=("S03", "S04")),
                                  self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.PARTIAL)
        self.assertIsNotNone(result.observation.items)
        self.assertEqual(result.observation.per_source["S04"]["status"], "blocked")
        self.assertEqual(connectors["crossref"].search_calls, [])

    def test_capability_snapshot_and_tool_names(self):
        connectors = {
            "papers": ScriptedConnector(source_ids=("S03",)),
            "records": ScriptedConnector(name="search_records", source_ids=("S08",)),
            "read_document": ScriptedConnector(name="read_document", source_ids=()),
        }
        registry = self.registry(connectors)
        snapshot = registry.capability_snapshot()
        self.assertIn("search_papers", snapshot["tools"])
        self.assertIn("S03", snapshot["sources"])
        self.assertFalse(snapshot["offline_only"])
        self.assertEqual(registry.tool_names(),
                         ["read_document", "search_papers", "search_records"])

    def test_toolless_registry_tool_names_respects_allowlist(self):
        config = make_config(policy_raw={
            "tool_allowlist": ["search_papers"]})
        registry = self.registry({
            "papers": ScriptedConnector(source_ids=("S03",)),
            "manual": ManualConnector(source_ids=("S11",)),
        }, config=config)
        self.assertEqual(registry.tool_names(), ["search_papers"])

    def test_query_rendered_from_card_template(self):
        seen: list[SearchRequest] = []

        class CapturingConnector(ScriptedConnector):
            def search(connector_self, request, ctx):  # noqa: N805
                seen.append(request)
                return self.search_ok("S03")

        connector = CapturingConnector(source_ids=("S03",))
        registry = self.registry({"papers": connector})
        task = make_task(params={})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertIn("张三", seen[0].query)
        self.assertIn("电池材料", seen[0].query)

    def test_missing_query_and_template_is_blocked(self):
        empty_card = make_cards()["Q04"]
        config = make_config()
        config.cards = dict(config.cards)
        config.cards["Q04"] = Card.from_dict({
            "card_id": "Q04", "task": "无模板", "track": "both",
            "source_ids": ["S08"], "query_templates": {}, "judgment_keys": [],
            "stages": ["executing"], "priority": 3, "max_results": 5,
            "target_gap": "x", "stop_conditions": [], "expected_facts": [],
            "misjudgments": [], "requires_fields": [],
        })
        connector = ScriptedConnector(name="search_records", source_ids=("S08",))
        registry = self.registry({"records": connector}, config=config)
        task = make_task(card_id="Q04", tool="search_records", sources=("S08",),
                         params={})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.BLOCKED)
        self.assertEqual(result.observation.stop_reason, RC.P_ACTION_INVALID)
        self.assertEqual(empty_card.query_templates.get("zh") is not None, True)

    def test_observation_ids_increase_per_run(self):
        connector = ScriptedConnector(source_ids=("S03",), outcomes=[
            self.search_ok("S03"), self.search_ok("S03")])
        registry = self.registry({"papers": connector})
        first = registry.execute(make_task(idempotency_key="IDEM-A"),
                                 self.opportunity, self.entity, now=NOW)
        second = registry.execute(make_task(task_id="T-0002", idempotency_key="IDEM-B"),
                                  self.opportunity, self.entity, now=NOW)
        self.assertTrue(first.observation.observation_id.startswith("TO-"))
        self.assertNotEqual(first.observation.observation_id,
                            second.observation.observation_id)


# --------------------------------------------------------------------------- #
# 8. build_registry 接线（Lead 约定）
# --------------------------------------------------------------------------- #
class BuildRegistryTest(ToolLayerTestCase):
    def test_build_registry_registers_all_default_connectors(self):
        registry = build_registry(self.config, self.policy, self.store,
                                  offline_only=True, fixture_root=FIXTURE_ROOT,
                                  sleep=self.sleeps.append)
        self.addCleanup(registry.close)
        self.assertEqual(
            sorted(registry.connectors),
            ["crossref", "http_html", "manual", "offline", "openalex",
             "paper_mcp", "read_document"])
        self.assertTrue(registry.offline_only)
        self.assertEqual(registry.tool_names(),
                         ["read_document", "search_papers", "search_records"])
        snapshot = registry.capability_snapshot()
        self.assertTrue(snapshot["offline_only"])
        self.assertIn("offline", snapshot["connectors"])

    def test_build_registry_offline_route_replays_fixtures(self):
        registry = build_registry(self.config, self.policy, self.store,
                                  offline_only=True, fixture_root=FIXTURE_ROOT,
                                  sleep=self.sleeps.append)
        self.addCleanup(registry.close)
        entity = Entity(entity_id="E-ACA-00004", run_id=RUN_ID,
                        track=Track.ACADEMIC, canonical_name="北京工商大学",
                        primary_unit="北京工商大学")
        opportunity = Opportunity(
            opportunity_id="O-ACA-00004-01", run_id=RUN_ID,
            entity_id="E-ACA-00004", track=Track.ACADEMIC,
            execution_unit="北京工商大学大型仪器设备共享中心",
            experiment_stage="待定位")
        task = make_task(task_id="T-BUILD-1", tool="search_records",
                         sources=("S08",), params={
                             "query": "北京工商大学 XRD 共享中心 试运行"},
                         idempotency_key="IDEM-BUILD-1")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertEqual(result.observation.items[0].source_id, "S08")
        self.assertEqual(len(result.documents), 1)
        self.assertEqual(list(result.texts.values())[0][:4], "来源：大")

    def test_build_registry_offline_read_fixture(self):
        registry = build_registry(self.config, self.policy, self.store,
                                  offline_only=True, fixture_root=FIXTURE_ROOT,
                                  sleep=self.sleeps.append)
        self.addCleanup(registry.close)
        task = make_task(tool="read_document", card_id="", params={
            "fixture_id": "PE-MOCK-WANHUA-2026-03-20"})
        result = registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertIn("高通量自动化平台", list(result.texts.values())[0])

    def test_build_registry_offline_never_uses_live_connectors(self):
        transport = FakeTransport([("api.openalex.org", json_http(OPENALEX_PAYLOAD)),
                                   ("api.crossref.org", json_http(CROSSREF_PAYLOAD))])
        registry = build_registry(self.config, self.policy, self.store,
                                  offline_only=True, fixture_root=FIXTURE_ROOT,
                                  transport=transport, sleep=self.sleeps.append)
        self.addCleanup(registry.close)
        # 主体不在夹具中的查询：离线回放返回 empty，但绝不退化为 live HTTP 调用
        entity = Entity(entity_id="E-ACA-00009", run_id=RUN_ID,
                        track=Track.ACADEMIC, canonical_name="完全不存在的主体")
        opportunity = Opportunity(
            opportunity_id="O-ACA-00009-01", run_id=RUN_ID,
            entity_id="E-ACA-00009", track=Track.ACADEMIC,
            execution_unit="完全不存在的主体", experiment_stage="待定位")
        task = make_task(task_id="T-0909", sources=("S03", "S04"),
                         params={"query": "高通量 XRD 自动化"},
                         idempotency_key="IDEM-OFFLINE-LIVE")
        result = registry.execute(task, opportunity, entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.EMPTY)
        self.assertEqual(transport.calls, [])
        self.assertEqual(self.store.budget_used(RUN_ID, OPP_ID).get("requests"), 2)

    def test_build_registry_offline_does_not_configure_mcp(self):
        registry = build_registry(
            self.config, self.policy, self.store, offline_only=True,
            fixture_root=FIXTURE_ROOT, sleep=self.sleeps.append,
            mcp_command=["definitely-no-such-mcp-command"])
        self.addCleanup(registry.close)
        paper_connector = registry.connectors["paper_mcp"]
        self.assertFalse(paper_connector.configured)
        self.assertIsNone(paper_connector._command)
        # 也不会因为离线执行而启动 MCP 子进程
        result = registry.execute(
            make_task(task_id="T-MCP-OFF", tool="search_records", sources=("S08",),
                      params={"query": "北京工商大学 XRD 共享中心 试运行"},
                      idempotency_key="IDEM-MCP-OFF"),
            self.opportunity, self.entity, now=NOW)
        self.assertIs(result.observation.status, ObsStatus.OK)
        self.assertFalse(paper_connector.configured)


if __name__ == "__main__":
    unittest.main(verbosity=2)
