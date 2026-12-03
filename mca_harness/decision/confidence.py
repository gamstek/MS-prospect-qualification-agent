"""Confidence rules shared by verification, scoring and tiering.

Two levels exist and must not be conflated:

* **claim confidence** -- what one document/claim can support on its own.  A
  single document can never be "high": high needs two independent original
  sources cross-supporting the same judgement (``thresholds.confidence``).
* **dimension / opportunity confidence** -- the minimum of the per-dimension
  confidences, capped at medium while dimensions are missing, forced low when a
  conflict or a proven compliance ban exists.

``access_levels.confidence_caps`` additionally caps ``manual_transcription``
evidence at medium: a transcription is not the original source.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..domain import Confidence, DimensionScore

_RANK = {Confidence.LOW: 1, Confidence.MEDIUM: 2, Confidence.HIGH: 3}


# --------------------------------------------------------------------------- #
# generic helpers
# --------------------------------------------------------------------------- #
def coerce_confidence(value: Any) -> Confidence | None:
    if value is None or value == "":
        return None
    if isinstance(value, Confidence):
        return value
    try:
        return Confidence(str(value))
    except ValueError:
        return None


def confidence_rank(value: Any) -> int:
    conf = coerce_confidence(value)
    return conf.rank if conf else 0


def min_confidence(values: Iterable[Any]) -> Confidence | None:
    usable = [c for c in (coerce_confidence(v) for v in values or ()) if c is not None]
    if not usable:
        return None
    return min(usable, key=lambda c: c.rank)


def cap_confidence(value: Any, cap: Any) -> Confidence | None:
    conf, ceiling = coerce_confidence(value), coerce_confidence(cap)
    if conf is None:
        return None
    if ceiling is None:
        return conf
    return ceiling if conf.rank > ceiling.rank else conf


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _access(doc: Any) -> str:
    return str(_value(_attr(doc, "access_level", "")) or "")


def _status(claim: Any) -> str:
    return str(_value(_attr(claim, "status", "accepted")) or "")


def _doc_for(claim: Any, documents: Mapping[str, Any]) -> Any:
    doc_id = str(_attr(claim, "document_id", "") or "")
    if not doc_id or not isinstance(documents, Mapping):
        return None
    return documents.get(doc_id)


def _confidence_cap(config: Any, access_level: str) -> Confidence | None:
    raw = config.thresholds.get("access_levels.confidence_caps", {}) if config is not None else {}
    if isinstance(raw, Mapping) and access_level in raw:
        return coerce_confidence(raw.get(access_level))
    return None


# --------------------------------------------------------------------------- #
# claim confidence
# --------------------------------------------------------------------------- #
def claim_confidence(claim: Any, documents: Mapping[str, Any], config: Any) -> Confidence:
    """Confidence a single verified claim can carry on its own (never high)."""
    if claim is None:
        return Confidence.LOW
    if _status(claim) == "conflict":
        return Confidence.LOW
    doc = _doc_for(claim, documents)
    if doc is None:
        return Confidence.LOW
    access = _access(doc)
    if access == "manual_transcription":
        base = Confidence.MEDIUM
    elif access in ("full_text", "article_text"):
        base = Confidence.MEDIUM
    elif access == "abstract":
        # only the abstract was read: usable for weak anchors, not reliable evidence
        base = Confidence.LOW
    else:  # index / metadata / unknown
        base = Confidence.LOW
    return cap_confidence(base, _confidence_cap(config, access)) or base


# --------------------------------------------------------------------------- #
# dimension confidence
# --------------------------------------------------------------------------- #
def _judgment_confidence(
    claims: Sequence[Any], documents: Mapping[str, Any], config: Any, cutoff: str | date | None,
) -> Confidence:
    # 局部 import 以避免 evidence <-> decision 的包级循环依赖
    from ..evidence import independence

    reliable = [
        claim for claim in claims
        if claim_confidence(claim, documents, config).rank >= Confidence.MEDIUM.rank
    ]
    if not reliable:
        return Confidence.LOW

    dated_originals = []
    for claim in reliable:
        doc = _doc_for(claim, documents)
        if _access(doc) != "manual_transcription":
            date = util.parse_date(_attr(doc, "publish_date"))
            if date is not None:
                dated_originals.append((claim, date))

    months = int(config.thresholds.get("time_windows.confidence_months", 36))
    reference = util.parse_date(cutoff)
    if cutoff is None:
        # Standalone calls without a batch cutoff use the most recent original.
        reference = max((day for _, day in dated_originals), default=None)
    recent = [
        claim for claim, day in dated_originals
        if reference is not None and util.in_window(day, reference, months)
    ]
    high_min = int(config.thresholds.get("confidence.high_min_independent_sources", 2))
    distinct_required = bool(config.thresholds.get("confidence.high_requires_distinct_source_families", True))
    families_needed = high_min if distinct_required else 1
    if (independence.independent_source_count(recent, documents) >= high_min
            and independence.distinct_source_families(recent, documents) >= families_needed):
        return Confidence.HIGH

    medium_min = int(config.thresholds.get("confidence.medium_min_independent_sources", 1))
    if (independence.independent_source_count(reliable, documents) >= medium_min
            or independence.distinct_source_families(reliable, documents) >= medium_min
            or independence.manual_transcription_only(reliable, documents)):
        return Confidence.MEDIUM
    return Confidence.LOW


def dimension_confidence(
    claims: Iterable[Any],
    documents: Mapping[str, Any],
    config: Any,
    *,
    conflict: bool = False,
    cutoff: str | date | None = None,
) -> Confidence | None:
    """Use the weakest judgment behind this dimension's scoring anchor."""
    claims = list(claims or ())
    if conflict or any(_status(claim) == "conflict" for claim in claims):
        return Confidence.LOW
    groups: dict[tuple[str, ...], list[Any]] = {}
    for claim in claims:
        if _status(claim) not in ("", "accepted"):
            continue
        key = (
            str(_attr(claim, "opportunity_id", "") or ""),
            str(_attr(claim, "judgment_key", "") or ""),
            str(_attr(claim, "fact_class", "") or ""),
            str(_attr(claim, "claim_scope", "unit") or "unit"),
            util.norm_for_match(str(_attr(claim, "applicable_unit", "") or "")),
            str(_value(_attr(claim, "support", "support")) or "support"),
            str(_attr(claim, "device_version", "") or ""),
            str(_attr(claim, "device_row", "") or ""),
        )
        groups.setdefault(key, []).append(claim)
    return min_confidence(
        _judgment_confidence(group, documents, config, cutoff)
        for group in groups.values()
    )


# --------------------------------------------------------------------------- #
# opportunity confidence
# --------------------------------------------------------------------------- #
def opportunity_confidence(
    dimensions: Mapping[str, DimensionScore] | Sequence[DimensionScore],
    *,
    missing: bool = False,
    conflict: bool = False,
    banned: bool = False,
) -> Confidence | None:
    """Minimum confidence of the evaluated dimensions, capped while incomplete."""
    if dimensions is None:
        values = []
    elif isinstance(dimensions, Mapping):
        values = list(dimensions.values())
    else:
        values = list(dimensions)
    if banned or conflict:
        return Confidence.LOW
    evaluated = []
    for dim_score in values:
        anchor = _attr(dim_score, "anchor", None)
        if anchor is None:
            continue
        conf = coerce_confidence(_attr(dim_score, "confidence", None))
        if conf is not None:
            evaluated.append(conf)
    base = min_confidence(evaluated)
    if base is None:
        return None
    if missing:
        base = cap_confidence(base, Confidence.MEDIUM)
    return base


__all__ = [
    "cap_confidence",
    "claim_confidence",
    "coerce_confidence",
    "confidence_rank",
    "dimension_confidence",
    "min_confidence",
    "opportunity_confidence",
]
