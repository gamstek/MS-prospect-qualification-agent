"""Render the seven-dimensional Q-card verification summary as a PNG."""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
from math import ceil, cos, pi, sin
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from ..domain import DIMENSIONS, Dimension

_WIDTH, _HEIGHT = 1560, 980
_CENTER = (780, 465)
_RADIUS = 282
_INK = "#182e40"
_MUTED = "#4e6575"
_GRID = "#cfdae3"
_FIELD = "#f8fbfd"
_ACCENT = "#087d79"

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
    "Automation and digitalization",
    "Intent and urgency",
    "Integration feasibility",
    "Compliance and data security",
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


def _point(vector: tuple[float, float], radius: float) -> tuple[float, float]:
    horizontal, vertical = vector
    return _CENTER[0] + radius * horizontal, _CENTER[1] + radius * vertical


def write_q_card_radar(
    path: Path, counts: Mapping[Dimension, int], totals: Mapping[Dimension, int]
) -> None:
    """Draw a radar whose radial coordinates are absolute verified card counts.

    Args:
        path: Destination PNG in an existing reports or staging directory.
        counts: Unique cards with verified support per dimension for one opportunity.
        totals: Registered card counts for each dimension, shown beside the axis labels.

    Raises:
        ValueError: A dimension has a negative count or more supporting cards than registered cards.
    """
    values = [(counts.get(dimension, 0), totals.get(dimension, 0)) for dimension in DIMENSIONS]
    if any(not 0 <= verified <= registered for verified, registered in values):
        raise ValueError("Q-card radar requires 0 <= verified <= registered for every dimension")

    maximum = max(4, max(verified for verified, _ in values))
    step = ceil(maximum / 5)
    scale = ceil(maximum / step) * step
    angles = [2 * pi * index / len(DIMENSIONS) - pi / 2 for index in range(len(DIMENSIONS))]
    vectors = [(cos(angle), sin(angle)) for angle in angles]

    face = _find_cjk_face()
    title_font, axis_font, count_font, detail_font, tick_font = (
        ImageFont.truetype(face, size) if face else ImageFont.load_default(size=size)
        for size in (48, 36, 35, 29, 26)
    )
    labels = tuple(dimension.value_cn for dimension in DIMENSIONS) if face else _ENGLISH_LABELS

    image = Image.new("RGB", (_WIDTH, _HEIGHT), "#ffffff")
    draw = ImageDraw.Draw(image, "RGBA")
    draw.rounded_rectangle((12, 12, _WIDTH - 12, _HEIGHT - 12), 30, fill=_FIELD, outline=_GRID)
    title = "七维 Q 卡核验" if face else "Q-card verification"
    draw.text((76, 69), title, font=title_font, fill=_INK)

    for tick in range(step, scale + 1, step):
        ring = [_point(vector, _RADIUS * tick / scale) for vector in vectors]
        draw.line([*ring, ring[0]], fill=_GRID, width=2)
    for vector in vectors:
        draw.line([_CENTER, _point(vector, _RADIUS)], fill=_GRID, width=2)

    outline = [_point(vector, _RADIUS * value[0] / scale) for vector, value in zip(vectors, values)]
    draw.polygon(outline, fill=(8, 125, 121, 49))
    draw.line([*outline, outline[0]], fill=_ACCENT, width=6, joint="curve")
    for x, y in dict.fromkeys(outline):
        draw.ellipse((x - 8, y - 8, x + 8, y + 8), fill=_ACCENT, outline="#ffffff", width=2)

    for tick in range(step, scale + 1, step):
        x, y = _point(vectors[0], _RADIUS * tick / scale)
        tick_at = (x + 20, y + 6)
        left, top, right, bottom = draw.textbbox(tick_at, str(tick), font=tick_font, anchor="lm")
        draw.rounded_rectangle((left - 4, top - 2, right + 4, bottom + 2), 5, fill=_FIELD)
        draw.text(tick_at, str(tick), font=tick_font, fill=_MUTED, anchor="lm")

    for vector, label, (verified, registered) in zip(vectors, labels, values):
        x, y = _point(vector, _RADIUS + 50)
        horizontal = vector[0]
        anchor = "ms" if abs(horizontal) < 0.01 else "ls" if horizontal > 0 else "rs"
        draw.text((x, y - 8), label, font=axis_font, fill=_INK, anchor=anchor)
        draw.text(
            (x, y + 37), f"{verified} / {registered}", font=count_font, fill=_ACCENT, anchor=anchor
        )

    legend = (
        "刻度按卡数计算。标注为有已核支持证据的卡数 / 本轨登记卡数。"
        if face
        else "Scale shows cards with verified support. Labels show supported / registered."
    )
    draw.line((76, 872, _WIDTH - 76, 872), fill=_GRID, width=2)
    draw.text((76, 922), legend, font=detail_font, fill=_MUTED, anchor="lm")
    image.resize((1200, 754), Image.Resampling.LANCZOS).save(path, format="PNG", optimize=True)
