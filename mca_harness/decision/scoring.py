"""Deterministic scoring of one opportunity (V2 §4 / technical design §4).

Rules implemented here:

* only ``accepted`` claims of the same opportunity and dimension are evidence;
* a dimension anchor is judged from 5 down to 0.  Anchor ``a>=1`` needs all of
  its ``fact_classes``, one of ``any_of`` (when declared), at least
  ``min_claims`` distinct claims, and the device-table gate for integration 4/5;
  anchor 0 needs an accepted rebuttal.  Highest satisfied anchor wins; no
  anchor at all leaves the dimension unscored (None), never an inferred value;
* ``contribution = weight * anchor / 5``.  Seven dimensions => formal total
  ``s``; otherwise lower bound ``l``, upper bound ``u`` and
  ``coverage = 1 - (u-l)/100`` with ``s=None``;
* qualification (academic identity / industry revenue) and the purchase window
  are separate gates, reported on the score but never mixed into ``s``.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..config import Config
from ..domain import (
    DIMENSIONS,
    Claim,
    Confidence,
    ClaimStatus,
    Dimension,
    DimensionScore,
    Entity,
    Opportunity,
    OpportunityScore,
    RequiredModule,
    Support,
    Track,
)
from . import confidence as confidence_mod
from . import device as device_mod
from .academic import evaluate_academic_workflow
from .industry import evaluate_industry_workflow
from .workflow import parallel_workflow_enabled, workflow_enabled

_BAN_FACT_CLASS = "compliance.rebuttal_blocked"


# --------------------------------------------------------------------------- #
# tolerant accessors (domain records or plain mappings)
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def _track(value: Any) -> str:
    return str(_value(value) or "")


def _dimension(value: Any) -> Dimension | None:
    if value is None:
        return None
    if isinstance(value, Dimension):
        return value
    try:
        return Dimension(str(value))
    except ValueError:
        return None


def _dim(claim: Any) -> Dimension | None:
    return _dimension(_attr(claim, "dimension", None))


def _status(claim: Any) -> str:
    return str(_value(_attr(claim, "status", "")) or "")


def _support(claim: Any) -> str:
    return str(_value(_attr(claim, "support", "support")) or "support")


def _claim_id(claim: Any) -> str:
    return str(_attr(claim, "claim_id", "") or "")


def _fact_class(claim: Any) -> str:
    return str(_attr(claim, "fact_class", "") or "")


def _validated(claim: Any) -> int | None:
    value = _attr(claim, "validated_anchor", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _opp_id(claim: Any) -> str:
    return str(_attr(claim, "opportunity_id", "") or "")


def _unique_claims(claims: Iterable[Any]) -> list[Any]:
    seen: set[int] = set()
    out: list[Any] = []
    for claim in claims:
        marker = id(claim)
        if marker in seen:
            continue
        seen.add(marker)
        out.append(claim)
    return out


def _weight(config: Config, track: str, dimension: str) -> int:
    try:
        return int(config.rubric.weight(track, dimension))
    except Exception:
        return 0


def _contribution(weight: int, anchor: int | None) -> float:
    if anchor is None:
        return 0.0
    return round(weight * anchor / 5.0, 4)


# --------------------------------------------------------------------------- #
# dimension scoring
# --------------------------------------------------------------------------- #
def _anchor_satisfied(
    score: int,
    spec: Any,
    support_claims: Sequence[Any],
    rebuttal_claims: Sequence[Any],
    config: Config,
    device_table: Any,
) -> tuple[bool, list[Any]]:
    if score == 0:
        if not bool(getattr(spec, "requires_rebuttal", False)):
            return False, []
        required = tuple(getattr(spec, "fact_classes", ()) or ())
        used = [
            c
            for c in rebuttal_claims
            if _validated(c) == 0 and (not required or _fact_class(c) in required)
        ]
        return (bool(used), used)

    used: list[Any] = []
    for fact_class in tuple(getattr(spec, "fact_classes", ()) or ()):
        hits = [c for c in support_claims if _fact_class(c) == fact_class]
        if not hits:
            return False, []
        used.extend(hits)
    any_of = tuple(getattr(spec, "any_of", ()) or ())
    if any_of:
        hits = [c for c in support_claims if _fact_class(c) in any_of]
        if not hits:
            return False, []
        used.extend(hits)
    used = _unique_claims(used)
    try:
        min_claims = int(getattr(spec, "min_claims", 1) or 1)
    except (TypeError, ValueError):
        min_claims = 1
    if len(used) < min_claims:
        return False, used
    device_level = int(getattr(spec, "device_table_level", 0) or 0)
    if device_level >= 4:
        gate = device_mod.gate_for_claims(
            device_level, used, config, device_table=device_table, strict=True
        )
        if not gate.ok:
            return False, used
    return True, used


def aggregate_dimension(
    dimension: Any,
    claims: Iterable[Any],
    config: Config,
    *,
    device_table: Any = None,
    documents: Mapping[str, Any] | None = None,
    cutoff: str | date | None = None,
) -> DimensionScore:
    """Highest evidence-supported anchor (0..5) for one dimension, or None."""
    dim = _dimension(dimension)
    if dim is None:
        return DimensionScore(Dimension.DIRECTION, None, (), (), None, ("UNKNOWN_DIMENSION",))
    claims = list(claims or ())
    conflict_claims = [
        c for c in claims if _dim(c) == dim and _status(c) == ClaimStatus.CONFLICT.value
    ]
    if conflict_claims:
        return DimensionScore(
            dim,
            None,
            tuple(sorted({_claim_id(c) for c in conflict_claims if _claim_id(c)})),
            (),
            Confidence.LOW,
            ("R_CONFLICT",),
        )

    usable = [
        c
        for c in claims
        if _dim(c) == dim
        and _status(c) in ("", ClaimStatus.ACCEPTED.value)
        and _validated(c) is not None
    ]
    if not usable:
        return DimensionScore(dim, None, (), (), None, ())

    support_claims = [c for c in usable if _support(c) == Support.SUPPORT.value]
    rebuttal_claims = [c for c in usable if _support(c) == Support.REBUTTAL.value]

    anchor: int | None = None
    contributing: list[Any] = []
    for candidate in range(5, -1, -1):
        spec = config.rubric.anchor(dim.value, candidate)
        if spec is None:
            continue
        ok, used = _anchor_satisfied(
            candidate, spec, support_claims, rebuttal_claims, config, device_table
        )
        if ok:
            anchor = candidate
            contributing = used or usable
            break

    if anchor is None:
        return DimensionScore(
            dim,
            None,
            tuple(sorted({_claim_id(c) for c in usable if _claim_id(c)})),
            tuple(sorted({_fact_class(c) for c in usable if _fact_class(c)})),
            confidence_mod.dimension_confidence(usable, documents or {}, config, cutoff=cutoff),
            ("NO_ANCHOR",),
        )

    notes = ("REBUTTAL_ANCHOR",) if anchor == 0 else ()
    fact_classes = tuple(sorted({_fact_class(c) for c in contributing if _fact_class(c)}))
    return DimensionScore(
        dim,
        anchor,
        tuple(sorted({_claim_id(c) for c in contributing if _claim_id(c)})),
        fact_classes,
        confidence_mod.dimension_confidence(contributing, documents or {}, config, cutoff=cutoff),
        notes,
    )


def _aggregate_required_modules(
    modules: Sequence[RequiredModule], claims: Sequence[Any], documents: Mapping[str, Any],
    config: Config, cutoff: str | date | None,
) -> DimensionScore:
    table = config.device_table
    rows = {row.row_no: row for row in table.rows} if table is not None else {}
    module_scores: dict[str, DimensionScore] = {}
    for module in modules:
        row = rows.get(module.device_row)
        bound: list[Any] = []
        if row is not None and table is not None and module.device_version == table.version:
            row_keys = {str(row.row_no), util.norm_for_match(row.model)}
            bound = [
                claim for claim in claims
                if _dim(claim) == Dimension.INTEGRATION
                and _attr(claim, "device_version") == module.device_version
                and util.norm_for_match(str(_attr(claim, "device_row") or "")) in row_keys
            ]
        module_scores[module.name] = aggregate_dimension(
            Dimension.INTEGRATION, bound, config, documents=documents, cutoff=cutoff,
        )

    levels = {name: score.anchor for name, score in module_scores.items()}
    known = {name: level for name, level in levels.items() if level is not None}
    if len(known) == len(levels):
        _, anchor = device_mod.weakest_required(known)
        notes = ("REBUTTAL_ANCHOR",) if anchor == 0 else ()
    else:
        anchor = None
        notes = ("REQUIRED_MODULE_PENDING",)
    has_conflict = any("R_CONFLICT" in score.notes for score in module_scores.values())
    confidence = None
    if has_conflict:
        notes += ("R_CONFLICT",)
        confidence = Confidence.LOW
    elif anchor is not None:
        confidence = confidence_mod.min_confidence(score.confidence for score in module_scores.values())
    return DimensionScore(
        dimension=Dimension.INTEGRATION,
        anchor=anchor,
        claim_ids=tuple(sorted({c for score in module_scores.values() for c in score.claim_ids})),
        fact_classes=tuple(sorted({f for score in module_scores.values() for f in score.fact_classes})),
        confidence=confidence,
        notes=notes,
        required_module_levels=levels,
    )


# --------------------------------------------------------------------------- #
# evidence helpers
# --------------------------------------------------------------------------- #
def _evidence_digest(claims: Sequence[Any]) -> str:
    accepted = [c for c in claims if _status(c) in ("", ClaimStatus.ACCEPTED.value)]
    payload = []
    for claim in sorted(accepted, key=lambda c: _claim_id(c)):
        entry = {
            "claim_id": _claim_id(claim),
            "document_id": str(_attr(claim, "document_id", "") or ""),
            "judgment_key": str(_attr(claim, "judgment_key", "") or ""),
            "fact_class": _fact_class(claim),
            "quote": util.norm_text(str(_attr(claim, "quote", "") or "")),
            "validated_anchor": _validated(claim),
        }
        if additional := _attr(claim, "additional_citations", ()):
            entry["additional_citations"] = [
                {"quote": util.norm_text(_attr(part, "quote", "")), "locator": _attr(part, "locator", "")}
                for part in additional
            ]
        payload.append(entry)
    return util.digest_obj(payload)


def _latest_evidence_date(claims: Sequence[Any], documents: Mapping[str, Any]) -> str | None:
    latest = None
    for claim in claims:
        if _status(claim) not in ("", ClaimStatus.ACCEPTED.value):
            continue
        doc = documents.get(str(_attr(claim, "document_id", "") or "")) if documents else None
        parsed = util.parse_date(_attr(doc, "publish_date", None)) if doc is not None else None
        if parsed is not None and (latest is None or parsed > latest):
            latest = parsed
    return latest.strftime(util.ISO_DATE) if latest else None


def _has_ban(claims: Sequence[Any]) -> bool:
    return any(
        _status(c) in ("", ClaimStatus.ACCEPTED.value) and _fact_class(c) == _BAN_FACT_CLASS
        for c in claims
    )


# --------------------------------------------------------------------------- #
# qualification
# --------------------------------------------------------------------------- #
def _parse_money(value: Any) -> float | None:
    direct = util.to_number(value)
    if direct is not None:
        return direct
    parsed = _parse_revenue_text(str(value or ""))
    return parsed.get("cny_100m") if parsed else None


def _parse_revenue_text(text: Any) -> dict[str, Any] | None:
    """Parse "2025年集团合并营收 12.5 亿元人民币" into qualification fields."""
    raw = util.norm_text(str(text or ""))
    if not raw:
        return None
    raw = re.sub(r"(?<=\d),(?=\d{3})", "", raw)  # 2,032.35 -> 2032.35
    amount: float | None = None
    match = re.search(r"(\d+(?:\.\d+)?)\s*亿元", raw)
    if match:
        amount = float(match.group(1))
    else:
        match = re.search(r"(\d+(?:\.\d+)?)\s*亿", raw)
        if match:
            amount = float(match.group(1))
        else:
            match = re.search(r"(\d+(?:\.\d+)?)\s*万元", raw)
            if match:
                amount = float(match.group(1)) / 10000.0
            else:
                match = re.search(r"(\d+(?:\.\d+)?)\s*元", raw)
                if match:
                    amount = float(match.group(1)) / 100000000.0
    if amount is None:
        return None
    currency = "CNY" if any(token in raw for token in ("人民币", "CNY", "RMB", "元")) else ""
    year_match = re.search(r"(20\d{2})\s*年", raw) or re.search(r"(20\d{2})", raw)
    fiscal_year = year_match.group(1) if year_match else ""
    scope = ""
    if "母公司" in raw or "单体" in raw:
        scope = "entity"
    elif "合并" in raw or "集团" in raw:
        scope = "group"
    return {
        "cny_100m": amount,
        "currency": currency,
        "fiscal_year": fiscal_year,
        "scope": scope,
    }


def _norm_year(value: Any) -> str:
    match = re.search(r"(20\d{2})", str(value or ""))
    return match.group(1) if match else ""


def _revenue_from_attrs(attrs: Mapping[str, Any]) -> dict[str, Any]:
    if not attrs:
        return {}
    raw = attrs.get("revenue_cny_100m")
    amount = _parse_money(raw)
    revenue: dict[str, Any] = {}
    if amount is not None:
        revenue.update(
            {
                "cny_100m": amount,
                "currency": str(attrs.get("revenue_currency") or ""),
                "fiscal_year": _norm_year(attrs.get("fiscal_year")),
                "scope": str(attrs.get("revenue_scope") or ""),
                "basis": "entity.attrs",
            }
        )
    elif raw not in (None, ""):
        revenue.update(
            {
                "cny_100m": None,
                "currency": str(attrs.get("revenue_currency") or ""),
                "fiscal_year": _norm_year(attrs.get("fiscal_year")),
                "scope": str(attrs.get("revenue_scope") or ""),
                "basis": "entity.attrs",
            }
        )
    return revenue


def _revenue_from_claims(claims: Sequence[Any]) -> dict[str, Any]:
    for claim in claims:
        if _status(claim) not in ("", ClaimStatus.ACCEPTED.value):
            continue
        if str(_attr(claim, "judgment_key", "") or "") != "PUR-GROUP-REVENUE":
            continue
        if _support(claim) == Support.REBUTTAL.value:
            continue
        text = f"{_attr(claim, 'fact', '')} {_attr(claim, 'quote', '')}"
        parsed = _parse_revenue_text(text)
        if parsed is None:
            return {"cny_100m": None, "basis": _claim_id(claim)}
        parsed["basis"] = _claim_id(claim)
        return parsed
    return {}


_CURRENCY_CNY = frozenset({"CNY", "RMB", "人民币", "元", "¥", "YUAN"})
_SCOPE_ALLOWED = frozenset(
    {"group", "entity", "合并", "单体", "集团", "母公司", "子", "group_or_entity", "consolidated", "standalone"}
)


def _qualification_detail(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Any], config: Config
) -> dict[str, Any]:
    """Internal: full qualification record (identity + revenue + basis)."""
    qual_conf = config.thresholds.get("qualification", {}) or {}
    track = _track(_attr(opportunity, "track", ""))
    result: dict[str, Any] = {
        "status": "pending",
        "reasons": [],
        "revenue": {},
        "identity": {},
        "track": track,
        "basis": [],
    }
    accepted = [c for c in claims or () if _status(c) in ("", ClaimStatus.ACCEPTED.value)]
    entity_track = _track(_attr(entity, "track", "")) if entity is not None else ""
    if entity is not None and entity_track and entity_track != track:
        result["status"] = "fail"
        result["reasons"] = ["TRACK_MISMATCH"]
        return result

    if track == Track.ACADEMIC.value:
        identity = str(_attr(entity, "identity_status", "") or "") if entity is not None else ""
        result["identity"] = {"source": "entity.identity_status", "value": identity}
        if bool(qual_conf.get("academic_requires_identity", True)):
            if identity == "verified":
                result["status"] = "pass"
                result["basis"] = ["entity.identity_status"]
            else:
                identity_claims = [
                    c
                    for c in accepted
                    if str(_attr(c, "judgment_key", "") or "") == "DIR-IDENTITY"
                    and _support(c) == Support.SUPPORT.value
                ]
                if identity_claims:
                    result["status"] = "pass"
                    result["basis"] = [cid for cid in (_claim_id(c) for c in identity_claims) if cid]
                    result["identity"] = {"source": "DIR-IDENTITY", "value": "claim"}
                elif identity == "ambiguous":
                    result["status"] = "pending"
                    result["reasons"] = ["IDENTITY_AMBIGUOUS"]
                elif (entity is not None
                      and _attr(entity, "canonical_name", "")
                      and _attr(entity, "primary_unit", "")):
                    # V2 §1: the input roster only needs name + unit to be
                    # disambiguated; a public homepage is an evidence upgrade,
                    # not an intake precondition.
                    result["status"] = "pass"
                    result["basis"] = ["entity.name+unit"]
                    result["reasons"] = ["IDENTITY_INPUT_DISAMBIGUATED"]
                else:
                    result["status"] = "pending"
                    result["reasons"] = ["IDENTITY_PENDING"]
        else:
            result["status"] = "pass"
        return result

    # industry / both tracks: revenue threshold
    revenue = _revenue_from_attrs(getattr(entity, "attrs", {}) or {}) if entity is not None else {}
    if not revenue:
        revenue = _revenue_from_claims(accepted)
    result["revenue"] = revenue
    if not revenue or revenue.get("cny_100m") is None:
        result["status"] = "pending"
        result["reasons"] = ["REVENUE_MISSING"]
        return result
    min_revenue = float(qual_conf.get("industry_min_revenue_cny_100m", 5.0))
    allowed_currency = str(qual_conf.get("industry_currency", "CNY") or "CNY").upper()
    min_year = str(qual_conf.get("industry_fiscal_year_min", "") or "")
    allowed_scope = str(qual_conf.get("industry_revenue_scope", "group_or_entity") or "group_or_entity")
    currency = str(revenue.get("currency") or "").upper()
    fiscal_year = str(revenue.get("fiscal_year") or "")
    scope = str(revenue.get("scope") or "")

    if not currency or currency not in {allowed_currency, "RMB", "人民币", "元", "¥", "YUAN"}:
        result["status"] = "pending"
        result["reasons"] = ["CURRENCY_MISSING" if not currency else "CURRENCY_NOT_CNY"]
        return result
    if not fiscal_year:
        result["status"] = "pending"
        result["reasons"] = ["FISCAL_YEAR_MISSING"]
        return result
    if min_year and fiscal_year < min_year:
        result["status"] = "pending"
        result["reasons"] = ["FISCAL_YEAR_STALE"]
        return result
    if not scope:
        result["status"] = "pending"
        result["reasons"] = ["SCOPE_MISSING"]
        return result
    if scope not in _SCOPE_ALLOWED:
        result["status"] = "pending"
        result["reasons"] = ["SCOPE_UNCLEAR"]
        return result
    if allowed_scope not in ("group_or_entity",) and scope != allowed_scope:
        result["status"] = "pending"
        result["reasons"] = ["SCOPE_OUT_OF_POLICY"]
        return result
    if float(revenue.get("cny_100m") or 0.0) >= min_revenue:
        result["status"] = "pass"
        result["basis"] = [str(revenue.get("basis") or "revenue")]
    else:
        result["status"] = "fail"
        result["reasons"] = ["REVENUE_BELOW_MIN"]
    return result


def qualification_detail(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Any], config: Config
) -> dict:
    """Full qualification record (identity / revenue / basis) for the verifier."""
    return _qualification_detail(opportunity, entity, claims, config)


def qualification_gate(
    opportunity: Opportunity, entity: Entity | None, claims: Sequence[Any], config: Config
) -> dict:
    """Return {"status": pass|fail|pending, "reasons": [...], "revenue": {...}}."""
    detail = _qualification_detail(opportunity, entity, claims, config)
    return {
        "status": detail["status"],
        "reasons": list(detail["reasons"]),
        "revenue": dict(detail.get("revenue") or {}),
    }


# --------------------------------------------------------------------------- #
# opportunity scoring
# --------------------------------------------------------------------------- #
def evaluate_opportunity(
    opportunity: Opportunity,
    claims: Sequence[Any],
    documents: Mapping[str, Any],
    config: Config,
    *,
    now: str | None = None,
    entity: Entity | None = None,
    cutoff: str | date | None = None,
) -> OpportunityScore:
    """Score one opportunity from its frozen accepted claims."""
    claims = list(claims or ())
    documents = documents or {}
    opp_id = str(_attr(opportunity, "opportunity_id", "") or "")
    run_id = str(_attr(opportunity, "run_id", "") or "")
    track = _track(_attr(opportunity, "track", ""))

    same = [c for c in claims if _opp_id(c) == opp_id]
    if not same and claims and all(not _opp_id(c) for c in claims):
        same = claims
    accepted = [c for c in same if _status(c) in ("", ClaimStatus.ACCEPTED.value)]

    dimensions: dict[str, DimensionScore] = {}
    conflict_dims: set[str] = set()
    modules = _attr(opportunity, "required_modules", ()) or ()
    for dim in DIMENSIONS:
        if dim == Dimension.INTEGRATION and modules:
            dim_score = _aggregate_required_modules(modules, same, documents, config, cutoff)
        else:
            dim_score = aggregate_dimension(
                dim, same, config, device_table=config.device_table, documents=documents, cutoff=cutoff,
            )
        if "R_CONFLICT" in tuple(dim_score.notes or ()):
            conflict_dims.add(dim.value)
        dimensions[dim.value] = dim_score

    missing = [dim for dim in DIMENSIONS if dimensions[dim.value].anchor is None]
    complete = not missing
    weights = {dim.value: _weight(config, track, dim.value) for dim in DIMENSIONS}
    contributions = {
        dim.value: _contribution(weights[dim.value], dimensions[dim.value].anchor)
        for dim in DIMENSIONS
    }
    closed_value = float(sum(contributions.values()))
    if complete:
        s: float | None = round(closed_value, 4)
        l: float | None = None
        u: float | None = None
        coverage = 1.0
    else:
        missing_values = {m.value for m in missing}
        l = round(
            sum(contributions[dim.value] for dim in DIMENSIONS if dim.value not in missing_values), 4
        )
        missing_weight = sum(weights[m.value] for m in missing)
        u = round(l + missing_weight, 4)
        s = None
        coverage = round(1.0 - (u - l) / 100.0, 4)

    has_conflict = bool(conflict_dims)
    has_ban = _has_ban(accepted)
    qualification = qualification_gate(opportunity, entity, same, config)
    qual_status = str(qualification.get("status") or "pending")
    opp_conf = confidence_mod.opportunity_confidence(
        dimensions, missing=not complete, conflict=has_conflict, banned=has_ban
    )

    latest = _latest_evidence_date(accepted, documents)
    pain_anchor = dimensions[Dimension.PAIN.value].anchor or 0
    compliance_anchor = dimensions[Dimension.COMPLIANCE.value].anchor
    risk_codes: list[str] = []
    if has_ban:
        risk_codes.append("COM-BLOCKED")
    for dim in sorted(conflict_dims):
        risk_codes.append(f"R_CONFLICT:{dim}")
    if qual_status == "fail":
        risk_codes.append("QUALIFICATION_FAIL")
    elif qual_status == "pending":
        risk_codes.append("QUALIFICATION_PENDING")
    if compliance_anchor is None or compliance_anchor <= 1:
        risk_codes.append("COMPLIANCE_LOW")
    compliance_risk = 8 * (1 if has_ban else 0) + 4 * len(conflict_dims)
    compliance_risk += 6 if qual_status == "fail" else (2 if qual_status == "pending" else 0)
    compliance_risk += 1 if (compliance_anchor is None or compliance_anchor <= 1) else 0

    reasons: list[str] = []
    for dim in missing:
        reasons.append(f"MISSING:{dim.value}")
    for dim in sorted(conflict_dims):
        reasons.append(f"CONFLICT:{dim}")
    if has_ban:
        reasons.append("BAN:compliance.rebuttal_blocked")
    reasons.append(f"QUALIFICATION:{qual_status}")
    reasons.append(f"WINDOW:{str(_value(_attr(opportunity, 'window_status', 'unknown')) or 'unknown')}")

    digest = _evidence_digest(same)
    if modules:
        digest = util.digest_obj({"claims": digest, "required_modules": [
            (module.name, module.device_version, module.device_row) for module in modules
        ]})
    score = OpportunityScore(
        score_id=util.make_id("SC", run_id, opp_id, digest),
        run_id=run_id,
        opportunity_id=opp_id,
        track=Track(track) if track in {t.value for t in Track} else Track.ACADEMIC,
        dimensions=dimensions,
        s=s,
        l=l,
        u=u,
        coverage=coverage,
        confidence=opp_conf,
        complete=complete,
        reasons=tuple(reasons),
        risk=tuple(risk_codes),
        qualification=qualification,
        window_status=str(_value(_attr(opportunity, "window_status", "unknown")) or "unknown"),
        evidence_digest=digest,
        config_digest=str(getattr(config, "digest", "") or ""),
        ordering={
            "total": s,
            "confidence_rank": opp_conf.rank if opp_conf else 0,
            "latest_evidence_date": latest,
            "pain": pain_anchor,
            "compliance_risk": compliance_risk,
            "opportunity_id": opp_id,
            "formal": s is not None,
        },
        computed_at=now or "",
    )
    if workflow_enabled(config, track):
        verified_claims = [claim for claim in same if isinstance(claim, Claim)]
        parallel = parallel_workflow_enabled(config)
        if track == Track.ACADEMIC.value:
            score.academic_workflow = evaluate_academic_workflow(
                opportunity, verified_claims, documents, score,
                task_classes=config.thresholds.get("qualification.academic_hard_gate_fact_classes", ()),
                cutoff=cutoff, entity=entity, parallel=parallel,
            )
        elif track == Track.INDUSTRY.value:
            score.industry_workflow = evaluate_industry_workflow(
                opportunity, entity, verified_claims, documents, score, cutoff=cutoff, parallel=parallel,
            )
    return score


def evaluate_run(
    opportunities: Iterable[Opportunity],
    claims_by_opp: Mapping[str, Sequence[Any]],
    documents: Mapping[str, Any],
    config: Config,
    *,
    now: str | None = None,
    entities: Mapping[str, Entity] | None = None,
    cutoff: str | date | None = None,
) -> dict[str, OpportunityScore]:
    """Score every opportunity of a run; returns ``{opportunity_id: score}``."""
    out: dict[str, OpportunityScore] = {}
    for opportunity in opportunities or ():
        opp_id = str(_attr(opportunity, "opportunity_id", "") or "")
        claims = list((claims_by_opp or {}).get(opp_id, ()))
        entity = None
        if entities:
            entity = entities.get(str(_attr(opportunity, "entity_id", "") or ""))
        out[opp_id] = evaluate_opportunity(
            opportunity, claims, documents, config, now=now, entity=entity, cutoff=cutoff,
        )
    return out


__all__ = [
    "aggregate_dimension",
    "evaluate_opportunity",
    "evaluate_run",
    "qualification_detail",
    "qualification_gate",
]
