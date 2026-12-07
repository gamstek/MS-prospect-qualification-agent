"""Publication-time validation for human reports and the run journal.

These are deliberately light-weight, deterministic checks.  They do not try to
re-understand the report text; they enforce the contract that matters for an
objective analysis product:

* the required report sections exist;
* every evidence id mentioned in the report exists in the frozen ledger;
* no placeholder/debug tokens leak into the published artifact;
* a machine-readable journal can be exported without rewriting the audit log.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any, Callable, Iterable, Mapping, Sequence
from urllib.parse import quote, urlsplit

from .. import util
from ..domain import AccessLevel, DocType
from ..errors import StoreError

CLAIM_ID_RE = re.compile(r"\bC-[A-Za-z0-9][A-Za-z0-9-]{2,}\b")
PLACEHOLDER_RE = re.compile(r"\b(TODO|TBD|NaN|undefined)\b")
REQUIRED_REPORT_SECTIONS = tuple(f"## {index}." for index in range(1, 9))
REQUIRED_SUMMARY_SECTIONS = ("## 1.", "## 2.", "## 3.")
REQUIRED_COMPREHENSIVE_SECTIONS = tuple(f"## {index}." for index in range(6))
_BRIEF_SECTIONS = ("评估结论", "主要依据及业务含义", "后续核实与推进条件", "详细报告")
_DETAIL_SECTIONS = ("评估结论", "评估范围与依据", "实验室建设意愿与采购条件", "自主实验室需求与试点可行性", "后续核实与推进条件", "证据回查")
_READER_LINK_RE = re.compile(r"\]\(<(https?://[^>\s]+)>\)")


def reader_source_target(url: str, *, page: int | None = None) -> str:
    """Build a Markdown destination for a public source or a known PDF page."""
    try:
        parsed = urlsplit(url or "")
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    if page and (not parsed.fragment or parsed.fragment.startswith("page=")):
        parsed = parsed._replace(fragment=f"page={page}")
    return quote(parsed.geturl(), safe=":/?#[]@!$&()*+,;=%")


def _reader_link_errors(body: str, source_urls: Iterable[str] | None) -> list[str]:
    if source_urls is None:
        return []
    allowed = {reader_source_target(url).partition("#")[0] for url in source_urls}
    linked = {match.partition("#")[0] for match in _READER_LINK_RE.findall(body)}
    unknown = linked - allowed
    return [f"有 {len(unknown)} 个链接在本批资料中找不到对应来源"] if unknown else []


def _missing_reader_sections(body: str, required: Sequence[str]) -> list[str]:
    headings = set(re.findall(r"^## (\S[^\r\n]*)", body, flags=re.MULTILINE))
    missing = [title for title in required if title not in headings]
    if required == _DETAIL_SECTIONS and not headings.intersection({"学者、团队与实验归属", "企业业务与执行基地", "评估对象与执行单位"}):
        missing.append("对象关联信息")
    return missing


def check_original_evidence(claims: Sequence[Any], documents: Mapping[str, Any], *,
                            read_text: Callable[[str], str], min_quote: int,
                            cutoff: str | None = None) -> tuple[list[str], set[str]]:
    """Recheck the actual archived bytes behind every accepted statement."""
    from ..evidence.verifier import citation_issue

    issues: list[str] = []
    traceable: set[str] = set()
    loaded: dict[str, str] = {}
    unavailable: dict[str, str] = {}
    for claim in claims:
        if getattr(claim.status, "value", claim.status) != "accepted":
            continue
        doc_id = claim.document_id
        doc = documents.get(doc_id)
        if not evidence_date_is_traceable(claim, doc, cutoff):
            issues.append(f"证据 {claim.claim_id} 原件缺失或没有可核验的日期依据")
            continue
        if doc_id not in loaded and doc_id not in unavailable:
            try:
                loaded[doc_id] = read_text(doc_id)
            except StoreError as error:
                unavailable[doc_id] = str(error)
        if doc_id in unavailable:
            issues.append(f"证据 {claim.claim_id} {unavailable[doc_id]}")
            continue
        text = loaded[doc_id]
        _, issue = citation_issue(doc, text, claim.citations, min_quote)
        if issue:
            issues.append(f"证据 {claim.claim_id} 无法在冻结正文定位引文。{issue}")
            continue
        traceable.add(claim.claim_id)
    return issues, traceable


def inventory_observed_date(document: Any, cutoff: str | None) -> date | None:
    """Only a registered original shared inventory record has this date basis."""
    from ..evidence.verifier import _access, _inventory_read_day, _shared_inventory

    if (document is None or getattr(document, "publish_date", None) or not _shared_inventory(document)
            or getattr(document, "doc_type", None) != DocType.FACILITY_NOTICE
            or _access(document) not in {"full_text", "article_text"}):
        return None
    ids = document.identifiers or {}
    if not all(ids.get(key) for key in ("facility_record_id", "catalog_institution", "facility_name")):
        return None
    fetched_day = _inventory_read_day(document)
    return fetched_day if fetched_day is not None and fetched_day == util.parse_date(cutoff) else None


def evidence_date_is_traceable(claim: Any, document: Any, cutoff: str | None) -> bool:
    from ..evidence.verifier import UNDATED_EVIDENCE, original_date_note

    if document is None:
        return False
    if util.parse_date(getattr(document, "publish_date", None)):
        return True
    if UNDATED_EVIDENCE in (getattr(claim, "reasons", ()) or ()) or original_date_note(claim):
        return True
    if is_traceable_profile_evidence(claim, document, cutoff):
        return True
    support = getattr(claim, "support", None)
    return (getattr(support, "value", support) == "background"
            and getattr(claim, "judgment_key", "") == "AUT-MENTION" and getattr(claim, "validated_anchor", None) is None
            and inventory_observed_date(document, cutoff) is not None
            and util.norm_text(getattr(claim, "quote", "")) == util.norm_text(f"设备名称：{document.identifiers['facility_name']}"))


def is_traceable_profile_evidence(claim: Any, document: Any, cutoff: str | None) -> bool:
    """Recognize profile evidence admitted for ordinary facts by the verifier."""
    from ..evidence.academic_originals import (
        PROFILE_SNAPSHOT, academic_snapshot_available, profile_direction_observed_day,
    )

    key = getattr(claim, "judgment_key", "")
    support = getattr(getattr(claim, "support", None), "value", None)
    anchor = getattr(claim, "validated_anchor", None)
    background = support == "background" and anchor is None
    identity = key == "DIR-IDENTITY" and support == "support" and anchor is None
    if anchor is not None:
        return profile_direction_observed_day(claim, document, cutoff) is not None
    direction = key == "DIR-MENTION" and support == "support"
    return (document is not None and getattr(document, "source_id", "") in {"S29", "S33"}
            and getattr(document, "access_level", None) in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            and (background or identity or direction)
            and PROFILE_SNAPSHOT in (getattr(claim, "reasons", ()) or ())
            and academic_snapshot_available(document, cutoff))


def profile_evidence_observed_date(claim: Any, document: Any, cutoff: str | None) -> date | None:
    from ..evidence.academic_originals import academic_snapshot_day

    return academic_snapshot_day(document, cutoff) if is_traceable_profile_evidence(claim, document, cutoff) else None


def validate_report_text(text: str, *, claims: Sequence[Any], config: Any,
                         track: str = "", reader_format: bool = False,
                         source_urls: Iterable[str] | None = None) -> dict:
    """Validate one rendered track report against the frozen claim set."""
    errors: list[str] = []
    warnings: list[str] = []
    body = str(text or "")
    if not body.strip():
        return {"ok": False, "errors": ["报告为空"], "warnings": [], "stats": {}}
    headings = set(re.findall(r"^## \d+\.(?=\s)", body, flags=re.MULTILINE))
    missing = (_missing_reader_sections(body, _DETAIL_SECTIONS) if reader_format else
               [heading for heading in REQUIRED_REPORT_SECTIONS if heading not in headings])
    errors.extend(f"缺少必需章节: {heading}" for heading in missing)
    claim_ids = {str(getattr(claim, "claim_id", "") or "") for claim in claims or ()}
    mentioned = set(CLAIM_ID_RE.findall(body))
    unknown = sorted(cid for cid in mentioned if cid not in claim_ids)
    if unknown:
        errors.append("报告引用了不存在的证据 ID: " + ", ".join(unknown[:8]))
    placeholders = sorted(set(PLACEHOLDER_RE.findall(body)))
    if placeholders:
        errors.append("报告出现占位/调试标记: " + ", ".join(placeholders))
    accepted = [claim for claim in claims or ()
                if str(getattr(getattr(claim, "status", ""), "value",
                               getattr(claim, "status", ""))) == "accepted"]
    if reader_format:
        errors.extend(_reader_link_errors(body, source_urls))
    elif accepted and not mentioned.intersection(claim.claim_id for claim in accepted):
        errors.append("报告未引用任何已接纳证据")
    stats = {
        "track": track,
        "chars": len(body),
        "mentioned_claim_ids": len(mentioned),
        "known_claim_ids": len(claim_ids),
        "accepted_claims": len(accepted),
    }
    return {"ok": not errors, "errors": errors, "warnings": warnings, "stats": stats}


def validate_summary_text(text: str, *, source_urls: Iterable[str] | None = None,
                          reader_format: bool = False) -> dict:
    body = str(text or "")
    errors = [] if body.strip() else ["摘要为空"]
    missing = (_missing_reader_sections(body, _BRIEF_SECTIONS) if reader_format else
               [heading for heading in REQUIRED_SUMMARY_SECTIONS if heading not in body])
    errors.extend(f"摘要缺少章节: {heading}" for heading in missing)
    placeholders = sorted(set(PLACEHOLDER_RE.findall(body)))
    if placeholders:
        errors.append("摘要出现占位/调试标记: " + ", ".join(placeholders))
    errors.extend(_reader_link_errors(body, source_urls))
    return {"ok": not errors, "errors": errors, "warnings": [],
            "stats": {"chars": len(body)}}


def validate_comprehensive_text(text: str, *, source_urls: Iterable[str] | None = None,
                                reader_format: bool = False) -> dict:
    body = str(text or "")
    headings = set(re.findall(r"^## \d+\.(?=\s)", body, flags=re.MULTILINE))
    missing = (_missing_reader_sections(body, _DETAIL_SECTIONS) if reader_format else
               [heading for heading in REQUIRED_COMPREHENSIVE_SECTIONS if heading not in headings])
    errors = [f"综合报告缺少章节：{heading}" for heading in missing]
    errors.extend(_reader_link_errors(body, source_urls))
    return {"ok": not errors, "errors": errors, "warnings": [], "stats": {"chars": len(body)}}


def build_journal(rows: Iterable[Mapping[str, Any]]) -> list[dict]:
    """Convert audit rows to a stable, JSONL-ready journal entry list."""
    journal: list[dict] = []
    for row in rows or ():
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {"raw": payload}
        journal.append({
            "seq": int(row.get("seq", 0) or 0),
            "event_id": str(row.get("event_id", "") or ""),
            "run_id": str(row.get("run_id", "") or ""),
            "opportunity_id": row.get("opportunity_id"),
            "task_id": row.get("task_id"),
            "stage": str(row.get("stage", "") or ""),
            "event_type": str(row.get("event_type", "") or ""),
            "created_at": str(row.get("created_at", "") or ""),
            "payload": payload if isinstance(payload, (dict, list)) else {},
        })
    return journal


def journal_jsonl(journal: Sequence[Mapping[str, Any]]) -> str:
    return "\n".join(json.dumps(dict(entry), ensure_ascii=False, sort_keys=True)
                     for entry in journal) + ("\n" if journal else "")


__all__ = [
    "CLAIM_ID_RE",
    "REQUIRED_REPORT_SECTIONS",
    "REQUIRED_SUMMARY_SECTIONS",
    "build_journal",
    "check_original_evidence",
    "evidence_date_is_traceable",
    "inventory_observed_date",
    "journal_jsonl",
    "reader_source_target",
    "validate_comprehensive_text",
    "validate_report_text",
    "validate_summary_text",
]
