"""Traceable appointment checks that preserve the original evaluation unit."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta, timezone
from urllib.parse import urlsplit

from .. import util
from ..config import Policy
from ..domain import AccessLevel, DocumentVersion, Entity, ToolObservation, Track
from ..tools.connectors.academic_portal import campus_root, institution_labels

AFFILIATION_SCOPE = "affiliation_diagnosis"
_CANDIDATE_LIMIT = 2
_TITLE_SEPARATORS = re.compile(r"\s*-{2,}\s*|\s+-\s+|[｜|·—：:]")
_ROLE = r"(?:副教授|助理教授|教授|副研究员|助理研究员|研究员|讲师|博士生导师|工程师)"
_UNIT = r"[\u3400-\u9fff]{2,36}?(?:大学|研究院|研究所|学院|研究中心|实验室|所)"
_YEAR = r"(?:19|20)\d{2}(?:\s*[./年]\s*(?:0?[1-9]|1[0-2])(?!\d)月?|\s*年)?"
_RANGE = re.compile(
    rf"^\s*(?:\(\d{{1,2}}\)\s*)?(?P<start>{_YEAR})\s*(?:-+|[–—~至])\s*"
    rf"(?P<end>至今|现在|目前|今|{_YEAR})\s*[:：,，]?\s*(?P<body>[^。；;]{{4,125}})"
)
_CURRENT = re.compile(r"(?:^|[。；;，,])\s*(?:目前任职于|现任职于|现任|目前任|现为)\s*(?P<body>[^。；;]{4,100})")
_APPOINTMENT = re.compile(
    rf"(?:^|[,，]\s*)(?:任职于|担任|任)?\s*(?P<unit>{_UNIT})"
    rf"[^,，;；。]{{0,18}}?{_ROLE}"
)
_TITLE_NAME_PREFIX = re.compile(r"^\s*(?:导师姓名|教师姓名|姓名|报告人)\s*[:：]?\s*")


@dataclass(frozen=True)
class AffiliationCandidate:
    """A rejected official discovery hit eligible for diagnostic reading."""

    candidate_id: str
    observation_id: str
    url: str
    title: str


@dataclass(frozen=True)
class AffiliationDiagnosis:
    """An explicit current and former appointment in one retained original."""

    document_id: str
    current_unit: str
    current_since: str
    current_quote: str
    current_line: int
    previous_unit: str
    previous_until: str
    previous_quote: str
    previous_line: int
    input_period_closed: bool


def _subject_title(title: str, names: set[str]) -> bool:
    label = _TITLE_NAME_PREFIX.sub("", util.nfkc(title))
    heading = _TITLE_SEPARATORS.split(label, maxsplit=1)[0]
    return util.norm_for_match(heading).casefold() in names


def academic_affiliation_candidates(
    entity: Entity, observations: Sequence[ToolObservation], policy: Policy | None = None,
) -> tuple[AffiliationCandidate, ...]:
    """Recover official, exact-name leads from filtered search observations.

    Args:
        entity: Academic subject and input unit fixed for this evaluation.
        observations: Ledger observations already scoped to one opportunity.
        policy: Current restrictions for the diagnostics route, when available.

    Returns:
        Up to two HTTPS candidate URLs with stable IDs tied to the archived hit.
    """
    if entity.track is not Track.ACADEMIC or not entity.primary_unit:
        return ()
    labels = (entity.canonical_name, *entity.aliases)
    names = {util.norm_for_match(name).casefold() for name in labels if name}
    candidates: dict[str, AffiliationCandidate] = {}
    for observation in observations:
        if (observation.run_id != entity.run_id
                or observation.tool not in {"search_records", "search_papers"}):
            continue
        for result in (getattr(observation, "actual_params", None) or {}).get("relevance_rejected", ()):
            if (not isinstance(result, Mapping) or result.get("source_id") != "S29"
                    or result.get("reason") != "target_unit_missing"):
                continue
            title, url = result.get("title"), result.get("url")
            if (not isinstance(title, str) or not isinstance(url, str)
                    or not _subject_title(title, names)):
                continue
            try:
                parts = urlsplit(url)
                if (parts.scheme == "http" and parts.port in (None, 80)
                        and not (parts.username or parts.password)):
                    parts = parts._replace(scheme="https", netloc=parts.hostname or "")
                url = parts.geturl()
            except ValueError:
                continue
            if not campus_root(url, policy) or parts.query or parts.fragment:
                continue
            key = util.url_key(url)
            if not key or key in candidates:
                continue
            candidates[key] = AffiliationCandidate(
                util.make_id("AFF", entity.run_id, observation.observation_id, key),
                observation.observation_id, url, title,
            )
            if len(candidates) == _CANDIDATE_LIMIT:
                return tuple(candidates.values())
    return tuple(candidates.values())


def _names_same_unit(left: str, right: str) -> bool:
    left_keys = {util.norm_for_match(name) for name in institution_labels(left)}
    right_keys = {util.norm_for_match(name) for name in institution_labels(right)}
    if left_keys.intersection(right_keys):
        return True
    # CAS appointment tables use the umbrella abbreviation and may shorten a named institute.
    prefix = re.compile(r"^(?:中科院|中国科学院)")
    if not (prefix.match(left) and prefix.match(right)
            and left.endswith("所") and right.endswith("所")):
        return False
    names = sorted((prefix.sub("", left), prefix.sub("", right)), key=len)
    short, long = names
    if not (5 <= len(short) <= len(long) <= len(short) + 5 and short[:2] == long[:2]):
        return False
    letters = iter(long)
    return all(letter in letters for letter in short)


def _year_month(value: str) -> tuple[int, int]:
    parts = re.findall(r"\d+", value)
    return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0


def classify_academic_affiliation(
    document: DocumentVersion, text: str, entity: Entity, cutoff: str,
) -> AffiliationDiagnosis | None:
    """Recognize explicit appointments in a retained candidate's named profile.

    Args:
        document: Source snapshot tagged by the diagnostic read workflow.
        text: Original archived text, before any model paraphrase.
        entity: Evaluated subject whose input unit remains unchanged.
        cutoff: Assessment cutoff in project date format.

    Returns:
        Current appointment and any explicitly closed input-unit period, or None.
    """
    deadline = util.parse_date(cutoff)
    released = util.parse_date(document.publish_date)
    fetched = util.parse_datetime(document.fetched_at)
    if not released and fetched and fetched.tzinfo:
        released = fetched.astimezone(timezone(timedelta(hours=8))).date()
    if (entity.track is not Track.ACADEMIC or document.run_id != entity.run_id or not deadline
            or (released and released > deadline) or not entity.primary_unit
            or document.source_id != "S29" or not campus_root(document.url)
            or document.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
            or document.identifiers.get("candidate_scope") != AFFILIATION_SCOPE):
        return None
    labels = (entity.canonical_name, *entity.aliases)
    names = {util.norm_for_match(name).casefold() for name in labels if name}
    lines = text.splitlines()
    latest_month = (deadline.year, deadline.month)
    for index, heading in enumerate(lines):
        if not _subject_title(heading, names):
            continue
        past, current = [], []
        for number, line in enumerate(lines[index:index + 20], start=index + 1):
            normalized = util.norm_text(line)
            if (number > index + 1 and _TITLE_NAME_PREFIX.match(normalized)
                    and not _subject_title(normalized, names)):
                break
            if len(normalized) > 250:
                continue
            if timeline := _RANGE.match(normalized):
                appointment = _APPOINTMENT.search(timeline["body"])
                started = _year_month(timeline["start"])
                if appointment is None or started > latest_month:
                    continue
                if timeline["end"] in {"今", "至今", "现在", "目前"}:
                    current.append((appointment["unit"], timeline["start"], line.strip(), number))
                elif started <= _year_month(timeline["end"]) <= latest_month:
                    past.append((appointment["unit"], timeline["end"], line.strip(), number))
            elif now := _CURRENT.search(normalized):
                if appointment := _APPOINTMENT.search(now["body"]):
                    current.append((appointment["unit"], "", line.strip(), number))
        active_units = {row[0] for row in current}
        if len(active_units) != 1:
            continue
        active = current[0]
        if _names_same_unit(active[0], entity.primary_unit):
            continue
        previous = next((row for row in past if _names_same_unit(row[0], entity.primary_unit)),
                        None)
        if previous and active[1] and _year_month(active[1]) < _year_month(previous[1]):
            # Overlapping roles may be concurrent. Preserve uncertainty on the original scope.
            previous = None
        return AffiliationDiagnosis(
            document.document_id, *active, *(previous or ("", "", "", 0)),
            input_period_closed=previous is not None,
        )
    return None
