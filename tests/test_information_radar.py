"""Offline checks for the independent review and scoring layers of the report PNG."""

from __future__ import annotations

import unittest
from dataclasses import replace
from math import sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

from PIL import Image, ImageChops, ImageColor, ImageDraw

from mca_harness.chainlit_history_import import browser_report_markdown, read_report_radars
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import DIMENSIONS, Conflict, Dimension, DocType, Run
from mca_harness.reporting import q_radar, radar
from mca_harness.reporting.information_types import (
    LEVEL_LABELS,
    InformationProfile,
    ReviewEstimate,
    ReviewLead,
)
from tests.test_score_radar import _claim
from tests.test_scoring import CFG, CUTOFF, OPP_ID, RUN_ID, make_doc, make_entity, make_opp


def _lead(dim: Dimension, level: int = 1, *, separate: bool = False) -> ReviewLead:
    return ReviewLead(
        dim,
        level,
        "样品需要多次测试",
        "第 3 页",
        "归属待核",
        "核对原件",
        "年报",
        document_id="D-1",
        separate=separate,
    )


class InformationRadarTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.run = Run(RUN_ID, CUTOFF.isoformat())
        self.profile = InformationProfile(OPP_ID, dict.fromkeys(DIMENSIONS, 5), 100, "待核")
        self.views: dict[str, Any] = {
            "entities": [make_entity()],
            "opportunities": [make_opp()],
            "scores": {},
            "documents": {},
            "claims": [],
            "conflicts": [],
            "observations": [],
            "receipt": {},
        }

    def _stage(self, *traceable: str) -> tuple[list[str], dict[str, Path]]:
        return q_radar.stage_q_card_radars(
            self.root, self.run, CFG, self.views, snapshot_id="test", traceable=set(traceable)
        )

    def test_full_information_cannot_fill_missing_scores_or_card_support(self) -> None:
        _, paths = self._stage()
        path = paths["q_radar_1"]
        with Image.open(path) as previous:
            legacy = previous.copy()
        self.views["information_profiles"] = {OPP_ID: self.profile}
        with patch.object(radar, "_draw_levels", wraps=radar._draw_levels) as plot:
            charts, updated = self._stage()
        self.assertEqual(plot.call_args.args[2], [None] * 7)
        self.assertEqual(updated, paths)
        self.assertEqual(charts, [f"![七维 Q 卡核验雷达图]({path.name})"])
        self.assertIn("不计分", q_radar.insert_report_intro("# 测试", charts))
        with Image.open(path) as current:
            self.assertEqual(current.size, (1200, 754))
            diff = ImageChops.difference(legacy, current)
            # A bare summary with no actual review items cannot create markers.
            # Only the information column changes (centered at x=1290 before scaling).
            self.assertIsNone(diff.crop((0, 120, 930, 754)).getbbox())
            self.assertIsNotNone(diff.crop((930, 120, 1055, 640)).getbbox())
            self.assertIsNone(diff.crop((1055, 120, 1200, 754)).getbbox())

    def test_three_guides_retain_five_distinct_levels_and_zero(self) -> None:
        radii = [radar._score_radius(i) for i in range(6)]
        self.assertEqual(radar._GUIDES, (1, 3, 5))
        self.assertEqual(radii[0], 0)
        self.assertEqual(radii[-1], radar._RADIUS)
        self.assertEqual(radii, sorted(set(radii)))
        self.assertTrue(0 < radar._GAP_RADIUS < radii[1])
        for i, radius in enumerate(radii):
            self.assertAlmostEqual((radius / radar._RADIUS) ** 2, i / 5)

    def test_empty_chart_and_english_layout_explain_the_scale(self) -> None:
        with (
            patch.object(radar, "_find_cjk_face", return_value=None),
            patch.object(
                ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text
            ) as text,
        ):
            self._stage()
        labels = [c.args[2] for c in text.call_args_list]
        self.assertIn("No scores", labels)
        self.assertTrue(any("Square-root scale" in label for label in labels))

    def test_outline_preserves_actual_radii_and_closes_across_seam(self) -> None:
        vectors = [(float(i), 1.0) for i in range(7)]
        levels = [1, 2, None, None, None, None, None]
        estimates = [1, 2, None, None, 3, 4, 5]
        draw = Mock()
        with patch.object(radar, "_dash") as dash:
            radar._draw_estimates(draw, vectors, estimates, levels)
        self.assertLess(0, radar._GAP_RADIUS)
        self.assertLess(radar._GAP_RADIUS, radar._RADIUS / 5)
        points = [
            radar._point(v, radar._GAP_RADIUS if n is None else radar._RADIUS * sqrt(n / 5))
            for v, n in zip(vectors, estimates, strict=True)
        ]
        self.assertEqual(
            [c.args[1:] for c in dash.call_args_list],
            [(points[i - 1], point) for i, point in enumerate(points)],
        )
        self.assertEqual(draw.polygon.call_args.args[0], points)
        self.assertEqual(draw.ellipse.call_count, 5)
        self.assertEqual(dash.call_args_list[1].kwargs["width"], 11)

    def test_review_scope_duplicates_and_zero_do_not_inflate_estimates(self) -> None:
        a, b, c, d, e, f, g = DIMENSIONS
        evidence = radar.RadarEvidence({a: 0, b: 3}, frozenset([c]), 40, 0, 25, 0)
        leads = (
            _lead(a),
            _lead(b),
            _lead(c),
            _lead(d),
            _lead(e, separate=True),
            _lead(f, 0),
            _lead(g),
        )
        profile = replace(
            self.profile,
            levels={**self.profile.levels, g: 0},
            leads=(*leads, _lead(d, 3)),
            estimates={lead.dimension: ReviewEstimate(2, "示例条件", lead) for lead in leads},
        )
        with (
            patch.object(radar, "_draw_estimates", wraps=radar._draw_estimates) as estimates,
            patch.object(radar, "_draw_levels", wraps=radar._draw_levels) as scores,
        ):
            radar.write_q_card_radar(
                self.root / "mixed.png", {}, {}, evidence=evidence, profile=profile
            )
        self.assertEqual(estimates.call_args.args[2], [0, 3, None, 2, None, None, None])
        self.assertEqual(scores.call_args.args[2], [0, 3, None, None, None, None, None])
        self.assertEqual(evidence.coverage_percent, 40)
        self.assertEqual(evidence.conflicts, {c})

    def test_verified_only_and_empty_views_need_no_information_profile(self) -> None:
        with patch.object(radar, "_dash", wraps=radar._dash) as dash:
            self._stage()
            dash.assert_not_called()
        evidence = radar.RadarEvidence(dict.fromkeys(DIMENSIONS, 5), frozenset(), 100, 0, 25, 0)
        self.assertEqual(radar._estimated_levels(evidence, None), [5] * 7)
        self.assertEqual(radar._estimated_levels(evidence, self.profile), [5] * 7)
        empty = radar.RadarEvidence({}, frozenset(), 0, 0, 25, 0)
        self.assertEqual(radar._estimated_levels(empty, self.profile), [None] * 7)

    def test_png_hollow_estimate_and_solid_verified_use_same_numeric_scale(self) -> None:
        path = self.root / "sample.png"
        dim = Dimension.DIRECTION
        lead = _lead(dim)
        for predicted, verified in ((1, None), (2, 1), (3, 3), (4, 1), (5, 5), (3, 0)):
            with self.subTest(predicted=predicted, verified=verified):
                profile = replace(
                    self.profile,
                    levels={dim: 1},
                    leads=(lead,),
                    coverage_percent=15,
                    estimates={dim: ReviewEstimate(predicted, "示例条件", lead)},
                )
                evidence = radar.RadarEvidence(
                    {dim: verified}, frozenset(), 0 if verified is None else 15, 0, 25, 0
                )
                radar.write_q_card_radar(path, {}, {}, evidence=evidence, profile=profile)
                with Image.open(path) as image:

                    def color(level: int, offset: int = 0) -> tuple[int, int, int]:
                        cx, cy = radar._CENTER
                        x = round(cx * image.width / radar._WIDTH)
                        y = round(
                            (cy - radar._RADIUS * sqrt(level / 5)) * image.height / radar._HEIGHT
                        )
                        return image.getpixel((x + offset, y))

                    if verified is not None:
                        ink = radar._REBUTTAL if not verified else radar._ACCENT
                        self.assertEqual(color(verified), ImageColor.getrgb(ink))
                    if verified != 0 and verified != predicted:
                        self.assertGreater(min(color(predicted)), 240)
                        edge = color(predicted, 5)
                        self.assertGreater(edge[2] - edge[0], 100)
                    self.assertEqual(
                        radar._estimated_levels(evidence, profile)[0],
                        0 if verified == 0 else predicted,
                    )

    def test_chainlit_reads_the_same_closed_chart_as_both_reports(self) -> None:
        folder = self.root
        self.root = folder / "reports"
        self.root.mkdir()
        self.views["information_profiles"] = {
            OPP_ID: replace(
                self.profile,
                leads=tuple(_lead(d) for d in DIMENSIONS),
                estimates={d: ReviewEstimate(2, "示例", _lead(d)) for d in DIMENSIONS},
            )
        }
        with patch.object(radar, "_draw_estimates", wraps=radar._draw_estimates) as coverage:
            charts, paths = self._stage()
        self.assertEqual(coverage.call_args.args[2:], ([2] * 7, [None] * 7))
        chart = paths["q_radar_1"]
        for brief in (True, False):
            text = q_radar.insert_report_intro("# 评估", charts)
            self.assertEqual(read_report_radars(folder, text), {chart.name: chart.read_bytes()})
            preview = browser_report_markdown(text, brief=brief, radar_urls={chart.name: "/chart"})
            self.assertIn("![七维 Q 卡核验雷达图](/chart)", preview)
            self.assertIn("实心点沿用已核档位，空心点待人工复核", preview)
            self.assertIn("预估不影响正式评分或排序", preview)

    def test_misindexed_profile_and_score_do_not_transfer_between_lots(self) -> None:
        other = "second-lot"
        self.views["opportunities"].append(
            make_opp(opportunity_id=other, execution_unit="脱敏样例材料表征与自动化研发中心" * 5)
        )
        claim = _claim("DIR-PARTIAL", "研发中心开展薄膜样品的结构分析")
        docs = {"D-1": make_doc(doc_type=DocType.ANNUAL_REPORT)}
        score = evaluate_opportunity(make_opp(), [claim], docs, CFG, cutoff=CUTOFF)
        self.views.update(
            claims=[claim],
            documents=docs,
            scores={OPP_ID: replace(score, opportunity_id=other)},
            information_profiles={OPP_ID: self.profile, other: self.profile},
        )
        with patch.object(q_radar, "write_q_card_radar") as draw:
            charts, paths = self._stage(claim.claim_id)
        self.assertEqual(len(set(paths.values())), 2)
        self.assertIn("脱敏样例", charts[1])
        first, second = (call.kwargs for call in draw.call_args_list)
        self.assertIs(first["profile"], self.profile)
        self.assertIsNone(second["profile"])
        self.assertEqual([row["evidence"].coverage_percent for row in (first, second)], [0, 0])

    def test_information_does_not_override_conflicts_or_unverified_rebuttals(self) -> None:
        direction = _claim("DIR-PARTIAL", "研发中心开展薄膜样品的结构分析")
        rebuttal = _claim("COM-BLOCKED", "此批数据禁止外部系统访问")
        claims = [direction, rebuttal]
        docs = {"D-1": make_doc(doc_type=DocType.ANNUAL_REPORT)}
        self.views.update(
            claims=claims,
            documents=docs,
            scores={OPP_ID: evaluate_opportunity(make_opp(), claims, docs, CFG, cutoff=CUTOFF)},
            conflicts=[Conflict("X", RUN_ID, OPP_ID, "DIR-PARTIAL", (direction.claim_id,))],
            information_profiles={OPP_ID: self.profile},
        )
        with patch.object(q_radar, "write_q_card_radar") as draw:
            self._stage(direction.claim_id, rebuttal.claim_id)
            evidence = draw.call_args.kwargs["evidence"]
            self.assertEqual(evidence.conflicts, {Dimension.DIRECTION})
            self.assertIsNone(evidence.levels[Dimension.DIRECTION])
            self.assertEqual(evidence.levels[Dimension.COMPLIANCE], 0)
            self.assertEqual(evidence.coverage_percent, 10)
            self._stage(direction.claim_id)
            self.assertEqual(draw.call_args.kwargs["evidence"].coverage_percent, 0)

    def test_information_badges_and_weighted_summaries_are_distinct(self) -> None:
        levels = dict(zip(DIMENSIONS, (1, 0, 2, 3, 4, 5, 3)))
        profile = replace(self.profile, levels=levels, coverage_percent=75)
        evidence = radar.RadarEvidence({Dimension.DIRECTION: 2}, frozenset(), 15, 12, 25, 13)
        with patch.object(
            ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text
        ) as text:
            radar.write_q_card_radar(
                self.root / "chart.png", {}, {}, evidence=evidence, profile=profile
            )
        labels = [" ".join(call.args[2].split()) for call in text.call_args_list]
        self.assertTrue(any("75% 6/7" in label for label in labels))
        self.assertTrue(any("15% 1/7" in label for label in labels))
        self.assertTrue(any("12 / 25" in label and "13" in label for label in labels))
        names = LEVEL_LABELS if radar._find_cjk_face() else radar._ENGLISH_LEVELS
        for level, name in enumerate(names):
            self.assertIn(f"L{level} {name}", labels)
