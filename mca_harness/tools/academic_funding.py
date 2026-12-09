"""Keep funding fields from scholarly indexes available as exact discovery leads."""

from __future__ import annotations

import re
from typing import Iterable, TypedDict

from .. import util


INDEX_FUNDING_RECORDS = "index_funding_records"
_AWARD_ID = re.compile(r"[A-Za-z0-9][-A-Za-z0-9/_.]{2,38}[A-Za-z0-9]")
_DATE = re.compile(r"(?:19|20)\d{2}[-/.]\d{1,2}(?:[-/.]\d{1,2})?")


class IndexFundingRecord(TypedDict):
    funder: str
    identifier: str


def index_funding_records(
    fields: Iterable[tuple[object, object]],
) -> list[IndexFundingRecord]:
    """Keep literal funder/identifier pairs from well-formed provider fields."""
    records: list[IndexFundingRecord] = []
    seen: set[tuple[str, str]] = set()
    for value, code in fields:
        if not isinstance(value, str) or not isinstance(code, str):
            continue
        funder = " ".join(util.norm_text(value).split())
        identifier = util.nfkc(code).strip()
        if (not funder or len(funder) > 180 or not _AWARD_ID.fullmatch(identifier)
                or not any(char.isdigit() for char in identifier) or _DATE.fullmatch(identifier)
                or (identifier.isdigit() and len(identifier) < 6)):
            continue
        key = funder.casefold(), identifier.casefold()
        if key in seen:
            continue
        records.append(IndexFundingRecord(funder=funder, identifier=identifier))
        seen.add(key)
    return records


def index_funding_line(record: IndexFundingRecord) -> str:
    """Label normalized provider fields as an index record for exact citation."""
    return f"论文索引资助方：{record['funder']} | 资助编号：{record['identifier']}"
