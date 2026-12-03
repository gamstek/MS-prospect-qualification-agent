"""Resolve project search parameters exclusively from this batch's public originals."""

from __future__ import annotations

import re

from .. import util
from ..domain import AccessLevel, DocType, Track
from .connectors.project_trace import project_in, project_publisher, project_titles


_LEGAL_COMPANY = r"[^\s，,。；:：\"“”]{4,48}(?:有限责任公司|有限公司)"
_IMPLEMENTER = re.compile(
    r'''(?:审议通过|同意|决定)[^。]{0,100}?(?:增加|新增|确定|变更为|由)\s*(?:其|公司)?(?:全资|控股)?(?:子公司)?\s*'''
    rf'''(?P<owner>{_LEGAL_COMPANY}|[\w\u3400-\u9fff]{{3,16}}?)\s*(?:为|作为)\s*(?:公司)?(?:的)?(?:募投|投资|建设)?项目\s*'''
    r'''["“《](?P<title>[^"”》\n]{8,65})["”》]\s*(?:的)?实施主体''', re.I)
_GLOSSARY = re.compile(rf"^\s*(?P<alias>[^\s指]{{3,18}})\s+指\s+(?P<owner>{_LEGAL_COMPANY})\s*[,，]"
                       r"[^。\n]{0,24}(?:全资|控股)子公司[^\n]*$", re.MULTILINE)
_PERMIT_PROJECT = re.compile(r"建设单位(?:\s*\([^\n)]*\))?\s*[:：]\s*(?P<owner>[^\n]+)\s*\n"
                             r"\s*建设项目名称\s*[:：]\s*(?P<title>[^:：]{8,100}?)\s*\n\s*"
                             r"(?:建设位置|建设地点)\s*[:：]\s*(?P<site>[^\n]+)")
_PERMIT_REF = re.compile(r"(?:许可证号|许可编号)\s*[:：]\s*([0-9A-Z-]{8,35})\b", re.I)
_ENV_REF = re.compile(r"[\u4e00-\u9fff]{0,12}环(?:审|批)\s*[\[〔【(]\s*20\d{2}\s*[\]〕】)]\s*\d{1,6}\s*号")
_ENV_REPORT = re.compile(r"《\s*([^《》]{6,130}?)\s*环境影响报告[书表]\s*》")
_ENV_SUBMITTED_REPORT = re.compile(r"(?:报批|报送|提交)(?:的)?\s*([^《》:：。]{6,130}?)\s*环境影响报告[书表]")
_ENV_SITE = re.compile(r"(?:建设地点\s*:|项目(?:拟)?(?:位于|选址于|设于))\s*([^。；;\n]{4,110})")


def _environmental_approval(text: str, issuer: str) -> dict | None:
    body = util.nfkc(text[:12000])
    if not re.search(r"环境影响报告[书表](?:的)?批复|环境影响评价文件(?:的)?审批决定", body[:2600]):
        return None
    addressee = re.search(rf"(?m)^\s*(?:建设单位\s*:\s*)?({re.escape(issuer)})\s*[:\n]", body)
    report = _ENV_REPORT.search(body) or _ENV_SUBMITTED_REPORT.search(body)
    ref = _ENV_REF.search(body[:3500])
    if not (addressee and report and ref and abs(report.start() - addressee.start()) < 1200
            and re.search(r"收悉|批复如下|同意(?:该|本)?项目", body[addressee.end():addressee.end() + 1800])):
        return None
    title = re.sub(r"\s+", "", report[1]).removeprefix(issuer)
    if len(title) < 6:
        return None
    site = _ENV_SITE.search(body[addressee.end():])
    return {"kind": "environmental_approval", "title": title, "titles": (title,),
            "subject": issuer, "subject_role": "environmental_approval_addressee",
            "subject_relation_quote": addressee[1], "scope_quote": report[0],
            "laboratory_project": bool(re.search(r"试验线|实验室|试验平台|中试|小试|研发|检测中心|质检中心", title)),
            "site": site[1].strip() if site else "", "approval_ref": ref[0]}


def disclosed_project_scopes(document, text: str, issuer: str) -> list[dict]:
    """Derive project and implementer bindings from dated official originals."""
    if not text or not document.publish_date or not issuer:
        return []
    issuer_key = util.norm_for_match(issuer)
    host = util.domain_of(document.url)
    if host.endswith(".gov.cn") and document.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}:
        if environment := _environmental_approval(text, issuer):
            return [environment]
    if host.endswith(".gov.cn") and re.search(r"建设工程项目规划核实证明书|建设工程规划许可证", document.title + text[:3500]):
        body = util.nfkc(text)
        record = _PERMIT_PROJECT.search(body)
        ref = _PERMIT_REF.search(body)
        if record and ref and util.norm_for_match(record["owner"]) == issuer_key:
            title = re.sub(r"\s+", "", record["title"])
            aliases = tuple(util.distinct_ordered((title, re.sub(r"\((?:甲|乙|丙|丁|戊)类厂房\)$", "", title))))
            parent = re.match(r"(.{12,}项目)[-_]?(?:[A-Z][0-9]{1,3})$", aliases[-1])
            return [{"kind": "permit", "title": title, "titles": aliases, "subject": issuer,
                     "parent_title": parent[1] if parent else "",
                     "site": record["site"].strip(), "project_id": ref[1],
                     "subject_relation_quote": record[0]}]
    if ((document.doc_type is not DocType.ANNUAL_REPORT
         and not re.search(r"募集资金|募投项目", document.title + text[:1200]))
            or host not in {"static.cninfo.com.cn", "static.sse.com.cn", "disc.static.szse.cn"}
            or issuer_key not in util.norm_for_match(text[:1300])):
        return []
    glossary = {}
    for match in _GLOSSARY.finditer(text):
        glossary.setdefault(match["alias"], set()).add((match["owner"], match[0].strip()))
    declarations = {}
    for match in _IMPLEMENTER.finditer(text):
        spelling = match["owner"].strip()
        if re.fullmatch(_LEGAL_COMPANY, spelling):
            owners = {(spelling, "")}
        else:
            owners = glossary.get(spelling, set())
        if len(owners) != 1:
            continue
        subject, glossary_quote = next(iter(owners))
        title = util.norm_text(match["title"])
        if util.norm_for_match(subject) == issuer_key:
            continue
        key = (util.norm_for_match(title), util.norm_for_match(subject))
        declarations.setdefault(key, {"kind": "declared", "title": title, "titles": (title,), "subject": subject,
                                      "subject_relation_quote": match[0], "subject_glossary_quote": glossary_quote})
    return list(declarations.values())


def _has_cited_continuation(row: dict, text: str, page_ranges) -> bool:
    if "continuation_page" not in row and "continuation_quote" not in row:
        return True
    page = row.get("page")
    continuation = row.get("continuation_page")
    if (not isinstance(page, int) or not 1 <= page < len(page_ranges) or continuation != page + 1):
        return False
    for index, key in ((page - 1, "row_quote"), (page, "continuation_quote")):
        bounds = page_ranges[index]
        if not isinstance(bounds, (tuple, list)) or len(bounds) != 2 or not all(isinstance(i, int) for i in bounds):
            return False
        start, end = bounds
        quote = row.get(key) or ""
        if not (quote and 0 <= start < end <= len(text) and util.find_quote(quote, text[start:end]).found):
            return False
    return True


def project_scope(store, config, run, opportunity, entity, document_id: str, title: str) -> dict | None:
    if opportunity.track is not Track.INDUSTRY or not document_id or not title:
        return None
    origin = store.find_document(document_id)
    if (origin is None or origin.run_id != run.run_id or not origin.publish_date
            or origin.publish_date > run.cutoff_date or origin.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
            or not project_publisher(origin.url, config.policy)):
        return None
    text = store.get_document_text(document_id) or ""
    if not text:
        return None
    issuer = entity.canonical_name
    compact = re.sub(r"(?:股份有限公司|有限责任公司|有限公司)$", "", issuer)
    labels = util.distinct_ordered((issuer, compact, *entity.aliases))
    if len(compact) >= 6 and re.match(r"^[\u4e00-\u9fff]{6}", compact):
        labels.append(compact[:4])
    scope = {"title": title, "origin_document_id": document_id, "issuer": issuer,
             "subject": opportunity.execution_unit, "issuer_labels": labels,
             "security_code": str((entity.attrs or {}).get("stock_code") or "").split(".")[0]}
    if opportunity.opportunity_type == "site_research" and opportunity.origin_document_id == document_id:
        names = util.distinct_ordered((opportunity.execution_unit, *opportunity.unit_aliases))
        scope.update(kind="site", titles=project_titles(title, budget_row=False), unit_labels=names)
        if title != opportunity.title or not project_in(f"{origin.title} {text}", scope):
            return None
        if not any(util.norm_for_match(name) in util.norm_for_match(text) for name in names):
            return None
        scope["issuer_host"] = util.domain_of(origin.url)
        declaration = config.sources.get(origin.source_id)
        if declaration and declaration.connector == "company_site_directory":
            for site in declaration.supports.get("companies", ()):
                if (issuer == site.get("name") and site.get("search_url") and site.get("article_path")
                        and util.domain_of(site["search_url"]) == scope["issuer_host"]):
                    scope["archive"] = {key: site[key] for key in ("search_url", "query_param", "article_path") if key in site}
        return scope
    original_scope_id = opportunity.opportunity_id
    if opportunity.parent_opportunity_id:
        if (opportunity.opportunity_type != "project_research" or opportunity.origin_document_id != document_id
                or opportunity.title != title):
            return None
        parent = store.get_opportunity(opportunity.parent_opportunity_id, run.run_id)
        if parent.entity_id != opportunity.entity_id or parent.parent_opportunity_id:
            return None
        original_scope_id = parent.opportunity_id
        scope["subject"] = parent.execution_unit
    linked = any(document_id in obs.document_ids and obs.tool == "read_document"
                 for obs in store.list_observations(run.run_id, original_scope_id))
    if not linked or util.norm_for_match(issuer) not in util.norm_for_match(text):
        return None
    declared = [record for record in disclosed_project_scopes(origin, text, issuer)
                if record["title"] == title and (not opportunity.parent_opportunity_id
                or record["subject"] == opportunity.execution_unit)]
    if len(declared) == 1:
        record = declared[0]
        return {**scope, **record, "issuer_labels": util.distinct_ordered((*labels, record["subject"]))}
    if origin.doc_type is not DocType.ANNUAL_REPORT:
        return None
    identifiers = origin.identifiers or {}
    for row in identifiers.get("construction_budget_rows", ()):
        if (row.get("project_title") == title and row.get("page")
                and util.find_quote(row.get("row_quote") or "", text).found
                and util.find_quote(row.get("header_quote") or "", text).found
                and _has_cited_continuation(row, text, identifiers.get("pdf_page_ranges", ()))):
            normalized_title = util.norm_for_match(title)
            matches = []
            for line in text.splitlines():
                match = re.fullmatch(r"\s*([^\s指]{3,18})\s+指\s+([^,，。]{6,60}(?:有限公司|有限责任公司))"
                                     r"\s*[,，]\s*(?:系|为)公司(?:全资|控股)子公司[^。]*\s*", line)
                if match and normalized_title.startswith(util.norm_for_match(match[1])):
                    matches.append((match[2].strip(), line.strip(), match[1]))
            owner_alias = ""
            if len({name for name, _, _ in matches}) == 1:
                scope.update(subject=matches[0][0], subject_relation_quote=matches[0][1])
                scope["issuer_labels"] = util.distinct_ordered((*labels, matches[0][0]))
                owner_alias = matches[0][2]
            if opportunity.opportunity_type == "project_research" and opportunity.execution_unit != scope["subject"]:
                return None
            result = {**scope, "kind": "budget", "titles": project_titles(title, budget_row=True, owner_alias=owner_alias),
                      "project_id": row.get("project_id") or "", "origin_page": row["page"]}
            if row.get("continuation_page"):
                result["continuation_page"] = row["continuation_page"]
            return result
    return None
