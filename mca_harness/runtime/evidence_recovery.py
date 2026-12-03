"""Plan direct reads from originals and exact identifiers already in the ledger."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from .. import util
from ..academic_papers import paper_task_priority, paper_task_signals
from ..domain import AccessLevel, DocType, DocumentVersion, QueryTask, ToolObservation, Track
from ..tools.connectors.open_paper_methods import normal_doi
from ..tools.connectors.publisher_papers import arxiv_id_for_doi, publisher_route
from ..tools.reader import pdf_parser_available

if TYPE_CHECKING:
    from ..tools.paper_archive import HistoricalPaper


PAPER_EXECUTION_FOCUS = (
    "按同一篇论文核对实体样品的制备和实际表征，再把作者贡献中的姓名或缩写对应到署名和单位。"
    "定位谁亲自实施、是否委托、设备或检测平台如何参与，以及有无同一项目或样品的上机、送样、校准或数据交接记录。"
    "只有机构名、设备目录、署名或计算结果时，明确写出仍缺的执行证据。"
)


def paper_recovery_dimensions(priority: int) -> tuple[str, ...]:
    """Target a process gap only when the discovery has a specific experimental signal."""
    return ("direction", "integration") if priority >= 2 else ("direction",)


@dataclass(frozen=True)
class OriginalRecovery:
    kind: str
    card: str
    source: str
    identifier: str
    origin_id: str
    url: str
    goal: str
    requests: int
    read_params: dict


def original_recoveries(
    observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
    documents: Mapping[str, DocumentVersion], *, cutoff: str, track: Track,
    domain_allowed: Callable[[str], bool], enabled_sources: set[str],
    historical: Sequence[HistoricalPaper] = (),
) -> list[OriginalRecovery]:
    reads = {util.url_key(task.params.get("url", "")) for task in tasks
             if task.tool == "read_document" and task.params.get("evidence_followup")}
    in_scope = {doc_id for observation in observations for doc_id in observation.document_ids}
    readable = {util.url_key(doc.url) for doc_id in in_scope if (doc := documents.get(doc_id))
                and doc.access_level not in {AccessLevel.METADATA, AccessLevel.ABSTRACT}}
    by_task = {task.task_id: task for task in tasks}
    result = []
    available = pdf_parser_available()
    for observation in observations:
        if observation.tool != "read_document":
            continue
        origin_task = by_task.get(observation.task_id)
        for doc_id in observation.document_ids:
            doc = documents.get(doc_id)
            if not doc or not doc.url or doc.source_id not in enabled_sources or not domain_allowed(doc.url):
                continue
            key = util.url_key(doc.url)
            ids = doc.identifiers or {}
            if track is Track.INDUSTRY and available:
                for link in ids.get("environmental_attachments", ()):
                    url = str(link.get("url") or "")
                    link_key = util.url_key(url)
                    if not url or link_key in reads or link_key in readable or not domain_allowed(url):
                        continue
                    result.append(OriginalRecovery("environmental_attachment", "Q08", doc.source_id,
                        url, doc_id, url, "回读同一官方公示挂载的环评批复或报告", 1,
                        {"url": url, "source_id": doc.source_id, "expected_type": "pdf", "max_chars": 30000,
                         "environmental_parent_id": doc_id}))
                    reads.add(link_key)
                parts = urlsplit(doc.url)
                if (doc.access_level == AccessLevel.METADATA and parts.scheme == "http"
                        and parts.hostname in {"static.sse.com.cn", "static.cninfo.com.cn"}
                        and parts.path.casefold().endswith(".pdf")):
                    url = parts._replace(scheme="https").geturl()
                    if key not in reads and key not in readable and domain_allowed(url):
                        result.append(OriginalRecovery("exchange_https_original", "Q09", doc.source_id,
                            key, doc_id, url, "用交易所 HTTPS 归档回读同一份 PDF", 1,
                            {"url": url, "source_id": doc.source_id, "expected_type": "pdf", "max_chars": 24000}))
                        reads.add(key)
            if key in reads or key in readable or not available:
                continue
            parse = ids.get("pdf_extraction") or {}
            if not (doc.access_level == AccessLevel.METADATA and (
                    (parse.get("status") == "parser_unavailable" and doc.source_id != "S39")
                    or (not parse and "缺可选依赖" in f"{doc.notes} {observation.error}"
                        and "PDF 正文未抽取" in f"{doc.notes} {observation.error}"))):
                continue
            if doc.publish_date and doc.publish_date > cutoff:
                continue
            params = dict(origin_task.params) if origin_task else {}
            params.update(url=doc.url, source_id=doc.source_id)
            params.setdefault("expected_type", "pdf")
            storage_limit = 40000 if params["expected_type"] == DocType.ANNUAL_REPORT.value else 20000
            params["max_chars"] = max(int(params.get("max_chars") or 0), storage_limit)
            card = origin_task.params.get("parent_card_id", "") if origin_task else ""
            if not card and doc.source_id == "S11":
                card = "Q09"
            result.append(OriginalRecovery("pdf_recovery", card, doc.source_id, doc.url, doc_id, doc.url,
                                          "用已可用的 PDF 解析器补读同一官方原件", 1, params))
            reads.add(key)

    if track is Track.ACADEMIC and "S39" in enabled_sources:
        has_task_candidates = any(
            (item.identifiers or {}).get("author_affiliation_status") == "matched" and paper_task_priority(item)
            for observation in observations for item in observation.items
            if item.publish_date and item.publish_date <= cutoff)
        generic_read = any((task.params.get("evidence_followup") or {}).get("kind") == "paper_methods"
                           and not (task.params.get("evidence_followup") or {}).get("task_priority") for task in tasks)
        exact_reads = {util.url_key(task.params.get("url", "")) for task in tasks
                       if task.tool == "read_document" and "S39" in task.sources
                       and not task.params.get("historical_paper")}
        recovered_dois = {normal_doi((doc.identifiers or {}).get("doi")) for doc_id in in_scope
                          if (doc := documents.get(doc_id)) is not None
                          and doc.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)}
        local_dois = set()
        attempted_local = {normal_doi(task.params.get("document_ref")) for task in tasks
                           if task.tool == "read_document" and task.params.get("historical_paper")}
        for original in historical:
            url = original.document.url
            if (original.doi in recovered_dois or original.doi in local_dois or original.doi in attempted_local
                    or not url or not domain_allowed(url)):
                continue
            result.append(OriginalRecovery("paper_methods", "Q02", "S39", original.doi, original.origin_item_id,
                url, "先读取同一 DOI 的已验证历史原件，核对实验分工和平台", 0,
                {"url": url, "source_id": "S39", "document_ref": original.doi, "historical_paper": True,
                 "max_chars": 80000, "task_priority": original.priority, "paper_execution_focus": True}))
            local_dois.add(original.doi)
        parent_observations = {obs.task_id: obs for obs in observations}
        for observation in reversed(observations):
            task = by_task.get(observation.task_id)
            if not task or task.tool != "read_document" or "S39" not in task.sources:
                continue
            parent_id = (task.params.get("evidence_followup_search_task_id") or task.params.get("search_task_id")
                         or task.params.get("article_search_task_id"))
            doi = normal_doi(task.params.get("document_ref"))
            parent = parent_observations.get(parent_id)
            if not doi or doi in recovered_dois or doi in local_dois or parent is None:
                continue
            origin = next((item for item in parent.items
                           if normal_doi((item.identifiers or {}).get("doi")) == doi
                           and util.url_key(item.url) == util.url_key(task.params.get("url", ""))
                           and (not item.publish_date or item.publish_date <= cutoff)), None)
            url = publisher_route(doi)
            key = util.url_key(url)
            if not origin or not url or key in exact_reads or key in readable or not domain_allowed(url):
                continue
            result.append(OriginalRecovery("paper_methods", "Q02", "S39", doi, origin.item_id, url,
                "全文入口未读到原件，从出版方按相同 DOI 回查方法、分工及致谢", 2,
                {"url": url, "source_id": "S39", "document_ref": doi, "max_chars": 80000,
                 "task_priority": paper_task_priority(origin), "alternate_of": task.task_id,
                 "paper_execution_focus": True}))
            exact_reads.add(key)
        candidates = []
        for observation in reversed(observations):
            for item in observation.items:
                info = item.identifiers or {}
                if (item.source_id not in {"S03", "S04", "S31", "S32"} or item.doc_type != DocType.PAPER
                        or info.get("author_affiliation_status") != "matched"
                        or not item.publish_date or item.publish_date > cutoff):
                    continue
                doi = normal_doi(info.get("doi"))
                if not doi or doi in recovered_dois or doi in local_dois:
                    continue
                url = publisher_route(doi)
                key = util.url_key(url)
                if not url or not domain_allowed(url) or key in exact_reads or key in readable:
                    continue
                priority = paper_task_priority(item)
                if not arxiv_id_for_doi(doi) and not paper_task_signals(item):
                    continue
                if not priority and has_task_candidates:
                    continue
                candidates.append((priority, OriginalRecovery("paper_methods", "Q02", "S39", doi, item.item_id, url,
                    "按已核作者和单位的 DOI 回读制样、实际表征、作者分工和测试平台", 2,
                    {"url": url, "source_id": "S39", "document_ref": doi, "max_chars": 80000,
                     "task_priority": priority, "paper_execution_focus": True})))
                exact_reads.add(key)
        for priority, candidate in sorted(candidates, key=lambda pair: -pair[0]):
            if priority or not generic_read:
                result.append(candidate)
                generic_read = generic_read or not priority
        refreshed = {normal_doi(task.params.get("document_ref")) for task in tasks
                     if task.tool == "read_document" and task.params.get("paper_attribution_refresh")}
        for document_id in sorted(in_scope):
            document = documents.get(document_id)
            if not document or document.access_level != AccessLevel.ARTICLE_TEXT:
                continue
            ids = document.identifiers or {}
            if not ids.get("historical_original") or any(
                    section.get("role") == "attribution" for section in ids.get("paper_sections", ())):
                continue
            doi = normal_doi(ids.get("doi"))
            publisher = publisher_route(doi)
            url = next((candidate for candidate in (publisher, document.url)
                        if candidate and util.url_key(candidate) not in exact_reads and domain_allowed(candidate)), "")
            if not doi or doi in refreshed or not url:
                continue
            result.append(OriginalRecovery("paper_methods", "Q02", "S39", doi, document_id, url,
                "历史正文已复用，定向补回同一 DOI 的作者分工及测试承担方", 2 if url == publisher else 1,
                {"url": url, "source_id": "S39", "document_ref": doi, "max_chars": 80000,
                 "paper_attribution_refresh": True, "paper_execution_focus": True, "task_priority": 2}))
            refreshed.add(doi)
    return result
