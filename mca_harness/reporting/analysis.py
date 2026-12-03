"""Objective analysis report: machine-readable conclusions, evidence and limits.

This module is the *analytical* companion of :mod:`mca_harness.reporting.report`.
The eight-section report renders the frozen ledger for humans; this module turns
the very same frozen view into a small, deterministic, JSON-serialisable record
that a caller (``app.generate_reports``) can validate before publishing:

* :func:`build_analysis` — pure function of the frozen view handed in by the
  runner.  It never reads the clock, the network or the ledger; ``generated_at``
  is supplied by the caller.  Every conclusion is derived only from **accepted**
  claims and frozen scores.  An opportunity without a formal total is rendered
  as “证据不足，未形成正式分” and never receives a fabricated or negative
  business judgement.
* :func:`validate_analysis` — the pre-publish gate.  It checks that every
  evidence id resolves to an accepted claim, that a ``supported`` conclusion
  really has evidence, that non-supported statuses are used correctly, that the
  score bindings / ``evidence_digest`` still agree with the claims view (only
  when the claims can actually be found — a filtered view must not create false
  positives), and that counts and keys are complete.
* :func:`render_analysis_markdown` — renders the analysis record as a human
  readable “客观分析摘要”.  It only formats; it performs no business
  computation.

Design notes / deliberate choices
---------------------------------
* The view normalisation helpers (``_as_items`` / ``_claim_map`` / ``_doc_map`` /
  ``_score_map`` / ``_entity_map``) and the Markdown table/number formatting are
  imported from :mod:`mca_harness.reporting.report` so the two renderers cannot
  drift apart.  They are still pure functions of their inputs.
* No import of :mod:`mca_harness.app` (the analysis layer must stay callable
  from tests and from the reporting layer without pulling in the application).
* The score's ``evidence_digest`` is rebuilt with the *same* implementation used
  by :mod:`mca_harness.decision.scoring` (``_evidence_digest``); the comparison
  is best effort: when the bound claims are not present in the supplied claims
  view, or the digest is not a content hash at all, validation only warns
  (“查不到不误报”).  A genuine content-hash mismatch with fully resolved claims
  is a blocking error.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..decision.scoring import _evidence_digest as _score_evidence_digest
from ..domain import DIMENSIONS, ClaimStatus, Dimension, Track
from .report import (
    _as_items,
    _claim_map,
    _doc_map,
    _entity_map,
    _fmt_num,
    _md,
    _plain_text,
    _score_dimensions,
    _score_map,
    _table,
    _threshold,
    _track_title,
)

__all__ = [
    "ANALYSIS_VERSION",
    "build_analysis",
    "render_analysis_markdown",
    "validate_analysis",
]

#: Version of the machine-readable analysis schema.
ANALYSIS_VERSION = "1"

#: The configured empty marker (``config/report_map.v1.json`` uses the same one).
_MARKER = "无／不适用"

#: Mandatory wording for every conclusion that has no formal total.
_INSUFFICIENT_TEXT = "证据不足，未形成正式分"

_TRACK_ORDER: dict[str, int] = {"academic": 0, "industry": 1}
_TIER_ORDER: dict[str, int] = {"priority": 0, "verify": 1, "excluded": 2}
_STATUS_ORDER: dict[str, int] = {
    "supported": 0,
    "no_formal_score": 1,
    "insufficient_evidence": 2,
}
_STATUSES: tuple[str, ...] = tuple(_STATUS_ORDER)
_STATUS_CN: dict[str, str] = {
    "supported": "有正式分结论",
    "no_formal_score": "未形成正式分",
    "insufficient_evidence": "证据不足",
}
_TIER_CN: dict[str, str] = {
    "priority": "优先名单",
    "verify": "待验证名单",
    "excluded": "排除/不建议名单",
}
_CONFIDENCE_CN: dict[str, str] = {"high": "高", "medium": "中", "low": "低"}
_TRACK_CN: dict[str, str] = {"academic": "学术", "industry": "产业"}
_TRACK_TITLE_FALLBACK: dict[str, str] = {
    "academic": "学术客户",
    "industry": "产业客户",
}

#: Required record keys (used by the validator as a completeness contract).
_TOP_LEVEL_KEYS: tuple[str, ...] = (
    "meta",
    "conclusions",
    "opportunities",
    "evidence",
    "gaps",
)
_META_KEYS: tuple[str, ...] = (
    "run_id",
    "cutoff_date",
    "generated_at",
    "config_digest",
    "device_table_version",
    "tracks",
    "counts",
)
_COUNT_KEYS: tuple[str, ...] = (
    "entities",
    "opportunities",
    "documents",
    "claims",
    "accepted_claims",
    "scores",
    "gaps",
    "conflicts",
)
_CONCLUSION_KEYS: tuple[str, ...] = (
    "conclusion_id",
    "track",
    "opportunity_id",
    "entity_id",
    "text",
    "status",
    "evidence_ids",
    "confidence",
    "tier",
    "coverage",
    "gaps",
)
_OPPORTUNITY_KEYS: tuple[str, ...] = (
    "opportunity_id",
    "entity",
    "unit",
    "track",
    "tier",
    "s",
    "l",
    "u",
    "coverage",
    "confidence",
    "complete",
    "evidence_ids",
)
_EVIDENCE_KEYS: tuple[str, ...] = (
    "claim_id",
    "opportunity_id",
    "judgment_key",
    "dimension",
    "fact",
    "quote",
    "locator",
    "document_id",
    "source_id",
    "status",
    "confidence",
    "fact_class",
)
_GAP_KEYS: tuple[str, ...] = (
    "reason_code",
    "priority",
    "dimension",
    "description",
    "suggested_cards",
)

#: Stable, auditable limitations.  Two of them are contractual requirements of
#: the objective analysis report: (a) no formal score is always phrased as
#: “证据不足”, never as a business judgement; (b) device / interface / business
#: effect items without a documented basis are “待核/不可评”.
_BASE_LIMITATIONS: tuple[str, ...] = (
    "本摘要只读取调用方传入的冻结视图（对象、机会、证据、评分、缺口、冲突），"
    "不访问网络、不读取系统时钟；生成时间取自 generated_at 参数。",
    "未形成正式总分的对象一律按“证据不足”表述：只列已接纳证据、区间与缺口，"
    "不编造结论，也不作负面业务判断。",
    "结论只基于已接纳 claim 与冻结评分；文档摘要、模型推断与说明文字不视为已核事实，"
    "结论引用的 evidence_ids 必须能在已接纳证据中找到。",
    "公司设备表、仪器接口文档、双方联合验证记录等无依据项，一律标“待核/不可评”；"
    "不得由品牌名、标准名或演示材料补推集成能力。",
    "业务效果（周转时长、返测率、人工分钟、节省金额、7×24 运行等）缺少试点基线，"
    "本批不可评，不得估作承诺值或结论。",
    "未抽中、未评分或仅部分维度有证据的对象不进入正式结论；其计数仍保留在 meta.counts，"
    "结论状态标记为证据不足或无正式分。",
    "未解决冲突、窗口未核、资格未决与设备表缺口只作为待补证事项，不转写为已核事实，"
    "也不据此给出负面业务判断。",
)


# --------------------------------------------------------------------------- #
# small tolerant accessors (domain records or plain mappings)
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _enum_str(value: Any) -> str:
    """Return the stable string value of an enum / scalar (``""`` for None)."""
    if value is None:
        return ""
    inner = getattr(value, "value", None)
    if inner is not None:
        return str(inner)
    return str(value)


def _text(value: Any, *, default: str = _MARKER) -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _raw_text(value: Any) -> str:
    return "" if value is None else str(value)


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _listify(value: Any) -> list[Any]:
    """Tolerant list conversion; a bare string is a one-element list."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        return [value[key] for key in sorted(value, key=str)]
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _str_list(value: Any) -> list[str]:
    """A list of non-empty strings in the given order (no de-duplication)."""
    out: list[str] = []
    for item in _listify(value):
        text = _enum_str(item)
        if text:
            out.append(text)
    return out


def _distinct(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(item for item in items if item))


def _is_accepted(claim: Any) -> bool:
    return _enum_str(_attr(claim, "status", "")) == ClaimStatus.ACCEPTED.value


def _claim_id(claim: Any) -> str:
    return _raw_text(_attr(claim, "claim_id", ""))


def _claim_opportunity(claim: Any) -> str:
    return _raw_text(_attr(claim, "opportunity_id", ""))


def _claim_dimension(claim: Any) -> str:
    return _enum_str(_attr(claim, "dimension", ""))


def _claim_status(claim: Any) -> str:
    return _enum_str(_attr(claim, "status", ""))


def _claim_confidence(claim: Any) -> str:
    return _enum_str(_attr(claim, "confidence", ""))


def _track_of(obj: Any) -> str:
    return _enum_str(_attr(obj, "track", ""))


def _track_rank(track: str) -> int:
    return _TRACK_ORDER.get(track, len(_TRACK_ORDER))


def _tier_value(score: Any) -> str:
    return _enum_str(_attr(score, "tier", None))


def _confidence_value(score: Any) -> str:
    return _enum_str(_attr(score, "confidence", None))


def _dimension_cn(value: Any) -> str:
    text = _enum_str(value)
    if not text:
        return _MARKER
    try:
        return Dimension(text).value_cn
    except ValueError:  # pragma: no cover - closed enum
        return text


def _track_label(meta: Mapping[str, Any], track: str) -> str:
    titles = meta.get("track_titles")
    title = ""
    if isinstance(titles, Mapping):
        title = _raw_text(titles.get(track))
    if not title:
        title = _TRACK_TITLE_FALLBACK.get(track)
    if not title:
        try:
            title = Track(track).value_cn
        except ValueError:  # pragma: no cover - unknown future track
            title = track
    return f"{title}（{track}）" if track else f"{title}（未标注路径）"


def _safe_track_title(config: Any, track: str) -> str:
    try:
        return str(_track_title(config, track))
    except Exception:  # pragma: no cover - display-only fallback
        return _TRACK_TITLE_FALLBACK.get(track, track)


# --------------------------------------------------------------------------- #
# record builders
# --------------------------------------------------------------------------- #
def _claim_record(claim: Any) -> dict[str, Any]:
    """One machine-readable evidence record (only for accepted claims)."""
    return {
        "claim_id": _claim_id(claim),
        "opportunity_id": _claim_opportunity(claim),
        "judgment_key": _raw_text(_attr(claim, "judgment_key", "")),
        "dimension": _claim_dimension(claim),
        "fact": _raw_text(_attr(claim, "fact", "")),
        "quote": _raw_text(_attr(claim, "quote", "")),
        "locator": _raw_text(_attr(claim, "locator", "")),
        **({"additional_citations": [
            {"quote": excerpt.quote, "locator": excerpt.locator} for excerpt in additional
        ]} if (additional := _attr(claim, "additional_citations", ())) else {}),
        "document_id": _raw_text(_attr(claim, "document_id", "")),
        "source_id": _raw_text(_attr(claim, "source_id", "")),
        "status": _claim_status(claim),
        "confidence": _claim_confidence(claim),
        "fact_class": _raw_text(_attr(claim, "fact_class", "")),
    }


def _bound_accepted_claim_ids(score: Any, opportunity_id: str,
                              claim_map: Mapping[str, Any]) -> list[str]:
    """Accepted claims bound by the score dimensions and belonging to the unit.

    Only claims that a) are bound to a dimension anchor, b) resolve in the frozen
    claims view, c) are accepted and d) belong to ``opportunity_id`` (an empty
    opportunity id is tolerated for synthetic callers) may support a conclusion.
    """
    if score is None:
        return []
    found: list[str] = []
    for dim_score in _score_dimensions(score).values():
        for raw in _listify(_attr(dim_score, "claim_ids", ()) or ()):
            claim_id = _enum_str(raw)
            if not claim_id:
                continue
            claim = claim_map.get(claim_id)
            if claim is None or not _is_accepted(claim):
                continue
            claim_opp = _claim_opportunity(claim)
            if claim_opp and claim_opp != opportunity_id:
                continue
            found.append(claim_id)
    return sorted(set(found))


def _missing_dimensions(score: Any) -> list[str]:
    dimensions = _score_dimensions(score) if score is not None else {}
    missing: list[str] = []
    for dimension in DIMENSIONS:
        dim_score = dimensions.get(dimension.value)
        anchor = _attr(dim_score, "anchor", None) if dim_score is not None else None
        if anchor is None:
            missing.append(dimension.value_cn)
    return missing


def _gaps_for_opportunity(gap_items: Sequence[Any], opportunity_id: str) -> list[Any]:
    return [
        gap for gap in gap_items
        if _raw_text(_attr(gap, "opportunity_id", "")) == opportunity_id
    ]


def _sorted_gaps(gap_items: Sequence[Any]) -> list[Any]:
    return sorted(
        gap_items,
        key=lambda gap: (
            -(_num(_attr(gap, "priority", 0.0)) or 0.0),
            _raw_text(_attr(gap, "opportunity_id", "")),
            _raw_text(_attr(gap, "gap_id", "")),
            _raw_text(_attr(gap, "reason_code", "")),
        ),
    )


def _gap_reason_codes(gap_items: Sequence[Any], opportunity_id: str) -> list[str]:
    ordered = _sorted_gaps(_gaps_for_opportunity(gap_items, opportunity_id))
    decoded = [_raw_text(_attr(gap, "reason_code", "")) for gap in ordered]
    return _distinct(decoded)


def _evidence_digest_of(claims: Sequence[Any]) -> str:
    """Recompute the frozen per-opportunity evidence digest (same algorithm)."""
    return _score_evidence_digest(list(claims))


def _looks_content_hash(value: str) -> bool:
    if len(value) != 64:
        return False
    return all(char in "0123456789abcdefABCDEF" for char in value)


# --------------------------------------------------------------------------- #
# build_analysis
# --------------------------------------------------------------------------- #
def _run_tracks(run: Any) -> list[str]:
    out: list[str] = []
    for value in _listify(_attr(run, "tracks", ()) or ()):
        track = _enum_str(value)
        if track and track not in out:
            out.append(track)
    return out


def _resolve_tracks(run: Any, entity_items: Sequence[Any], opp_items: Sequence[Any],
                    score_map: Mapping[str, Any]) -> list[str]:
    tracks = _run_tracks(run)
    if tracks:
        return tracks
    derived: set[str] = set()
    for item in entity_items:
        track = _track_of(item)
        if track:
            derived.add(track)
    for item in opp_items:
        track = _track_of(item)
        if track:
            derived.add(track)
    for score in score_map.values():
        track = _track_of(score)
        if track:
            derived.add(track)
    return sorted(derived, key=lambda track: (_track_rank(track), track))


def _device_table_version(run: Any, config: Any) -> str | None:
    value = _attr(run, "device_table_version", None)
    if value in (None, ""):
        table = _attr(config, "device_table", None)
        value = _attr(table, "version", None) if table is not None else None
    text = _raw_text(value).strip()
    return text or None


def _config_digest(run: Any, config: Any) -> str:
    value = _raw_text(_attr(run, "config_digest", "")).strip()
    if value:
        return value
    return _raw_text(_attr(config, "digest", "")).strip()


def _limitations(receipt: Any, device_table_version: str | None,
                 conflict_count: int) -> list[str]:
    limitations = list(_BASE_LIMITATIONS)
    if device_table_version is None:
        limitations.append(
            "本批未提供公司设备表版本：集成 4/5 分与设备行/接口映射不可评，相关项一律待核。")
    if conflict_count:
        limitations.append(
            f"本批有 {conflict_count} 条未解决冲突：相关判断只按待核处理，"
            "不转写为已核结论或负面业务判断。")
    if isinstance(receipt, Mapping) and receipt.get("closure_ok") is False:
        limitations.append(
            "本批回执闭合未通过：受理计数需复核，未闭合行不进入对象、证据与结论。")
    return limitations


def _make_conclusion(*, run_id: str, opportunity_id: str, entity_id: str, track: str,
                     score: Any, evidence_ids: Sequence[str], gap_codes: Sequence[str],
                     entity_name: str, index: int) -> dict[str, Any]:
    """Build one conclusion strictly from accepted evidence + frozen score."""
    ids = sorted(set(_str_list(evidence_ids)))
    tier = _tier_value(score) if score is not None else ""
    confidence = _confidence_value(score) if score is not None else ""
    coverage = _num(_attr(score, "coverage", None)) if score is not None else None

    if score is None:
        status = "insufficient_evidence"
        total = len(ids)
        text = (
            f"{_INSUFFICIENT_TEXT}：本机会尚无冻结评分记录（已接纳证据 {total} 条），"
            "不产出结论、不赋名次，也不作负面业务判断。"
        )
    elif _attr(score, "s", None) is not None and ids:
        status = "supported"
        total_text = _fmt_num(_attr(score, "s", None), default=_MARKER)
        tier_text = _TIER_CN.get(tier, tier or _MARKER)
        confidence_text = _CONFIDENCE_CN.get(confidence, confidence or _MARKER)
        coverage_text = _fmt_num(coverage, default=_MARKER)
        text = (
            f"已形成正式总分 S={total_text}（档位：{tier_text}；机会置信：{confidence_text}；"
            f"覆盖率：{coverage_text}）：结论仅基于冻结评分与 {len(ids)} 条已接纳证据，"
            "不作超出证据的业务判断。"
        )
    elif _attr(score, "s", None) is not None:
        # A frozen score claims a formal total but none of its bound claims can be
        # resolved to accepted evidence: never turn that into a "supported"
        # conclusion (the validator reports the underlying inconsistency).
        status = "insufficient_evidence"
        text = (
            f"{_INSUFFICIENT_TEXT}：评分记录缺少可解析的已接纳证据绑定，"
            "不将评分转写为结论；待补证复核后再评。"
        )
    else:
        status = "no_formal_score"
        missing = _missing_dimensions(score)
        missing_text = ("缺维度：" + "、".join(missing)) if missing else "评分不完整（缺维度待核）"
        coverage_text = _fmt_num(coverage, default=_MARKER)
        low = _fmt_num(_attr(score, "l", None), default=_MARKER)
        high = _fmt_num(_attr(score, "u", None), default=_MARKER)
        text = (
            f"{_INSUFFICIENT_TEXT}：本机会{missing_text}（覆盖率 {coverage_text}；"
            f"区间 L={low}–U={high}），不赋名次、不作负面业务判断，待补证后再评。"
        )

    conclusion_id = f"CN-{opportunity_id}" if opportunity_id else util.make_id(
        "CN", run_id, track, index)
    return {
        "conclusion_id": conclusion_id,
        "track": track,
        "opportunity_id": opportunity_id,
        "entity_id": entity_id,
        "entity": entity_name,
        "text": text,
        "status": status,
        "evidence_ids": ids,
        "confidence": confidence or None,
        "tier": tier or None,
        "coverage": coverage,
        "gaps": sorted(set(_str_list(gap_codes))),
    }


def _build_opportunities(*, score_map: Mapping[str, Any], opp_map: Mapping[str, Any],
                         entity_map: Mapping[str, Any],
                         claim_map: Mapping[str, Any]) -> list[dict[str, Any]]:
    entries: list[tuple[tuple, dict[str, Any]]] = []
    for opportunity_id in sorted(score_map):
        score = score_map[opportunity_id]
        opportunity = opp_map.get(opportunity_id)
        entity_id = _raw_text(_attr(opportunity, "entity_id", "")) if opportunity is not None else ""
        entity = entity_map.get(entity_id) if entity_id else None
        track = _track_of(score)
        if not track and opportunity is not None:
            track = _track_of(opportunity)
        tier = _tier_value(score)
        record = {
            "opportunity_id": opportunity_id,
            "entity_id": entity_id or None,
            "entity": ((_raw_text(_attr(entity, "canonical_name", "")) or None)
                       if entity is not None else None),
            "unit": ((_raw_text(_attr(opportunity, "execution_unit", "")) or None)
                     if opportunity is not None else None),
            "track": track,
            "tier": tier or None,
            "s": _num(_attr(score, "s", None)),
            "l": _num(_attr(score, "l", None)),
            "u": _num(_attr(score, "u", None)),
            "coverage": _num(_attr(score, "coverage", None)),
            "confidence": _confidence_value(score) or None,
            "complete": bool(_attr(score, "complete", False)),
            "evidence_ids": _bound_accepted_claim_ids(score, opportunity_id, claim_map),
        }
        sort_key = (
            _track_rank(track),
            _TIER_ORDER.get(tier, len(_TIER_ORDER)),
            _num(_attr(score, "rank", None)) if _attr(score, "rank", None) is not None else 10 ** 9,
            opportunity_id,
        )
        entries.append((sort_key, record))
    entries.sort(key=lambda item: item[0])
    return [record for _key, record in entries]


def build_analysis(*, run: Any, receipt: Any, entities: Any, opportunities: Any,
                   claims: Any, documents: Any, scores: Any, gaps: Any, conflicts: Any,
                   config: Any, generated_at: str) -> dict[str, Any]:
    """Build the deterministic, JSON-serialisable objective analysis record.

    The function is a pure function of the frozen view: no file/network access and
    no wall-clock read.  ``generated_at`` must be supplied by the caller.
    """
    entity_items = _as_items(entities)
    opp_items = _as_items(opportunities)
    claim_items = _as_items(claims)
    document_items = _as_items(documents)
    gap_items = _as_items(gaps)
    conflict_items = _as_items(conflicts)
    score_map = _score_map(scores)
    claim_map = _claim_map(claim_items)
    entity_map = _entity_map(entity_items)
    opp_map = {
        _raw_text(_attr(item, "opportunity_id", "")): item
        for item in opp_items
        if _raw_text(_attr(item, "opportunity_id", ""))
    }
    accepted_claims = [claim for claim in claim_items if _is_accepted(claim)]
    accepted_by_opp: dict[str, list[Any]] = {}
    for claim in accepted_claims:
        accepted_by_opp.setdefault(_claim_opportunity(claim), []).append(claim)

    tracks = _resolve_tracks(run, entity_items, opp_items, score_map)
    device_version = _device_table_version(run, config)
    limitations = _limitations(receipt, device_version, len(conflict_items))

    counts = {
        "entities": len(entity_items),
        "opportunities": len(opp_items),
        "documents": len(document_items),
        "claims": len(claim_items),
        "accepted_claims": len(accepted_claims),
        "scores": len(score_map),
        "gaps": len(gap_items),
        "conflicts": len(conflict_items),
    }
    closure = receipt.get("closure_ok") if isinstance(receipt, Mapping) else None
    meta = {
        "analysis_version": ANALYSIS_VERSION,
        "run_id": _raw_text(_attr(run, "run_id", "")),
        "cutoff_date": _raw_text(_attr(run, "cutoff_date", "")),
        "generated_at": _raw_text(generated_at),
        "config_digest": _config_digest(run, config),
        "device_table_version": device_version,
        "tracks": tracks,
        "track_titles": {track: _safe_track_title(config, track) for track in tracks},
        "receipt_closure_ok": closure if isinstance(closure, bool) else None,
        "counts": counts,
        "limitations": limitations,
    }

    evidence = [
        _claim_record(claim)
        for claim in sorted(
            accepted_claims,
            key=lambda claim: (_claim_opportunity(claim), _claim_id(claim)),
        )
    ]

    opportunity_records = _build_opportunities(
        score_map=score_map, opp_map=opp_map, entity_map=entity_map,
        claim_map=claim_map)

    source_gaps = _sorted_gaps(gap_items)
    gap_records: list[dict[str, Any]] = []
    for gap in source_gaps:
        gap_records.append({
            "gap_id": _raw_text(_attr(gap, "gap_id", "")),
            "opportunity_id": _raw_text(_attr(gap, "opportunity_id", "")),
            "reason_code": _raw_text(_attr(gap, "reason_code", "")),
            "priority": _num(_attr(gap, "priority", 0.0)) or 0.0,
            "dimension": _enum_str(_attr(gap, "dimension", None)) or None,
            "description": _raw_text(_attr(gap, "description", "")),
            "suggested_cards": _str_list(_attr(gap, "suggested_cards", ())),
        })

    # one conclusion per frozen score + one “insufficient evidence” conclusion for
    # every opportunity that never received a score (never dropped silently).
    conclusions: list[dict[str, Any]] = []
    universe = sorted(set(opp_map) | set(score_map))
    for index, opportunity_id in enumerate(universe, start=1):
        score = score_map.get(opportunity_id)
        opportunity = opp_map.get(opportunity_id)
        accepted_for_opp = sorted(
            accepted_by_opp.get(opportunity_id, []),
            key=lambda claim: _claim_id(claim),
        )
        if score is not None:
            bound_ids = _bound_accepted_claim_ids(score, opportunity_id, claim_map)
            evidence_ids = bound_ids
            if not bound_ids and _attr(score, "s", None) is None and accepted_for_opp:
                # partial scoring with no anchored dimension: still list the
                # accepted evidence the analyst may use for the follow-up review.
                evidence_ids = [_claim_id(claim) for claim in accepted_for_opp]
        else:
            evidence_ids = [_claim_id(claim) for claim in accepted_for_opp]
        entity_id = ""
        if opportunity is not None:
            entity_id = _raw_text(_attr(opportunity, "entity_id", ""))
        if not entity_id and accepted_for_opp:
            entity_id = _raw_text(_attr(accepted_for_opp[0], "entity_id", ""))
        entity = entity_map.get(entity_id) if entity_id else None
        entity_name = _raw_text(_attr(entity, "canonical_name", "")) if entity is not None else ""
        track = _track_of(score) if score is not None else ""
        if not track and opportunity is not None:
            track = _track_of(opportunity)
        conclusions.append(_make_conclusion(
            run_id=_raw_text(_attr(run, "run_id", "")),
            opportunity_id=opportunity_id,
            entity_id=entity_id,
            track=track,
            score=score,
            evidence_ids=evidence_ids,
            gap_codes=_gap_reason_codes(gap_items, opportunity_id),
            entity_name=entity_name,
            index=index,
        ))
    conclusions.sort(key=lambda item: (
        _track_rank(_enum_str(item.get("track"))),
        _STATUS_ORDER.get(_enum_str(item.get("status")), len(_STATUS_ORDER)),
        _raw_text(item.get("opportunity_id")),
    ))

    analysis: dict[str, Any] = {
        "meta": meta,
        "limitations": list(limitations),
        "conclusions": conclusions,
        "opportunities": opportunity_records,
        "evidence": evidence,
        "gaps": gap_records,
    }
    # The analysis carries its own pre-publication validation result so the
    # Markdown summary can display a truthful validation status; the caller must
    # still re-run ``validate_analysis`` on the frozen views before publishing.
    analysis["validation"] = validate_analysis(
        analysis, claims=claim_items, documents=document_items,
        scores=score_map, config=config)
    return analysis


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def _add(errors: list[str], warnings: list[str], *, error: bool, message: str) -> None:
    (errors if error else warnings).append(str(message))


def _type_error(errors: list[str], where: str, key: str, expected: str) -> None:
    errors.append(f"{where} 字段 {key} 类型错误：应为 {expected}")


def _require_keys(record: Any, keys: Sequence[str], where: str,
                  errors: list[str]) -> bool:
    if not isinstance(record, Mapping):
        errors.append(f"{where} 不是对象（dict）")
        return False
    missing = [key for key in keys if key not in record]
    if missing:
        errors.append(f"{where} 缺少必需键：{', '.join(missing)}")
    return True


def _as_record_list(value: Any, where: str, errors: list[str]) -> list[Mapping[str, Any]]:
    if value is None:
        errors.append(f"{where} 缺失")
        return []
    if not isinstance(value, (list, tuple)):
        errors.append(f"{where} 必须是列表")
        return []
    out: list[Mapping[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, Mapping):
            errors.append(f"{where}[{index}] 不是对象（dict）")
            continue
        out.append(item)
    return out


def _num_equal(left: Any, right: Any) -> bool:
    left_value, right_value = _num(left), _num(right)
    if left_value is None or right_value is None:
        return left_value is None and right_value is None
    return abs(left_value - right_value) <= 1e-9


def _norm_opt(value: Any) -> str:
    return _enum_str(value)


def validate_analysis(analysis: dict, *, claims: Any, documents: Any, scores: Any,
                      config: Any) -> dict[str, Any]:
    """Pre-publication checks for one analysis record.

    Returns ``{"ok": bool, "errors": [...], "warnings": [...], "stats": {...}}``.
    ``errors`` block publication.  ``warnings`` are reported but non-blocking: in
    particular a score whose bound claims are absent from the supplied claims view
    (or whose ``evidence_digest`` cannot be rebuilt from them) is *not* treated as
    a failure — “查不到不误报”.  An analysis evidence record that does not resolve
    to an accepted claim in the supplied view is still an error: the machine
    readable evidence list is the core traceability contract.
    """
    errors: list[str] = []
    warnings: list[str] = []
    stats: dict[str, Any] = {}

    claim_items = _as_items(claims)
    claim_map = _claim_map(claim_items)
    doc_map = _doc_map(_as_items(documents))
    score_map = _score_map(scores)
    accepted_claim_ids = {
        _claim_id(claim) for claim in claim_items if _is_accepted(claim)
    }
    min_quote = int(_threshold(config, "report.min_quote_chars", 8) or 8)

    if not isinstance(analysis, Mapping):
        return {
            "ok": False,
            "errors": ["analysis 必须是 dict"],
            "warnings": [],
            "stats": {},
        }
    try:
        json.dumps(analysis, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        errors.append(f"analysis 不是 JSON 可序列化对象：{exc}")

    # -- top level / meta -------------------------------------------------- #
    for key in _TOP_LEVEL_KEYS:
        if key not in analysis:
            errors.append(f"analysis 缺少顶层键：{key}")
    meta = analysis.get("meta")
    if not isinstance(meta, Mapping):
        errors.append("analysis.meta 缺失或不是对象（dict）")
        meta = {}
    else:
        for key in _META_KEYS:
            if key not in meta:
                errors.append(f"analysis.meta 缺少必需键：{key}")
        for key in ("run_id", "cutoff_date", "generated_at"):
            if key in meta and not _raw_text(meta.get(key)).strip():
                warnings.append(f"analysis.meta.{key} 为空，发布前应补齐批次信息。")
        tracks = meta.get("tracks")
        if not isinstance(tracks, (list, tuple)):
            errors.append("analysis.meta.tracks 必须是列表")
        else:
            for track in tracks:
                if _enum_str(track) not in _TRACK_CN:
                    warnings.append(f"analysis.meta.tracks 含未登记路径：{_enum_str(track)}")

    limitations_value = meta.get("limitations")
    if limitations_value is None:
        limitations_value = analysis.get("limitations")
    if not isinstance(limitations_value, (list, tuple)):
        errors.append("analysis 缺少 limitations 列表（meta.limitations）")
        limitations: list[str] = []
    else:
        limitations = [_raw_text(item) for item in limitations_value if _raw_text(item).strip()]
        if not limitations:
            errors.append("analysis.limitations 不能为空：必须写明证据不足与待核/不可评口径")
    limitation_text = "".join(limitations)
    if limitations:
        for token in ("证据不足", "待核", "不可评"):
            if token not in limitation_text:
                errors.append(f"analysis.limitations 缺少必需口径：“{token}”")

    # -- counts ------------------------------------------------------------ #
    counts = meta.get("counts")
    if not isinstance(counts, Mapping):
        errors.append("analysis.meta.counts 缺失或不是对象（dict）")
        counts = {}
    for key in _COUNT_KEYS:
        if key not in counts:
            errors.append(f"analysis.meta.counts 缺少键：{key}")
            continue
        value = counts.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            _type_error(errors, "analysis.meta.counts", key, "非负整数")

    # -- evidence ---------------------------------------------------------- #
    evidence_records = _as_record_list(analysis.get("evidence"), "analysis.evidence", errors)
    evidence_index: dict[str, Mapping[str, Any]] = {}
    for index, record in enumerate(evidence_records):
        where = f"analysis.evidence[{index}]"
        _require_keys(record, _EVIDENCE_KEYS, where, errors)
        claim_id = _enum_str(record.get("claim_id"))
        if not claim_id:
            errors.append(f"{where} 缺少 claim_id")
            continue
        if claim_id in evidence_index:
            errors.append(f"analysis.evidence 中 claim_id 重复：{claim_id}")
            continue
        evidence_index[claim_id] = record
        status = _enum_str(record.get("status"))
        if status != ClaimStatus.ACCEPTED.value:
            errors.append(f"证据 {claim_id} 状态为 {status or '空'}，analysis.evidence 只允许已接纳证据")
        claim = claim_map.get(claim_id)
        if claim is None:
            errors.append(
                f"证据 {claim_id} 不在传入证据视图：analysis.evidence 只能包含已接纳 claim")
        else:
            if not _is_accepted(claim):
                errors.append(f"证据 {claim_id} 在冻结证据中不是已接纳状态，不得作为结论依据")
            expected = _claim_record(claim)
            for key in _EVIDENCE_KEYS:
                if _norm_opt(record.get(key)) != _norm_opt(expected.get(key)):
                    errors.append(f"证据 {claim_id} 的字段 {key} 与冻结 claim 不一致")
            if record.get("additional_citations", []) != expected.get("additional_citations", []):
                errors.append(f"证据 {claim_id} 的附加引文与冻结 claim 不一致")
        document_id = _enum_str(record.get("document_id"))
        if not document_id:
            warnings.append(f"证据 {claim_id} 缺少 document_id。")
        elif doc_map and document_id not in doc_map:
            warnings.append(
                f"证据 {claim_id} 的文档版本 {document_id} 不在传入 documents 视图（跳过）。")
        quote = _enum_str(record.get("quote"))
        if quote and len(util.norm_for_match(quote)) < min_quote:
            warnings.append(f"证据 {claim_id} 的原文摘记过短（<{min_quote} 字），无法定位。")

    # -- opportunities ----------------------------------------------------- #
    opportunity_records = _as_record_list(
        analysis.get("opportunities"), "analysis.opportunities", errors)
    opportunity_index: dict[str, Mapping[str, Any]] = {}
    for index, record in enumerate(opportunity_records):
        where = f"analysis.opportunities[{index}]"
        _require_keys(record, _OPPORTUNITY_KEYS, where, errors)
        opportunity_id = _enum_str(record.get("opportunity_id"))
        if not opportunity_id:
            errors.append(f"{where} 缺少 opportunity_id")
            continue
        if opportunity_id in opportunity_index:
            errors.append(f"analysis.opportunities 中 opportunity_id 重复：{opportunity_id}")
            continue
        opportunity_index[opportunity_id] = record
        evidence_ids = _str_list(record.get("evidence_ids"))
        if not isinstance(record.get("evidence_ids"), (list, tuple)):
            errors.append(f"机会 {opportunity_id} 的 evidence_ids 必须是列表")
        for evidence_id in evidence_ids:
            if evidence_id not in accepted_claim_ids:
                errors.append(
                    f"机会 {opportunity_id} 引用证据 {evidence_id}，但在传入证据中不存在或不是已接纳")
            elif evidence_index and evidence_id not in evidence_index:
                errors.append(
                    f"机会 {opportunity_id} 引用证据 {evidence_id}，但不在 analysis.evidence 中")
            claim = claim_map.get(evidence_id)
            claim_opp = _claim_opportunity(claim) if claim is not None else ""
            if claim is not None and claim_opp and claim_opp != opportunity_id:
                errors.append(
                    f"机会 {opportunity_id} 引用证据 {evidence_id} 属于机会 {claim_opp}")
        score = score_map.get(opportunity_id)
        if score is None:
            errors.append(f"机会 {opportunity_id} 在传入 scores 视图中不存在（分析记录与冻结评分不一致）")
            continue
        if _raw_text(_attr(score, "opportunity_id", "")) not in ("", opportunity_id):
            errors.append(
                f"机会 {opportunity_id} 对应的 score.opportunity_id 不一致："
                f"{_raw_text(_attr(score, 'opportunity_id', ''))}")
        for key in ("s", "l", "u", "coverage"):
            if not _num_equal(record.get(key), _attr(score, key, None)):
                errors.append(f"机会 {opportunity_id} 的 {key} 与冻结评分不一致")
        if _norm_opt(record.get("confidence")) != _confidence_value(score):
            errors.append(f"机会 {opportunity_id} 的置信度与冻结评分不一致")
        if _norm_opt(record.get("tier")) != _tier_value(score):
            errors.append(f"机会 {opportunity_id} 的档位与冻结评分不一致")
        if bool(record.get("complete")) != bool(_attr(score, "complete", False)):
            errors.append(f"机会 {opportunity_id} 的 complete 与冻结评分不一致")
        expected_ids = set(_bound_accepted_claim_ids(score, opportunity_id, claim_map))
        if set(evidence_ids) != expected_ids:
            errors.append(
                f"机会 {opportunity_id} 的 evidence_ids 与冻结评分绑定的已接纳证据不一致")
    score_ids = set(score_map)
    missing_scores = sorted(score_ids - set(opportunity_index))
    extra_scores = sorted(set(opportunity_index) - score_ids)
    for opportunity_id in missing_scores:
        errors.append(f"评分 {opportunity_id} 缺少对应的 opportunities 记录（每个 score 必须一条）")
    for opportunity_id in extra_scores:
        errors.append(f"opportunities 中的 {opportunity_id} 没有对应的冻结评分")

    # -- conclusions ------------------------------------------------------- #
    conclusion_records = _as_record_list(
        analysis.get("conclusions"), "analysis.conclusions", errors)
    conclusion_ids: set[str] = set()
    status_counts = {status: 0 for status in _STATUSES}
    for index, record in enumerate(conclusion_records):
        where = f"analysis.conclusions[{index}]"
        _require_keys(record, _CONCLUSION_KEYS, where, errors)
        conclusion_id = _enum_str(record.get("conclusion_id"))
        if not conclusion_id:
            errors.append(f"{where} 缺少 conclusion_id")
        elif conclusion_id in conclusion_ids:
            errors.append(f"analysis.conclusions 中 conclusion_id 重复：{conclusion_id}")
        conclusion_ids.add(conclusion_id)
        status = _enum_str(record.get("status"))
        if status not in _STATUS_ORDER:
            errors.append(f"结论 {conclusion_id} 的状态非法：{status or '空'}")
            continue
        status_counts[status] += 1
        opportunity_id = _enum_str(record.get("opportunity_id"))
        if not opportunity_id:
            errors.append(f"结论 {conclusion_id} 缺少 opportunity_id")
        entity_id = _enum_str(record.get("entity_id"))
        if not entity_id:
            warnings.append(f"结论 {conclusion_id} 的 entity_id 为空，追踪性不足。")
        text = _raw_text(record.get("text"))
        if not text.strip():
            errors.append(f"结论 {conclusion_id} 的 text 为空")
        if status != "supported" and _INSUFFICIENT_TEXT not in text:
            errors.append(
                f"结论 {conclusion_id} 无正式分时必须写“{_INSUFFICIENT_TEXT}”")
        for token in ("None", "TODO", "TBD"):
            if token in text:
                warnings.append(f"结论 {conclusion_id} 文本含占位/空值标记 {token}。")

        evidence_ids_value = record.get("evidence_ids")
        if not isinstance(evidence_ids_value, (list, tuple)):
            errors.append(f"结论 {conclusion_id} 的 evidence_ids 必须是列表")
            evidence_ids: list[str] = []
        else:
            evidence_ids = _str_list(evidence_ids_value)
        if len(evidence_ids) != len(set(evidence_ids)):
            errors.append(f"结论 {conclusion_id} 的 evidence_ids 重复")
        for evidence_id in evidence_ids:
            if evidence_id not in accepted_claim_ids:
                errors.append(
                    f"结论 {conclusion_id} 引用证据 {evidence_id}，但在传入证据中不存在或不是已接纳")
            elif evidence_index and evidence_id not in evidence_index:
                errors.append(
                    f"结论 {conclusion_id} 引用证据 {evidence_id}，但不在 analysis.evidence 中")
            claim = claim_map.get(evidence_id)
            claim_opp = _claim_opportunity(claim) if claim is not None else ""
            if claim is not None and claim_opp and opportunity_id and claim_opp != opportunity_id:
                errors.append(
                    f"结论 {conclusion_id} 引用证据 {evidence_id} 属于机会 {claim_opp}")

        score = score_map.get(opportunity_id) if opportunity_id else None
        if status == "supported":
            if not evidence_ids:
                errors.append(
                    f"结论 {conclusion_id} 标记 supported 但没有任何可解析的已接纳证据 "
                    "（不得出现无依据的 supported 结论）")
            if score is None:
                errors.append(f"结论 {conclusion_id} 标记 supported 但传入 scores 中无本机会评分")
            else:
                if _attr(score, "s", None) is None:
                    errors.append(
                        f"结论 {conclusion_id} 标记 supported 但冻结评分没有正式总分")
                bound = set(_bound_accepted_claim_ids(score, opportunity_id, claim_map))
                if evidence_ids and not set(evidence_ids).issubset(bound):
                    errors.append(
                        f"结论 {conclusion_id} 的证据不在冻结评分绑定的已接纳证据中")
                if _num_equal(record.get("coverage"), _attr(score, "coverage", None)) is False:
                    errors.append(f"结论 {conclusion_id} 的 coverage 与冻结评分不一致")
                if _norm_opt(record.get("confidence")) != _confidence_value(score):
                    errors.append(f"结论 {conclusion_id} 的置信度与冻结评分不一致")
                if _norm_opt(record.get("tier")) != _tier_value(score):
                    errors.append(f"结论 {conclusion_id} 的档位与冻结评分不一致")
            if opportunity_index and opportunity_id not in opportunity_index:
                errors.append(
                    f"结论 {conclusion_id} 标记 supported 但 analysis.opportunities 无本机会记录")
        elif status == "no_formal_score":
            if score is None:
                errors.append(
                    f"结论 {conclusion_id} 标记 no_formal_score 但传入 scores 中无本机会评分")
            elif _attr(score, "s", None) is not None:
                errors.append(
                    f"结论 {conclusion_id} 标记 no_formal_score 但冻结评分已有正式总分")
        else:  # insufficient_evidence
            if score is not None and _attr(score, "s", None) is not None:
                errors.append(
                    f"结论 {conclusion_id} 标记 insufficient_evidence 但冻结评分已有正式总分")
            if score is not None and evidence_ids:
                bound = set(_bound_accepted_claim_ids(score, opportunity_id, claim_map))
                if not set(evidence_ids).issubset(bound):
                    warnings.append(
                        f"结论 {conclusion_id} 的 evidence_ids 未全部绑定到冻结评分（证据不足场景仅作参考）。")
        track = _enum_str(record.get("track"))
        if track and score is not None:
            score_track = _track_of(score)
            if score_track and track != score_track:
                errors.append(f"结论 {conclusion_id} 的 track 与冻结评分不一致")

    # -- gaps -------------------------------------------------------------- #
    gap_records = _as_record_list(analysis.get("gaps"), "analysis.gaps", errors)
    for index, record in enumerate(gap_records):
        where = f"analysis.gaps[{index}]"
        _require_keys(record, _GAP_KEYS, where, errors)
        reason_code = _enum_str(record.get("reason_code"))
        if not reason_code:
            errors.append(f"{where} 缺少 reason_code")
        if _num(record.get("priority")) is None:
            _type_error(errors, where, "priority", "数字")
        dimension = _enum_str(record.get("dimension"))
        if dimension and dimension not in {d.value for d in DIMENSIONS}:
            errors.append(f"{where} 的 dimension 非法：{dimension}")
        if not isinstance(record.get("suggested_cards"), (list, tuple)):
            _type_error(errors, where, "suggested_cards", "列表")

    # -- counts vs record lists (internal consistency) --------------------- #
    if isinstance(analysis.get("opportunities"), (list, tuple)):
        if counts.get("scores") != len(opportunity_records):
            errors.append(
                "meta.counts.scores 与 analysis.opportunities 条数不一致："
                f"{counts.get('scores')} != {len(opportunity_records)}")
    if isinstance(analysis.get("evidence"), (list, tuple)):
        if counts.get("accepted_claims") != len(evidence_records):
            errors.append(
                "meta.counts.accepted_claims 与 analysis.evidence 条数不一致："
                f"{counts.get('accepted_claims')} != {len(evidence_records)}")
    if isinstance(analysis.get("gaps"), (list, tuple)):
        if counts.get("gaps") != len(gap_records):
            errors.append(
                "meta.counts.gaps 与 analysis.gaps 条数不一致："
                f"{counts.get('gaps')} != {len(gap_records)}")
    if isinstance(counts.get("claims"), int) and isinstance(counts.get("accepted_claims"), int):
        if counts["accepted_claims"] > counts["claims"]:
            errors.append("meta.counts.accepted_claims 不得大于 meta.counts.claims")
    if isinstance(counts.get("opportunities"), int) and isinstance(counts.get("scores"), int):
        if counts["scores"] > counts["opportunities"]:
            errors.append("meta.counts.scores 不得大于 meta.counts.opportunities")

    # cross-view drifts are warnings: a filtered view must not block publication
    if claim_items:
        if counts.get("claims") != len(claim_items):
            warnings.append(
                "meta.counts.claims 与传入 claims 视图条数不同（可能是过滤视图）。")
        if counts.get("accepted_claims") != len(accepted_claim_ids):
            warnings.append(
                "meta.counts.accepted_claims 与传入 claims 视图的已接纳条数不同（可能是过滤视图）。")
    if score_map and counts.get("scores") != len(score_map):
        warnings.append("meta.counts.scores 与传入 scores 视图条数不同（可能是过滤视图）。")
    if doc_map and counts.get("documents") != len(doc_map):
        warnings.append("meta.counts.documents 与传入 documents 视图条数不同（可能是过滤视图）。")

    # -- score bindings / evidence_digest ---------------------------------- #
    scores_checked = 0
    for opportunity_id in sorted(score_map):
        score = score_map[opportunity_id]
        if _raw_text(_attr(score, "opportunity_id", "")) not in ("", opportunity_id):
            errors.append(f"评分键 {opportunity_id} 与 score.opportunity_id 不一致")
        scores_checked += 1
        bound_found = True
        for dim_name, dim_score in sorted(_score_dimensions(score).items()):
            declared_dim = _enum_str(_attr(dim_score, "dimension", None))
            if declared_dim and declared_dim != dim_name:
                errors.append(
                    f"评分 {opportunity_id} 的维度键 {dim_name} 与 DimensionScore.dimension "
                    f"{declared_dim} 不一致")
            for raw_claim_id in _listify(_attr(dim_score, "claim_ids", ()) or ()):
                claim_id = _enum_str(raw_claim_id)
                claim = claim_map.get(claim_id)
                if claim is None:
                    bound_found = False
                    warnings.append(
                        f"评分 {opportunity_id} 维度 {dim_name} 引用的证据 {claim_id or '空'} "
                        "不在传入证据视图，跳过该项校验（查不到不误报）。")
                    continue
                claim_status = _claim_status(claim)
                if claim_status != ClaimStatus.ACCEPTED.value:
                    errors.append(
                        f"评分 {opportunity_id} 维度 {dim_name} 引用的证据 {claim_id} "
                        f"状态为 {claim_status or '空'}，不能作为评分依据")
                claim_dim = _claim_dimension(claim)
                if claim_dim and claim_dim != dim_name:
                    errors.append(
                        f"评分 {opportunity_id} 维度 {dim_name} 引用的证据 {claim_id} "
                        f"维度为 {claim_dim}")
                claim_opp = _claim_opportunity(claim)
                if claim_opp and claim_opp != opportunity_id:
                    errors.append(
                        f"评分 {opportunity_id} 引用的证据 {claim_id} 属于机会 {claim_opp}")
        digest = _raw_text(_attr(score, "evidence_digest", "")).strip()
        if not digest:
            if _attr(score, "s", None) is not None:
                warnings.append(
                    f"评分 {opportunity_id} 有正式总分但缺少 evidence_digest，无法核验。")
            continue
        if not bound_found:
            warnings.append(
                f"评分 {opportunity_id} 的部分绑定证据不在传入视图，"
                "跳过 evidence_digest 核验（查不到不误报）。")
            continue
        same_run_claims = [
            claim for claim in claim_items
            if _claim_opportunity(claim) == opportunity_id
        ]
        if not same_run_claims:
            warnings.append(
                f"评分 {opportunity_id} 在传入证据视图中没有本机会证据，"
                "跳过 evidence_digest 核验（查不到不误报）。")
            continue
        expected_digest = _evidence_digest_of(same_run_claims)
        if expected_digest == digest:
            continue
        if _looks_content_hash(digest):
            errors.append(
                f"评分 {opportunity_id} 的 evidence_digest 与传入已接纳证据重算结果不一致")
        else:
            warnings.append(
                f"评分 {opportunity_id} 的 evidence_digest 不是 sha256 内容摘要，"
                "无法核算，跳过（查不到不误报）。")

    stats.update({
        "conclusions": len(conclusion_records),
        "supported": status_counts.get("supported", 0),
        "no_formal_score": status_counts.get("no_formal_score", 0),
        "insufficient_evidence": status_counts.get("insufficient_evidence", 0),
        "opportunities": len(opportunity_records),
        "evidence": len(evidence_records),
        "gaps": len(gap_records),
        "scores_checked": scores_checked,
        "claims_checked": len(claim_map),
        "documents_checked": len(doc_map),
        "errors": len(errors),
        "warnings": len(warnings),
    })
    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "stats": stats,
    }


# --------------------------------------------------------------------------- #
# markdown rendering
# --------------------------------------------------------------------------- #
def _display(value: Any, *, limit: int = 220) -> str:
    """Render any scalar for the human-readable summary; never ``None``/``{}``."""
    if value is None:
        return _MARKER
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_display(item, limit=limit) for item in value]
        items = [item for item in items if item != _MARKER]
        return "、".join(items) if items else _MARKER
    if isinstance(value, (int, float)):
        return _fmt_num(value, default=_MARKER)
    if isinstance(value, Mapping):
        # The analysis schema only contains primitives; a raw dict would mean
        # corrupted input and must not leak a Python repr into the report.
        return _MARKER
    text = str(value).strip()
    return text if text else _MARKER


def _md_display(value: Any, *, limit: int = 220) -> str:
    return _md(_display(value, limit=limit), limit=limit)


def _conclusion_track(conclusion: Mapping[str, Any]) -> str:
    return _enum_str(conclusion.get("track"))


def _render_track_list(meta: Mapping[str, Any],
                       conclusions: Sequence[Mapping[str, Any]]) -> list[str]:
    """Ordered tracks: meta.tracks first, then any track only seen in conclusions."""
    tracks: list[str] = []
    for item in _listify(meta.get("tracks") or ()):
        track = _enum_str(item)
        if track and track not in tracks:
            tracks.append(track)
    for conclusion in conclusions:
        track = _conclusion_track(conclusion)
        if track and track not in tracks:
            tracks.append(track)
    return tracks


def _render_meta_section(meta: Mapping[str, Any], counts: Mapping[str, Any]) -> list[str]:
    lines: list[str] = ["## 1. 批次元信息", ""]
    track_values = _listify(meta.get("tracks") or ())
    track_text = "、".join(_track_label(meta, _enum_str(track)) for track in track_values)
    rows = [
        ("批次 run_id", _display(meta.get("run_id"))),
        ("研究截止日", _display(meta.get("cutoff_date"))),
        ("生成时间", _display(meta.get("generated_at"))),
        ("规则摘要（config_digest）", _display(meta.get("config_digest"))),
        ("设备表版本", _display(meta.get("device_table_version"))),
        ("路径（tracks）", track_text or _MARKER),
        ("分析版本", _display(meta.get("analysis_version"))),
        ("回执闭合", _display(meta.get("receipt_closure_ok"))),
    ]
    lines.extend(_table(["字段", "值"], rows))
    lines.append("")
    lines.append("### 1.1 冻结视图计数")
    lines.append("")
    count_rows = [(key, _display(counts.get(key)))
                  for key in _COUNT_KEYS]
    lines.extend(_table(["视图", "数量"], count_rows))
    lines.append("")
    return lines


def _render_limitations_section(limitations: Sequence[str]) -> list[str]:
    lines: list[str] = ["## 2. 限制与不可评项", ""]
    items = [_raw_text(item).strip() for item in limitations]
    items = [item for item in items if item]
    if not items:
        lines.append(f"- {_MARKER}：本摘要未登记限制说明（仍须按证据与缺口核验）。")
    else:
        lines.extend(f"- {_plain_text(item, limit=500)}" for item in items)
    lines.append("")
    return lines


def _render_conclusions_section(meta: Mapping[str, Any],
                                conclusions: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = ["## 3. 按轨结论", ""]
    tracks = _render_track_list(meta, conclusions)
    if not tracks:
        lines.append(f"{_MARKER}：本批没有冻结机会，不产出结论。")
        lines.append("")
        return lines
    for index, track in enumerate(tracks, start=1):
        label = _track_label(meta, track)
        lines.append(f"### 3.{index} {label}")
        lines.append("")
        track_conclusions = [
            conclusion for conclusion in conclusions
            if _conclusion_track(conclusion) == track
        ]
        if not track_conclusions:
            lines.append(f"{_MARKER}：本轨没有冻结评分或不产出结论。")
            lines.append("")
            continue
        for conclusion in track_conclusions:
            status = _enum_str(conclusion.get("status"))
            status_text = _STATUS_CN.get(status, status or _MARKER)
            confidence = _enum_str(conclusion.get("confidence"))
            tier = _enum_str(conclusion.get("tier"))
            gaps = _str_list(conclusion.get("gaps"))
            evidence_ids = _str_list(conclusion.get("evidence_ids"))
            lines.append(
                f"- **{_plain_text(_display(conclusion.get('conclusion_id')), limit=80)}**"
                f"（机会 {_display(conclusion.get('opportunity_id'))}；"
                f"对象 {_display(conclusion.get('entity'))}；状态：{status_text}）")
            lines.append(f"  - 结论：{_plain_text(_display(conclusion.get('text')), limit=600)}")
            lines.append(
                f"  - 置信：{_CONFIDENCE_CN.get(confidence, confidence or _MARKER)}；"
                f"档位：{_TIER_CN.get(tier, tier or _MARKER)}；"
                f"覆盖率：{_display(conclusion.get('coverage'))}")
            lines.append(
                f"  - 证据 ID：{'、'.join(evidence_ids) if evidence_ids else _MARKER}")
            lines.append(
                f"  - 缺口理由码：{'、'.join(gaps) if gaps else _MARKER}")
        lines.append("")
    return lines


def _render_opportunities_section(
        opportunities: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = ["## 4. 机会评分表", ""]
    if not opportunities:
        lines.append(f"{_MARKER}：本批没有冻结评分机会。")
        lines.append("")
        return lines
    rows = []
    for record in opportunities:
        track = _enum_str(record.get("track"))
        tier = _enum_str(record.get("tier"))
        confidence = _enum_str(record.get("confidence"))
        evidence_ids = _str_list(record.get("evidence_ids"))
        rows.append((
            _display(record.get("opportunity_id")),
            _display(record.get("entity")),
            _display(record.get("unit")),
            _track_label({}, track) if track else _MARKER,
            _TIER_CN.get(tier, tier or _MARKER),
            _display(record.get("s")),
            _display(record.get("l")),
            _display(record.get("u")),
            _display(record.get("coverage")),
            _CONFIDENCE_CN.get(confidence, confidence or _MARKER),
            _display(record.get("complete")),
            "、".join(evidence_ids) if evidence_ids else _MARKER,
        ))
    lines.extend(_table(
        ["机会 ID", "对象", "执行单元", "路径", "档位", "S", "L", "U",
         "覆盖率", "置信", "完整", "证据 ID"],
        rows))
    lines.append("")
    lines.append("- 无正式总分的行 S 记为“无／不适用”，L–U 为冻结区间；"
                 "证据 ID 仅列已接纳且绑定到本机会评分的 claim。")
    lines.append("")
    return lines


def _render_gaps_section(gaps: Sequence[Mapping[str, Any]]) -> list[str]:
    lines: list[str] = ["## 5. 缺口摘要", ""]
    if not gaps:
        lines.append(f"{_MARKER}：本批无开放缺口。")
        lines.append("")
        return lines
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for record in gaps:
        reason_code = _enum_str(record.get("reason_code")) or _MARKER
        grouped.setdefault(reason_code, []).append(record)
    summary_rows = []
    for reason_code in sorted(
            grouped,
            key=lambda code: (
                -max(_num(record.get("priority")) or 0.0 for record in grouped[code]),
                code,
            )):
        items = grouped[reason_code]
        priority = max(_num(record.get("priority")) or 0.0 for record in items)
        summary_rows.append((reason_code, len(items), _fmt_num(priority, default=_MARKER)))
    lines.append("### 5.1 缺口计数（按理由码）")
    lines.append("")
    lines.extend(_table(["理由码", "条数", "最高优先序"], summary_rows))
    lines.append("")
    lines.append("### 5.2 缺口明细")
    lines.append("")
    ordered = sorted(
        gaps,
        key=lambda record: (
            -(_num(record.get("priority")) or 0.0),
            _enum_str(record.get("opportunity_id")),
            _enum_str(record.get("reason_code")),
        ))
    shown = ordered[:100]
    detail_rows = []
    for record in shown:
        detail_rows.append((
            _display(record.get("priority")),
            _display(record.get("opportunity_id")),
            _display(record.get("reason_code")),
            _dimension_cn(record.get("dimension")),
            _display(record.get("description")),
            "、".join(_str_list(record.get("suggested_cards"))) or _MARKER,
        ))
    lines.extend(_table(
        ["优先序", "机会 ID", "理由码", "维度", "说明", "建议卡号"], detail_rows))
    if len(ordered) > len(shown):
        lines.append("")
        lines.append(f"- 明细仅列前 {len(shown)} 条（按优先序）；其余 {len(ordered) - len(shown)} 条"
                     "以机器可读 analysis 记录为准。")
    lines.append("")
    return lines


def _render_validation_section(analysis: Mapping[str, Any]) -> list[str]:
    lines: list[str] = ["## 6. 校验状态", ""]
    validation = analysis.get("validation")
    if not isinstance(validation, Mapping):
        lines.append(
            f"- 校验结果：{_MARKER}（摘要未内置校验结果；发布前须对冻结视图运行 "
            "validate_analysis）。")
        lines.append("")
        return lines
    ok = bool(validation.get("ok"))
    errors = [_raw_text(item) for item in _listify(validation.get("errors") or ())]
    warnings = [_raw_text(item) for item in _listify(validation.get("warnings") or ())]
    stats = validation.get("stats")
    lines.append(f"- 校验结果：{'通过' if ok else '未通过'}")
    lines.append(f"- 错误：{len(errors)} 条；警告：{len(warnings)} 条")
    if isinstance(stats, Mapping):
        parts = [
            f"结论 {_display(stats.get('conclusions'))} 条",
            f"（有正式分 {_display(stats.get('supported'))}／"
            f"未形成正式分 {_display(stats.get('no_formal_score'))}／"
            f"证据不足 {_display(stats.get('insufficient_evidence'))}）",
            f"机会 {_display(stats.get('opportunities'))} 个",
            f"证据 {_display(stats.get('evidence'))} 条",
            f"缺口 {_display(stats.get('gaps'))} 条",
        ]
        lines.append("- 统计：" + "；".join(parts) + "。")
    if errors:
        lines.append("- 错误明细：")
        for item in errors[:10]:
            lines.append(f"  - {_plain_text(item, limit=300)}")
        if len(errors) > 10:
            lines.append(f"  - 其余 {len(errors) - 10} 条错误以 validate_analysis 输出为准。")
    if warnings:
        lines.append("- 警告示例（最多 5 条）：")
        for item in warnings[:5]:
            lines.append(f"  - {_plain_text(item, limit=300)}")
        if len(warnings) > 5:
            lines.append(f"  - 其余 {len(warnings) - 5} 条警告以 validate_analysis 输出为准。")
    lines.append(
        "- 说明：以上为 build_analysis 内置的预校验结果；发布前须以冻结视图重新运行 "
        "validate_analysis，且报告 Markdown 的外部引用格式由报告层另行校验。")
    lines.append("")
    return lines


def render_analysis_markdown(analysis: dict) -> str:
    """Render the analysis record as the human-readable “客观分析摘要” (Markdown).

    Pure formatting: no business computation, no file/network access.  Empty
    values are rendered as the configured “无／不适用” marker; no ``None``,
    ``TODO`` or placeholder text is emitted.
    """
    if not isinstance(analysis, Mapping):
        analysis = {}
    meta = analysis.get("meta")
    meta = meta if isinstance(meta, Mapping) else {}
    counts = meta.get("counts")
    counts = counts if isinstance(counts, Mapping) else {}
    limitations_value = meta.get("limitations")
    if limitations_value is None:
        limitations_value = analysis.get("limitations")
    limitations = [
        _raw_text(item) for item in _listify(limitations_value or ())
    ]
    conclusions = _as_items(analysis.get("conclusions"))
    opportunities = _as_items(analysis.get("opportunities"))
    gaps = _as_items(analysis.get("gaps"))

    lines: list[str] = ["# 客观分析摘要", ""]
    lines.append(
        "> 本摘要只读取冻结视图的机器可读分析结果；结论只基于已接纳证据与冻结评分，"
        "未形成正式总分者按“证据不足”表述，设备/接口/业务效果无依据项标“待核/不可评”。")
    lines.append("")
    lines.extend(_render_meta_section(meta, counts))
    lines.extend(_render_limitations_section(limitations))
    lines.extend(_render_conclusions_section(meta, conclusions))
    lines.extend(_render_opportunities_section(opportunities))
    lines.extend(_render_gaps_section(gaps))
    lines.extend(_render_validation_section(analysis))
    lines.append("---")
    lines.append(
        "> 说明：本摘要由 build_analysis 确定性生成，不含模型逐步推理；"
        "未形成正式总分的机会不赋名次、不作负面业务判断。")
    lines.append("")
    return "\n".join(lines)
