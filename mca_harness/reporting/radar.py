"""Render verified scores and tentative business estimates on one 0–5 scale."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from math import cos, hypot, pi, sin, sqrt
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..domain import DIMENSIONS, Dimension
from .information_types import LEVEL_LABELS, InformationProfile

_WIDTH, _HEIGHT = 1560, 980
_CENTER = (391, 495)
_RADIUS = 276
_GAP_RADIUS = 38
_GUIDES = (1, 3, 5)
_INK = "#152c45"
_MUTED = "#596e85"
_GRID = "#d7e2ec"
_FIELD = "#ffffff"
_ACCENT = "#008573"
_INFO = "#305a9b"
_REVIEW = "#3268c9"
_FAINT = "#8a9cb0"
_ENGLISH_LEVELS = ("No data", "Lead", "Indirect", "Direct", "Cross-check", "Confirmed")
_REBUTTAL = "#b13729"
_CONFLICT = "#99560b"
_REVIEW_TOPICS = {
    Dimension.DIRECTION: ("实验归属", "Operator"),
    Dimension.PAIN: ("流程耗时", "Wait time"),
    Dimension.PURCHASING_POWER: ("设备经费", "Funding"),
    Dimension.AUTOMATION: ("运行记录", "Run logs"),
    Dimension.WILLINGNESS: ("建设计划", "Plans"),
    Dimension.INTEGRATION: ("设备接口", "Interface"),
    Dimension.COMPLIANCE: ("数据权限", "Access"),
}

_CJK_FACES = (
    "msyh.ttc",
    "NotoSansCJKsc-Regular.otf",
    "NotoSansCJK-Regular.ttc",
    "NotoSansSC-Regular.otf",
    "NotoSansSC-VF.ttf",
    "PingFang.ttc",
    "Hiragino Sans GB.ttc",
    "wqy-microhei.ttc",
    "simhei.ttf",
)
_ENGLISH_LABELS = (
    "Direction fit",
    "Pain intensity",
    "Purchasing power",
    "Digital readiness",
    "Intent and urgency",
    "Integration feasibility",
    "Compliance & data",
)


@lru_cache(maxsize=1)
def _find_cjk_face() -> str | None:
    for name in _CJK_FACES:
        try:
            ImageFont.truetype(name, 24)
        except OSError:
            continue
        return name
    return None


def _score_radius(value: int) -> float:
    """Map both series to the same square-root scale, including exact zero."""
    return _RADIUS * sqrt(value / 5)


def _point(vector: tuple[float, float], radius: float) -> tuple[float, float]:
    horizontal, vertical = vector
    return _CENTER[0] + radius * horizontal, _CENTER[1] + radius * vertical


@dataclass(frozen=True)
class RadarEvidence:
    """Displayable frozen anchors, their weight share and distinct Q-card activity."""

    levels: Mapping[Dimension, int | None]
    conflicts: frozenset[Dimension]
    coverage_percent: int
    attempted: int
    registered: int
    simulated: int
    fact_counts: Mapping[Dimension, int] = field(default_factory=dict)
    probe_auditable: bool = True


def _estimated_levels(
    evidence: RadarEvidence, profile: InformationProfile | None
) -> list[int | None]:
    """Start with traceable anchors and add only attributable tentative estimates."""
    values = []
    for dim in DIMENSIONS:
        verified = evidence.levels.get(dim)
        if dim in evidence.conflicts:
            values.append(None)
            continue
        proposal = profile.estimates.get(dim) if profile else None
        if (
            proposal
            and profile
            and verified != 0
            and proposal.lead.dimension == dim
            and proposal.lead in profile.leads
            and profile.estimate_for(proposal.lead)
            and profile.levels.get(dim, 0) > 0
            and type(proposal.anchor) is int
            and 1 <= proposal.anchor <= 5
            and (verified is None or proposal.anchor > verified)
        ):
            values.append(proposal.anchor)
        else:
            values.append(verified)
    return values


def _dash(
    draw: ImageDraw.ImageDraw,
    start: tuple[float, float],
    end: tuple[float, float],
    *,
    width: int = 5,
) -> None:
    """Fit evenly spaced blue dashes to one edge or legend sample."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    count = max(1, round(hypot(dx, dy) / 25))
    for index in range(count):
        a, b = (index + 0.18) / count, (index + 0.82) / count
        draw.line(
            (start[0] + a * dx, start[1] + a * dy, start[0] + b * dx, start[1] + b * dy),
            fill=_REVIEW,
            width=width,
        )


def _draw_estimates(
    draw: ImageDraw.ImageDraw,
    vectors: list[tuple[float, float]],
    estimates: list[int | None],
    levels: list[int | None],
) -> None:
    """Close the estimate outline on the verified scale, reserving zero for rebuttal.

    Args:
        draw: Canvas shared with the numeric score layer.
        vectors: Unit vectors in the seven-dimensional rubric order.
        estimates: Estimated scores. A gap bends inward without a marker.
        levels: Verified scores. A wider blue rim keeps coincident points visible.
    """
    if not any(value is not None for value in estimates):
        return
    points = [
        _point(vector, _GAP_RADIUS if value is None else _score_radius(value))
        for vector, value in zip(vectors, estimates, strict=True)
    ]
    shared = [a is not None and a == b for a, b in zip(estimates, levels, strict=True)]
    draw.polygon(points, fill=(50, 104, 201, 36))
    for i, point in enumerate(points):
        if point != points[i - 1]:
            width = 11 if shared[i] and shared[i - 1] else 5
            _dash(draw, points[i - 1], point, width=width)
    for i, (x, y) in enumerate(points):
        if estimates[i] is None or estimates[i] == 0:
            continue
        r = 15 if shared[i] else 10
        draw.ellipse((x - r, y - r, x + r, y + r), fill="white", outline=_REVIEW, width=5)


def _draw_levels(
    draw: ImageDraw.ImageDraw,
    vectors: list[tuple[float, float]],
    levels: list[int | None],
) -> None:
    """Plot adjacent measured axes only. A diamond at the origin denotes rebuttal."""
    points = [
        _point(vector, _score_radius(level)) if level is not None else None
        for vector, level in zip(vectors, levels)
    ]
    if None not in points:
        draw.polygon([p for p in points if p is not None], fill=(8, 125, 121, 35))
    for index, point in enumerate(points):
        if point is None:
            continue
        previous = points[index - 1]
        if previous is not None:
            draw.line((previous, point), fill=_ACCENT, width=6)
        if levels[index] and (previous is None or points[(index + 1) % len(points)] is None):
            draw.line((_CENTER, point), fill=_ACCENT, width=4)
    for point in points:
        if point is None or point == _CENTER:
            continue
        x, y = point
        draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill=_ACCENT, outline="white", width=3)
    if 0 in levels:
        x, y = _CENTER
        draw.polygon(
            [(x, y - 14), (x + 14, y), (x, y + 14), (x - 14, y)],
            fill=_REBUTTAL,
            outline="white",
            width=2,
        )


def write_q_card_radar(
    path: Path,
    counts: Mapping[Dimension, int],
    totals: Mapping[Dimension, int],
    *,
    evidence: RadarEvidence,
    profile: InformationProfile | None = None,
) -> None:
    """Draw verified scores, review topics and the opportunity's probe receipt.

    Args:
        path: Destination PNG beside the Markdown reports.
        counts: Unique supporting cards per dimension, never used for radial coordinates.
        totals: Registered cards per dimension.
        evidence: Validated levels, coverage and first probes for this opportunity.
        profile: Optional review leads. Their information levels never set a score radius.

    Raises:
        ValueError: A card count, frozen level or information level is out of range.
    """
    levels = [evidence.levels.get(dim) for dim in DIMENSIONS]
    values = [(counts.get(dim, 0), totals.get(dim, 0)) for dim in DIMENSIONS]
    if any(not 0 <= supported <= registered for supported, registered in values):
        raise ValueError("Q-card radar requires 0 <= verified <= registered for every dimension")
    if any(
        value is not None and (type(value) is not int or not 0 <= value <= 5) for value in levels
    ):
        raise ValueError("Evidence levels must be integers from 0 to 5 or None")
    if profile and any(
        dim not in DIMENSIONS or type(level) is not int or level not in range(len(LEVEL_LABELS))
        for dim, level in profile.levels.items()
    ):
        raise ValueError("Information levels must be integers from L0 to L5")
    verified = frozenset(dim for dim in DIMENSIONS if evidence.levels.get(dim) is not None)
    estimates = _estimated_levels(evidence, profile)
    pending = sum(a is not None and a != b for a, b in zip(estimates, levels, strict=True))
    angles = [2 * pi * index / len(DIMENSIONS) - pi / 2 for index in range(len(DIMENSIONS))]
    vectors = [(cos(angle), sin(angle)) for angle in angles]

    face = _find_cjk_face()
    title_font, stat_font, body_font, label_font, tick_font = (
        ImageFont.truetype(face, size) if face else ImageFont.load_default(size=size)
        for size in (43, 31, 28, 24, 21)
    )
    if face == "msyh.ttc":
        try:
            title_font, number_font = (ImageFont.truetype("msyhbd.ttc", n) for n in (42, 30))
        except OSError:
            number_font = body_font
    else:
        number_font = body_font
    labels = tuple(dim.value_cn for dim in DIMENSIONS) if face else _ENGLISH_LABELS
    short = (
        ("方向", "痛点", "购买力", "自动化", "意愿", "集成", "合规")
        if face
        else ("Fit", "Pain", "Budget", "Digital", "Intent", "Systems", "Compliance")
    )
    image = Image.new("RGB", (_WIDTH, _HEIGHT), "#ffffff")
    draw = ImageDraw.Draw(image, "RGBA")
    draw.rounded_rectangle(
        (10, 10, _WIDTH - 10, _HEIGHT - 10), 28, fill=_FIELD, outline=_GRID, width=2
    )
    title = "七维证据评分" if face else "Evidence scores"
    coverage = "已核加权覆盖" if face else "Weighted verified"
    unit = " 维" if face else ""
    information = "未提供信息画像" if face else "No information profile"
    if profile:
        caption = "信息加权覆盖" if face else "Weighted info"
        information = f"{caption}  {profile.coverage_percent}%    {profile.covered}/7{unit}"
    draw.text((54, 75), title, font=title_font, fill=_INK, anchor="lm")
    draw.text(
        (550, 76),
        f"{coverage}  {evidence.coverage_percent}%    {len(verified)}/7{unit}",
        font=stat_font,
        fill=_ACCENT,
        anchor="lm",
    )
    draw.line((1012, 57, 1012, 96), fill=_GRID, width=2)
    draw.text(
        (1506, 76), information, font=stat_font, fill=_INFO if profile else _MUTED, anchor="rm"
    )
    draw.line((54, 130, 1506, 130), fill=_GRID, width=2)

    for tick, tint in zip(reversed(_GUIDES), ("#f8fafc", "#f1f5fa", "#eaf0f7"), strict=True):
        ring = [_point(vector, _score_radius(tick)) for vector in vectors]
        draw.polygon(ring, fill=tint, outline="#c6d4e2", width=2)
    for vector in vectors:
        draw.line([_CENTER, _point(vector, _RADIUS)], fill="#c6d4e2", width=2)
    _draw_estimates(draw, vectors, estimates, levels)
    _draw_levels(draw, vectors, levels)
    if not any(n is not None for n in estimates):
        cx, cy = _CENTER
        draw.ellipse((cx - 94, cy - 94, cx + 94, cy + 94), fill=_FIELD, outline=_GRID, width=2)
        draw.text(
            _CENTER,
            "暂无法估分" if face else "No scores",
            font=label_font,
            fill=_MUTED,
            anchor="mm",
        )

    # Numeric columns share baselines and colors with their respective series.
    name_x, estimate_x, score_x, info_x, count_x = 789, 1055, 1148, 1290, 1447
    headers = (
        ("维度", "预估", "已核", "信息等级", "依据 / 待查")
        if face
        else ("Dimension", "Est.", "Verified", "Information", "Facts / gap")
    )
    columns = (name_x, estimate_x, score_x, info_x, count_x)
    draw.rounded_rectangle((768, 168, 1518, 231), 13, fill="#f0f4f8")
    for x, header in zip(columns, headers, strict=True):
        ink = {estimate_x: _REVIEW, score_x: _ACCENT}.get(x, _MUTED)
        font = tick_font if x == count_x or not face else label_font
        draw.text((x, 199), header, font=font, fill=ink, anchor="lm" if x == name_x else "mm")
    empty = "—" if face else "-"
    for i, dim in enumerate(DIMENSIONS):
        level = levels[i]
        value = estimates[i]
        if dim in evidence.conflicts:
            text, color = ("冲突" if face else "Conflict"), _CONFLICT
        elif level is None:
            text, color = empty, _FAINT
        elif level == 0:
            text, color = "0", _REBUTTAL
        else:
            text, color = str(level), _ACCENT

        sideways = abs(vectors[i][0]) > 0.9
        label = f"{short[i]}  0" if level == 0 and not sideways else short[i]
        font = body_font if face else tick_font
        x, y = _point(vectors[i], _RADIUS + 47)
        if sideways:
            x, y = _point(vectors[i], _RADIUS + 27 + draw.textlength(label, font=font) / 2)
        elif vectors[i][1] < 0 and abs(vectors[i][0]) > 0.5:
            y -= 17
        axis_ink = (
            color
            if level is not None or dim in evidence.conflicts
            else (_REVIEW if value is not None else _MUTED)
        )
        draw.text((x, y), label, font=font, fill=axis_ink, anchor="mm")
        if sideways and level == 0:
            draw.text((x, y + 34), "0", font=font, fill=color, anchor="mm")

        y = 275 + i * 82
        if i:
            draw.line((782, y - 41, 1506, y - 41), fill="#e5ebf2", width=2)
        draw.text(
            (name_x, y), labels[i], font=label_font if face else tick_font, fill=_INK, anchor="lm"
        )
        draw.text(
            (estimate_x, y),
            str(value) if value is not None else empty,
            font=number_font if value is not None else label_font,
            fill=_REVIEW if value is not None else _FAINT,
            anchor="mm",
        )
        draw.text(
            (score_x, y),
            text,
            font=number_font if level is not None else tick_font,
            fill=color,
            anchor="mm",
        )
        if profile:
            strength = profile.levels.get(dim, 0)
            description = (LEVEL_LABELS if face else _ENGLISH_LEVELS)[strength]
            draw.text(
                (info_x, y),
                f"L{strength}  {description}",
                font=tick_font,
                fill=_MUTED if strength else _FAINT,
                anchor="mm",
            )
        else:
            draw.text((info_x, y), empty, font=label_font, fill=_FAINT, anchor="mm")
        if dim in evidence.conflicts:
            basis = "核对冲突" if face else "Conflict"
        elif level is not None:
            count = evidence.fact_counts.get(dim)
            basis = empty
            if count:
                basis = f"{count} 条事实" if face else f"{count} fact{'s' if count != 1 else ''}"
        else:
            basis = _REVIEW_TOPICS[dim][0 if face else 1]
        draw.text(
            (count_x, y), basis, font=tick_font, fill=color if level is not None else _MUTED,
            anchor="mm",
        )

    draw.line((54, 836, 1506, 836), fill=_GRID, width=2)
    draw.line((56, 879, 112, 879), fill=_ACCENT, width=6)
    draw.ellipse((74, 869, 94, 889), fill=_ACCENT, outline="white", width=2)
    known = "已核评分" if face else "Verified"
    draw.text((129, 879), known, font=label_font, fill=_INK, anchor="lm")
    if verified or pending:
        _dash(draw, (278, 879), (334, 879))
        if pending:
            draw.ellipse((296, 869, 316, 889), fill="white", outline=_REVIEW, width=5)
            note = (
                f"预估评分  ·  空心点待复核（{pending} 维）"
                if face
                else f"Estimate  ·  {pending} to review"
            )
        else:
            note = "预估与已核重合" if face else "Estimate matches verified"
    else:
        note = "暂无预估" if face else "No estimates"
    draw.text((351, 879), note, font=label_font, fill=_INFO, anchor="lm")
    scale = (
        "由内向外  1、3、5 档  ·  平方根刻度" if face else "Rings  1, 3, 5  ·  Square-root scale"
    )
    draw.text((54, 927), scale, font=tick_font, fill=_MUTED, anchor="lm")
    activity = (
        f"Q 卡实查 / 登记   {evidence.attempted} / {evidence.registered}     "
        f"仅模拟首查   {evidence.simulated} 张"
        if face
        else f"Q cards sent / total  {evidence.attempted} / {evidence.registered}    "
        f"Simulated only  {evidence.simulated}"
    )
    if not evidence.probe_auditable:
        activity = (
            f"Q 卡登记 {evidence.registered} 张  ·  缺少首查回执"
            if face
            else f"{evidence.registered} Q cards  ·  No probe receipts"
        )
    draw.text((1506, 879), activity, font=label_font, fill=_INK, anchor="rm")
    rule = (
        "0 为已核反证   ·   横线表示暂无分值   ·   预估不计入正式评分"
        if face
        else "0 = rebuttal   ·   Dash = unknown   ·   Estimates are provisional"
    )
    draw.text((1506, 927), rule, font=tick_font, fill=_MUTED, anchor="rm")
    image.resize((1200, 754), Image.Resampling.LANCZOS).save(path, format="PNG", optimize=True)
