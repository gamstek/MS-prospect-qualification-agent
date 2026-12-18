"""Plan direct reads from originals and exact identifiers already in the ledger."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Mapping, Sequence
from urllib.parse import urlsplit

from .. import util
from ..academic_papers import paper_recovery_priority, paper_task_priority
from ..config import Policy
from ..domain import (
    RC,
    AccessLevel,
    Claim,
    ClaimStatus,
    Dimension,
    DocType,
    DocumentVersion,
    ObsStatus,
    QueryTask,
    Support,
    TaskStatus,
    ToolObservation,
    Track,
)
from ..tools.connectors.open_paper_methods import normal_doi
from ..tools.connectors.publisher_papers import arxiv_id_for_doi, publisher_route
from ..tools.reader import pdf_parser_available
from .academic_seeds import grant_campus_entry_url
from .original_followup import ARCHIVE_KIND
from .retry_policy import certificate_failure

if TYPE_CHECKING:
    from ..tools.paper_archive import HistoricalPaper


PAPER_EXECUTION_FOCUS = (
    "按同一篇论文核对实体样品的制备和实际表征，再把作者贡献中的姓名或缩写对应到署名和单位。"
    "定位谁亲自实施、是否委托、设备或检测平台如何参与，以及有无同一项目或样品的上机、送样、校准或数据交接记录。"
    "同时保留致谢中的资助号。只看到署名、设备目录或计算结果时，明确写出仍缺的执行证据。"
)

_READABLE_ORIGINALS = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}


def original_url_key(url: str, policy: Policy) -> str:
    """Merge aliases of a known campus page without conflating paths or query IDs."""
    if not url or not (campus := grant_campus_entry_url(url, policy)):
        return url
    parts = urlsplit(campus)
    return parts._replace(netloc=(parts.hostname or "").removeprefix("www."),
                          path=parts.path.rstrip("/")).geturl()


def covered_read_urls(observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
                      documents: Mapping[str, DocumentVersion], policy: Policy) -> set[str]:
    """Do not re-fetch a committed original or a pending read for the same opportunity."""
    read_tasks = {task.task_id: task for task in tasks if task.tool == "read_document"}
    urls = {str(task.params.get("url") or "") for task in read_tasks.values()
            if task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}}
    for observation in observations:
        if not observation.status.usable:
            continue
        originals = [doc for doc_id in observation.document_ids if (doc := documents.get(doc_id)) is not None
                     and doc.access_level in _READABLE_ORIGINALS]
        if originals:
            urls.update(doc.url for doc in originals)
            if task := read_tasks.get(observation.task_id):
                urls.add(str(task.params.get("url") or ""))
    return {original_url_key(url, policy) for url in urls if url}


def certificate_failed_originals(observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
                                 policy: Policy) -> set[str]:
    """Recognize aliases of an academic URL whose certificate could not be verified."""
    failed = {observation.task_id for observation in observations if not observation.document_ids
              and certificate_failure(str(observation.stop_reason or ""), str(observation.error or ""))}
    return {original_url_key(url, policy) for task in tasks if task.tool == "read_document" and task.task_id in failed
            and (url := str(task.params.get("url") or "")) and grant_campus_entry_url(url, policy)}


def prior_original_reads(observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
                         documents: Mapping[str, DocumentVersion], claims: Sequence[Claim],
                         policy: Policy) -> tuple[dict, ...]:
    """Recover document access and evidence outcomes from all rounds of this opportunity."""
    states = {}
    by_task = {task.task_id: task for task in tasks}
    fact_keys: dict[str, set[str]] = {}
    for claim in claims:
        if claim.status is ClaimStatus.ACCEPTED and claim.support is Support.SUPPORT:
            fact_keys.setdefault(claim.document_id, set()).add(claim.judgment_key)
    for obs in observations:
        task = by_task.get(obs.task_id)
        url = str(task.params.get("url") or "") if task else str(obs.actual_params.get("url") or "")
        found = [doc for doc_id in obs.document_ids if (doc := documents.get(doc_id)) is not None]
        if not found and obs.tool == "read_document" and url:
            key = original_url_key(url, policy)
            states.setdefault(key, (-1, {"url": key, "status": "failed", "outcome": obs.status.value}))
        for doc in found:
            key = original_url_key(doc.url, policy) or doc.document_id
            rank = doc.access_level.rank
            previous = states.get(key)
            if previous is not None and previous[0] > rank:
                continue
            status = ("read" if doc.access_level in _READABLE_ORIGINALS else
                      "abstract" if doc.access_level is AccessLevel.ABSTRACT else "index_only")
            origin = by_task.get(task.params.get("search_task_id")) if task else None
            states[key] = rank, {"url": key, "document_id": doc.document_id, "title": doc.title,
                                 "status": status, "card_id": (origin or task).card_id if task else "",
                                 "accepted_keys": sorted(fact_keys.get(doc.document_id, ()))}
    return tuple(state for _, state in states.values())


def paper_recovery_dimensions(priority: int) -> tuple[str, ...]:
    """Target a process gap only when the discovery has a specific experimental signal."""
    return ("direction", "integration") if priority >= 2 else ("direction",)


def retained_paper_dois(claims: Sequence[Claim], documents: Mapping[str, DocumentVersion]) -> frozenset[str]:
    """Prioritize the exact paper already used for a substantive direction candidate."""
    related = {claim.document_id for claim in claims if claim.status is ClaimStatus.ACCEPTED
               and claim.judgment_key == "DIR-IDENTITY" and claim.support is Support.SUPPORT}
    return frozenset(
        doi for claim in claims
        if claim.dimension is Dimension.DIRECTION and claim.support is Support.SUPPORT
        and ((claim.status is ClaimStatus.ACCEPTED and (claim.validated_anchor or 0) >= 2)
             or (claim.document_id in related and claim.judgment_key == "DIR-MATERIAL-TASK"
                 and claim.reason_code == RC.R_ANCHOR_UNSUPPORTED))
        and (document := documents.get(claim.document_id)) is not None and document.doc_type is DocType.PAPER
        and (doi := normal_doi((document.identifiers or {}).get("doi") or document.url))
    )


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
    matched_paper_index: bool = False


def original_recoveries(
    observations: Sequence[ToolObservation], tasks: Sequence[QueryTask],
    documents: Mapping[str, DocumentVersion], *, cutoff: str, track: Track,
    domain_allowed: Callable[[str], bool], enabled_sources: set[str],
    historical: Sequence[HistoricalPaper] = (), focused_dois: frozenset[str] = frozenset(),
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
        has_task_candidates = bool(focused_dois) or any(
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
            priority = max(original.priority, 4 if original.doi in focused_dois else 0)
            result.append(OriginalRecovery("paper_methods", "Q02", "S39", original.doi, original.origin_item_id,
                url, "先读取同一 DOI 的已验证历史原件，核对实验分工和平台", 0,
                {"url": url, "source_id": "S39", "document_ref": original.doi, "historical_paper": True,
                 "max_chars": 80000, "task_priority": priority, "paper_execution_focus": True}))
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
            # The title search is already the last permitted archive attempt.
            search = by_task.get(parent_id)
            proof = (search.params.get("evidence_followup") or {}) if search else {}
            if (proof.get("kind") == ARCHIVE_KIND or observation.status == ObsStatus.BLOCKED
                    or observation.per_source.get("S39", {}).get("limited")):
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
                "全文入口未读到原件，从出版方按相同 DOI 回查方法、分工及致谢", 3 if doi.startswith("10.1016/") else 2,
                {"url": url, "source_id": "S39", "document_ref": doi, "max_chars": 80000,
                 "task_priority": max(paper_task_priority(origin), 4 if doi in focused_dois else 0),
                 "alternate_of": task.task_id,
                 "paper_execution_focus": True}))
            exact_reads.add(key)
        candidates = []
        position_read = any(task.params.get("byline_position_lead") for task in tasks)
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
                focused = doi in focused_dois
                priority = max(paper_recovery_priority(item), 4 if focused else 0)
                new_lead = priority and not focused and not paper_task_priority(item)
                if new_lead:
                    search = by_task.get(observation.task_id)
                    if (
                        not search or search.card_id != "Q02" or search.tool != "search_papers"
                        or observation.tool != search.tool or not observation.status.usable
                        or observation.request_count <= 0
                        or observation.actual_params.get("fixture_requests")
                        or item.source_id not in search.sources
                        or item.source_id not in enabled_sources
                        or observation.per_source.get(item.source_id, {}).get("limited")
                    ):
                        continue
                position_only = new_lead and priority == 1
                if not priority and not arxiv_id_for_doi(doi):
                    continue
                if not priority and has_task_candidates:
                    continue
                candidates.append((priority, OriginalRecovery("paper_methods", "Q02", "S39", doi, item.item_id, url,
                    "按已核作者和单位的 DOI 回读制样、表征、作者分工和致谢", 3 if doi.startswith("10.1016/") else 2,
                    {"url": url, "source_id": "S39", "document_ref": doi, "max_chars": 80000,
                     "task_priority": priority, "paper_execution_focus": True,
                     **({"byline_position_lead": True} if position_only else {}),
                     **({"focus_observation_id": observation.observation_id} if focused else {})},
                    matched_paper_index=True)))
        for priority, candidate in sorted(candidates, key=lambda pair: -pair[0]):
            key = util.url_key(candidate.url)
            if key in exact_reads:
                continue
            if candidate.read_params.get("byline_position_lead"):
                if position_read:
                    continue
                position_read = True
            if priority or not generic_read:
                result.append(candidate)
                exact_reads.add(key)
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
