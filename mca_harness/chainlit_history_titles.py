"""Subject names used in local conversation titles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from mca_harness import util


def _clean(value: str) -> str:
    cleaned = util.public_event_text(value)
    if len(cleaned) >= 2 and (cleaned[0], cleaned[-1]) in {('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’")}:
        return cleaned[1:-1].strip()
    return cleaned


@dataclass(frozen=True)
class ResearchSubject:
    name: str
    track: str
    unit: str = ""

    def __post_init__(self) -> None:
        name = _clean(self.name)
        if not name or self.track not in {"academic", "industry"}:
            raise ValueError("A title subject requires a name and research track")
        unit = _clean(self.unit) if self.track == "academic" else ""
        if util.norm_text(unit).casefold() == util.norm_text(name).casefold():
            unit = ""
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "unit", unit)

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.track, util.norm_text(self.name).casefold(), util.norm_text(self.unit).casefold()


def subject_title(subjects: Sequence[ResearchSubject]) -> str:
    first = subjects[0]
    if len(subjects) == 1:
        return f"{first.name} · {first.unit}" if first.unit else first.name
    return f"{first.name}、{subjects[1].name}（{len(subjects)} 个对象）"
