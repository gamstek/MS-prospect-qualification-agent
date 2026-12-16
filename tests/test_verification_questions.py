"""Offline checks for the per-opportunity verification list in detailed reports."""

from __future__ import annotations

from unittest import TestCase

from mca_harness.domain import RC, Tier, WindowStatus
from mca_harness.reporting.reader import _ReaderReport, render_reader_report

from .test_reporting import build_view


class VerificationQuestionTests(TestCase):
    def setUp(self) -> None:
        self.view = build_view()
        self.view["documents"] = {doc.document_id: doc for doc in self.view["documents"]}
        self.reader = _ReaderReport(
            self.view["run"], self.view["config"], self.view, None, None, None
        )
        self.academic, self.industry = self.view["opportunities"]
        self.key = self.academic.opportunity_id
        self.score = self.reader.scores[self.key]

    def test_questions_are_scoped_and_do_not_update_scores(self) -> None:
        self.assertEqual(self.reader.verification_questions(self.key), [])
        self.score.s = None
        self.score.complete = False
        self.score.dimensions["pain"].anchor = None
        self.score.dimensions["automation"].anchor = 0
        self.score.dimensions["integration"].anchor = None
        self.score.dimensions["integration"].notes = (RC.R_CONFLICT,)
        before = self.score.to_dict()
        questions = self.reader.verification_questions(self.key)
        self.assertEqual(sum(row.startswith("- ") for row in questions), 2)
        self.assertIn("上机", questions[2])
        self.assertIn("冲突原件", questions[3])
        self.assertEqual(self.reader.verification_questions(self.industry.opportunity_id), [])
        self.assertEqual(self.score.to_dict(), before)

    def test_questions_stay_in_the_detailed_followup_section(self) -> None:
        score = self.reader.scores[self.industry.opportunity_id]
        score.s = None
        score.complete = False
        score.dimensions["pain"].anchor = None
        score.dimensions["purchasing_power"].anchor = None
        args = {
            "run": self.view["run"],
            "config": self.view["config"],
            "views": self.view,
            "track": "industry",
        }
        body = render_reader_report(**args)
        followup = body.split("## 后续核实与推进条件", 1)[1].split("## 证据回查", 1)[0]
        self.assertIn("售前待核问题", followup)
        self.assertIn("送检到放行", followup)
        self.assertIn("本基地", followup)
        self.assertNotIn("售前待核问题", render_reader_report(**args, kind="summary"))

    def test_closed_or_excluded_opportunities_get_no_questions(self) -> None:
        self.score.dimensions["direction"].anchor = None
        self.score.tier = Tier.EXCLUDED
        self.assertEqual(self.reader.verification_questions(self.key), [])
        self.score.tier = Tier.VERIFY
        for status in (WindowStatus.CLOSED_PENDING_RESULT, WindowStatus.AWARDED):
            self.academic.window_status = status
            self.assertEqual(self.reader.verification_questions(self.key), [])
        self.academic.window_status = WindowStatus.OPEN_SOLICITATION
        self.academic.window_deadline = "2025-04-01"
        self.assertEqual(self.reader.verification_questions(self.key), [])

    def test_ambiguous_identity_only_prompts_for_identity(self) -> None:
        self.reader.entities[self.academic.entity_id].identity_status = "ambiguous"
        self.score.dimensions["direction"].anchor = None
        questions = self.reader.verification_questions(self.key)
        self.assertEqual(sum(row.startswith("- ") for row in questions), 1)
        self.assertIn("同名主体", questions[2])
        self.score.opportunity_id = self.industry.opportunity_id
        self.assertEqual(self.reader.verification_questions(self.key), [])
