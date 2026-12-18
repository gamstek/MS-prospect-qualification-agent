"""Offline score, card, PNG and publication contracts for the seven-axis report."""

from __future__ import annotations

import unittest
from copy import deepcopy
from dataclasses import replace
from math import sqrt
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import Mock, patch

from PIL import Image, ImageColor, ImageDraw

from mca_harness import app
from mca_harness.chainlit_history_import import browser_report_markdown, is_report_radar
from mca_harness.decision.scoring import evaluate_opportunity
from mca_harness.domain import (
    DIMENSIONS,
    AccessLevel,
    Claim,
    ClaimStatus,
    Conflict,
    Dimension,
    DocType,
    QueryTask,
    Run,
    Snapshot,
    Support,
    ToolObservation,
    Track,
)
from mca_harness.reporting import q_radar, radar
from mca_harness.reporting.narrative import _TOPICS, _ReportWriter
from mca_harness.reporting.publish import check_original_evidence
from mca_harness.reporting.reader import _ReaderReport, render_reader_report
from mca_harness.runtime.q_coverage import coverage_blocker, coverage_cards
from mca_harness.store import open_store
from tests.report_stub import offline_report_writer
from tests.test_scoring import (
    CFG,
    CUTOFF,
    NOW,
    OPP_ID,
    RUN_ID,
    make_claim,
    make_doc,
    make_entity,
    make_opp,
)


def _claim(key: str, quote: str) -> Claim:
    rule = CFG.rubric.judgment_keys[key]
    return make_claim(
        key,
        rule.fact_class,
        rule.base_anchor,
        judgment_key=key,
        fact=quote,
        quote=quote,
        support=Support.REBUTTAL if rule.base_anchor == 0 else Support.SUPPORT,
    )


def _started(task: str, **overrides: Any) -> dict[str, Any]:
    return {
        "event_type": "upstream_request_started",
        "run_id": RUN_ID,
        "opportunity_id": OPP_ID,
        "task_id": task,
        "payload": {"resource": "external", "request_id": f"request-{task}"},
        **overrides,
    }


class ScoreRadarTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run = Run(RUN_ID, CUTOFF.isoformat())
        self.doc = make_doc(doc_type=DocType.ANNUAL_REPORT)
        self.claims = [
            _claim("DIR-PARTIAL", "研发中心开展薄膜样品的结构分析"),
            _claim("PAIN-BOTTLENECK", "研发中心的薄膜样品在测试前积压"),
            _claim("PAIN-QUANT-HINT", "送测样品平均排队时间超过三天"),
        ]
        self.original = "。".join(claim.quote for claim in self.claims)
        self.task = QueryTask("T9", RUN_ID, OPP_ID, "Q09", "核验年报", "search_records")
        self.obs = ToolObservation(
            "O9",
            RUN_ID,
            OPP_ID,
            "T9",
            self.task.tool,
            document_ids=("D-1",),
        )
        self.views = {
            "entities": [make_entity()],
            "opportunities": [make_opp()],
            "documents": {"D-1": self.doc},
            "claims": self.claims,
            "tasks": [self.task],
            "observations": [self.obs],
            "events": [],
            "conflicts": [],
            "receipt": {},
        }
        self.score = evaluate_opportunity(
            make_opp(), self.claims, {"D-1": self.doc}, CFG, cutoff=CUTOFF
        )
        self.views["scores"] = {OPP_ID: self.score}

    def _chart(self) -> tuple[radar.RadarEvidence, dict[Dimension, int]]:
        _, traceable = check_original_evidence(
            self.claims,
            self.views["documents"],
            read_text=lambda _: self.original,
            min_quote=8,
            cutoff=self.run.cutoff_date,
        )
        with patch.object(q_radar, "write_q_card_radar") as draw:
            q_radar.stage_q_card_radars(
                self.root,
                self.run,
                CFG,
                self.views,
                snapshot_id="S",
                traceable=traceable,
            )
        draw.assert_called_once()
        return draw.call_args.kwargs["evidence"], draw.call_args.args[1]

    def test_cross_card_annual_report_scores_without_granting_card_support(self) -> None:
        evidence, counts = self._chart()
        self.assertEqual(sum(counts.values()), 0)
        self.assertEqual(evidence.fact_counts, {Dimension.DIRECTION: 1, Dimension.PAIN: 2})
        self.assertEqual(list(evidence.levels.values()), [2, 4, None, None, None, None, None])
        self.assertEqual(evidence.coverage_percent, 40)
        self.assertEqual(evidence.attempted, 0)
        self.views["scores"].clear()
        self.assertEqual(self._chart()[0].coverage_percent, 0)

    def test_chart_counts_frozen_facts_even_without_probe_records(self) -> None:
        self.views["tasks"] = []
        evidence, counts = self._chart()
        self.assertFalse(evidence.probe_auditable)
        self.assertFalse(any(counts.values()))
        report = _ReaderReport(self.run, CFG, self.views, None, set(), None)
        progress = "\n".join(report.q_card_coverage_lines(OPP_ID, detailed=True))
        self.assertIn("缺少首查回执", progress)
        self.assertNotIn("已实查 0 张", progress)
        with patch.object(
            ImageDraw.ImageDraw, "text", autospec=True, side_effect=ImageDraw.ImageDraw.text
        ) as drawn:
            radar.write_q_card_radar(self.root / "basis.png", counts, {}, evidence=evidence)
        labels = [call.args[2] for call in drawn.call_args_list]
        if radar._find_cjk_face():
            self.assertIn("1 条事实", labels)
            self.assertIn("2 条事实", labels)
            self.assertIn("设备经费", labels)
            self.assertTrue(any("缺少首查回执" in label for label in labels))
        else:
            self.assertIn("1 fact", labels)
            self.assertIn("2 facts", labels)
            self.assertIn("Funding", labels)
            self.assertTrue(any("No probe receipts" in label for label in labels))
        self.assertFalse(any("0 / " in label for label in labels))
        self.claims.pop()
        self.assertEqual(self._chart()[0].fact_counts, {Dimension.DIRECTION: 1})

    def test_same_card_support_does_not_fill_a_missing_frozen_score(self) -> None:
        self.views["tasks"] = [replace(self.task, card_id="Q04")]
        self.claims[:] = [_claim("PAIN-PARTIAL-METRIC", "样品送测记录显示单次排队耗时三天")]
        self.original = self.claims[0].quote
        self.views["scores"].clear()
        evidence, counts = self._chart()
        self.assertEqual(counts[Dimension.PAIN], 1)
        self.assertIsNone(evidence.levels[Dimension.PAIN])
        self.assertEqual(evidence.coverage_percent, 0)

    def test_another_lot_of_same_entity_cannot_reuse_claims_or_first_probes(self) -> None:
        other = "second-lot"
        self.views["opportunities"].append(make_opp(opportunity_id=other, lot_ref="lot-2"))
        self.views["scores"][other] = replace(self.score, opportunity_id=other)
        self.views["events"] = [_started("T9")]
        with patch.object(q_radar, "write_q_card_radar") as draw:
            _, paths = q_radar.stage_q_card_radars(
                self.root,
                self.run,
                CFG,
                self.views,
                snapshot_id="S",
                traceable={claim.claim_id for claim in self.claims},
            )
        self.assertEqual(len(set(paths.values())), 2)
        charts = [call.kwargs["evidence"] for call in draw.call_args_list]
        self.assertCountEqual(
            [(c.coverage_percent, c.attempted) for c in charts], [(40, 1), (0, 0)]
        )

    def test_academic_coverage_uses_frozen_track_weights(self) -> None:
        self.views["opportunities"] = [make_opp(track=Track.ACADEMIC)]
        self.views["entities"] = [make_entity(track=Track.ACADEMIC)]
        self.views["scores"][OPP_ID] = replace(self.score, track=Track.ACADEMIC)
        self.assertEqual(self._chart()[0].coverage_percent, 45)

    def test_zero_requires_a_traceable_rebuttal_and_counts_for_coverage(self) -> None:
        rebuttal = _claim("COM-BLOCKED", "研发中心明确禁止外部系统访问此批数据")
        self.claims[:] = [rebuttal]
        self.original = rebuttal.quote
        self.views["scores"][OPP_ID] = evaluate_opportunity(
            make_opp(),
            self.claims,
            self.views["documents"],
            CFG,
            cutoff=CUTOFF,
        )
        evidence, counts = self._chart()
        self.assertEqual(evidence.levels[Dimension.COMPLIANCE], 0)
        self.assertEqual(evidence.coverage_percent, 10)
        self.assertEqual(sum(counts.values()), 0)
        for support in (Support.BACKGROUND, Support.SUPPORT):
            self.claims[0] = replace(rebuttal, support=support)
            self.assertIsNone(self._chart()[0].levels[Dimension.COMPLIANCE])

    def test_partial_trace_cannot_display_a_combined_anchor_or_infer_a_lower_one(self) -> None:
        self.original = self.original.replace(self.claims[-1].quote, "未披露时长")
        evidence, _ = self._chart()
        self.assertIsNone(evidence.levels[Dimension.PAIN])
        self.assertEqual(evidence.coverage_percent, 15)
        self.assertEqual(self.score.dimensions["pain"].anchor, 4)
        self.assertEqual(self.score.coverage, 0.40)

    def test_scope_status_and_source_restrictions(self) -> None:
        base = self.claims[0]
        for change in (
            {"opportunity_id": "another-site"},
            {"entity_id": "other-entity"},
            {"run_id": "another-run"},
            {"claim_scope": "group"},
            {"status": ClaimStatus.REJECTED},
            {"dimension": Dimension.PAIN},
            {"support": Support.BACKGROUND},
            {"validated_anchor": None},
            {"locator": ""},
        ):
            with self.subTest(change=change):
                self.claims[0] = replace(base, **change)
                self.assertIsNone(self._chart()[0].levels[Dimension.DIRECTION])
        self.claims[0] = base
        for change in (
            {"run_id": "other"},
            {"publish_date": "2027-01-01"},
            {"access_level": AccessLevel.INDEX},
        ):
            with self.subTest(change=change):
                self.views["documents"]["D-1"] = replace(self.doc, **change)
                self.assertEqual(self._chart()[0].coverage_percent, 0)

    def test_wrong_score_or_missing_reference_is_pending(self) -> None:
        for change in (
            {"opportunity_id": "other-lot"},
            {"track": Track.ACADEMIC},
            {"run_id": "other"},
        ):
            with self.subTest(change=change):
                self.views["scores"][OPP_ID] = replace(self.score, **change)
                self.assertEqual(self._chart()[0].coverage_percent, 0)
        self.views["scores"][OPP_ID] = self.score
        self.score.dimensions["pain"].claim_ids = ("PAIN-BOTTLENECK",)
        self.assertIsNone(self._chart()[0].levels[Dimension.PAIN])
        row = self.score.dimensions["direction"]
        for ids in ((), ("absent",), ("PAIN-BOTTLENECK",)):
            row.claim_ids = ids
            self.assertIsNone(self._chart()[0].levels[Dimension.DIRECTION])

    def test_conflicts_block_only_their_own_axis_and_opportunity(self) -> None:
        conflict = Conflict("X", RUN_ID, OPP_ID, "DIR-PARTIAL", ("DIR-PARTIAL",))
        self.views["conflicts"] = [conflict, replace(conflict, opportunity_id="other")]
        evidence, _ = self._chart()
        self.assertEqual(evidence.conflicts, {Dimension.DIRECTION})
        self.assertEqual(evidence.coverage_percent, 25)
        conflict.status = "resolved"
        self.claims[1].status = ClaimStatus.CONFLICT
        evidence, _ = self._chart()
        self.assertEqual(evidence.conflicts, {Dimension.PAIN})
        self.assertEqual(evidence.coverage_percent, 15)
        self.score.dimensions["direction"].notes = ("R_CONFLICT",)
        self.assertEqual(self._chart()[0].coverage_percent, 0)

    def test_external_first_probes_exclude_reads_reservations_and_other_scopes(self) -> None:
        tasks = self.views["tasks"]
        for n in (10, 11, 12, 13, 14, 15, 16):
            tasks.append(replace(self.task, task_id=f"T{n}", card_id=f"Q{n}"))
        tasks.append(replace(self.task, task_id="read", card_id="Q10", tool="read_document"))
        self.views["observations"].append(
            replace(
                self.obs,
                task_id="T11",
                actual_params={"fixture_requests": 3},
            )
        )
        self.views["events"] = [
            _started("T9"),
            _started("T9"),
            _started("read"),
            _started("T11", event_type="tool_request_reserved"),
            _started("T12", opportunity_id="other"),
            _started("T13", run_id="other"),
            _started("T14", payload={"resource": "model", "request_id": "r"}),
            _started("T15", payload={"resource": "external"}),
            _started("T16", event_type="upstream_request_finished"),
        ]
        evidence, _ = self._chart()
        self.assertEqual((evidence.attempted, evidence.simulated), (1, 1))
        self.assertGreater(evidence.registered, 2)

    def test_publication_uses_archived_quotes_and_transport_at_the_real_entry(self) -> None:
        info = app.create_run(
            text="企业全称\n测试材料集团",
            track="industry",
            run_id=RUN_ID,
            cutoff=self.run.cutoff_date,
            out_dir=self.root,
        )
        folder = Path(info["run_dir"])
        with open_store(folder / "ledger.sqlite") as ledger:
            run = ledger.get_run(RUN_ID)
            self.assertEqual(ledger.list_opportunities(RUN_ID)[0].opportunity_id, OPP_ID)
            ledger.add_task(self.task)
            ledger.record_observation(
                self.obs,
                [self.doc],
                {"D-1": self.original},
                claims=self.claims,
            )
            ledger.log_event(
                RUN_ID,
                "executing",
                "upstream_request_started",
                _started("T9")["payload"],
                opportunity_id=OPP_ID,
                task_id="T9",
            )
            ledger.save_score(self.score)
            ledger.save_snapshot(
                Snapshot(
                    "S",
                    RUN_ID,
                    NOW,
                    run.config_digest,
                    ledger.evidence_digest(RUN_ID),
                    {"run": run.to_dict(), "scores": [self.score.to_dict()]},
                )
            )
        with (
            offline_report_writer(),
            patch.object(
                q_radar,
                "write_q_card_radar",
                wraps=q_radar.write_q_card_radar,
            ) as draw,
        ):
            publication = app.generate_reports(folder)
        evidence = draw.call_args.kwargs["evidence"]
        self.assertEqual((evidence.coverage_percent, evidence.attempted), (40, 1))
        path = Path(publication["files"]["q_radar_1"])
        self.assertTrue(is_report_radar(path.name))
        with Image.open(path) as image:
            self.assertEqual((image.format, image.size), ("PNG", (1200, 754)))
            image.verify()
        for name in ("summary.md", "report.md"):
            markdown = (path.parent / name).read_text(encoding="utf-8")
            preview = browser_report_markdown(markdown, radar_urls={path.name: "/chart.png"})
            self.assertIn("](/chart.png)", preview.split("\n## ", 1)[0])
            self.assertIn("七维证据评分", markdown)
            self.assertIn("同卡支持", markdown)
            self.assertIn("登记 25 张，已实查 1 张", markdown)
            self.assertNotIn("轴长为该维度有已核支持证据的 Q 卡数", markdown)

    def test_old_fourteen_card_receipt_yields_twelve_audited_first_probes(self) -> None:
        entity, opp = make_entity(track=Track.ACADEMIC), make_opp(track=Track.ACADEMIC)
        cards = coverage_cards(CFG, opp.track)
        eligible = [c.card_id for c in cards if not coverage_blocker(c, entity, opp, CFG)]
        tasks = [replace(self.task, task_id=key, card_id=key) for key in eligible[:15]]
        tasks.append(
            replace(
                self.task,
                task_id="read",
                tool="read_document",
                card_id="READ",
                params={"search_task_id": eligible[13]},
            )
        )
        rows = [
            {
                "card_id": c.card_id,
                "task": c.task,
                "requests": int(c.card_id in eligible[:14]),
                "first_probe_status": "sent" if c.card_id in eligible[:14] else "pending",
                "reason": "过时的预扣统计",
                "status": "no_support",
            }
            for c in cards
        ]
        old = _started(
            "", event_type="q_card_coverage", payload={"attempted": 14, "cards": rows, "total": 24}
        )
        events = [
            *(_started(task.task_id) for task in tasks[:12]),
            _started(eligible[12], event_type="tool_request_reserved"),
            _started(eligible[12], event_type="tool_request_released"),
            _started("read"),
            old,
        ]
        self.claims.clear()
        self.views.update(
            entities=[entity],
            opportunities=[opp],
            scores={},
            tasks=tasks,
            events=events,
            observations=[
                replace(self.obs, task_id=eligible[12], request_count=3, document_ids=()),
                replace(self.obs, task_id=eligible[14], actual_params={"fixture_requests": 2}),
            ],
        )
        before = deepcopy(events)
        chart, _ = self._chart()
        self.assertEqual((chart.attempted, chart.registered, chart.simulated), (12, 24, 1))
        writer = _ReportWriter(Mock(), "fixture", 0, max_tokens=1024)
        draft = {
            key: {"refs": [], "findings": "", "gaps": "待核。", "review": ""} for key in _TOPICS
        }
        with patch.object(writer, "draft", return_value=draft):
            narrative = writer.render(
                self.run,
                CFG,
                self.views,
                traceable=set(),
                read_document=lambda _: "",
            )
        reports = [
            render_reader_report(
                run=self.run, config=CFG, views=self.views, kind=kind, traceable=set()
            )
            for kind in ("summary", "report")
        ]
        for text in [*reports, narrative]:
            self.assertIn("登记 24 张，已实查 12 张", text)
            self.assertIn("离线模拟核验 1 张", text)
            self.assertNotIn("已实查 14 张", text)
            self.assertNotIn("过时的预扣统计", text)
        for detail in (reports[1], narrative):
            lines = detail.splitlines()
            for i in (12, 13):
                line = next(line for line in lines if line.startswith(f"| {eligible[i]} |"))
                self.assertIn("待首查", line)
                self.assertIn("传输启动回执", line)
            self.assertEqual(detail.count("| 已实查 / "), 12)
        self.assertEqual(events, before)

    def test_local_support_and_rebuttal_are_distinct_from_first_probes(self) -> None:
        self.claims[:] = [
            replace(self.claims[1], review_card_id="Q04"),
            _claim("COM-BLOCKED", "执行单位禁止外部系统访问本项目数据"),
        ]
        self.original = "。".join(claim.quote for claim in self.claims)
        self.views["tasks"] = [replace(self.task, card_id="Q26")]
        self.views["events"] = [_started("T9")]
        chart, counts = self._chart()
        self.assertEqual(chart.attempted, 1)
        self.assertEqual(counts[Dimension.PAIN], 1)
        self.assertEqual(counts[Dimension.COMPLIANCE], 0)
        report = _ReaderReport(
            self.run,
            CFG,
            self.views,
            None,
            {c.claim_id for c in self.claims},
            None,
        )
        text = "\n".join(report.q_card_coverage_lines(OPP_ID, detailed=True))
        self.assertIn("已实查 1 张，有支持证据 1 张，有已核反证 1 张", text)
        self.assertIn("有支持证据 / 待首查 | 本卡通过复核本机会", text)
        self.assertIn("已实查 / 有已核反证", text)

    def test_legacy_only_progress_is_attributed_and_never_drawn_as_a_send(self) -> None:
        event = _started(
            "",
            event_type="q_card_coverage",
            payload={
                "attempted": 1,
                "cards": [{"card_id": "Q09", "task": "旧登记项", "status": "pending"}],
            },
        )
        for tasks, events in (([], [_started("T9"), event]), ([self.task], [event])):
            self.views.update(tasks=tasks, events=events)
            report = _ReaderReport(self.run, CFG, self.views, None, set(), None)
            text = "\n".join(report.q_card_coverage_lines(OPP_ID, detailed=True))
            self.assertIn("历史 Q 卡回执", text)
            self.assertIn("原统计未复核", text)
            self.assertIn("旧登记项", text)
            self.assertIn("按传输回执可核实 0 / 25 张", text)
            self.assertEqual(self._chart()[0].attempted, 0)

    def test_legacy_pending_without_probe_reason_or_positive_dimensions(self) -> None:
        row = {
            "card_id": "Q26",
            "task": "反证核验",
            "status": "verified",
            "support_dimensions": [],
            "first_probe_status": "pending",
            "reason": "旧统计混入了非正向证据",
        }
        self.views.update(
            tasks=[],
            events=[_started("", event_type="q_card_coverage", payload={"cards": [row]})],
        )
        report = _ReaderReport(self.run, CFG, self.views, None, set(), None)
        text = "\n".join(report.q_card_coverage_lines(OPP_ID, detailed=True))
        self.assertIn("有支持证据 0 张", text)
        self.assertIn("| Q26 | 反证核验 | 待首查 | 旧回执未列出正向支持维度。 |", text)
        self.assertNotIn("旧统计混入", text)


class ScoreImageTests(unittest.TestCase):
    def test_only_a_fully_verified_chart_has_an_area_fill(self) -> None:
        draw = Mock()
        vectors = [(float(i), 1.0) for i in range(len(DIMENSIONS))]
        radar._draw_levels(draw, vectors, [3] * len(DIMENSIONS))
        draw.polygon.assert_called_once()
        self.assertEqual(len(draw.polygon.call_args.args[0]), 7)

    def test_sparse_axes_never_join_across_gaps_and_adjacent_axes_wrap(self) -> None:
        draw = Mock()
        vectors = [(float(i), 1.0) for i in range(7)]
        radar._draw_levels(draw, vectors, [2, None, 4, None, None, None, 3])
        segments = [
            call.args[0] for call in draw.line.call_args_list if call.args[0][0] != radar._CENTER
        ]
        self.assertEqual(
            segments,
            [
                (
                    radar._point(vectors[-1], radar._RADIUS * sqrt(3 / 5)),
                    radar._point(vectors[0], radar._RADIUS * sqrt(2 / 5)),
                )
            ],
        )
        draw.polygon.assert_not_called()
        self.assertEqual(draw.ellipse.call_count, 3)

    def test_empty_single_and_zero_have_distinct_pixels_on_the_fixed_scale(self) -> None:
        with TemporaryDirectory() as folder:
            path = Path(folder) / "chart.png"
            for level in (None, 0, 1, 5):
                with self.subTest(level=level):
                    evidence = radar.RadarEvidence(
                        {Dimension.DIRECTION: level},
                        frozenset(),
                        0 if level is None else 15,
                        0,
                        25,
                        0,
                    )
                    radar.write_q_card_radar(path, {}, {}, evidence=evidence)
                    with Image.open(path) as image:
                        cx, cy = radar._CENTER
                        x = round(cx * image.width / radar._WIDTH)
                        y = round(
                            (cy - radar._RADIUS * sqrt((level or 0) / 5))
                            * image.height
                            / radar._HEIGHT
                        )
                        color = image.getpixel((x, y))
                        if level is None:
                            self.assertNotEqual(color, ImageColor.getrgb(radar._ACCENT))
                            self.assertNotEqual(color, ImageColor.getrgb(radar._REBUTTAL))
                        else:
                            ink = radar._ACCENT if level else radar._REBUTTAL
                            self.assertEqual(color, ImageColor.getrgb(ink))
