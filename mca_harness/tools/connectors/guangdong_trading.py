"""Public notice search and original records on the Guangdong trading portal."""

from __future__ import annotations

import datetime as dt
import json
import re
from urllib.parse import urlencode, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..reader import html_to_text
from ..procurement_attachments import guangdong_procurement_attachments
from ..base import aggregate_results, combine_status
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, ReadRequest, SearchRequest, ToolDocument, ToolResult,
    TransportError, build_document, build_item, classify_http_status, html_headers, make_result,
    source_status, urllib_transport,
)
from .procurement import _NOTICE_SUFFIX, _target_names

HOST = "ygp.gdzwfw.gov.cn"
PORTAL = f"https://{HOST}/ggzy-portal/"
SEARCH_URL = PORTAL + "search/v2/items"
DETAIL_URL = PORTAL + "center/apis/trading-notice/new/"
PUBLISHER = "广东省公共资源交易平台"
_JSON_HEADERS = {**html_headers(), "Accept": "application/json", "Referer": PORTAL}
_TRADE_REF = re.compile(r"E\d{18,22}", re.I)
_NOTICE_ID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", re.I)
_PHASES = {"3C14": "招标公告", "3C31": "开标记录", "3C42": "评标报告",
           "3C51": "中标候选人公示", "3C52": "中标结果公告", "3C61": "合同信息"}
_PHASE_SUFFIX = re.compile(r"\((?:" + "|".join(_PHASES.values()) + r")\)$")
_CONTACT_FIELD = re.compile(r"联系人|联系方式|联系电话|电话|传真|手机|电子邮件|邮\s*箱|证件")
_CONTACT_VALUE = re.compile(
    r"(?<!\d)(?:0\d{2,3}[-— ]?\d{7,8}|1[3-9]\d{9})(?!\d)|"
    r"[A-Za-z0-9._%+*-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _public_redirect(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == HOST


def _published_at(value) -> str | None:
    stamp = str(value or "")
    return util.iso_date(f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}" if
                         re.fullmatch(r"\d{14}", stamp) else stamp[:10])


def _search_target(request: SearchRequest) -> tuple[str, str]:
    reference = str(request.opportunity.get("project_ref") or "").strip()
    title = util.norm_text(str(request.filters.get("procurement_notice_title") or
                              request.filters.get("project_title") or
                              request.opportunity.get("title") or ""))
    if title.startswith(("学术机会", "产业机会", "自动识别")) or ":" in title:
        title = ""
    if request.filters.get("procurement_notice_title"):
        title = _PHASE_SUFFIX.sub("", title).rsplit("_", 1)[-1]
    title = _NOTICE_SUFFIX.sub("", title).strip()
    return title, reference


def _date_range(request: SearchRequest, ctx: ConnectorContext) -> tuple[str, str]:
    cutoff = util.parse_date(request.filters.get("cutoff_date")) or util.parse_date(ctx.now[:10])
    cutoff = cutoff or util.utc_now().date()
    anchor = util.parse_date(request.filters.get("procurement_notice_date"))
    title, reference = _search_target(request)
    origin = util.parse_date(request.filters.get("project_origin_date"))
    lot = request.filters.get("verified_lot_scope") or {}
    if lot and (start := util.parse_date(lot.get("contract_date") or lot.get("origin_date"))):
        end = cutoff
    elif anchor:
        end = min(cutoff, anchor + dt.timedelta(days=119))
        start = anchor - dt.timedelta(days=1)
    elif origin and request.filters.get("project_title") and title and not reference:
        start = origin
        end = min(cutoff, origin + dt.timedelta(days=365))
    elif re.fullmatch(r"20\d{2}", request.year):
        start = dt.date(int(request.year), 1, 1)
        end = min(cutoff, dt.date(int(request.year), 12, 31))
    else:
        start, end = cutoff - dt.timedelta(days=119), cutoff
    return start.strftime("%Y%m%d000000"), end.strftime("%Y%m%d235959")


def _notice_link(row: dict) -> str | None:
    phase = str(row.get("tradingProcess") or "")
    edition = str(row.get("edition") or "")
    region = str(row.get("regionCode") or "")
    project = str(row.get("projectCode") or "")
    notice_id = str(row.get("noticeId") or "")
    if (edition != "v3" or phase not in _PHASES or row.get("noticeSecondType") != "A"
            or not re.fullmatch(r"44\d{4}", region) or not _TRADE_REF.fullmatch(project)
            or not _NOTICE_ID.fullmatch(notice_id)
            or not re.fullmatch(r"A\d{2}", str(row.get("projectType") or ""))):
        return None
    query = urlencode({"noticeId": notice_id, "projectCode": project, "bizCode": phase,
                       "siteCode": region, "publishDate": row.get("publishDate", ""),
                       "titleDetails": "工程建设", "classify": row.get("projectType", "")})
    if re.fullmatch(r"\d{15,25}", str(row.get("nodeId") or "")):
        query += f"&nodeId={row['nodeId']}"
    return f"{PORTAL}#/{region}/new/jygg/{edition}/A?{query}"


def _clean_original(text: str) -> str:
    visible = []
    hide_next = False
    for line in text.splitlines():
        if hide_next:
            hide_next = False
            continue
        label = line.strip().rstrip("：:")
        if _CONTACT_FIELD.search(label):
            hide_next = bool(_CONTACT_FIELD.fullmatch(label) or
                             re.fullmatch(r"(?:招标人|代理机构|采购人)?联系人", label))
            continue
        visible.append(_CONTACT_VALUE.sub("[联系方式已隐去]", line))
    return "\n".join(visible)


def _original_text(columns: list[dict]) -> str:
    lines = []
    for column in columns:
        if not isinstance(column, dict):
            continue
        for row in column.get("multiKeyValueTableList") or ():
            for cell in (row if isinstance(row, list) else [row]):
                if not isinstance(cell, dict) or not cell.get("isShow"):
                    continue
                label, value = cell.get("key"), cell.get("value")
                if label and value not in (None, "") and isinstance(value, (str, int, float)):
                    lines.append(f"{label}：{value}")
        content = str(column.get("richtext") or "")
        if content:
            plain = html_to_text(content)[1] if "<" in content else content
            lines.append(plain)
    return _clean_original("\n".join(lines))


class GuangdongPublicTradingConnector(BaseConnector):
    """One bounded public search, with a separate original-reading entry point."""

    name = "search_records"
    connector_type = "guangdong_public_trading"

    def __init__(self, source_ids=("S37",), *, transport=None, timeout: float = 9.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict:
        return {**super().capability(), "automated": True, "access_level": AccessLevel.ARTICLE_TEXT.value,
                "supports": {"entities": ["buyer", "opportunity"],
                             "filters": ["project_ref", "project_title", "trade_classify", "trade_site_code"],
                             "fields": ["title", "url", "published_date"], "per_source_limit": 10}}

    def supports_search(self, request: SearchRequest) -> bool:
        title, reference = _search_target(request)
        scope = " ".join(str(value or "") for value in (
            request.entity.get("canonical_name"), request.opportunity.get("buyer"),
            request.opportunity.get("execution_unit"), request.opportunity.get("site"), title,
        ))
        gd_match = bool(re.search(
            r"广东|广州|深圳|珠海|汕头|佛山|韶关|湛江|肇庆|江门|茂名|惠州|梅州|汕尾|河源|阳江|清远|东莞|中山|潮州|揭阳|云浮|粤",
            scope,
        ))
        return request.track == "industry" and request.card_id in {"Q14", "Q15"} and bool(
            _TRADE_REF.fullmatch(reference) or request.filters.get("trade_site_code") or gd_match
        )

    def _result(self, status: ObsStatus, request, *, tool=None, error=None, items=(), documents=(), count=1):
        source_id = request.source_id if tool else (request.sources or self.source_ids)[0]
        source_id = source_id or self.source_ids[0]
        result = make_result(tool or self.name, status, request=request.to_dict(), error=error,
                             items=items, documents=documents, request_count=count,
                             per_source={source_id: source_status(
                                 source_id, status, count=len(items) + len(documents), error=error,
                                 limited=status in {ObsStatus.BLOCKED, ObsStatus.DEGRADED})})
        result.retry_allowed = False
        return result

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        title, reference = _search_target(request)
        trade_reference = reference if _TRADE_REF.fullmatch(reference) else ""
        if trade_reference and request.filters.get("verified_lot_scope"):
            navigated = self._search_reference(request, trade_reference)
            if ctx.reserve_request and not ctx.reserve_request():
                return navigated
            direct = self._search_catalog(request, ctx, title, trade_reference, keyword=trade_reference)
            payload = request.to_dict()
            sid = (request.sources or self.source_ids)[0]
            steps = {label: {**result.request.get("discovery_routes", {}).get(sid, {}),
                             "status": result.status.value, "count": len(result.items), "error": result.error}
                     for label, result in (("node_list", navigated), ("post_contract_catalog", direct))}
            payload["discovery_routes"] = {sid: {"provider": self.connector_type, "steps": steps}}
            merged = aggregate_results(self.name, (navigated, direct), request=payload)
            merged.status = combine_status(steps, item_count=len(merged.items))
            merged.per_source[sid] = source_status(sid, merged.status, count=len(merged.items), error=merged.error)
            merged.retry_allowed = False
            return merged
        if trade_reference and not title:
            return self._search_reference(request, trade_reference)
        return self._search_catalog(request, ctx, title, trade_reference)

    def _search_catalog(self, request, ctx, title: str, trade_reference: str, *, keyword: str = "") -> ToolResult:
        names = _target_names(request)
        unit = str(request.opportunity.get("execution_unit") or "").strip()
        if unit and unit not in names and len(unit) >= 4:
            names.insert(0, unit)
        keyword = keyword or title or trade_reference or (unit if unit in names else "") or min(names, key=len, default="")
        if not keyword:
            return self._result(ObsStatus.BLOCKED, request, error="广东交易查询缺少采购人或项目", count=0)
        start, end = _date_range(request, ctx)
        if start[:8] > end[:8]:
            return self._result(ObsStatus.BLOCKED, request, error="广东交易检索起日晚于报告截止日", count=0)
        body = {"keyword": keyword[:85], "type": "trading-type", "secondType": "",
                "siteCode": "44", "publishStartTime": start, "publishEndTime": end,
                "total": 0, "pageNo": 1, "pageSize": 10, "openConvert": False}
        try:
            response = self.transport(HttpRequest(SEARCH_URL, method="POST", timeout=self.timeout,
                body=json.dumps(body, ensure_ascii=False).encode(),
                headers={**_JSON_HEADERS, "Content-Type": "application/json"},
                redirect_allowed=_public_redirect))
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._result(status, request, error=f"广东交易公开检索 HTTP {response.status}")
            data = response.json()
            payload = data.get("data") if isinstance(data, dict) and data.get("errcode") == 0 else None
            records = payload.get("pageData") if isinstance(payload, dict) else None
            if not isinstance(records, list):
                return self._result(ObsStatus.DEGRADED, request, error="广东交易公告列表不可读")
        except (OSError, TypeError, ValueError, TransportError) as exc:
            return self._result(ObsStatus.DEGRADED, request, error=f"广东交易公开检索失败：{type(exc).__name__}")

        matches = []
        for row in records:
            if not isinstance(row, dict) or not (url := _notice_link(row)):
                continue
            notice_title = util.norm_text(str(row.get("noticeTitle") or ""))
            if trade_reference:
                relevant = str(row.get("projectCode") or "").casefold() == trade_reference.casefold()
            else:
                relevant = any(util.norm_for_match(value) in util.norm_for_match(notice_title)
                               for value in ([title] if title else names))
            if relevant:
                matches.append((row, url, notice_title))
        return self._search_result(request, matches, {"query": body["keyword"], "start": start, "end": end})

    def _search_result(self, request: SearchRequest, matches: list, route: dict) -> ToolResult:
        phases = ("3C52", "3C61", "3C51", "3C14") if request.card_id == "Q15" else ("3C14", "3C52", "3C61")
        priority = {phase: i for i, phase in enumerate(phases)}
        matches.sort(key=lambda entry: priority.get(entry[0]["tradingProcess"], len(priority)))
        source_id = (request.sources or self.source_ids)[0]
        items = [build_item(title=title + "（" + _PHASES[row["tradingProcess"]] + "）",
                            url=url, publisher=PUBLISHER, source_id=source_id,
                            source_family=HOST, doc_type=DocType.PROCUREMENT_NOTICE,
                            publish_date=_published_at(row.get("publishDate")), rank=rank,
                            identifiers={"provider": self.connector_type,
                                         "project_ref": row["projectCode"],
                                         "notice_id": row["noticeId"],
                                         "trading_process": row["tradingProcess"]})
                 for rank, (row, url, title) in enumerate(matches[:request.max_results], 1)]
        result = self._result(ObsStatus.OK if items else ObsStatus.EMPTY, request, items=items)
        result.request["discovery_routes"] = {source_id: {"provider": self.connector_type,
            "domain": HOST, **route}}
        return result

    def _search_reference(self, request: SearchRequest, project: str) -> ToolResult:
        region = str(request.filters.get("trade_site_code") or project[1:7])
        classification = str(request.filters.get("trade_classify") or "A99")
        if not re.fullmatch(r"44\d{4}", region) or not re.fullmatch(r"A\d{2}", classification):
            return self._result(ObsStatus.BLOCKED, request, error="非广东登记工程交易编号", count=0)
        params = {"projectCode": project, "tradingType": "A", "siteCode": region,
                  "classify": classification, "bizCode": "3C14"}
        try:
            status, nodes, error = self._public_detail_get("nodeList", params)
        except (OSError, TypeError, ValueError, TransportError) as exc:
            return self._result(ObsStatus.DEGRADED, request, error=f"广东项目环节检索失败：{type(exc).__name__}")
        if status is not ObsStatus.OK or not isinstance(nodes, list):
            return self._result(status if error else ObsStatus.DEGRADED, request,
                                error=error or "广东项目公告环节列表不可读")
        matches = []
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for group in node.get("dsList") or ():
                if not isinstance(group, dict):
                    continue
                for label, ids in group.items():
                    phase = label.partition("@")[0]
                    for notice_id in (ids if isinstance(ids, list) else []):
                        row = {"edition": "v3", "projectCode": project, "tradingProcess": phase,
                               "noticeSecondType": "A", "regionCode": region, "noticeId": notice_id,
                               "projectType": classification, "nodeId": node.get("nodeId")}
                        if url := _notice_link(row):
                            matches.append((row, url, project))
        published_phases = sorted({group_key.partition("@")[0] for node in nodes if isinstance(node, dict)
                                 for group in (node.get("dsList") or ()) if isinstance(group, dict)
                                 for group_key in group})
        return self._search_result(request, matches, {"project_ref": project, "site_code": region,
                                                      "published_phase_codes": published_phases})

    def _public_detail_get(self, endpoint: str, params: dict):
        response = self.transport(HttpRequest(DETAIL_URL + endpoint + "?" + urlencode(params),
            timeout=self.timeout, headers=_JSON_HEADERS,
            redirect_allowed=_public_redirect))
        status = classify_http_status(response.status)
        if status is not ObsStatus.OK:
            return status, None, f"广东交易公告 HTTP {response.status}"
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("errcode") != 0:
            return ObsStatus.DEGRADED, None, "广东交易公告正文暂不可读"
        return ObsStatus.OK, payload.get("data"), None

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        def result(status, *, error=None, documents=(), count=1):
            return self._result(status, request, tool="read_document", error=error,
                                documents=documents, count=count)
        if ctx.offline_only:
            return result(ObsStatus.BLOCKED, error="离线模式不请求广东交易公告", count=0)
        target = util.guangdong_trade_notice_url(request.url)
        if not target or target["bizCode"] not in _PHASES:
            return result(ObsStatus.BLOCKED, error="广东交易公告链接不符合公开原件格式", count=0)
        detail = {key: value for key, value in target.items() if key != "classify"}
        count = 1
        try:
            if "nodeId" not in detail:
                node_params = {key: target[key] for key in ("siteCode", "tradingType", "bizCode", "classify")}
                status, node, error = self._public_detail_get("singleNode", node_params)
                if status is not ObsStatus.OK or not re.fullmatch(r"\d{15,25}", str(node or "")):
                    return result(status if error else ObsStatus.DEGRADED,
                                  error=error or "广东交易公告缺少原件环节编号")
                if ctx.reserve_request and not ctx.reserve_request():
                    return result(ObsStatus.BLOCKED, error="广东交易公告详情的请求预算已用尽")
                detail["nodeId"] = str(node)
                count += 1
            status, data, error = self._public_detail_get("detail", detail)
            if status is not ObsStatus.OK or not isinstance(data, dict):
                return result(status if error else ObsStatus.DEGRADED,
                              error=error or "广东交易公告详情异常", count=count)
            columns = data.get("tradingNoticeColumnModelList")
            text = _original_text(columns) if isinstance(columns, list) else ""
            title = util.norm_text(str(data.get("title") or ""))
            publish_date = _published_at(data.get("publishDate"))
        except (OSError, TypeError, ValueError, TransportError) as exc:
            return result(ObsStatus.DEGRADED, error=f"广东交易正文读取失败：{type(exc).__name__}", count=count)
        if not text or not title or not publish_date:
            return result(ObsStatus.DEGRADED, error="广东交易原件缺少正文、题名或公开日", count=count)
        phase = target["bizCode"]
        project = target["projectCode"]
        anchored_text = f"{title}\n交易公告环节：{_PHASES[phase]}\n项目编号：{project}\n{text}"
        retained = anchored_text[:request.max_chars]
        identifiers = {"project_ref": project, "notice_id": target["noticeId"], "trading_process": phase}
        attachments = guangdong_procurement_attachments(request.url, columns)
        fingerprint = None
        if attachments:
            identifiers["procurement_attachments"] = attachments
            fingerprint = util.digest_obj({"text": retained, "notice_id": target["noticeId"],
                                           "procurement_attachments": attachments})
        document = build_document(run_id=ctx.run_id, source_id=request.source_id or self.source_ids[0],
            url=request.url, publisher=PUBLISHER, title=f"{title}（{_PHASES[phase]}）",
            text=retained, doc_type=DocType.PROCUREMENT_NOTICE,
            source_family=HOST, access_level=AccessLevel.ARTICLE_TEXT, locator_kind="paragraph",
            publish_date=publish_date, fetched_at=ctx.now,
            identifiers=identifiers, fingerprint=fingerprint)
        return result(ObsStatus.OK, documents=[ToolDocument(document, retained)], count=count)
