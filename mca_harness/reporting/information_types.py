"""Read-only information for human review, independent of formal scoring."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ..domain import Dimension

LEVEL_LABELS = ("暂无资料", "相关线索", "间接支持", "直接证据", "交叉验证", "业务确认")


@dataclass(frozen=True)
class InformationSignal:
    """A candidate passage from one source, with no scoring authority.

    The excerpt must be a contiguous passage from the supplied text. A separate
    scope identifies a related project, site or actor outside the main scope.
    """

    dimension: Dimension
    excerpt: str
    locator: str
    reason: str
    next_step: str
    separate: bool = False


@dataclass(frozen=True)
class ReviewLead:
    """A bounded, attributable item for a person to check against a source.

    Level is the strength of the information trail, never a score or probability.
    Separate items are listed for investigation outside the present opportunity.
    """

    dimension: Dimension
    level: int
    excerpt: str
    locator: str
    reason: str
    next_step: str
    source_kind: str
    title: str = ""
    url: str = ""
    document_id: str = ""
    claim_id: str = ""
    date: str = ""
    separate: bool = False
    observation_id: str = ""


@dataclass(frozen=True)
class ReviewEstimate:
    """A tentative business anchor and the single review passage supporting it."""

    anchor: int
    basis: str
    lead: ReviewLead


@dataclass(frozen=True)
class InformationProfile:
    """One frozen opportunity's review queue, including unscored leads.

    Levels map the seven dimensions to L0 through L5. Coverage is the sum of
    weights with information (0–100). Maturity describes the frozen workflow.
    """

    opportunity_id: str
    levels: Mapping[Dimension, int]
    coverage_percent: int
    maturity: str
    leads: tuple[ReviewLead, ...] = ()
    estimates: Mapping[Dimension, ReviewEstimate] = field(default_factory=dict)

    def estimate_for(self, lead: ReviewLead) -> ReviewEstimate | None:
        """Return the proposed anchor only on the row which motivated it."""
        item = self.estimates.get(lead.dimension)
        if item and item.lead == lead and not lead.separate and lead.level > 0:
            return item
        return None

    @property
    def covered(self) -> int:
        """Count informed dimensions, independent of their track weights."""
        return sum(level > 0 for level in self.levels.values())
