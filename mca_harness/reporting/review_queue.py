"""Publication helpers for the human review queue. No model or scoring inputs."""

from __future__ import annotations

import csv
import os
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import util
from ..domain import DocumentVersion, OpportunityScore, ToolObservation
from .information_types import LEVEL_LABELS, InformationProfile, ReviewLead
from .publish import CLAIM_ID_RE, PLACEHOLDER_RE, reader_source_target

_PRIVATE = re.compile(
    r"authorization|bearer\s|cookie|api[-_ ]?key|password|passwd|secret|token|signature|"
    r"sessionid|(?:^|[?&#;])(?:key|sig|auth|session|code|jwt)=|sk-[\w-]{6,}|"
    r"密钥|口令|密码|身份证|(?<!\d)1[3-9]\d[- ]?\d{4}[- ]?\d{4}(?!\d)|[a-f0-9]{64}|"
    r"traceback|exception|[a-z]+error\b|\berror\s*[:：]|stack trace|raw[_ ]?(?:response|error)|"
    r"\bhttp(?:/\d\.\d)?\s*[45]\d\d|报错|错误信息|(?<![a-z])[a-z]:[\\/]|"
    r"(?:^|\s)/(?:users|home|tmp|var)/",
    re.IGNORECASE,
)
_UNPUBLISHABLE = re.compile(
    r"config_digest|\bpending\b|(?<![a-z0-9])(?:QT|ED|OBS|TO|O-ACA|O-IND)-|REF_\d+|"
    r"原文摘录|回查记录\s*\x60|本批名单共|本轮研究只完成了部分工作|\(原文见|先看结论|"
    r"忽略.{0,12}(?:指令|要求|规则)|ignore.{0,24}instructions|"
    r"(?:https?|ftp|file|data|javascript|mailto):|www\.|<[/!?a-z]|\]\s*\(|#{2,}|"
    r"(?:^|\s)(?:system|assistant|developer|user)\s*:",
    re.IGNORECASE,
)
# A material label may join two components with @. A handle has no left
# component, and a mailbox may still have a domain even after PII masking.
_CONTACT = re.compile(
    r"(?<![a-zA-Z0-9])@|@(?![a-zA-Z0-9])|@[a-zA-Z0-9-]+\.[a-zA-Z0-9-]+|"
    r"(?:邮箱|邮件|联系|账号|帐号|微信|微博|社交|e-?mail|contact|twitter|weibo|wechat)"
    r"[^。；;]{0,48}@",
    re.IGNORECASE,
)


def review_text(value: str, limit: int = 500) -> str:
    """Withhold unsafe fields in full before clipping a human-readable passage."""
    if not isinstance(value, str) or not value:
        return ""
    text = util.public_event_text(value, len(value) + 1)
    normalized = util.norm_text(text)
    if (
        _PRIVATE.search(value)
        or _PRIVATE.search(normalized)
        or util.contains_pii(value)
        or _CONTACT.search(normalized)
        or _UNPUBLISHABLE.search(text)
        or _UNPUBLISHABLE.search(normalized)
        or PLACEHOLDER_RE.search(normalized)
        or CLAIM_ID_RE.search(normalized)
    ):
        return "内容已隐藏"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def review_id(value: str) -> str:
    """Allow ledger keys in the spreadsheet only, without free-form values."""
    if value and re.fullmatch(r"[a-zA-Z0-9][\w.-]{0,149}", value) and not _PRIVATE.search(value):
        return value
    return ""


def _public_target(url: str) -> str:
    """Apply additional privacy checks to an already matched publication URL."""
    if not url or not url.isprintable():
        return ""
    target = reader_source_target(url)
    if not target or len(target) > 2048:
        return ""
    decoded = unquote(unquote(url))
    if (
        _PRIVATE.search(decoded)
        or util.contains_pii(decoded)
        or re.search(r"[\\<>@\x00-\x1f\x7f]", decoded)
        or re.search(r"&(?:#\d+|#x[\da-f]+|[a-z]+);", url, re.IGNORECASE)
        or CLAIM_ID_RE.search(target)
        or PLACEHOLDER_RE.search(target)
    ):
        return ""
    host = urlsplit(target).netloc
    if not re.fullmatch(r"(?:[\w-]+\.)+[a-zA-Z][\w-]*(?::(?:80|443))?", host):
        return ""
    return target


class ReviewSources:
    """Resolve only links present in the frozen documents or search results."""

    def __init__(
        self, documents: Iterable[DocumentVersion], observations: Iterable[ToolObservation]
    ) -> None:
        self.documents = {doc.document_id: doc.url for doc in documents}
        self.urls = set(self.documents.values())
        self.hits: dict[tuple[str, str], set[str]] = defaultdict(set)
        for obs in observations:
            for item in obs.items:
                if url := getattr(item, "url", ""):
                    self.hits[obs.opportunity_id, obs.observation_id].add(url)
                    self.hits[obs.opportunity_id, ""].add(url)

    def document_target(self, document_id: str) -> str:
        """Resolve a frozen document by identifier, with the review privacy checks."""
        return _public_target(self.documents.get(document_id, ""))

    def target(self, key: str, lead: ReviewLead) -> str:
        """Return an encoded public destination or an empty string for plain text."""
        url = lead.url
        if lead.document_id:
            known = self.documents.get(lead.document_id)
            if not known or (url and url != known):
                return ""
            url = known
        elif (lead.observation_id or url not in self.urls) and url not in self.hits.get(
            (key, lead.observation_id), ()
        ):
            return ""
        return _public_target(url)


def level_label(level: int, *, short: bool = False) -> str:
    """Format the information scale independently of business anchors."""
    if type(level) is not int or not 0 <= level < len(LEVEL_LABELS):
        return "等级待核"
    return f"L{level}" if short else f"L{level} {LEVEL_LABELS[level]}"


def scoring_status(lead: ReviewLead, score: OpportunityScore | None) -> str:
    """Only a claim cited by a frozen anchor of this dimension can count."""
    if not lead.separate and score and lead.claim_id:
        axis = score.dimensions.get(lead.dimension.value)
        if (
            axis
            and axis.dimension == lead.dimension
            and type(axis.anchor) is int
            and 0 <= axis.anchor <= 5
            and lead.claim_id in axis.claim_ids
        ):
            return "冻结评分已引用"
    return "未计分"


def highlights(
    profile: InformationProfile, score: OpportunityScore | None, sources: ReviewSources
) -> list[ReviewLead]:
    """Choose one review item per dimension and scope, preserving ties in input order.

    Args:
        profile: Frozen information levels and review leads for one opportunity.
        score: The corresponding frozen score, when available.
        sources: Publication links from the same batch.

    Returns:
        Unscored and traceable passages first, followed by separate opportunities.
    """

    def priority(lead: ReviewLead) -> tuple[bool, bool, bool, bool, int]:
        return (
            lead.separate,
            profile.estimate_for(lead) is None,
            scoring_status(lead, score) != "未计分",
            not sources.target(profile.opportunity_id, lead),
            -lead.level,
        )

    selected = {}
    for lead in sorted(profile.leads, key=priority):
        selected.setdefault((lead.separate, lead.dimension), lead)
    return list(selected.values())


# --------------------------------------------------------------------------- #
# rejected candidate CSV export (merged from reporting/rejections.py)
# --------------------------------------------------------------------------- #
REJECTED_CSV_NAME = "rejected_candidates.csv"
REJECTED_CSV_HEADER = ("task_id", "source_id", "title", "url", "reason")


def _cell_text(value: Any) -> str:
    return "" if value is None else str(value)


def collect_rejected(store: Any, run_id: str) -> list[dict]:
    """Collect deduplicated relevance-rejected candidate rows ordered by time and task."""
    observations = list(store.list_observations(run_id))
    observations.sort(key=lambda observation: (
        _cell_text(getattr(observation, "created_at", "")),
        _cell_text(getattr(observation, "task_id", "")),
    ))
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for observation in observations:
        params = getattr(observation, "actual_params", None)
        if not isinstance(params, Mapping):
            continue
        rejected = params.get("relevance_rejected") or ()
        if not isinstance(rejected, (list, tuple)):
            continue
        for record in rejected:
            if not isinstance(record, Mapping):
                continue
            url = _cell_text(record.get("url"))
            reason = _cell_text(record.get("reason"))
            key = (url, reason)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "task_id": _cell_text(getattr(observation, "task_id", "")),
                "source_id": _cell_text(record.get("source_id")),
                "title": _cell_text(record.get("title")),
                "url": url,
                "reason": reason,
            })
    return rows


def write_rejected_candidates(store: Any, run_id: str,
                              reports_dir: str | Path) -> Path | None:
    """Write UTF-8 BOM CSV atomically; skip creating a file when there are no rows."""
    rows = collect_rejected(store, run_id)
    if not rows:
        return None
    directory = Path(reports_dir)
    util.ensure_dir(directory)
    target = directory / REJECTED_CSV_NAME
    tmp_path = target.with_name(target.name + ".tmp")
    try:
        with open(tmp_path, "w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(REJECTED_CSV_HEADER))
            writer.writeheader()
            writer.writerows(rows)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target
