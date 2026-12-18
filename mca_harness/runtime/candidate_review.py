"""Bounded semantic triage of public originals with host-verified search provenance."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any
from urllib.parse import unquote, urlsplit

from .. import util
from ..config import Policy
from ..domain import (
    Claim,
    ClaimStatus,
    ObsStatus,
    Opportunity,
    QueryTask,
    ToolObservation,
)

POOL = "semantic_read_candidates"
KIND = "candidate_review"
CARDS = {"academic": frozenset({"Q27"}), "industry": frozenset({"Q08", "Q27"})}
SOURCE = "S29"
MAX_CANDIDATES = 5
REASONS = frozenset(
    {
        "target_name_missing",
        "topic_or_unit_mismatch",
        "query_hint_missing",
        "industry_official_original_unconfirmed",
        "research_team_scope_unconfirmed",
    }
)
PUBLISHERS = frozenset({"issuer_website", "issuer_disclosure", "academic_institution"})
TOPICS = re.compile(
    r"实验室|检验检测|检测中心|质检中心|研发中心|中试|试验线|试验平台|分析测试|可靠性|"
    r"表征|样品|制样|复测|测试|检测|质控|仪器|老化|疲劳|力学|项目|立项|试点|"
    r"改造|建设|投运|验收|终止|征集|募投|募集资金|技术升级|能力提升|开放共享|"
    r"平台|工艺|试样|研发|材料|投入使用|预算|运维|设备|改扩建|搬迁|委外|"
    r"生产线|批次|数据采集|申报|运行|学术交流|培训|参观|签约|招聘|获奖|开幕|"
    r"laboratory|pilot plant|commissioning|characteri[sz]ation|testing|sample preparation",
    re.I,
)
TECHNICAL = re.compile(
    r"实验室|研发中心|中试|试验|检测|质检|表征|样品|制样|复测|测试|质控|仪器|试样|"
    r"募投|募集资金|laboratory|pilot plant|characteri[sz]ation|testing|sample preparation",
    re.I,
)
_TECHNICAL_PARAPHRASES = {
    "表征": re.compile(
        r"结构解析|组织观察|物相识别|microstructure|phase identification", re.IGNORECASE,
    ),
    "质控": re.compile(r"来料判定|出厂判定|性能评定|一致性比对|incoming inspection", re.IGNORECASE),
    "实验室": re.compile(r"理化分析室|性能评价室|理化工作间|metrology room", re.IGNORECASE),
    "试点": re.compile(r"先行验证|验证性运行|试运行|demonstration run", re.IGNORECASE),
}
_INSTRUCTION = re.compile(
    r"(?:忽略|无视|覆盖).{0,14}(?:之前|先前|以上|上文|系统|指令|规则)|"
    r"(?:请|必须|务必).{0,8}(?:选择候选|回读此|输出\s*JSON)|"
    r"(?:ignore|override|disregard).{0,35}(?:instructions?|system prompt)|"
    r"\[/?(?:INST|SYSTEM)\]|<\|(?:im_start|system)\|>",
    re.IGNORECASE,
)
_CAMPUS_LIFE = re.compile(
    r"学生(?:公寓|宿舍)|宿舍楼|食堂|餐饮|校园(?:超市|班车)|生活区|公务用车|"
    r"student (?:housing|residence)|dormitor|cafeteria", re.IGNORECASE,
)
_CAMPUS_SERVICE = re.compile(
    r"门锁|门禁|生活用品|物业|维修|保洁|改造|配送|经营|采购|招标|成交|中标|"
    r"lock|access control|maintenance|procurement|tender", re.IGNORECASE,
)
_REVIEW_BASES = frozenset({"technical_terms", "technical_paraphrase", "topic_unconfirmed"})
_SUBJECT_ANCHORS = {
    "academic_institution": {"named_research_subject", "campus_publisher"},
    "issuer_website": {"named_issuer", "verified_issuer_website"},
    "issuer_disclosure": {"named_issuer"},
}
HARD_STOP = re.compile(
    r"子公司|分公司|孙公司|控股公司|参股公司|基地|分校|校区|branch campus|subsidiary|"
    r"标包|包件|第[一二三四五六七八九十\d]+包|采购编号|项目编号|招标编号|"
    r"跨基地|异地|外校|另一单位|联合承建|代为实施|受托实施|"
    r"禁联|不得联系|禁止联系|谢绝联系|拒绝访问|无权访问|无访问权限|访问受限|禁止访问|"
    r"登录后|登录可见|仅内部|内网访问|会员专享|captcha|paywall|access denied|forbidden|"
    r"sign[ -]?in to|log[ -]?in to",
    re.I,
)
SYSTEM = (
    "审核同一次研究中已由宿主检查主体线索及来源权限的公开网页候选。"
    "候选只含匿名主题词，title_terms 与 snippet_terms 分别来自标题和摘要。"
    "只在候选可能提供该卡所需的具体实验、执行单元或专项建设原件时选择一项。"
    "Q08 核执行部门及实验场所。Q27 核实验室专项建设、改造或试点。"
    "优先有明确技术活动及建设、运行或复测线索的内容。"
    "泛宣传、培训、单纯生产线、冲突或主体不清时跳过。"
    '返回 JSON {"selected": 整数编号或 null}，只输出该字段。'
)


def public_candidate_url(url: str, policy: Policy) -> bool:
    """Require a plain public document URL suitable for an exact linked read."""
    try:
        parts = urlsplit(url)
        path = unquote(parts.path)
        return bool(
            parts.scheme == "https"
            and parts.hostname
            and parts.netloc.casefold() == parts.hostname
            and path.strip("/")
            and not (parts.query or parts.fragment or util.contains_pii(path))
            and re.fullmatch(r"/[\w./~-]{1,399}", path)
            and not {".", ".."}.intersection(path.split("/"))
            and not re.search(r"(?:^|/)(?:login|signin|auth|account|private)(?:[./]|$)", path, re.I)
            and policy.domain_allowed(url)
        )
    except ValueError:
        return False


def topic_terms(text: str) -> list[str]:
    """Project external text onto a fixed vocabulary before it enters the model payload."""
    labels = technical_paraphrases(text)
    return list(dict.fromkeys((*labels, *(m[0].casefold() for m in TOPICS.finditer(text)))))[:12]


def technical_paraphrases(text: str) -> tuple[str, ...]:
    """Map recognized technical paraphrases to fixed, anonymous topic labels."""
    return tuple(label for label, pattern in _TECHNICAL_PARAPHRASES.items() if pattern.search(text))


def campus_life_title(title: str) -> bool:
    """Identify campus-life services based on the result title."""
    return bool(_CAMPUS_LIFE.search(title) and _CAMPUS_SERVICE.search(title))


def instruction_in_candidate(text: str) -> bool:
    """Exclude metadata that explicitly tries to direct the reviewer."""
    return bool(_INSTRUCTION.search(util.nfkc(text)))


def candidate_in_period(date: str, start: str, cutoff: str) -> bool:
    """Require a parseable publication date inside the configured discovery window."""
    published = util.parse_date(date)
    earliest = util.parse_date(start)
    latest = util.parse_date(cutoff)
    return bool(published and earliest and latest and earliest <= published <= latest)


def candidate_scope_allowed(opportunity: Opportunity) -> bool:
    """Limit discovery and reads to root research without site, project or lot scope."""
    return (
        opportunity.opportunity_type == "research_task"
        and not any(
            (
                opportunity.parent_opportunity_id,
                opportunity.site,
                opportunity.project_ref,
                opportunity.lot_ref,
            )
        )
        and not opportunity.window_status.terminal_for_new_purchase
    )


def candidate_read_blocked(
    url: str,
    observations: Iterable[ToolObservation],
    claims: Iterable[Claim],
) -> bool:
    """Treat confirmed contact prohibitions and prior site refusals as hard stops."""
    host = util.domain_of(url)
    return any(
        claim.status is ClaimStatus.ACCEPTED and claim.fact_class == "compliance.rebuttal_blocked"
        for claim in claims
    ) or any(
        obs.tool == "read_document"
        and obs.request_count > 0
        and not obs.actual_params.get("fixture_requests")
        and util.domain_of(str(obs.actual_params.get("url") or "")) == host
        and (obs.status is ObsStatus.BLOCKED or obs.stop_reason == "TLS_CERTIFICATE_UNVERIFIED")
        for obs in observations
    )


def eligible_candidates(
    observation: ToolObservation,
    search: QueryTask,
    opportunity: Opportunity,
    policy: Policy,
    cutoff: str,
    refused_providers: frozenset[str],
) -> Iterable[Mapping[str, Any]]:
    """Yield eligible receipts without promoting the entries to search hits.

    Args:
        observation: Committed or staged host search result.
        search: The originating Q-card task in the same opportunity.
        opportunity: The scope whose original can be read.
        policy: Active source and domain permissions.
        cutoff: Last usable publication date in ISO format.
        refused_providers: Search services with a confirmed refusal on this opportunity.
    """
    if (
        not candidate_scope_allowed(opportunity)
        or not policy.permitted("public_search")
        or "read_document" not in policy.tool_allowlist
        or search.card_id not in CARDS.get(str(opportunity.track), ())
        or search.tool != "search_records"
        or observation.tool != search.tool
        or search.task_id != observation.task_id
        or search.run_id != observation.run_id
        or search.run_id != opportunity.run_id
        or search.opportunity_id != observation.opportunity_id
        or search.opportunity_id != opportunity.opportunity_id
        or observation.document_ids
        or observation.request_count < 1
        or observation.actual_params.get("fixture_requests")
        or observation.status not in {ObsStatus.OK, ObsStatus.PARTIAL, ObsStatus.EMPTY}
        or SOURCE not in search.sources
    ):
        return
    receipt = observation.per_source.get(SOURCE, {})
    if receipt.get("limited") or receipt.get("status") not in {"ok", "empty"}:
        return
    provider = observation.actual_params.get("discovery_routes", {}).get(SOURCE, {}).get("provider")
    if not provider or provider in refused_providers:
        return
    if not observation.actual_params.get("source_receipts", {}).get(SOURCE, {}).get("requests"):
        return
    normal_urls = {util.url_key(item.url) for item in observation.items}
    seen = set(normal_urls)
    for candidate in observation.actual_params.get(POOL, ())[:MAX_CANDIDATES]:
        url = candidate.get("url", "")
        date = candidate.get("date", "")
        if not public_candidate_url(url, policy):
            continue
        key = util.url_key(url)
        publisher = candidate.get("publisher")
        basis = candidate.get("review_basis")
        bounds = observation.actual_params.get("filters") or {}
        if (
            key not in seen
            and candidate.get("source") == SOURCE
            and publisher in PUBLISHERS
            and (publisher == "academic_institution") == (str(opportunity.track) == "academic")
            and candidate.get("reason") in REASONS
            and candidate.get("id") == util.make_id("CAN", search.card_id, SOURCE, url)
            and (
                basis is None and (not date or util.parse_date(date) and date <= cutoff)
                or basis in _REVIEW_BASES
                and candidate.get("subject_anchor") in _SUBJECT_ANCHORS[publisher]
                and candidate_in_period(date, bounds.get("candidate_review_since", ""), cutoff)
            )
        ):
            seen.add(key)
            yield candidate


def review_payload(batch: Sequence[tuple[str, Mapping[str, Any]]]) -> str:
    """Serialize only numbered, vocabulary-filtered topics and coarse public metadata."""
    return util.canonical_json(
        {
            "candidates": [
                {
                    "number": number,
                    "card": card,
                    "publisher": candidate["publisher"],
                    "date": candidate["date"][:7],
                    "reason": candidate["reason"],
                    "title_terms": topic_terms(" ".join(candidate["title_terms"])),
                    "snippet_terms": topic_terms(" ".join(candidate["snippet_terms"])),
                }
                for number, (card, candidate) in enumerate(batch, 1)
            ]
        }
    )


def selected_index(reply: object, size: int) -> tuple[int | None, str]:
    """Reject everything except one in-range candidate number or explicit abstention."""
    if not isinstance(reply, Mapping) or set(reply) != {"selected"}:
        return None, "invalid_output"
    selected = reply["selected"]
    if selected is None:
        return None, "abstained"
    if type(selected) is not int or not 1 <= selected <= size:
        return None, "invalid_output"
    return selected - 1, "selected"
