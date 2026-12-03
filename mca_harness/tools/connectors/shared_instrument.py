"""Public university instrument inventory and equipment record reader."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Mapping
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..reader import decode_body, extract_document_text, looks_like_challenge
from ..web_search import is_public_result
from .academic_portal import PortalLookup, campus_root, institution_labels, institution_mentioned
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, ReadRequest, SearchRequest,
    ToolDocument, ToolResult, TransportError, build_document, build_item,
    classify_http_status, html_headers, make_result, source_status, urllib_transport,
)


_CARDS = frozenset({"Q03", "Q04", "Q26"})
_AJAX_LIST = "AJAX/Index/Equipment/getEquipments/0"
_AJAX_HANDLER = re.compile(r"['\"]AJAX/Index/Equipment/getEquipments/(?:0)?['\"]", re.I)
_AJAX_RECORD = r"ajax/[^/]+/equipment/view/([1-9]\d*)"
_HTML_RECORD = r"equipment/([1-9]\d*)"
_INSTRUMENT_TERMS = re.compile(
    r"原位测试|热膨胀|热机械|疲劳|拉伸|微纳力学|力学|三轴|万能试验机|X射线衍射(?:仪)?|"
    r"XRD|扫描电子显微镜|扫描电镜|透射电子显微镜|透射电镜|拉曼|红外|质谱|核磁|色谱|"
    r"光谱|显微镜|磁性能|电化学|压痕|硬度|热分析|热重|粒度|差示扫描", re.I)
_CONTACT_LINE = re.compile(r"^\s*(?:联系人|负责人员|联系电话|电话|邮箱|电子邮件|微信|QQ群)\s*[:：]?")
_FIELD_MARKERS = re.compile(r"(?:型\s*号|生产厂家|仪器编号|主要规格及技术指标|主要规格和技术参数)")
_INFO_BLOCK = re.compile(r"\bclass\s*=\s*['\"][^'\"]*\bequipment_basic_info\b[^'\"]*['\"]", re.I)
_DETAIL_TITLE = re.compile(
    r"<(h[1-6]|div)\b[^>]*\bclass\s*=\s*['\"][^'\"]*(?<![\w-])(?:modal-title|title)(?![\w-])[^'\"]*['\"][^>]*>(.*?)</\1>",
    re.I | re.S)
_CATALOG_LINK = re.compile(r"大型仪器|共享仪器|开放仪器|仪器设备|共享平台|仪器目录|仪器列表|仪器分类|校级平台|设备目录|设备列表|equipment (?:catalog|inventory)", re.I)
_CATALOG_NAVIGATION = re.compile(r"公告|新闻|采购|购置|招标|制度|须知|操作指南|收费标准|收费规则|更多", re.I)
_CATEGORY_LABEL = re.compile(r"(?:学院|中心|部门|课题组|分类|类别|平台)(?:\s*[(（]\s*\d+\s*[)）])?$")
_SEARCH_FIELD = re.compile(r"仪器|设备|关键词|关键字|^(?:q|query|search|keywords?)$|instrument|equipment", re.I)


class _InstrumentRecordLinks(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, str]] = []
        self.href = ""
        self.label: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.href = dict(attrs).get("href") or ""
            self.label = []

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            label = util.norm_text("".join(self.label))
            if label:
                self.links.append((self.href, label))
            self.href = ""
            self.label = []

    def handle_data(self, data):
        if self.href:
            self.label.append(data)


def _terms(request: SearchRequest) -> list[str]:
    configured = request.filters.get("instrument_terms", ())
    if isinstance(configured, str):
        configured = [configured]
    if not isinstance(configured, (list, tuple)):
        configured = []
    query = f"{request.query} {request.entity.get('material_direction') or ''}"
    terms = [util.norm_text(value) for value in configured if isinstance(value, str)]
    terms.extend(_INSTRUMENT_TERMS.findall(query))
    return util.distinct_ordered(term for term in terms if 1 < len(term) <= 24)[:2]


def _without_contact_fields(text: str) -> str:
    result = []
    skip_contact_value = False
    for line in text.splitlines():
        normalized = re.sub(r"\s+", "", line)
        if _CONTACT_LINE.search(normalized):
            skip_contact_value = ":" not in normalized and "：" not in normalized
            continue
        if line.strip() and skip_contact_value:
            skip_contact_value = False
            continue
        result.append(line)
    return util.redact_pii("\n".join(result)).strip()


def _detail_title(html: str, adapter: str) -> str:
    if adapter == "genee_html":
        block = _INFO_BLOCK.search(html)
        if not block:
            return ""
        html = html[block.end():]
    title = _DETAIL_TITLE.search(html)
    if not title:
        return ""
    fragment = title[2].encode("utf-8")
    extracted = extract_document_text(fragment, "text/html; charset=utf-8", "html")
    return util.clip(util.norm_text(str(extracted.get("text") or "")), 160)


class SharedInstrumentConnector(BaseConnector):
    """Discover public equipment catalogues and read attributable device records."""

    connector_type = "shared_instrument"

    def __init__(self, *, source_ids=("S08",), transport=None, provider=None, timeout: float = 12.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.provider = provider
        self.timeout = timeout

    @classmethod
    def applicable(cls, supports: Mapping, card_id: str, unit: str) -> bool:
        if supports.get("discover_official"):
            return bool(unit)
        return cls.directory_for(supports, card_id, unit) is not None

    @staticmethod
    def directory_for(supports: Mapping, card_id: str, unit: str) -> Mapping | None:
        target = util.norm_for_match(unit)
        if card_id not in _CARDS or not target:
            return None
        for directory in supports.get("directories", ()):
            if target in {util.norm_for_match(alias) for alias in directory.get("units", ())}:
                return directory
        return None

    def capability(self) -> dict:
        return {**super().capability(), "automated": True,
                "supports": {"entities": ["institution", "instrument"],
                             "filters": ["instrument_terms"], "per_source_limit": 4},
                "note": "按机构和设备发现公开目录，逐条读取登记详情。仪器能力和预约报价归属对应平台。"}

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = self._sources_of(request)[0]
        payload = request.to_dict()
        unit = str(request.entity.get("primary_unit") or request.opportunity.get("execution_unit") or "")
        source = ctx.config.sources.get(source_id) if ctx.config is not None else None
        if source and source.supports.get("discover_official") and request.track == "academic" and unit:
            return self._discover(request, ctx, source_id, unit)
        directory = self.directory_for(source.supports, request.card_id, unit) if source else None
        if not directory or request.track != "academic":
            return self._result(self.name, source_id, ObsStatus.BLOCKED, payload, 0,
                                "该对象暂无已登记的公开仪器目录", "INSTRUMENT_DIRECTORY_NOT_CONFIGURED")
        catalog = str(directory.get("catalog") or "")
        host = urlsplit(catalog).hostname
        adapter = directory.get("adapter")
        if adapter not in {"genee_ajax", "genee_html"} or not self._allowed(catalog, host, ctx):
            return self._result(self.name, source_id, ObsStatus.BLOCKED, payload, 0,
                                "目录域或公开接口未经登记", "P_POLICY_DENIED")
        base = catalog.split("/category/", 1)[0].rstrip("/") + "/"
        attempts = []
        payload["discovery_routes"] = {source_id: {"provider": self.connector_type, "domain": host,
                                                     "catalog": catalog, "searches": attempts}}
        terms = _terms(request) or [""]
        for term in terms:
            if attempts and ctx.reserve_request is not None and not ctx.reserve_request():
                return self._result(self.name, source_id, ObsStatus.UNKNOWN_EMPTY, payload, len(attempts),
                                    "补充设备检索词因请求预算耗尽未执行", "P_BUDGET_EXHAUSTED")
            params = urlencode({"keywords": term})
            headers = html_headers()
            if adapter == "genee_ajax":
                headers.update({"X-Requested-With": "XMLHttpRequest", "Referer": catalog,
                                "Content-Type": "application/x-www-form-urlencoded"})
                url = urljoin(base, _AJAX_LIST)
                body = urlencode({"ajax_form[m]": "instrument", "ajax_form[keywords]": term}).encode()
                method = "POST"
            else:
                url = f"{catalog}?{params}" if term else catalog
                method, body = "GET", b""
            allowed = lambda candidate: self._allowed(candidate, host, ctx)
            if not allowed(url):
                return self._result(self.name, source_id, ObsStatus.BLOCKED, payload, len(attempts),
                                    "公开目录检索接口越界", "P_POLICY_DENIED")
            attempts.append({"query": term, "url": url})
            try:
                response = self.transport(HttpRequest(url=url, body=body, method=method, headers=headers,
                                                      timeout=self.timeout, redirect_allowed=allowed))
            except (OSError, TransportError):
                return self._result(self.name, source_id, ObsStatus.DEGRADED, payload, len(attempts),
                                    "公开仪器目录请求失败", "INSTRUMENT_DIRECTORY_UNAVAILABLE")
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._result(self.name, source_id, status, payload, len(attempts),
                                    f"公开仪器目录 HTTP {response.status}", "INSTRUMENT_DIRECTORY_HTTP_ERROR")
            if not allowed(response.url or url):
                return self._result(self.name, source_id, ObsStatus.BLOCKED, payload, len(attempts),
                                    "目录重定向越界", "P_POLICY_DENIED")
            html = decode_body(response.body, response.content_type)
            if looks_like_challenge(html[:800]):
                return self._result(self.name, source_id, ObsStatus.BLOCKED, payload, len(attempts),
                                    "目录需要访问验证", "CAPTCHA_CHALLENGE")
            links = _InstrumentRecordLinks()
            links.feed(html)
            links.close()
            items = []
            seen = set()
            institution = str(directory.get("institution") or unit)
            for href, label in links.links:
                item_url = urljoin(base, href.removeprefix("gini-ajax:"))
                record_id = self._record_id(item_url, directory)
                if not record_id or record_id in seen or not allowed(item_url):
                    continue
                seen.add(record_id)
                items.append(build_item(title=label, url=item_url, publisher=institution, source_id=source_id,
                                        source_family=f"web:{host}", doc_type=DocType.FACILITY_NOTICE,
                                        access_level=AccessLevel.METADATA, rank=len(items) + 1,
                                        identifiers=self._identifiers(institution, record_id)))
                if len(items) >= max(1, min(4, request.max_results)):
                    break
            attempts[-1]["count"] = len(items)
            if items:
                return self._result(self.name, source_id, ObsStatus.OK, payload, len(attempts), items=items)
            explicit_empty = re.search(r"data-more\s*=\s*['\"]-1['\"]|(?:共有仪器|共)\s*0\s*(?:台|项)|无符合条件的仪器", html)
            if not explicit_empty:
                return self._result(self.name, source_id, ObsStatus.UNKNOWN_EMPTY, payload, len(attempts),
                                    "目录响应无可辨认的仪器原件链接或空记录标识", "INSTRUMENT_RESULT_UNCERTAIN")
        return self._result(self.name, source_id, ObsStatus.EMPTY, payload, len(attempts))

    def _discover(self, request, ctx, source_id, unit):
        lookup = PortalLookup(self, request, ctx, source_id)
        institution = institution_labels(unit)[-1]
        terms = _terms(request)
        focus = " ".join(terms)
        relevant, domains = set(), set()
        directory_searches = util.distinct_ordered([f"{institution} 大型仪器共享平台 设备目录",
                                                    f'"{institution}" 大型仪器共享平台 {focus}'.strip()])
        scoped_search = False
        pending = []
        form_searches = set()
        ajax_searches = set()
        normalized_terms = [util.norm_for_match(term).casefold().removesuffix("仪") for term in terms]
        seen, items = set(), []
        while len(seen) < 6 and not items:
            if not pending:
                confirmed = [domain for domain, match in lookup.campus_checks.items() if match]
                campus_choices = confirmed or list(domains)
                campus = campus_choices[0] if len(campus_choices) == 1 else ""
                if directory_searches:
                    hits = lookup.search(directory_searches.pop(0))
                elif not scoped_search and campus:
                    scoped_search = True
                    hits = lookup.search(f'{focus} 仪器设备 开放共享'.strip(), domain=campus)
                else:
                    break
                for hit in hits:
                    domain = campus_root(hit.url, ctx.policy)
                    if (scoped_search and domain == campus or
                            institution_mentioned(unit, f"{hit.title} {hit.site} {hit.snippet}")):
                        relevant.add(hit.url)
                        domains.add(domain)
                candidates = [hit for hit in hits if hit.url not in seen and not _CATALOG_NAVIGATION.search(hit.title)
                              and (not scoped_search or campus_root(hit.url, ctx.policy) == campus)]
                candidates.sort(key=lambda hit: (hit.url not in relevant, not bool(_CATALOG_LINK.search(hit.title))))
                pending = [hit.url for hit in candidates if hit.url in relevant or campus_root(hit.url, ctx.policy) in domains][:2]
                continue
            url = pending.pop(0)
            if url in seen:
                continue
            seen.add(url)
            page = lookup.fetch(url)
            if page is None:
                continue
            root = campus_root(page.url)
            if not lookup.confirms_campus(page, institution, check_home=url in relevant):
                continue

            leads = []
            if (_FIELD_MARKERS.search(page.text) and _INSTRUMENT_TERMS.search(page.title)
                    and not _CATALOG_NAVIGATION.search(page.title)):
                leads.append((page.url, page.title))
            page_path = urlsplit(page.url).path
            record_links = page.links
            if "/category/" in page_path and _AJAX_HANDLER.search(page.html):
                base = page.url.split("/category/", 1)[0] + "/"
                if base not in ajax_searches:
                    ajax_searches.add(base)
                    term = terms[0] if terms else ""
                    records = lookup.fetch(urljoin(base, _AJAX_LIST), method="POST", link_base=base,
                        body=urlencode({"ajax_form[m]": "instrument", "ajax_form[keywords]": term}).encode(),
                        headers={"X-Requested-With": "XMLHttpRequest", "Referer": page.url,
                                 "Content-Type": "application/x-www-form-urlencoded"})
                    if records:
                        record_links += records.links
            for target, label in record_links:
                path = urlsplit(target).path
                if (path != page_path and _INSTRUMENT_TERMS.search(label) and not _CATALOG_NAVIGATION.search(label)
                        and not _CATALOG_LINK.fullmatch(label) and not _CATEGORY_LABEL.search(label)):
                    leads.append((target, label))
            if normalized_terms:
                leads = [(target, label) for target, label in leads
                         if any(term in util.norm_for_match(label).casefold() for term in normalized_terms)]
            record_urls = set()
            for target, label in leads:
                if target in record_urls:
                    continue
                record_urls.add(target)
                adapter = "genee_ajax" if re.search(r"/" + _AJAX_RECORD + r"$", urlsplit(target).path) else "html"
                identifiers = {**self._identifiers(institution, util.make_id("DEV", target)),
                               "catalog_url": page.url, "portal_adapter": adapter}
                items.append(build_item(title=label, url=target, publisher=institution, source_id=source_id,
                                        source_family=f"web:{root}", doc_type=DocType.FACILITY_NOTICE,
                                        access_level=AccessLevel.METADATA, rank=len(items) + 1, identifiers=identifiers))
                if len(items) >= min(4, request.max_results):
                    break
            if not items:
                catalog_links = [target for target, label in page.links if target not in seen
                                 and _CATALOG_LINK.search(label) and not _CATALOG_NAVIGATION.search(label)]
                term = terms[0] if terms else ""
                for action, key, label in page.search_fields:
                    if term and action not in form_searches and (_SEARCH_FIELD.search(label) or _SEARCH_FIELD.search(key)):
                        parts = urlsplit(action)
                        query = dict(parse_qsl(parts.query, keep_blank_values=True))
                        query[key] = term
                        target = parts._replace(query=urlencode(query)).geturl()
                        form_searches.add(action)
                        if target not in seen:
                            pending.insert(0, target)
                        break
                pending.extend(util.distinct_ordered(catalog_links)[:2])
        return lookup.result(items)

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        tool = "read_document"
        source_id = request.source_id or self.source_ids[0]
        payload = request.to_dict()
        if ctx.offline_only:
            return self._result(tool, source_id, ObsStatus.BLOCKED, payload, 0,
                                "离线模式禁止读目录原件", "OFFLINE_ONLY")
        source = ctx.config.sources.get(source_id) if ctx.config is not None else None
        discovered = bool(source and source.supports.get("discover_official"))
        if discovered:
            binding = request.inventory_scope
            catalog = str(binding.get("catalog_url") or "")
            institution = str(binding.get("catalog_institution") or "")
            adapter = str(binding.get("portal_adapter") or "html")
            root = campus_root(catalog, ctx.policy)
            allowed = lambda candidate: bool(root and institution and campus_root(candidate, ctx.policy) == root
                                             and urlsplit(candidate).path == urlsplit(request.url).path
                                             and urlsplit(candidate).query == urlsplit(request.url).query)
            record_id = util.make_id("DEV", request.url)
        else:
            directories = source.supports.get("directories", ()) if source else ()
            directory = next((entry for entry in directories if self._record_id(request.url, entry)), {})
            catalog, adapter = str(directory.get("catalog") or ""), str(directory.get("adapter") or "")
            institution = str(directory.get("institution") or next(iter(directory.get("units", ())), ""))
            record_id = self._record_id(request.url, directory)
            host = urlsplit(catalog).hostname if catalog else None
            allowed = lambda candidate: bool(record_id and self._allowed(candidate, host, ctx)
                                             and self._record_id(candidate, directory) == record_id)
        if not allowed(request.url):
            return self._result(tool, source_id, ObsStatus.BLOCKED, payload, 0,
                                "仪器原件缺少同校目录或对应设备记录的来源绑定", "P_POLICY_DENIED")
        headers = html_headers()
        if adapter == "genee_ajax":
            headers.update({"X-Requested-With": "XMLHttpRequest", "Referer": catalog})
        try:
            response = self.transport(HttpRequest(request.url, headers=headers, timeout=self.timeout,
                                                  redirect_allowed=allowed))
        except (OSError, TransportError):
            return self._result(tool, source_id, ObsStatus.DEGRADED, payload, 1,
                                "共享仪器详情请求失败", "INSTRUMENT_RECORD_UNAVAILABLE")
        status = classify_http_status(response.status)
        if status is not ObsStatus.OK:
            return self._result(tool, source_id, status, payload, 1,
                                f"共享仪器详情 HTTP {response.status}", "INSTRUMENT_RECORD_HTTP_ERROR")
        final_url = response.url or request.url
        if not allowed(final_url):
            return self._result(tool, source_id, ObsStatus.BLOCKED, payload, 1,
                                "仪器详情跳转到了其他记录", "P_POLICY_DENIED")
        extracted = extract_document_text(response.body, response.content_type, "html")
        original = str(extracted.get("text") or "")
        if looks_like_challenge(original[:800]):
            return self._result(tool, source_id, ObsStatus.BLOCKED, payload, 1,
                                "仪器详情需要访问验证", "CAPTCHA_CHALLENGE")
        text = _without_contact_fields(original)
        if not _FIELD_MARKERS.search(text):
            return self._result(tool, source_id, ObsStatus.UNKNOWN_EMPTY, payload, 1,
                                "仪器详情无可辨识登记字段", "INSTRUMENT_RECORD_UNCERTAIN")
        html = decode_body(response.body, response.content_type)
        title = "" if discovered and adapter == "html" and not _INFO_BLOCK.search(html) else _detail_title(
            html, "genee_html" if discovered and _INFO_BLOCK.search(html) else adapter)
        if discovered and not title:
            label = str(binding.get("facility_label") or "")
            original_title = str(extracted.get("title") or "")
            title = label if label and util.find_quote(label, original).found else original_title
            if not _INSTRUMENT_TERMS.search(title) or _CATALOG_NAVIGATION.search(title):
                return self._result(tool, source_id, ObsStatus.UNKNOWN_EMPTY, payload, 1,
                                    "公开原件未核到具体设备名称", "INSTRUMENT_RECORD_UNCERTAIN")
        host = urlsplit(final_url).hostname
        identifiers = self._identifiers(institution, record_id)
        if discovered:
            identifiers["catalog_url"] = catalog
        fields = [("facility_name", "设备名称", title)]
        for key, name, label in (("facility_model", "规格型号", r"(?:品牌|规格|仪器|设备)?型[^\S\n]*号"),
                                 ("facility_asset_number", "设备编号", "仪器编号")):
            match = re.search(rf"^[^\S\n]*{label}[^\S\n]*(?:[:：]|\n)[^\S\n]*([^\n]+)", text, re.M)
            fields.append((key, name, util.clip(match[1].strip(), 100) if match else ""))
        rendered_fields = []
        for key, label, value in fields:
            if value:
                identifiers[key] = value
                rendered_fields.append(f"{label}：{value}")
        if rendered_fields:
            text = "\n".join(rendered_fields) + "\n\n" + text
        dates = set(extracted.get("publication_dates") or ())
        note = "公开共享平台的设备登记。购置、入网及抓取日期分别保留原口径。"
        text = text[:request.max_chars] if request.max_chars else text
        document = build_document(run_id=ctx.run_id, source_id=source_id, url=final_url, text=text,
                                  publisher=institution, title=title or "共享仪器登记详情", doc_type=DocType.FACILITY_NOTICE,
                                  source_family=f"web:{host}", publish_date=next(iter(dates)) if len(dates) == 1 else None,
                                  fetched_at=ctx.now, access_level=AccessLevel.ARTICLE_TEXT,
                                  locator_kind="paragraph", identifiers=identifiers, notes=note)
        return self._result(tool, source_id, ObsStatus.OK, payload, 1, documents=[ToolDocument(document, text)])

    @staticmethod
    def _allowed(url: str, host: str | None, ctx: ConnectorContext) -> bool:
        try:
            parts = urlsplit(url)
            return bool(host and parts.scheme == "https" and parts.hostname == host and parts.port in (None, 443)
                        and not (parts.username or parts.password) and is_public_result(url)
                        and (ctx.policy is None or ctx.policy.domain_allowed(url)))
        except ValueError:
            return False

    @staticmethod
    def _record_id(url: str, directory: Mapping) -> str:
        try:
            parts = urlsplit(url)
        except ValueError:
            return ""
        catalog = urlsplit(str(directory.get("catalog") or ""))
        if parts.hostname != catalog.hostname or parts.query or parts.fragment or parts.scheme != "https":
            return ""
        prefix, sep, _ = catalog.path.partition("/category/")
        if not sep or not parts.path.startswith(prefix + "/"):
            return ""
        kind = directory.get("adapter")
        if kind not in {"genee_ajax", "genee_html"}:
            return ""
        match = re.fullmatch(_AJAX_RECORD if kind == "genee_ajax" else _HTML_RECORD,
                             parts.path[len(prefix) + 1:])
        return match.group(1) if match else ""

    @staticmethod
    def _identifiers(institution: str, record_id: str) -> dict:
        return {"facility_scope": "shared_inventory", "facility_record_id": record_id,
                "catalog_institution": institution, "discovery_route": "official_instrument_inventory"}

    @staticmethod
    def _result(tool, source_id, status, payload, requests, error=None, reason=None, *, items=(), documents=()):
        return make_result(tool, status, items=items, documents=documents, request=payload, request_count=requests,
                           per_source={source_id: source_status(source_id, status, count=len(items) + len(documents),
                                                                error=error, limited=status is ObsStatus.BLOCKED)},
                           error=error, stop_reason=reason)
