"""Read-only adapter for the public CNBM procurement portal and notice archive."""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Mapping
from decimal import Decimal
from urllib.parse import urlencode, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..procurement_attachments import html_procurement_attachments
from ..reader import html_to_text
from .base import (BaseConnector, ConnectorContext, HttpRequest, ReadRequest, SearchRequest,
                   ToolDocument, ToolResult, TransportError, build_document, build_item,
                   classify_http_status, html_headers, make_result, source_status, urllib_transport)

ORIGIN = "https://c.cnbm.com.cn"
PORTAL_URL = f"{ORIGIN}/cnbm-portal-view/"
API_URL = "https://c-ntm.cnbmbuy.com/gateway/cnbm-portal/"
PUBLISHER = "中国建材集团采购平台"
_DETAIL = re.compile(r"/procurementDetail\?noticeCode=(N[0-9]{4,14})")
_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,55}")
_TESTING = re.compile(r"检测系统|试验机|测试仪器|分析仪|视觉检测|实验室|质检设备|计量校[验准]|检定|检测")
_PROJECT_CAPACITY = re.compile(r"(?:年产|年生产)\s*(\d+(?:\.\d+)?)\s*(万|千)?\s*(吨|件|台|套)")
_DEADLINE = re.compile(r"(?:递交截止时间|响应截止时间|报价截止时间|投标截止时间)[:：\s]*(20\d{2})[年\-/](\d{1,2})[月\-/](\d{1,2})(?:日)?\s*(?:(\d{1,2})[时:：](\d{1,2}))?")
_AWARD_INDEX_LABEL = re.compile(r"中标公告|成交公告|结果公告|合同公告")
_SOLICITATION_INDEX_LABEL = re.compile(r"(?:采购|招标|询价|询比|谈判|竞争性磋商)公告")
_NOTICE_SUFFIX = re.compile(r"(?:采购|招标|询价|询比|竞价)?(?:成交|中标|结果|变更|采购|招标)?(?:公告|公示)$")
_EXACT_RESULT_PHASES = ("RESULT_ANNOUNCEMENT", "BID_ANNOUNCEMENT")


def _text(value) -> str:
    return util.norm_text(str(value or ""))


def _norm(value) -> str:
    return util.norm_for_match(_text(value)).casefold()


def _code(value) -> str:
    value = _text(value)
    return value if _CODE.fullmatch(value) else ""


def portal_notice_code(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if (parts.scheme, parts.netloc, parts.path, parts.query) != ("https", "c.cnbm.com.cn", "/cnbm-portal-view/", ""):
        return ""
    match = _DETAIL.fullmatch(parts.fragment)
    return match[1] if match else ""


def _notice_url(code: str) -> str:
    return f"{PORTAL_URL}#/procurementDetail?noticeCode={code}"


def _capacity(title) -> str:
    match = _PROJECT_CAPACITY.search(_text(title))
    if not match:
        return ""
    magnitude = {"万": 10000, "千": 1000}.get(match[2], 1)
    amount = Decimal(match[1]) * magnitude
    return f"{int(amount)}{match[3]}" if 10 <= amount <= 100000000 and int(amount) == amount else ""


def _equipment_query(title: str) -> str:
    title = _NOTICE_SUFFIX.sub("", _text(title))
    parts = re.split(r"[-—－:：/]+", title)
    equipment = re.sub(r"[（(](?:第?[一二三四五六七八九十\d]+次|重招|重新采购)[)）]$", "", parts[-1]).strip()
    distinctive = re.sub(r"(?:在线)?(?:检测|监测|分析)(?:设备|系统|装置|仪|仪表)$", "", equipment).strip()
    return next((part for part in (distinctive, equipment, title) if 4 <= len(part) <= 80), "")


def _same_lot(row: Mapping, reference: str) -> bool:
    return (_code(row.get("bidCode")) or _code(row.get("projectCode"))) == reference


def _scope(request: SearchRequest) -> tuple[list[str], list[str], str, str]:
    scope = request.filters.get("verified_project_scope") or {}
    if not isinstance(scope, Mapping):
        scope = {}
    buyer_values = (scope.get("subject"),) if scope.get("subject_relation_quote") else (
        request.opportunity.get("buyer"), scope.get("subject"), scope.get("issuer"),
        request.opportunity.get("execution_unit"), request.entity.get("canonical_name"),
        request.entity.get("legal_name"),
    )
    buyers = []
    for value in buyer_values:
        name = _text(value)
        if len(name) >= 6 and name.endswith(("公司", "研究院", "研究所", "中心", "大学", "学院", "医院", "厂")) and name not in buyers:
            buyers.append(name)
    raw_titles = scope.get("titles") or ()
    if isinstance(raw_titles, str):
        raw_titles = (raw_titles,)
    headings = (scope.get("title"), *raw_titles)
    titles = [_norm(value) for value in headings if len(_norm(value)) >= 8]
    capacities = {quantity for value in headings if (quantity := _capacity(value))}
    capacity = next(iter(capacities)) if len(capacities) == 1 else ""
    raw_terms = scope.get("equipment_keywords") or ()
    if isinstance(raw_terms, str):
        raw_terms = (raw_terms,)
    term = next((_text(value) for value in raw_terms if 2 <= len(_text(value)) <= 25 and _TESTING.search(_text(value))), "检测")
    if "检测" in term and len(term) > 3:
        term = "检测"
    return buyers, titles, term, capacity


def _deadline(text: str) -> str:
    match = _DEADLINE.search(text)
    if not match:
        return ""
    try:
        date = dt.date(int(match[1]), int(match[2]), int(match[3])).isoformat()
        return f"{date}T{int(match[4]):02d}:{int(match[5]):02d}:00+08:00" if match[4] else date
    except ValueError:
        return ""


class _CnbmApiError(Exception):
    def __init__(self, status: ObsStatus, message: str):
        super().__init__(message)
        self.status = status


class CnbmProcurementConnector(BaseConnector):
    name = "search_records"
    connector_type = "cnbm_procurement"

    def __init__(self, source_ids=("S42",), *, transport=None, timeout: float = 15.0):
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict:
        return {"tool": self.name, "connector": self.connector_type, "source_ids": list(self.source_ids),
                "automated": True, "access_level": AccessLevel.ARTICLE_TEXT.value,
                "supports": {"entities": ["buyer", "site", "procurement_lot"],
                             "filters": ["verified_project_scope", "verified_lot_scope", "project_ref", "cutoff_date"],
                             "fields": ["notice_id", "buyer", "project_ref", "bid_ref", "releaseTime", "businessTitle"],
                             "per_source_limit": 10},
                "note": "中国建材公开招采公告，正文和公开时点由详情、公开列表互校。"}

    def supports_search(self, request: SearchRequest) -> bool:
        return request.track == "industry" and bool(request.filters.get("verified_lot_scope")
                                                      or _scope(request)[0] or _code(request.filters.get("project_ref")))

    def _api(self, path: str, ctx: ConnectorContext, data=None):
        url = API_URL + path
        if ctx.policy is not None and not ctx.policy.domain_allowed(url):
            raise _CnbmApiError(ObsStatus.BLOCKED, "中国建材公告接口域未获准")
        response = self.transport(HttpRequest(
            url, method="POST" if data is not None else "GET",
            body=json.dumps(data, ensure_ascii=False).encode() if data is not None else None,
            headers={**html_headers(), "Accept": "application/json", "Content-Type": "application/json",
                     "Origin": ORIGIN, "Referer": PORTAL_URL}, timeout=self.timeout,
            max_body_bytes=4 * 1024 * 1024, redirect_allowed=lambda _: False))
        status = classify_http_status(response.status)
        if status is not ObsStatus.OK:
            raise _CnbmApiError(status, f"中国建材公告接口 HTTP {response.status}")
        envelope = response.json()
        if not isinstance(envelope, Mapping) or envelope.get("code") not in (200, "200") or envelope.get("success") is False:
            raise _CnbmApiError(ObsStatus.DEGRADED, "中国建材公告接口未返回成功的数据包")
        return envelope.get("data")

    def _list(self, keyword: str, ctx: ConnectorContext, cutoff, *, company_code: str = "",
              window_days: int = 124) -> list[Mapping]:
        query = {"keyword": keyword, "businessType": "NOTICE", "noticePolymerizeType": "",
                 "projectTypeList": [], "pageNum": 1, "pageSize": 30}
        if cutoff:
            query["releaseDateStart"] = (cutoff - dt.timedelta(days=window_days)).isoformat()
            query["releaseDateEnd"] = cutoff.isoformat()
        if company_code:
            query["companyCode"] = company_code
        data = self._api("sysSsoHome/query", ctx, query)
        if not isinstance(data, Mapping) or not isinstance(data.get("records"), list):
            raise _CnbmApiError(ObsStatus.DEGRADED, "中国建材公告列表响应结构变化")
        return [row for row in data["records"] if isinstance(row, Mapping)]

    @staticmethod
    def _cutoff(request, ctx):
        run = ctx.store.get_run(ctx.run_id) if ctx.store is not None and ctx.run_id else None
        value = getattr(run, "cutoff_date", None) or getattr(request, "filters", {}).get("cutoff_date") or ctx.now
        return util.parse_date(value)

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        if guard := self.offline_guard(request, ctx):
            return guard
        sid = (request.sources or self.source_ids)[0]
        payload = request.to_dict()
        if isinstance(lot_scope := request.filters.get("verified_lot_scope"), Mapping):
            return self._search_verified_lot(request, ctx, sid, payload, lot_scope)
        buyers, titles, term, capacity = _scope(request)
        buyer_keys = {_norm(name) for name in buyers}
        reference = _code(request.filters.get("project_ref") or request.opportunity.get("project_ref"))
        if not buyers and not reference:
            return self._result(self.name, sid, payload, ObsStatus.BLOCKED, 0, error="无可核定的采购主体或标包编号")
        requested_buyer = buyers[0] if buyers else ""
        keyword = reference or requested_buyer
        count = 1
        cutoff = self._cutoff(request, ctx)
        route = {"provider": "cnbm_procurement", "domain": "c.cnbm.com.cn", "query": keyword}
        payload["discovery_routes"] = {sid: route}
        try:
            rows = self._list(keyword, ctx, cutoff, window_days=3650 if reference else 124)
        except _CnbmApiError as exc:
            return self._result(self.name, sid, payload, exc.status, count, error=str(exc))
        except (OSError, ValueError, TypeError, TransportError) as exc:
            return self._result(self.name, sid, payload, ObsStatus.DEGRADED, count,
                                error=f"中国建材公告搜索失败：{type(exc).__name__}")
        followup_error = None
        stop_reason = None
        if not reference:
            company_codes = {_code(row.get("companyCode")) for row in rows
                             if _norm(row.get("tenderName")) == _norm(requested_buyer) and _code(row.get("companyCode"))}
            if len(company_codes) == 1:
                company_code = next(iter(company_codes))
                for field, query, days in (("equipment_keyword", term, 124), ("capacity_keyword", capacity, 365)):
                    if not query:
                        continue
                    if ctx.reserve_request is not None and not ctx.reserve_request():
                        followup_error = "中国建材公告定向复查因请求预算耗尽未执行"
                        stop_reason = "P_BUDGET_EXHAUSTED"
                        break
                    count += 1
                    route[field] = query
                    try:
                        rows += self._list(query, ctx, cutoff, company_code=company_code, window_days=days)
                    except (_CnbmApiError, OSError, ValueError, TypeError, TransportError) as exc:
                        followup_error = f"中国建材公告定向复查未完成：{type(exc).__name__}"
                        break
        selected = {}
        for row in rows:
            code = _text(row.get("businessCode"))
            title = _text(row.get("businessTitle"))
            buyer = _text(row.get("tenderName"))
            release = util.iso_date(row.get("releaseTime"))
            project, bid = _code(row.get("projectCode")), _code(row.get("bidCode"))
            if (not portal_notice_code(_notice_url(code)) or not title or not buyer or not release or not (bid or project)
                    or (cutoff and release > cutoff.isoformat()) or (buyer_keys and _norm(buyer) not in buyer_keys)):
                continue
            exact_project = any(t in _norm(title) for t in titles)
            same_capacity = bool(capacity and capacity == _capacity(title))
            if reference and reference not in {bid, project}:
                continue
            if not reference and not exact_project and not same_capacity and not _TESTING.search(title):
                continue
            rank = (int(exact_project), int(same_capacity),
                    int(bool(re.search(r"外观检测|检测系统|试验机|测试仪器|分析仪|视觉检测", title))), release)
            selected.setdefault(code, (rank, build_item(
                title=title, url=_notice_url(code), publisher=PUBLISHER, source_id=sid,
                source_family="c.cnbm.com.cn", publish_date=release, doc_type=DocType.PROCUREMENT_NOTICE,
                access_level=AccessLevel.METADATA, snippet=util.redact_pii(_text(row.get("businessContentText")))[:350],
                identifiers={"buyer": buyer, "notice_id": code, "project_ref": bid or project,
                             "parent_project_ref": project, "bid_ref": bid,
                             "discovery_route": "cnbm_procurement", "match_scope": "lot_exact" if reference
                             else "project_exact" if exact_project else "project_capacity" if same_capacity else "buyer"})))
        items = [item for _, item in sorted(selected.values(), key=lambda pair: pair[0], reverse=True)]
        items = items[:max(1, min(10, request.max_results))]
        if followup_error:
            status = ObsStatus.PARTIAL if items else ObsStatus.UNKNOWN_EMPTY
        else:
            status = ObsStatus.OK if items else ObsStatus.EMPTY
        return self._result(self.name, sid, payload, status, count, items=items, error=followup_error, stop_reason=stop_reason)

    def _search_verified_lot(self, request, ctx, sid, payload, scope):
        buyer = _text(scope.get("buyer"))
        ref, parent = _code(scope.get("project_ref")), _code(scope.get("parent_project_ref"))
        origin_date = util.iso_date(scope.get("origin_date"))
        origin_notice = _text(scope.get("notice_id"))
        equipment = _equipment_query(scope.get("title"))
        if not (buyer and ref and origin_date and portal_notice_code(_notice_url(origin_notice))):
            return self._result(self.name, sid, payload, ObsStatus.BLOCKED, 0, error="缺少已核的标包采购人、原件、编号或日期")
        cutoff = self._cutoff(request, ctx)
        keywords = [("lot", ref)]
        if parent and parent != ref:
            keywords.append(("project", parent))
        if equipment:
            keywords.append(("equipment", equipment))
        checks = [(kind, query, "") for kind, query in keywords]
        if parent:
            checks += [("phase", parent, phase) for phase in _EXACT_RESULT_PHASES]

        route = {"provider": "cnbm_procurement", "domain": "c.cnbm.com.cn",
                 "query": ref, "searches": [], "phase_checks": {}}
        payload["discovery_routes"] = {sid: route}
        indexed = {}
        error = None
        stop = None
        count = 0
        for kind, query, phase in checks:
            if count and ctx.reserve_request is not None and not ctx.reserve_request():
                error, stop = "标包复查未完成，请求预算耗尽", "P_BUDGET_EXHAUSTED"
                break
            count += 1
            try:
                if kind == "phase":
                    rows = self._api("cpBidNoticeInfo/getRelInfo?" + urlencode({
                        "noticeType": phase, "projectCode": query,
                    }), ctx)
                    if not isinstance(rows, list):
                        raise _CnbmApiError(ObsStatus.DEGRADED, "中国建材标包阶段响应结构变化")
                    exact = sum(isinstance(row, Mapping) and _text(row.get("selfType")) == phase
                                and _norm(row.get("tenderName")) == _norm(buyer)
                                and _same_lot(row, ref) and _code(row.get("projectCode")) == query for row in rows)
                    route["phase_checks"][phase] = {"index_records": len(rows), "same_buyer_and_lot": exact}
                    continue
                days = 365 if kind == "equipment" else 3650
                rows = self._list(query, ctx, cutoff, window_days=days)
                route["searches"].append({"kind": kind, "query": query, "returned": len(rows)})
                for row in rows:
                    if (code := portal_notice_code(_notice_url(_text(row.get("businessCode"))))):
                        indexed.setdefault(code, row)
            except (_CnbmApiError, OSError, ValueError, TypeError, TransportError) as exc:
                error = f"标包公开复查部分失败：{type(exc).__name__}"
                if kind == "phase":
                    route["phase_checks"][phase] = {"status": "unavailable"}
                else:
                    route["searches"].append({"kind": kind, "query": query, "status": "unavailable"})

        records = []
        for code, row in indexed.items():
            title, row_buyer = _text(row.get("businessTitle")), _text(row.get("tenderName"))
            published = util.iso_date(row.get("releaseTime"))
            project, bid = _code(row.get("projectCode")), _code(row.get("bidCode"))
            if (code == origin_notice or not (title and published and (bid or project))
                    or _norm(row_buyer) != _norm(buyer) or (cutoff and published > cutoff.isoformat())):
                continue
            published_result_label = _text(row.get("polymerizeTypeName"))
            if (_same_lot(row, ref) and (not parent or parent == project)
                    or (equipment and _norm(equipment) in _norm(title) and _TESTING.search(title))):
                records.append((code, row, title, row_buyer, published, project, bid, published_result_label))

        first_solicitations = {}
        for _, _, _, _, published, project, bid, label in records:
            ref_key = bid or project
            if _SOLICITATION_INDEX_LABEL.fullmatch(label):
                first_solicitations[ref_key] = min(published, first_solicitations.get(ref_key, published))
        selected = {}
        for code, row, title, row_buyer, published, project, bid, published_result_label in records:
            result_hint = bool(_AWARD_INDEX_LABEL.search(published_result_label))
            if _same_lot(row, ref) and (not parent or parent == project):
                match, priority, group = "lot_exact", 3, code
            else:
                group = bid or project
                first = first_solicitations.get(group)
                match, priority = ("same_buyer_related", 1)
                if first and first > origin_date:
                    match, priority = ("same_buyer_new", 2)
                elif first and first < origin_date:
                    match = "same_buyer_historical"
            rank = (priority, int(result_hint), published)
            if group in selected and selected[group][0] >= rank:
                continue
            selected[group] = (rank, build_item(
                title=title, url=_notice_url(code), publisher=PUBLISHER, source_id=sid,
                source_family="c.cnbm.com.cn", publish_date=published, doc_type=DocType.PROCUREMENT_NOTICE,
                access_level=AccessLevel.METADATA, snippet=util.redact_pii(_text(row.get("businessContentText")))[:350],
                identifiers={"buyer": row_buyer, "notice_id": code, "project_ref": bid or project,
                             "parent_project_ref": project, "bid_ref": bid,
                             "discovery_route": "cnbm_lot_followup", "match_scope": match,
                             "publisher_notice_label": published_result_label}))
        items = [item for _, item in sorted(selected.values(), key=lambda pair: pair[0], reverse=True)]
        items = items[:max(1, min(10, request.max_results))]
        if error:
            status = ObsStatus.PARTIAL if items else ObsStatus.UNKNOWN_EMPTY
        else:
            status = ObsStatus.OK if items else ObsStatus.EMPTY
        return self._result(self.name, sid, payload, status, count, items=items, error=error, stop_reason=stop)

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        sid = request.source_id or self.source_ids[0]
        payload = request.to_dict()
        code = portal_notice_code(request.url)
        if ctx.offline_only or not code:
            return self._result("read_document", sid, payload, ObsStatus.BLOCKED, 0,
                                error="只读取中国建材指定的公开公告原件")
        count = 1
        try:
            detail = self._api("cpBidNoticeInfo/queryByCodeFromNotice?" + urlencode({"noticeCode": code}), ctx)
            if not isinstance(detail, Mapping):
                raise _CnbmApiError(ObsStatus.DEGRADED, "中国建材公告详情结构变化")
            buyer, title = _text(detail.get("tenderName")), _text(detail.get("noticeTitle"))
            project, bid = _code(detail.get("projectCode")), _code(detail.get("bidCode"))
            if not buyer or not title or not (project or bid) or not detail.get("contentText"):
                raise _CnbmApiError(ObsStatus.UNKNOWN_EMPTY, "中国建材公告详情缺少采购人、标识或正文")
            if ctx.reserve_request is not None and not ctx.reserve_request():
                return self._result("read_document", sid, payload, ObsStatus.BLOCKED, count,
                                    error="核对公告公开日所需请求预算已耗尽", stop_reason="P_BUDGET_EXHAUSTED")
            count += 1
            created = util.parse_date(detail.get("createTime"))
            cutoff = self._cutoff(request, ctx)
            rows = self._list(title, ctx, cutoff, window_days=max(31, (cutoff - created).days + 14)
                              if cutoff and created else 124)
            exact = [row for row in rows if row.get("businessCode") == code
                     and _norm(row.get("tenderName")) == _norm(buyer)
                     and _code(row.get("projectCode")) == project and _code(row.get("bidCode")) == bid]
            if (len(exact) != 1 or not (published := util.iso_date(exact[0].get("releaseTime")))
                    or (cutoff and published > cutoff.isoformat())):
                raise _CnbmApiError(ObsStatus.UNKNOWN_EMPTY, "公告详情与公开列表的原件编号或公开日无法唯一核对")
            _, body = html_to_text(str(detail["contentText"]))
        except _CnbmApiError as exc:
            return self._result("read_document", sid, payload, exc.status, count, error=str(exc))
        except (OSError, ValueError, TypeError, TransportError) as exc:
            return self._result("read_document", sid, payload, ObsStatus.DEGRADED, count,
                                error=f"中国建材公告读取失败：{type(exc).__name__}")
        if not body:
            return self._result("read_document", sid, payload, ObsStatus.UNKNOWN_EMPTY, count, error="无可定位的正文")
        scope = request.project_scope or {}
        buyer_verified = bool(scope.get("subject") and _norm(scope["subject"]) == _norm(buyer))
        if scope and not buyer_verified:
            return self._result("read_document", sid, payload, ObsStatus.BLOCKED, count,
                                error="公告采购人未与已核法人唯一对应", stop_reason="P_DEPENDENCY_UNMET")
        phase = _text(detail.get("selfType"))
        deadline, platform_deadline = _deadline(body), _text(detail.get("quoteStopTime"))
        portal_time = util.parse_datetime(platform_deadline)
        body_time = util.parse_datetime(deadline)
        conflict = bool(portal_time and body_time and portal_time.replace(tzinfo=None) != body_time.replace(tzinfo=None))
        related = detail.get("relCountList") or ()
        phase_counts = {str(row.get("type")): int(row["count"]) for row in related
                        if isinstance(row, Mapping) and re.fullmatch(r"[A-Z_]{3,45}", str(row.get("type") or ""))
                        and re.fullmatch(r"\d{1,6}", str(row.get("count")))}
        retained = util.redact_pii(f"{title}\n采购人：{buyer}\n项目编号：{project or bid}\n"
                                   + (f"标段编号：{bid}\n" if bid and bid != project else "") + body)[:request.max_chars]
        identifiers = {"buyer": buyer, "project_ref": bid or project, "parent_project_ref": project,
                       "bid_ref": bid, "notice_id": code, "publisher_phase": phase,
                       "body_deadline": deadline, "platform_deadline": platform_deadline,
                       "deadline_conflict": conflict, "public_phase_counts": phase_counts}
        files = html_procurement_attachments(request.url, str(detail["contentText"]))
        if files:
            identifiers["procurement_attachments"] = files
        if detail.get("sourceUrl") == "https://zc.cnbm.com.cn/epoint-sso/default/codelogin":
            identifiers["procurement_file_access"] = "publisher_login"
        if buyer_verified:
            from .project_trace import project_in

            identifiers.update(verified_project_subject=buyer, project_seed_document_id=scope.get("origin_document_id"),
                               project_budget_matched=project_in(f"{title} {body}", scope))
        document = build_document(
            run_id=ctx.run_id, source_id=sid, url=request.url, publisher=PUBLISHER, title=title,
            text=retained, doc_type=DocType.PROCUREMENT_NOTICE, source_family="c.cnbm.com.cn",
            publish_date=published, fetched_at=ctx.now, access_level=AccessLevel.ARTICLE_TEXT,
            locator_kind="paragraph", identifiers=identifiers,
            notes=" ".join(note for condition, note in (
                (conflict, "公告正文与平台截止字段不同，分别保留。"),
                (identifiers.get("procurement_file_access") and not files, "原发布方的采购入口要求供应商登录。"),
            ) if condition))
        return self._result("read_document", sid, payload, ObsStatus.OK, count, documents=(ToolDocument(document, retained),))

    @staticmethod
    def _result(tool, sid, payload, status, count, *, error=None, items=(), documents=(), stop_reason=None):
        return make_result(tool, status, request=payload, request_count=count, items=items, documents=documents,
                           error=error, stop_reason=stop_reason,
                           per_source={sid: source_status(sid, status, count=len(items) or len(documents),
                                                         error=error, limited=status is ObsStatus.BLOCKED)})
