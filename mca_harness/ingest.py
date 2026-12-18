"""名单受理（ingest）: workbook / pasted-text -> entities, opportunities, receipt.

Implements ``docs/CONTRACTS.md`` §6.1.  The module is deliberately pure: it
reads an input carrier, normalises rows into :class:`mca_harness.domain.Entity`
records, performs deterministic de-duplication / clarification / unsupported
classification, applies the documented large-batch stratified sampling and
returns an :class:`IngestResult` together with a *closed* receipt
(``raw_rows == valid + duplicates + clarify + unsupported``).  It never touches
the ledger, the clock or the network; the caller persists the result.

Two input families are recognised:

* academic rosters -- the four sheets ``材料领域院士 / 大杰青 / 大长江 / 大千人``
  or any single table whose header contains ``姓名`` plus unit/direction/title/
  source columns (``materials_talent_roster*.xlsx`` and the assistant table are
  accepted);
* enterprise rosters -- any sheet whose header contains ``企业全称``.

Sheets whose title names a supplier / partner-customer / benchmark list
(``供应商``、``合作客户``、``对标``…) are accepted as input but recorded as
*unsupported* rows, as required by 业务设计 §1.

The only third-party dependency is ``openpyxl`` (optional; a clear
:class:`mca_harness.errors.InputError` is raised when it is missing).  Pasted
text / CSV / TSV need no third-party package.
"""

from __future__ import annotations

import csv
import io
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from . import util
from .domain import Entity, Opportunity, RequiredModule, ResearchStatus, Run, Track, WindowStatus
from .errors import InputError

__all__ = [
    "SamplingConfig",
    "IngestResult",
    "ingest_workbook",
    "ingest_text",
    "detect_track",
]

# --------------------------------------------------------------------------- #
# constants
# --------------------------------------------------------------------------- #
ACADEMIC_SHEET_TITLES: tuple[str, ...] = ("材料领域院士", "大杰青", "大长江", "大千人")

#: sheet-name fragments that mark an explicitly *unsupported* roster family
UNSUPPORTED_SHEET_HINTS: tuple[str, ...] = (
    "供应商", "合作客户", "对标", "客户名单", "渠道商", "经销商", "厂商客户",
)

_HEADER_SCAN_LIMIT = 15          # rows scanned for the header line
_DEFAULT_DIRECTION = "未标注方向"
_DEFAULT_THRESHOLD = 100
_DEFAULT_FIRST_CHECK = 20
_DEFAULT_LOW_PUBLICITY_QUOTA = 4
_DEFAULT_SEED = 20261125

#: canonical academic column -> accepted header spellings (normalised)
_ACADEMIC_COLUMNS: dict[str, tuple[str, ...]] = {
    "name": ("姓名", "名字", "学者姓名", "专家姓名", "人员姓名"),
    "unit": ("单位", "工作单位", "所在单位", "单位名称", "任职单位"),
    "research_field": ("研究领域", "研究方向", "专业方向", "领域"),
    "profile_url": ("官方主页", "教师主页", "官方主页链接"),
    "title": ("正式称号或学部", "称号", "学部", "人才称号", "正式称号"),
    "age": ("年龄(岁)", "年龄"),
    "birth_year": ("出生年", "出生年份"),
    "selected_year": ("入选或获批年", "入选年", "获批年", "入选年份"),
    "unit_scope": ("单位口径",),
    "primary_source": ("主来源", "主要来源", "来源"),
    "supplementary_source": ("补充来源",),
    "verification_status": ("核验状态", "核验"),
    "remarks": ("备注", "说明"),
    "required_modules": ("一期必需模块", "required_modules"),
}

_INDUSTRY_COLUMNS: dict[str, tuple[str, ...]] = {
    "name": ("企业全称", "企业名称", "公司全称", "公司名称", "名称"),
    "main_direction": ("主材料方向", "主方向"),
    "sub_direction": ("细分方向",),
    "products": ("代表材料或产品", "代表产品", "代表材料"),
    "related": ("关联方向",),
    "progress": ("材料进展(公开披露)", "材料进展"),
    "location": ("企业所在地", "所在地", "注册地"),
    "stock_code": ("证券代码", "股票代码"),
    "revenue": ("2025合并营收(亿元)", "2025合并营收", "合并营收", "营收(亿元)", "营收", "营业收入"),
    "scale_basis": ("规模口径",),
    "revenue_basis": ("年报或规模依据", "规模依据"),
    "progress_basis": ("材料进展依据",),
    "required_modules": ("一期必需模块", "required_modules"),
}

#: academic columns that make a header a *plausible* academic roster header
_ACADEMIC_SUPPORT_COLUMNS = ("unit", "research_field", "title", "primary_source",
                             "supplementary_source", "unit_scope")

#: industry columns that make a header a *plausible* enterprise header
_INDUSTRY_SUPPORT_COLUMNS = ("main_direction", "stock_code", "revenue",
                             "scale_basis", "location", "sub_direction")


# --------------------------------------------------------------------------- #
# public data structures
# --------------------------------------------------------------------------- #
@dataclass
class SamplingConfig:
    """Configurable first-round sampling (业务设计 §1 “100/20/4” defaults)."""

    enabled: bool = True
    threshold: int = _DEFAULT_THRESHOLD
    first_check: int = _DEFAULT_FIRST_CHECK
    low_publicity_quota: int = _DEFAULT_LOW_PUBLICITY_QUOTA
    seed: int = _DEFAULT_SEED


@dataclass
class IngestResult:
    """Result of one intake call (frozen data, no ledger writes)."""

    receipt: dict
    entities: list[Entity] = field(default_factory=list)
    opportunities: list[Opportunity] = field(default_factory=list)
    clarify_rows: list[dict] = field(default_factory=list)
    unsupported_rows: list[dict] = field(default_factory=list)
    duplicate_rows: list[dict] = field(default_factory=list)
    not_sampled: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def sampled_entity_ids(self) -> list[str]:
        return [opp.entity_id for opp in self.opportunities]


# --------------------------------------------------------------------------- #
# internal carriers
# --------------------------------------------------------------------------- #
@dataclass
class _Sheet:
    title: str
    rows: list[tuple[str, ...]]


@dataclass
class _Row:
    """One normalised input data row (before de-duplication)."""

    kind: str                     # "academic" | "industry"
    sheet: str
    row_no: int                   # 1-based Excel row number
    values: dict[str, str] = field(default_factory=dict)
    raw: tuple[str, ...] = ()

    def get(self, key: str) -> str:
        return self.values.get(key, "")


# --------------------------------------------------------------------------- #
# small text helpers (deterministic, no locale dependence)
# --------------------------------------------------------------------------- #
_WS_RE = re.compile(r"\s+")


def _norm(value: Any) -> str:
    """NFKC + whitespace-stripped text used for identity keys and headers."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value))
    return _WS_RE.sub("", text).strip()


def _clean(value: Any) -> str:
    """Display-preserving cleaning: keep Chinese punctuation, collapse blanks."""
    if value is None:
        return ""
    text = str(value).replace("\r\n", "\n").replace("\r", "\n")
    return _WS_RE.sub(" ", text).strip()


def _int_or_none(value: Any) -> int | None:
    text = _norm(value)
    if not text:
        return None
    match = re.search(r"\d{4}", text)
    if match:
        return int(match.group(0))
    match = re.search(r"\d+", text)
    return int(match.group(0)) if match else None


def _float_or_none(value: Any) -> float | None:
    text = _norm(value)
    if not text:
        return None
    text = text.replace(",", "").replace("，", "")
    match = re.search(r"-?\d+(?:\.\d+)?", text)
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:  # pragma: no cover - regex guarantees a number
        return None


def _parse_revenue_scope(header_notes: str) -> str:
    """“合并”=group / “单体”=entity (CONTRACTS §6.1)."""
    text = _norm(header_notes)
    if "单体" in text:
        return "entity"
    if "合并" in text:
        return "group"
    return "group"  # documented default for the enterprise roster


def _is_unsupported_sheet(title: str) -> bool:
    text = _norm(title)
    return any(hint in text for hint in UNSUPPORTED_SHEET_HINTS)


def _norm_track(track: Any) -> str:
    if isinstance(track, Track):
        return track.value
    text = str(track or "").strip().lower()
    if text in ("academic", "学术", "学术客户", "aca"):
        return "academic"
    if text in ("industry", "产业", "产业客户", "ind"):
        return "industry"
    raise InputError(f"track 必须是 academic 或 industry，收到：{track!r}")


def _track_code(track: str) -> str:
    return "ACA" if track == "academic" else "IND"


# --------------------------------------------------------------------------- #
# optional openpyxl
# --------------------------------------------------------------------------- #
def _import_openpyxl():
    try:  # pragma: no cover - exercised only when the dependency is absent
        import openpyxl  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise InputError(
            "导入 .xlsx 名单需要 openpyxl；请先安装 openpyxl，"
            "或把名单另存为 CSV/TSV 后用 ingest_text 受理。"
        ) from exc
    return openpyxl


# --------------------------------------------------------------------------- #
# header detection
# --------------------------------------------------------------------------- #
def _match_column(cell: str, columns: Mapping[str, tuple[str, ...]]) -> str | None:
    """Return the canonical column key for one header cell (best effort)."""
    text = _norm(cell)
    if not text:
        return None
    for key, aliases in columns.items():
        for alias in aliases:
            target = _norm(alias)
            if text == target:
                return key
    # tolerate decorated headers such as “企业全称 · 点击核验” / “营收（亿元）”
    for key, aliases in columns.items():
        for alias in aliases:
            target = _norm(alias)
            if len(target) >= 4 and (text.startswith(target) or target.startswith(text)):
                return key
    return None


def _map_header(row: Sequence[str], columns: Mapping[str, tuple[str, ...]]) -> dict[str, int]:
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(row):
        key = _match_column(cell, columns)
        if key is not None and key not in mapping:
            mapping[key] = idx
    return mapping


def _scan_header(sheet: _Sheet, columns: Mapping[str, tuple[str, ...]],
                 required: str, support: Sequence[str]) -> tuple[int, dict[str, int]] | None:
    for idx, row in enumerate(sheet.rows[:_HEADER_SCAN_LIMIT]):
        if not any(_norm(cell) for cell in row):
            continue
        mapping = _map_header(row, columns)
        if required not in mapping:
            continue
        if any(key in mapping for key in support):
            return idx, mapping
    return None


def _classify_sheet(sheet: _Sheet) -> tuple[str, int | None, dict[str, int], str]:
    """Return ``(kind, header_row, column_map, note)`` for one sheet.

    ``kind`` is one of ``academic`` / ``industry`` / ``unsupported`` / ``ignore``.
    """
    title = _norm(sheet.title)
    if any(name in title for name in ACADEMIC_SHEET_TITLES):
        found = _scan_header(sheet, _ACADEMIC_COLUMNS, "name", _ACADEMIC_SUPPORT_COLUMNS)
        if found:
            return "academic", found[0], found[1], "academic-sheet"
        # titled roster sheet whose header is decorated beyond recognition:
        # fall back to the first row containing the person-name column
        for idx, row in enumerate(sheet.rows[:_HEADER_SCAN_LIMIT]):
            mapping = _map_header(row, _ACADEMIC_COLUMNS)
            if "name" in mapping:
                return "academic", idx, mapping, "academic-sheet-fallback"
        return "ignore", None, {}, "titled-sheet-without-header"
    if _is_unsupported_sheet(sheet.title):
        idx, mapping = _first_header_like(sheet)
        return "unsupported", idx, mapping, "supplier-or-benchmark-list"
    found = _scan_header(sheet, _INDUSTRY_COLUMNS, "name", _INDUSTRY_SUPPORT_COLUMNS)
    if found:
        return "industry", found[0], found[1], "enterprise-sheet"
    # weak enterprise header: a lone “企业全称” column (e.g. pasted name list)
    for idx, row in enumerate(sheet.rows[:_HEADER_SCAN_LIMIT]):
        mapping = _map_header(row, _INDUSTRY_COLUMNS)
        if "name" in mapping and len([cell for cell in row if _norm(cell)]) <= 2:
            return "industry", idx, mapping, "enterprise-header-weak"
    found = _scan_header(sheet, _ACADEMIC_COLUMNS, "name", _ACADEMIC_SUPPORT_COLUMNS)
    if found:
        return "academic", found[0], found[1], "single-academic-table"
    # weak academic header: a lone “姓名” column (e.g. pasted name list)
    for idx, row in enumerate(sheet.rows[:_HEADER_SCAN_LIMIT]):
        mapping = _map_header(row, _ACADEMIC_COLUMNS)
        if "name" in mapping and len([cell for cell in row if _norm(cell)]) <= 2:
            return "academic", idx, mapping, "academic-header-weak"
    return "ignore", None, {}, "not-a-roster"


def _first_header_like(sheet: _Sheet) -> tuple[int | None, dict[str, int]]:
    name_tokens = ("姓名", "名称", "单位", "企业")
    for idx, row in enumerate(sheet.rows[:_HEADER_SCAN_LIMIT]):
        cells = [_norm(cell) for cell in row]
        if any(token in cell for cell in cells for token in name_tokens):
            mapping = _map_header(row, _ACADEMIC_COLUMNS)
            mapping.update({k: v for k, v in _map_header(row, _INDUSTRY_COLUMNS).items()
                            if k not in mapping})
            return idx, mapping
    return None, {}


# --------------------------------------------------------------------------- #
# data rows
# --------------------------------------------------------------------------- #
def _iter_data_rows(sheet: _Sheet, header_row: int | None) -> Iterable[tuple[int, tuple[str, ...]]]:
    """Yield ``(1-based row number, cells)`` for non-empty rows after the header."""
    start = (header_row + 1) if header_row is not None else 0
    for idx in range(start, len(sheet.rows)):
        row = sheet.rows[idx]
        if not any(_norm(cell) for cell in row):
            continue
        yield idx + 1, row


def _cell(row: Sequence[str], mapping: Mapping[str, int], key: str) -> str:
    idx = mapping.get(key)
    if idx is None or idx >= len(row):
        return ""
    return _clean(row[idx])


def _to_row(kind: str, sheet_title: str, row_no: int, raw: Sequence[str],
            mapping: Mapping[str, int]) -> _Row:
    if kind == "academic":
        values = {
            "name": _cell(raw, mapping, "name"),
            "unit": _cell(raw, mapping, "unit"),
            "research_field": _cell(raw, mapping, "research_field"),
            "profile_url": _cell(raw, mapping, "profile_url"),
            "title": _cell(raw, mapping, "title"),
            "age": _cell(raw, mapping, "age"),
            "birth_year": _cell(raw, mapping, "birth_year"),
            "selected_year": _cell(raw, mapping, "selected_year"),
            "unit_scope": _cell(raw, mapping, "unit_scope"),
            "primary_source": _cell(raw, mapping, "primary_source"),
            "supplementary_source": _cell(raw, mapping, "supplementary_source"),
            "verification_status": _cell(raw, mapping, "verification_status"),
            "remarks": _cell(raw, mapping, "remarks"),
        }
    else:
        values = {
            "name": _cell(raw, mapping, "name"),
            "main_direction": _cell(raw, mapping, "main_direction"),
            "sub_direction": _cell(raw, mapping, "sub_direction"),
            "products": _cell(raw, mapping, "products"),
            "related": _cell(raw, mapping, "related"),
            "progress": _cell(raw, mapping, "progress"),
            "location": _cell(raw, mapping, "location"),
            "stock_code": _cell(raw, mapping, "stock_code"),
            "revenue": _cell(raw, mapping, "revenue"),
            "scale_basis": _cell(raw, mapping, "scale_basis"),
            "revenue_basis": _cell(raw, mapping, "revenue_basis"),
            "progress_basis": _cell(raw, mapping, "progress_basis"),
        }
    values["required_modules"] = _cell(raw, mapping, "required_modules")
    return _Row(kind=kind, sheet=sheet_title, row_no=row_no, values=values,
                raw=tuple(_clean(cell) for cell in raw))


# --------------------------------------------------------------------------- #
# workbook reading
# --------------------------------------------------------------------------- #
def _read_workbook(path: str | Path) -> tuple[list[_Sheet], str, str]:
    openpyxl = _import_openpyxl()
    p = Path(path)
    if not p.exists():
        raise InputError(f"名单文件不存在：{p}")
    if p.suffix.lower() not in (".xlsx", ".xlsm", ".xltx"):
        raise InputError(f"不支持的工作簿扩展名 {p.suffix!r}；请用 .xlsx 或改用 ingest_text。")
    try:
        workbook = openpyxl.load_workbook(str(p), data_only=True, read_only=False)
    except Exception as exc:  # noqa: BLE001 - surface any openpyxl failure as input error
        raise InputError(f"无法读取工作簿 {p}: {exc}") from exc
    sheets: list[_Sheet] = []
    try:
        for worksheet in workbook.worksheets:
            rows: list[tuple[str, ...]] = []
            for row in worksheet.iter_rows(values_only=True):
                rows.append(tuple("" if cell is None else str(cell) for cell in row))
            sheets.append(_Sheet(title=str(worksheet.title), rows=rows))
    finally:
        workbook.close()
    return sheets, util.sha256_file(p), str(p)


# --------------------------------------------------------------------------- #
# pasted-text / CSV parsing
# --------------------------------------------------------------------------- #
_TEXT_TOKEN_RE = re.compile(r"[\s,，、;；|]+")


def _read_text_rows(text: str) -> tuple[list[_Sheet], str]:
    """Parse pasted text into a single synthetic sheet.

    Tab separated -> TSV; otherwise ASCII/full-width comma separated -> CSV;
    otherwise free-form "姓名 单位 方向" tokens.  A header row is preserved when
    present; headerless input is handled by :func:`ingest_text`.
    """
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    digest = util.sha256_text(raw)
    lines = [line for line in raw.split("\n")]
    if not any(line.strip() for line in lines):
        raise InputError("粘贴文本为空，无法受理名单。")
    tsv = any("\t" in line for line in lines if line.strip())
    csv_hint = (not tsv) and any("," in line or "，" in line for line in lines if line.strip())
    rows: list[tuple[str, ...]] = []
    if tsv:
        reader = csv.reader(io.StringIO(raw), delimiter="\t")
        for cells in reader:
            if any(_norm(cell) for cell in cells):
                rows.append(tuple(cells))
    elif csv_hint:
        normalized = raw.replace("，", ",").replace("；", ";")
        reader = csv.reader(io.StringIO(normalized), delimiter=",")
        for cells in reader:
            if any(_norm(cell) for cell in cells):
                rows.append(tuple(cells))
    else:
        for line in lines:
            stripped = line.strip()
            if not stripped:
                continue
            cells = tuple(part for part in _TEXT_TOKEN_RE.split(stripped) if part)
            rows.append(cells or (stripped,))
    return [_Sheet(title="粘贴文本", rows=rows)], digest


# --------------------------------------------------------------------------- #
# de-duplication and clarification
# --------------------------------------------------------------------------- #
def _birth_key(row: _Row) -> int | None:
    return _int_or_none(row.get("birth_year"))


def _academic_candidate_rank(row: _Row) -> tuple[bool, bool, bool, int]:
    return (
        bool(row.get("unit")),
        "已核实" in _norm(row.get("verification_status")),
        bool(row.get("profile_url")),
        sum(bool(row.get(field)) for field in ("research_field", "primary_source"))
        + int(_birth_key(row) is not None),
    )


def _split_academic(rows: Sequence[_Row]) -> tuple[list[_Row], list[dict], list[dict]]:
    """Return ``(valid_rows, duplicate_rows, clarify_rows)`` for an academic roster.

    Rules (CONTRACTS §6.1 + technical design §1.2):

    * identical ``(规范姓名, 规范单位)`` -> keep the strongest row and record duplicates;
    * same name, different units: if every row carries a birth year and they are
      identical the rows describe one person with several affiliations (merged,
      later rows become duplicates); distinct birth years describe different
      people (kept separately); remaining candidates are ranked by supplied
      affiliation, verification status, and available source details;
    * rows explicitly marked ``存疑`` are clarified and excluded from merging.
    """
    clarify: list[dict] = []
    groupable: list[_Row] = []
    for row in rows:
        if not row.get("name"):
            clarify.append(_clarify_payload(row, "缺少姓名", "name"))
            continue
        flag = _norm(row.get("verification_status")) + "|" + _norm(row.get("remarks"))
        if "存疑" in flag:
            clarify.append(_clarify_payload(row, "身份或材料贡献存疑，待核（原表标注“存疑”）", "verification_status"))
            continue
        groupable.append(row)

    groups: dict[str, list[_Row]] = {}
    order: list[str] = []
    for row in groupable:
        key = _norm(row.get("name"))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(row)

    valid: list[_Row] = []
    duplicates: list[dict] = []
    for key in order:
        rows_by_unit: dict[str, list[_Row]] = {}
        for row in groups[key]:
            rows_by_unit.setdefault(_norm(row.get("unit")), []).append(row)
        unique: list[_Row] = []
        for unit_rows in rows_by_unit.values():
            primary = max(unit_rows, key=_academic_candidate_rank)
            unique.append(primary)
            duplicates.extend(_duplicate_payload(row, primary, "姓名+单位完全相同，合并为同一对象")
                              for row in unit_rows if row is not primary)
        if len(unique) == 1:
            valid.extend(unique)
            continue
        births = [_birth_key(row) for row in unique]
        if all(birth is not None for birth in births):
            if len(set(births)) == 1:
                primary = unique[0]
                for row in unique[1:]:
                    duplicates.append(_duplicate_payload(
                        row, primary, "同名同出生年、不同单位：同一人多单位，合并保留任职关系"))
                primary.values["_merged_affiliations"] = "；".join(
                    util.distinct_ordered([row.get("unit") for row in unique]))
                valid.append(primary)
                continue
            if len(set(births)) == len(unique):
                for row in unique:
                    row.values["_disambiguation"] = "同名不同出生年，按出生年区分为不同学者"
                valid.extend(unique)
                continue
        primary = max(unique, key=_academic_candidate_rank)
        reason = "同名候选按名单已有单位、核验状态和资料排序，采用首位"
        primary.values["_disambiguation"] = reason
        valid.append(primary)
        duplicates.extend(_duplicate_payload(row, primary, reason) for row in unique if row is not primary)
    return valid, duplicates, clarify


def _split_industry(rows: Sequence[_Row]) -> tuple[list[_Row], list[dict], list[dict], list[str]]:
    """Return ``(valid_rows, duplicate_rows, clarify_rows, warnings)`` for industry."""
    clarify: list[dict] = []
    warnings: list[str] = []
    seen: dict[str, _Row] = {}
    valid: list[_Row] = []
    duplicates: list[dict] = []
    for row in rows:
        name = row.get("name")
        if not name:
            clarify.append(_clarify_payload(row, "缺少企业全称", "name"))
            continue
        key = _norm(name)
        if key in seen:
            first = seen[key]
            duplicates.append(_duplicate_payload(row, first, "规范企业全称重复，合并为同一法人"))
            if row.get("stock_code") and first.get("stock_code") \
                    and _norm(row.get("stock_code")) != _norm(first.get("stock_code")):
                warnings.append(
                    f"{row.sheet}!{row.row_no}: 企业全称重复但证券代码不一致"
                    f"（{first.get('stock_code')} vs {row.get('stock_code')}），已按重复行合并并保留首行")
            continue
        seen[key] = row
        valid.append(row)
    return valid, duplicates, clarify, warnings


def _duplicate_payload(row: _Row, first: _Row, reason: str) -> dict:
    return {
        "sheet": row.sheet,
        "row_no": row.row_no,
        "duplicate_of_sheet": first.sheet,
        "duplicate_of_row_no": first.row_no,
        "name": row.get("name"),
        "unit": row.get("unit") if row.kind == "academic" else "",
        "reason": reason,
    }


def _clarify_payload(row: _Row, reason: str, needs: str) -> dict:
    payload = {
        "sheet": row.sheet,
        "row_no": row.row_no,
        "name": row.get("name"),
        "unit": row.get("unit") if row.kind == "academic" else "",
        "reason": reason,
        "needs": needs,
        "status": "受影响的这一行暂停，不进有效对象、不建机会",
    }
    return payload


def _unsupported_payload(sheet: str, row_no: int, cells: Sequence[str], reason: str) -> dict:
    return {
        "sheet": sheet,
        "row_no": row_no,
        "reason": reason,
        "cells": [cell for cell in cells if _norm(cell)][:8],
    }


# --------------------------------------------------------------------------- #
# entity construction
# --------------------------------------------------------------------------- #
def _academic_entity(run: Run, seq: int, row: _Row) -> Entity:
    name = row.get("name")
    unit = row.get("unit")
    affiliations = row.values.get("_merged_affiliations") or unit
    attrs: dict[str, Any] = {
        "age_raw": row.get("age"),
        "age_years": _int_or_none(row.get("age")) if row.get("age") else None,
        "birth_year": _birth_key(row),
        "selected_year": _int_or_none(row.get("selected_year")) if row.get("selected_year") else None,
        "research_direction": row.get("research_field"),
        "unit_scope": row.get("unit_scope"),
        "primary_source": row.get("primary_source"),
        "supplementary_source": row.get("supplementary_source"),
        "verification_status": row.get("verification_status"),
        "remarks": row.get("remarks"),
        "affiliations": [part for part in _split_affiliations(affiliations)],
        "raw_sheet": row.sheet,
        "raw_row": row.row_no,
    }
    if row.values.get("_disambiguation"):
        attrs["name_disambiguation"] = row.values["_disambiguation"]
    if row.get("profile_url"):
        attrs["profile_url"] = row.get("profile_url")
    status = "verified" if "已核实" in _norm(row.get("verification_status")) else "pending"
    entity = Entity(
        entity_id=util.format_seq_id("E-ACA", seq),
        run_id=run.run_id,
        track=Track.ACADEMIC,
        canonical_name=name,
        aliases=(),
        primary_unit=unit or None,
        group_name=None,
        raw_row_no=row.row_no,
        identity_status=status,
        identity_evidence=tuple(
            part for part in (row.get("primary_source"), row.get("supplementary_source")) if part
        ),
        material_direction=row.get("research_field") or None,
        title_label=row.get("title") or None,
        attrs=attrs,
        created_at=run.created_at or "",
    )
    return entity


def _split_affiliations(text: str) -> list[str]:
    if not text:
        return []
    parts = re.split(r"[；;、]", text)
    return [part.strip() for part in parts if part.strip()]


def _industry_entity(run: Run, seq: int, row: _Row, revenue_scope: str) -> Entity:
    name = row.get("name")
    revenue = _float_or_none(row.get("revenue"))
    attrs: dict[str, Any] = {
        "main_direction": row.get("main_direction"),
        "sub_direction": row.get("sub_direction"),
        "representative_products": row.get("products"),
        "related_directions": row.get("related"),
        "location": row.get("location"),
        "stock_code": row.get("stock_code"),
        "revenue_cny_100m": revenue,
        "revenue_currency": "CNY",
        "fiscal_year": "2025",
        "revenue_scope": revenue_scope,          # group=合并 / entity=单体
        "scale_basis": row.get("scale_basis"),   # 规模口径（上市企业/集团主体/产线规模…）
        "revenue_basis": row.get("revenue_basis"),
        "material_progress": row.get("progress"),
        "material_progress_basis": row.get("progress_basis"),
        "raw_sheet": row.sheet,
        "raw_row": row.row_no,
    }
    status = "verified" if row.get("stock_code") else "pending"
    return Entity(
        entity_id=util.format_seq_id("E-IND", seq),
        run_id=run.run_id,
        track=Track.INDUSTRY,
        canonical_name=name,
        aliases=(),
        primary_unit=name,
        group_name=None,
        raw_row_no=row.row_no,
        identity_status=status,
        identity_evidence=tuple(
            part for part in (row.get("stock_code"), row.get("revenue_basis")) if part
        ),
        material_direction=row.get("main_direction") or None,
        title_label=None,
        attrs=attrs,
        created_at=run.created_at or "",
    )


def _is_low_publicity(entity: Entity) -> bool:
    """“公开度低” = the *input row itself* lacks source / revenue / basis fields.

    Academic rows must carry both documented source columns (主来源 + 补充来源);
    an enterprise row without a disclosed 2025 revenue or without the annual-report
    / scale basis is low-publicity as well.  The definition is deliberately based
    on the intake columns only -- it never infers from the web.
    """
    attrs = entity.attrs or {}
    if entity.track == Track.ACADEMIC:
        return not (attrs.get("primary_source") and attrs.get("supplementary_source"))
    return attrs.get("revenue_cny_100m") is None or not attrs.get("revenue_basis")


# --------------------------------------------------------------------------- #
# deterministic sampling
# --------------------------------------------------------------------------- #
def _seeded_key(seed: int, entity_id: str) -> str:
    return util.short_hash(f"{seed}|{entity_id}", 32)


def _sampling_defaults(config: Any) -> SamplingConfig:
    thresholds = getattr(config, "thresholds", None)
    getter = getattr(thresholds, "get", None)
    if not callable(getter):
        return SamplingConfig()
    try:
        return SamplingConfig(
            enabled=True,
            threshold=int(getter("batch.large_batch_threshold", _DEFAULT_THRESHOLD)),
            first_check=int(getter("batch.first_check", _DEFAULT_FIRST_CHECK)),
            low_publicity_quota=int(getter("batch.low_publicity_quota", _DEFAULT_LOW_PUBLICITY_QUOTA)),
            seed=int(getter("batch.sampling_seed", _DEFAULT_SEED)),
        )
    except (TypeError, ValueError):  # pragma: no cover - defensive against bad config
        return SamplingConfig()


def _largest_remainder(caps: Mapping[str, int], slots: int) -> dict[str, int]:
    """Allocate ``slots`` proportionally over ``caps``; deterministic tie-break."""
    total = sum(caps.values())
    allocation = {key: 0 for key in caps}
    if slots <= 0 or total <= 0:
        return allocation
    slots = min(slots, total)
    base_total = 0
    remainders: list[tuple[float, str, int]] = []
    for key in sorted(caps):
        cap = caps[key]
        raw_quota = slots * cap / total
        base = int(raw_quota)
        allocation[key] = base
        base_total += base
        remainders.append((raw_quota - base, key, cap))
    remainder = slots - base_total
    remainders.sort(key=lambda item: (-item[0], item[1]))
    for _, key, cap in remainders:
        if remainder <= 0:
            break
        if allocation[key] < cap:
            allocation[key] += 1
            remainder -= 1
    return allocation


@dataclass
class _SamplePlan:
    sampled_ids: list[str]
    not_sampled: list[str]
    strata: list[dict]
    note: str
    applied: bool
    low_publicity_available: int
    low_publicity_sampled: int


def _plan_sampling(entities: Sequence[Entity], sampling: SamplingConfig) -> _SamplePlan:
    total = len(entities)
    low_total = sum(1 for entity in entities if _is_low_publicity(entity))
    if not sampling.enabled:
        return _SamplePlan(
            sampled_ids=[entity.entity_id for entity in entities],
            not_sampled=[],
            strata=[],
            note="抽样已关闭（enabled=False）：全部有效对象进入首轮。",
            applied=False,
            low_publicity_available=low_total,
            low_publicity_sampled=low_total,
        )
    if total <= sampling.threshold:
        return _SamplePlan(
            sampled_ids=[entity.entity_id for entity in entities],
            not_sampled=[],
            strata=[],
            note=(f"有效对象 {total} ≤ 阈值 {sampling.threshold}：全部进入首轮，不抽样。"),
            applied=False,
            low_publicity_available=low_total,
            low_publicity_sampled=low_total,
        )

    target = min(sampling.first_check, total)
    strata_map: dict[str, list[Entity]] = {}
    for entity in entities:
        direction = (entity.material_direction or "").strip() or _DEFAULT_DIRECTION
        key = f"{entity.track.value}×{direction}"
        strata_map.setdefault(key, []).append(entity)
    strata_by_track: dict[str, list[str]] = {}
    for key in sorted(strata_map):
        strata_by_track.setdefault(key.split("×", 1)[0], []).append(key)

    def order(items: Sequence[Entity]) -> list[Entity]:
        return sorted(items, key=lambda e: (_seeded_key(sampling.seed, e.entity_id), e.entity_id))

    for key in strata_map:
        strata_map[key] = order(strata_map[key])

    picked: list[Entity] = []
    picked_ids: set[str] = set()
    picked_by_track: dict[str, int] = {}

    def take(entity: Entity) -> None:
        if entity.entity_id not in picked_ids:
            picked.append(entity)
            picked_ids.add(entity.entity_id)
            picked_by_track[entity.track.value] = picked_by_track.get(entity.track.value, 0) + 1

    # 1) low-publicity quota first -- round robin across strata (业务设计“小层轮换”)
    quota = min(sampling.low_publicity_quota, low_total, target)
    low_by_stratum = {
        key: [e for e in strata_map[key] if _is_low_publicity(e)]
        for key in strata_map
    }
    low_keys = [key for key in sorted(strata_map) if low_by_stratum[key]]
    if low_keys and quota > 0:
        offset = sampling.seed % len(low_keys)
        guard = 0
        while len(picked) < quota and guard < total * 2:
            progressed = False
            for index in range(len(low_keys)):
                key = low_keys[(offset + guard + index) % len(low_keys)]
                for candidate in low_by_stratum[key]:
                    if candidate.entity_id not in picked_ids:
                        take(candidate)
                        progressed = True
                        break
                if len(picked) >= quota:
                    break
            if not progressed:
                break
            guard += 1

    # 2) track quotas: both directions must be represented; allocate the 20
    #    first-check seats proportionally to the number of valid entities.
    track_totals = {
        track: sum(1 for entity in entities if entity.track.value == track)
        for track in sorted({entity.track.value for entity in entities})
    }
    track_alloc = _largest_remainder(track_totals, target)
    for track in track_totals:
        if track_totals[track] and track_alloc.get(track, 0) == 0 and target >= len(track_totals):
            track_alloc[track] = 1

    def fill_track(track: str, need: int) -> int:
        keys = strata_by_track.get(track, [])
        if need <= 0 or not keys:
            return 0
        filled = 0
        offset = sampling.seed % max(1, len(keys))
        rounds = 0
        # small-stratum round robin inside the track
        while filled < need and rounds < 3:
            progressed = False
            for index in range(len(keys)):
                if filled >= need:
                    break
                key = keys[(offset + rounds * len(keys) + index) % len(keys)]
                for candidate in strata_map[key]:
                    if candidate.entity_id in picked_ids:
                        continue
                    take(candidate)
                    filled += 1
                    progressed = True
                    break
            if not progressed:
                break
            rounds += 1
        # proportional remainder inside the track
        if filled < need:
            capacities = {
                key: len([e for e in strata_map[key] if e.entity_id not in picked_ids])
                for key in keys
            }
            allocation = _largest_remainder(capacities, need - filled)
            for key in keys:
                wanted = allocation.get(key, 0)
                for candidate in strata_map[key]:
                    if wanted <= 0:
                        break
                    if candidate.entity_id in picked_ids:
                        continue
                    take(candidate)
                    wanted -= 1
                    filled += 1
        return filled

    # A small track may already exceed its proportional share after the low-publicity
    # pass. Keep a seat for each still unrepresented track within the batch target.
    unrepresented = {
        track for track in track_totals if track_alloc[track] and not picked_by_track.get(track)
    }
    for track in sorted(track_totals):
        unrepresented.discard(track)
        available = target - len(picked) - len(unrepresented)
        remaining = track_alloc[track] - picked_by_track.get(track, 0)
        fill_track(track, min(remaining, available))
    if len(picked) < target:
        fill_track(sorted(track_totals)[0], target - len(picked))
    # 3) safety net: deterministic fill if a stratum was too small
    if len(picked) < target:
        for entity in order(entities):
            if len(picked) >= target:
                break
            take(entity)

    sampled_ids = [entity.entity_id for entity in picked]
    not_sampled = [entity.entity_id for entity in entities if entity.entity_id not in picked_ids]

    strata_rows: list[dict] = []
    for key in sorted(strata_map):
        members = strata_map[key]
        sampled_members = [e for e in members if e.entity_id in picked_ids]
        low_members = [e for e in members if _is_low_publicity(e)]
        low_sampled = [e for e in sampled_members if _is_low_publicity(e)]
        strata_rows.append({
            "stratum": key,
            "total": len(members),
            "sampled": len(sampled_members),
            "low_publicity_total": len(low_members),
            "low_publicity_sampled": len(low_sampled),
            "uncovered_reason": "" if sampled_members else "首轮名额不足，未覆盖（小层轮换）",
        })

    achieved_low = sum(1 for entity in picked if _is_low_publicity(entity))
    note = (
        f"有效对象 {total} > 阈值 {sampling.threshold}：按 track×主方向 分层，"
        f"固定种子 {sampling.seed} 抽取 {len(picked)} 个；"
        f"低公开度对象 {low_total} 个，要求配额 {sampling.low_publicity_quota}，"
        f"实际抽中 {achieved_low} 个；其余 {len(not_sampled)} 个未抽中，记为未评估。"
    )
    if achieved_low < quota:
        note += f"（可用的低公开度对象仅 {low_total} 个，配额未能完全满足）"
    return _SamplePlan(
        sampled_ids=sampled_ids,
        not_sampled=not_sampled,
        strata=strata_rows,
        note=note,
        applied=True,
        low_publicity_available=low_total,
        low_publicity_sampled=achieved_low,
    )


# --------------------------------------------------------------------------- #
# opportunity construction
# --------------------------------------------------------------------------- #
def plan_batch_sampling(entities: Sequence[Entity], sampling: SamplingConfig | None = None,
                        *, config: Any | None = None) -> "_SamplePlan":
    """Plan batch sampling with the supplied rules, falling back to business design defaults.

    The batch owner must call this **once over all tracks** so "first 20 of the
    batch" is not multiplied by the number of input files.
    """
    sampling = sampling or _sampling_defaults(config) if config is not None else (
        sampling or SamplingConfig())
    return _plan_sampling(list(entities), sampling)


def _entity_sequence(entity_id: str) -> int:
    suffix = entity_id.rsplit("-", 1)[-1]
    try:
        return int(suffix)
    except ValueError:  # pragma: no cover - ids are always generated here
        return 0


def _parse_required_modules(raw: str, run: Run, config: Any) -> tuple[RequiredModule, ...]:
    if not raw:
        return ()
    try:
        records = json.loads(raw)
    except ValueError:
        raise ValueError("一期必需模块须填写 JSON 数组") from None
    if not isinstance(records, list):
        raise ValueError("一期必需模块须填写 JSON 数组")
    modules = tuple(RequiredModule.from_dict(record) for record in records)
    if len({util.norm_for_match(module.name) for module in modules}) != len(modules):
        raise ValueError("一期必需模块名须唯一")
    table = getattr(config, "device_table", None)
    expected_version = run.device_table_version or (table.version if table else None)
    if expected_version and any(module.device_version != expected_version for module in modules):
        raise ValueError(f"一期必需模块的设备表版本须与本批版本 {expected_version} 一致")
    if table and any(all(row.row_no != module.device_row for row in table.rows) for module in modules):
        raise ValueError("一期必需模块引用的行号不在本批设备表中")
    return modules


def _opportunity_for(run: Run, entity: Entity, modules: tuple[RequiredModule, ...] = ()) -> Opportunity:
    code = _track_code(entity.track.value)
    seq = _entity_sequence(entity.entity_id)
    execution_unit = entity.primary_unit or entity.group_name or entity.canonical_name
    return Opportunity(
        opportunity_id=f"O-{code}-{seq:05d}-01",
        run_id=run.run_id,
        entity_id=entity.entity_id,
        track=entity.track,
        execution_unit=execution_unit,
        experiment_stage="待定位",
        opportunity_type="research_task",
        buyer=None if entity.track == Track.ACADEMIC else entity.canonical_name,
        project_ref=None,
        parent_opportunity_id=None,
        title=f"{entity.canonical_name}：首轮研究机会（执行单元与实验环节待定位）",
        research_status=ResearchStatus.QUEUED,
        window_status=WindowStatus.UNKNOWN,
        window_deadline=None,
        window_tz=run.cutoff_tz or util.TZ_SHANGHAI,
        notes="导入阶段建立的初始机会；不为待澄清对象建机会。",
        created_at=run.created_at or "",
        updated_at=run.created_at or "",
        required_modules=modules,
    )


# --------------------------------------------------------------------------- #
# receipt
# --------------------------------------------------------------------------- #
def _receipt_base(*, run: Run, config: Any, track: str, input_kind: str,
                  input_ref: str, input_digest: str) -> dict:
    versions = getattr(config, "versions", None)
    versions = dict(versions) if isinstance(versions, Mapping) else {}
    config_digest = getattr(config, "digest", "") or run.config_digest or ""
    return {
        "run_id": run.run_id,
        "track": track,
        "input_kind": input_kind,
        "input_path": input_ref,
        "input_digest": input_digest,
        "cutoff_date": run.cutoff_date,
        "cutoff_tz": run.cutoff_tz,
        "tracks": list(run.tracks),
        "material_scope": list(run.material_scope),
        "roster_version": run.roster_version,
        "config_digest": config_digest,
        "config_versions": versions,
        "device_table_version": run.device_table_version,
        "material_scope_note": "" if run.material_scope else "本批未限定材料方向，按名单全部方向受理",
    }


def _finish_result(*, result: IngestResult, run: Run, config: Any, track: str,
                   input_kind: str, input_ref: str, input_digest: str,
                   raw_rows: int, sheets: list[dict], sampling: SamplingConfig,
                   plan: _SamplePlan | None, warnings: list[str],
                   revenue_scope: str | None) -> IngestResult:
    receipt = _receipt_base(run=run, config=config, track=track, input_kind=input_kind,
                            input_ref=input_ref, input_digest=input_digest)
    valid = len(result.entities)
    duplicates = len(result.duplicate_rows)
    clarify = len(result.clarify_rows)
    unsupported = len(result.unsupported_rows)
    opportunities = len(result.opportunities)
    sampled = len(plan.sampled_ids) if plan is not None else opportunities
    not_sampled = len(result.not_sampled)
    closure_ok = (raw_rows == valid + duplicates + clarify + unsupported)
    receipt.update({
        "raw_rows": raw_rows,
        "valid_entities": valid,
        "duplicate_rows": duplicates,
        "clarify_rows": clarify,
        "unsupported_rows": unsupported,
        "not_sampled_rows": not_sampled,
        "sampled_entities": sampled,
        "opportunity_splits": opportunities,
        "closure_ok": closure_ok,
        "closure_equation": (
            f"原始行 {raw_rows} = 有效对象 {valid} + 重复合并 {duplicates} + "
            f"待澄清 {clarify} + 暂不支持 {unsupported}"
        ),
        "sheets": sheets,
        "duplicates": list(result.duplicate_rows),
        "clarifications": list(result.clarify_rows),
        "unsupported": list(result.unsupported_rows),
        "not_sampled_entity_ids": list(result.not_sampled),
        "sampling": {
            "enabled": sampling.enabled,
            "threshold": sampling.threshold,
            "first_check": sampling.first_check,
            "low_publicity_quota": sampling.low_publicity_quota,
            "seed": sampling.seed,
            "applied": bool(plan.applied) if plan else False,
            "target": sampling.first_check,
            "sampled": sampled,
            "not_sampled": not_sampled,
            "low_publicity_available": plan.low_publicity_available if plan else 0,
            "low_publicity_sampled": plan.low_publicity_sampled if plan else 0,
            "strata": plan.strata if plan else [],
        },
        "sampling_note": plan.note if plan else "未执行抽样。",
        "revenue_scope": revenue_scope or "",
        "warnings": list(warnings),
    })
    result.receipt = receipt
    result.warnings = list(warnings)
    return result


# --------------------------------------------------------------------------- #
# shared pipeline
# --------------------------------------------------------------------------- #
def _run_pipeline(*, run: Run, config: Any, track: str, sampled_sheets: list[_Sheet],
                  ignored: list[str], input_kind: str, input_ref: str,
                  input_digest: str, sampling: SamplingConfig | None,
                  revenue_scope: str | None = None) -> IngestResult:
    if not isinstance(run, Run):
        raise InputError("ingest 需要 mca_harness.domain.Run 实例（批次记录）")
    sampling = sampling or _sampling_defaults(config)
    warnings: list[str] = []

    sheet_meta: list[tuple[str, str, int]] = []
    rows: list[_Row] = []
    unsupported: list[dict] = []
    ignored_sheets = list(ignored)

    for sheet in sampled_sheets:
        kind, header_row, mapping, note = _classify_sheet(sheet)
        if kind not in ("academic", "industry", "unsupported"):
            ignored_sheets.append(sheet.title)
            continue
        # an unsupported roster family (供应商/合作客户/对标) is always reported,
        # regardless of which track the caller is importing
        if kind in ("academic", "industry") and kind != track:
            ignored_sheets.append(sheet.title)
            continue
        data = list(_iter_data_rows(sheet, header_row))
        sheet_meta.append((sheet.title, kind, len(data)))
        if kind == "unsupported":
            for row_no, cells in data:
                unsupported.append(_unsupported_payload(
                    sheet.title, row_no, cells,
                    "供应商/合作客户/对标类名单暂不支持；可改按学术团队或企业自身需求筛选"))
            continue
        for row_no, cells in data:
            rows.append(_to_row(kind, sheet.title, row_no, cells, mapping))

    if not sheet_meta:
        detected = [sheet.title for sheet in sampled_sheets]
        raise InputError(
            f"工作簿中未找到 {track} 名单（学术需含“姓名”表头，产业需含“企业全称”表头）；"
            f"检测到的工作表：{detected}"
        )
    total_rows = sum(item[2] for item in sheet_meta)
    if total_rows == 0:
        raise InputError("名单工作表存在但没有任何数据行（原始行为 0）")

    academic_rows = [row for row in rows if row.kind == "academic"]
    industry_rows = [row for row in rows if row.kind == "industry"]

    valid_rows: list[_Row] = []
    duplicates: list[dict] = []
    clarify: list[dict] = []
    if academic_rows:
        valid_rows, dup_a, clarify = _split_academic(academic_rows)
        duplicates.extend(dup_a)
    if industry_rows:
        valid_i, dup_i, clarify_i, warnings_i = _split_industry(industry_rows)
        valid_rows.extend(valid_i)
        duplicates.extend(dup_i)
        clarify.extend(clarify_i)
        warnings.extend(warnings_i)

    # build entities in encounter order
    entities: list[Entity] = []
    verified_rows: list[_Row] = []
    modules_by_entity: dict[str, tuple[RequiredModule, ...]] = {}
    seqs: dict[str, int] = {"academic": 0, "industry": 0}
    for row in valid_rows:
        try:
            modules = _parse_required_modules(row.get("required_modules"), run, config)
        except ValueError as exc:
            clarify.append(_clarify_payload(row, str(exc), "required_modules"))
            continue
        seqs[row.kind] += 1
        seq = seqs[row.kind]
        if row.kind == "academic":
            entity = _academic_entity(run, seq, row)
        else:
            entity = _industry_entity(run, seq, row, revenue_scope or "group")
        entities.append(entity)
        verified_rows.append(row)
        if modules:
            modules_by_entity[entity.entity_id] = modules
    valid_rows = verified_rows

    # deterministic sampling + initial opportunities
    plan = _plan_sampling(entities, sampling)
    sampled = set(plan.sampled_ids)
    opportunities: list[Opportunity] = []
    for entity in entities:
        entity.attrs["low_publicity"] = _is_low_publicity(entity)
        direction = (entity.material_direction or "").strip() or _DEFAULT_DIRECTION
        entity.attrs["sampling_stratum"] = f"{entity.track.value}×{direction}"
        entity.attrs["sampled"] = entity.entity_id in sampled
        if entity.entity_id in sampled:
            entity.attrs.pop("not_sampled_reason", None)
            opportunities.append(_opportunity_for(run, entity, modules_by_entity.get(entity.entity_id, ())))
        else:
            entity.attrs["not_sampled_reason"] = "未评估（未抽中首轮抽样）"

    # per-sheet statistics (valid / duplicate / clarify / unsupported)
    stats: dict[str, dict[str, Any]] = {}
    for title, kind, count in sheet_meta:
        stats[title] = {"sheet": title, "kind": kind, "raw_rows": count,
                        "valid": 0, "duplicates": 0, "clarify": 0, "unsupported": 0}
    for row in valid_rows:
        if row.sheet in stats:
            stats[row.sheet]["valid"] += 1
    for row in duplicates:
        if row["sheet"] in stats:
            stats[row["sheet"]]["duplicates"] += 1
    for row in clarify:
        if row["sheet"] in stats:
            stats[row["sheet"]]["clarify"] += 1
    for row in unsupported:
        if row["sheet"] in stats:
            stats[row["sheet"]]["unsupported"] += 1

    result = IngestResult(
        receipt={},
        entities=entities,
        opportunities=opportunities,
        clarify_rows=clarify,
        unsupported_rows=unsupported,
        duplicate_rows=duplicates,
        not_sampled=list(plan.not_sampled),
        warnings=warnings,
    )
    result = _finish_result(
        result=result, run=run, config=config, track=track,
        input_kind=input_kind, input_ref=input_ref, input_digest=input_digest,
        raw_rows=total_rows, sheets=[stats[key] for key in stats],
        sampling=sampling, plan=plan, warnings=warnings,
        revenue_scope=revenue_scope,
    )
    # transparency: sheets that were present but belong to the other track / are notes
    result.receipt["ignored_sheets"] = list(ignored_sheets)
    return result


# --------------------------------------------------------------------------- #
# public API
# --------------------------------------------------------------------------- #
def detect_track(path: str | Path) -> str | None:
    """Detect ``academic`` / ``industry`` / ``mixed`` for a roster carrier.

    Returns ``None`` when the file is readable but contains no recognisable
    roster sheet.  Raises :class:`InputError` for unsupported / unreadable input.
    """
    p = Path(path)
    suffix = p.suffix.lower()
    if not p.exists():
        raise InputError(f"名单文件不存在：{p}")
    if suffix in (".xlsx", ".xlsm", ".xltx"):
        sheets, _, _ = _read_workbook(p)
    elif suffix in (".csv", ".tsv", ".txt", ".md"):
        sheets, _ = _read_text_rows(p.read_text(encoding="utf-8-sig"))
    else:
        raise InputError(
            f"不支持的文件类型 {suffix!r}；支持 .xlsx/.xlsm 与 .csv/.tsv/.txt/.md")
    kinds = {_classify_sheet(sheet)[0] for sheet in sheets}
    academic = "academic" in kinds
    industry = "industry" in kinds
    if academic and industry:
        return "mixed"
    if academic:
        return "academic"
    if industry:
        return "industry"
    return None


def ingest_workbook(path: str | Path, *, run: Run, config: Any, track: str,
                    sampling: SamplingConfig | None = None) -> IngestResult:
    """Accept an .xlsx roster and return entities, initial opportunities and a closed receipt."""
    track = _norm_track(track)
    sheets, digest, ref = _read_workbook(path)
    revenue_scope = _detect_workbook_revenue_scope(sheets)
    return _run_pipeline(
        run=run, config=config, track=track, sampled_sheets=sheets, ignored=[],
        input_kind="workbook", input_ref=ref, input_digest=digest,
        sampling=sampling, revenue_scope=revenue_scope,
    )


def _detect_workbook_revenue_scope(sheets: Sequence[_Sheet]) -> str:
    """Read the enterprise sheet preamble for “合并/单体” disclosure notes."""
    notes: list[str] = []
    for sheet in sheets:
        kind, header_row, _, _ = _classify_sheet(sheet)
        if kind != "industry":
            continue
        stop = header_row if header_row is not None else _HEADER_SCAN_LIMIT
        for row in sheet.rows[:stop]:
            notes.append(" ".join(_clean(cell) for cell in row))
    return _parse_revenue_scope(" ".join(notes))


def _synthesize_text_header(sheet: _Sheet, track: str) -> _Sheet:
    """Give headerless pasted rows positional columns (name / unit / direction)."""
    headers = ("姓名", "单位", "研究领域") if track == "academic" else ("企业全称",)
    width = max((len(row) for row in sheet.rows), default=1)
    width = max(width, len(headers))
    header = tuple(headers) + tuple("" for _ in range(width - len(headers)))
    return _Sheet(title=sheet.title, rows=[header] + list(sheet.rows))


def ingest_text(text: str, *, run: Run, config: Any, track: str,
                sampling: SamplingConfig | None = None) -> IngestResult:
    """Accept pasted text / CSV / TSV and return the same result shape as workbook intake."""
    track = _norm_track(track)
    sheets, digest = _read_text_rows(text)
    if not any(_classify_sheet(sheet)[0] in ("academic", "industry", "unsupported")
               for sheet in sheets):
        sheets = [_synthesize_text_header(sheet, track) for sheet in sheets]
    return _run_pipeline(
        run=run, config=config, track=track, sampled_sheets=sheets, ignored=[],
        input_kind="text", input_ref="<pasted-text>", input_digest=digest,
        sampling=sampling, revenue_scope="group",
    )
