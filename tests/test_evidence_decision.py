"""Offline choices for research follow-ups with a bounded request budget."""

import unittest
from dataclasses import replace

from mca_harness.domain import AccessLevel, Claim, ClaimStatus, Dimension, Entity, Opportunity, Support, Track
from mca_harness.runtime.async_runtime import RunCancelled
from mca_harness.runtime.evidence_decision import EvidenceOption, choose_evidence_next, comparison_evidence, infer_performing_role
from mca_harness.runtime.evidence_history import EvidenceRouteHistory
from tests.test_scoring import make_doc


class EvidenceDecisionTests(unittest.TestCase):
    def setUp(self):
        self.field = EvidenceOption("field", "Q03", "field_trial", "核对 14307 工作面的试样和检测承担方",
                                   ("D-field",), estimated_requests=2)
        self.school = EvidenceOption("lot", "Q15", "institution_procurement", "复核校级标包",
                                    ("D-lot",), estimated_requests=2)
        self.grant = EvidenceOption("grant", "Q05", "official_project", "追同一个立项的设备费",
                                    ("D-grant",), estimated_requests=2)
        self.instrument = EvidenceOption("instrument", "Q04", "instrument_model", "核对在用设备和排班",
                                         ("D-lab",), estimated_requests=2)
        self.service = EvidenceOption("service", "Q03", "external_testing", "核对委托交接和检测报告",
                                      ("D-service",), estimated_requests=2)

    def test_association_uses_field_evidence_before_broad_institution_purchase(self):
        outcome = choose_evidence_next([self.school, self.grant, self.field],
                                       gap_code="G_ACADEMIC_ASSOCIATION", requests_remaining=2)
        self.assertEqual(outcome.option_ids, ("field",))
        self.assertEqual(outcome.evidence_ids, ("D-field",))
        self.assertIn("14307", outcome.expected_change)
        self.assertIn("保留缺口", outcome.stop_if)

    def test_verified_local_paper_can_be_recovered_with_no_remaining_requests(self):
        historical = EvidenceOption("local-paper", "Q02", "paper_methods", "补读署名、分工和平台",
                                    ("I-paper",), estimated_requests=0, target_dimensions=("integration",))
        decision = choose_evidence_next([self.field, historical], requests_remaining=0,
                                        missing_weights={"integration": 10})
        self.assertEqual(decision.option_ids, ("local-paper",))

    def test_verified_role_changes_which_need_question_gets_the_slot(self):
        options = [self.school, self.instrument, self.service]
        for role, selected, term in (("internal", "instrument", "内部承担"),
                                     ("external", "service", "数据交接")):
            with self.subTest(role=role):
                result = choose_evidence_next(options, gap_code="G_ACADEMIC_NEED", role=role,
                                              requests_remaining=2)
                self.assertEqual(result.option_ids, (selected,))
                self.assertIn(term, result.reason)

    def test_model_can_choose_a_different_gap_using_a_known_original(self):
        received = []

        def model(payload):
            received.append(payload)
            return {"option_ids": ["grant"], "evidence_ids": ["C-funding-clue"],
                    "reason": "已读原件给出了立项标识，先据此查拨款表。现场试样还没有定位线索。",
                    "expected_change": "若核实专项目的，就可以更新购买力。",
                    "stop_if": "找不到本项目的拨款表则保留缺口。"}

        field = replace(self.field, target_dimensions=("direction",))
        grant = replace(self.grant, target_dimensions=("purchasing_power",))
        decision = choose_evidence_next([field, grant], gap_code="G_ACADEMIC_ASSOCIATION",
            requests_remaining=4, model=model, max_choices=1, known_evidence_ids=["C-funding-clue"],
            missing_weights={"direction": 20, "purchasing_power": 15},
            option_gap_codes={"field": "G_ACADEMIC_ASSOCIATION", "grant": ""})
        self.assertEqual(decision.method, "model")
        self.assertEqual(decision.option_ids, ("grant",))
        self.assertEqual(decision.evidence_ids, ("C-funding-clue",))
        self.assertIn("更新购买力", decision.expected_change)
        self.assertEqual(len(received), 1)
        self.assertEqual({opt["option_id"] for opt in received[0]["options"]}, {"field", "grant"})

    def test_many_high_weight_options_do_not_hide_a_different_uncovered_dimension(self):
        grants = [
            replace(self.grant, option_id=f"grant-{index}", target_dimensions=("purchasing_power",))
            for index in range(15)
        ]
        instrument = replace(self.instrument, target_dimensions=("integration",))

        def model(payload):
            offered = [option["option_id"] for option in payload["options"]]
            self.assertIn("instrument", offered)
            self.assertIn("grant-0", offered)
            self.assertLess(len(offered), len(grants))
            return {"option_ids": ["instrument"], "evidence_ids": ["D-lab"],
                    "reason": "先沿论文表征方法核查平台记录。",
                    "expected_change": "同组运行记录可以推进集成核验。",
                    "stop_if": "没有具名记录时保留缺口。"}

        decision = choose_evidence_next(
            [*grants, instrument], requests_remaining=4, model=model, max_choices=1,
            missing_weights={"purchasing_power": 20, "integration": 10}, option_gap_codes={},
        )
        self.assertEqual((decision.method, decision.option_ids), ("model", ("instrument",)))

    def test_incomplete_explanation_preserves_model_choice(self) -> None:
        stable = "索引记载两个资助号。一个编号已回查两次，暂不重复"
        response = {
            "option_ids": ["grant"],
            "evidence_ids": ["D-grant"],
            "reason": stable + "；而另一个编号对应的",
            "expected_change": "用具名立项核对依托单位。",
            "stop_if": "若正式原件仍未披露依托单位，则",
        }
        decisions = [
            choose_evidence_next(
                [self.field, self.grant],
                gap_code="G_ACADEMIC_ASSOCIATION",
                requests_remaining=2,
                model=lambda _: {**response, "reason": reason},
            )
            for reason in (response["reason"], "尚待确认立项公告所列的", "这项运行记录是可复核的")
        ]
        self.assertEqual(decisions[0].reason, stable + "。")
        self.assertIn("沿已读原件的标识补证。", decisions[1].reason)
        self.assertEqual(decisions[2].reason, "这项运行记录是可复核的")
        for decision in decisions:
            self.assertEqual((decision.method, decision.option_ids), ("model", ("grant",)))
            self.assertEqual(decision.evidence_ids, ("D-grant",))
            self.assertEqual(decision.expected_change, response["expected_change"])
            self.assertIn("保留缺口", decision.stop_if)

    def test_model_cannot_invent_a_choice_reference_or_exceed_budget(self):
        alternatives = [
            {"option_ids": ["new-search"]},
            {"option_ids": ["field"], "evidence_ids": ["D-invented"]},
            {"option_ids": ["field"], "evidence_ids": ["D-grant"]},
            {"option_ids": ["field", "grant"]},
            {"option_ids": ["field", "field"]},
            {"option_ids": ["lot"]},
            {"option_ids": ["grant"]},
        ]
        for response in alternatives:
            with self.subTest(response=response):
                decision = choose_evidence_next([self.school, self.grant, self.field],
                    gap_code="G_ACADEMIC_ASSOCIATION", requests_remaining=2,
                    model=lambda payload: (response if response in alternatives[-2:] else
                                           {**response, "reason": "根据现场记录核对执行方。"}))
                self.assertEqual(decision.option_ids, ("field",))
                self.assertEqual(decision.method, "rule")

    def test_full_budget_skip_no_model_call_and_propagate_cancellation(self):
        calls = []

        def model(payload):
            calls.append(payload)
            raise RunCancelled("cancelled for test")

        unavailable = choose_evidence_next([self.field, self.grant], requests_remaining=1, model=model)
        self.assertEqual(unavailable.option_ids, ())
        self.assertEqual(calls, [])
        with self.assertRaises(RunCancelled):
            choose_evidence_next([self.field, self.grant], requests_remaining=4, model=model)

    def test_missing_weight_per_request_controls_order_and_deduplicates_gain(self):
        fast = replace(self.instrument, estimated_requests=1, target_dimensions=("automation",))
        duplicate = replace(fast, option_id="same-dimension", estimated_requests=2)
        grant = replace(self.grant, estimated_requests=3, target_dimensions=("purchasing_power", "direction"))
        weights = {"automation": 10, "purchasing_power": 15}
        chosen = choose_evidence_next([duplicate, grant, fast], requests_remaining=6,
            missing_weights=weights, model=lambda _: {"option_ids": ["grant", "instrument"]})
        self.assertEqual(chosen.option_ids, ("instrument", "grant"))
        self.assertEqual(chosen.method, "rule")
        self.assertEqual(grant.new_weight(weights), 15)
        self.assertEqual(weights, {"automation": 10, "purchasing_power": 15})

    def test_actual_read_and_verification_yield_changes_the_order_within_budget(self):
        weights = {"pain": 25, "automation": 10, "integration": 10}
        general = replace(self.field, target_dimensions=("pain", "automation", "integration"))
        direct = replace(self.instrument, target_dimensions=("automation",))
        self.assertEqual(choose_evidence_next([direct, general], requests_remaining=4, max_choices=1,
                                             missing_weights=weights).option_ids, ("field",))
        general = replace(general, history=EvidenceRouteHistory(attempts=3, requests=20, readbacks=1, dimension_hits={}))
        direct = replace(direct, history=EvidenceRouteHistory(attempts=2, requests=2, readbacks=2,
                                                            dimension_hits={"automation": 2}))
        result = choose_evidence_next([general, direct], requests_remaining=6, max_choices=1, missing_weights=weights)
        self.assertEqual(result.option_ids, ("instrument",))
        self.assertEqual(general.estimate(weights), {"estimated_new_weight": 18, "estimated_requests": 5,
                                                     "historical_attempts": 3, "historical_readbacks": 1,
                                                     "historical_requests": 20})
        self.assertEqual(direct.request_cost(), 2)
        self.assertEqual(choose_evidence_next([general], requests_remaining=4, missing_weights=weights).option_ids, ())


    def test_comparison_keeps_its_actual_independence_without_vetoing_the_route(self):
        fast = replace(self.instrument, option_id="list", estimated_requests=1, target_dimensions=("automation",))
        direct = replace(fast, option_id="logs", estimated_requests=2, question="核实同一设备的实际运行和执行方")
        records = {"logs": [
            {"claim_id": "C-role", "source_family": "doi:paper", "dimension": "automation"},
            {"claim_id": "C-owner", "source_family": "official:facility", "dimension": "direction"},
        ]}
        comparison = {"option_id": "logs", "compared_with": "list", "claim_ids": ["C-role", "C-owner"],
                      "hypotheses": ["课题组实际运行设备", "仪器只是共享平台登记"],
                      "discriminator": "同设备编号的运行记录和签名人所属执行单位",
                      "if_present": "确认对方有实际运行任务", "if_conflicting": "按外协或共享服务流程复核"}
        args = dict(gap_code="G_ACADEMIC_NEED", role="internal", requests_remaining=2,
                    max_choices=1, missing_weights={"automation": 10})

        def select(response, evidence):
            return choose_evidence_next([fast, direct], **args, compared_evidence=evidence,
                model=lambda _: {"option_ids": ["logs"], "comparison": response,
                                 "reason": "设备登记已定位，运行记录才能查明执行人。"})

        decision = select(comparison, records)
        self.assertEqual((decision.option_ids, decision.method), (("logs",), "model"))
        self.assertEqual(decision.comparison["independent_originals"], 2)
        incomplete = select({**comparison, "claim_ids": ["C-role", "C-madeup"]}, records)
        self.assertEqual(incomplete.option_ids, ("logs",))
        self.assertIsNone(incomplete.comparison)
        duplicate = {"logs": [records["logs"][0], {**records["logs"][1], "source_family": "doi:paper"}]}
        self.assertEqual(select(comparison, duplicate).comparison["independent_originals"], 1)
        external = replace(fast, kind="external_testing")
        regulated = choose_evidence_next([external, direct], **{**args, "role": "external"}, compared_evidence=records,
                                         model=lambda _: {"option_ids": ["logs"], "comparison": comparison})
        self.assertEqual(regulated.option_ids, ("list",))

    def test_comparison_evidence_selects_verified_originals_and_collapses_mirrors(self):
        opportunity = Opportunity("O-test", "R-test", "E-test", Track.INDUSTRY,
                                  execution_unit="A 生产基地", experiment_stage="质检")
        option = replace(self.instrument, target_dimensions=("automation",))

        def claim(key, doc, unit="A 生产基地", dimension=Dimension.AUTOMATION):
            return Claim(key, "R-test", "O-test", "E-test", "AUT-PARTIAL", dimension, "可核事实", "原句", "正文",
                         doc, applicable_unit=unit, status=ClaimStatus.ACCEPTED)

        claims = [claim("C-live", "D-live"), claim("C-mirror", "D-mirror"), claim("C-review", "D-review"),
                  claim("C-wrong", "D-wrong", unit="B 生产基地"),
                  claim("C-topic", "D-irrelevant", dimension=Dimension.DIRECTION)]
        documents = {row.document_id: make_doc(row.document_id, run_id="R-test", access_level=AccessLevel.ARTICLE_TEXT,
                       source_family=f"family:{row.document_id}", content_fingerprint=f"fingerprint:{row.document_id}")
                     for row in claims}
        documents["D-mirror"].content_fingerprint = documents["D-live"].content_fingerprint
        documents["D-review"].access_level = AccessLevel.ABSTRACT
        rows = comparison_evidence([option], claims, documents, opportunity, "2026-12-01")[option.option_id]
        self.assertEqual([row["claim_id"] for row in rows], ["C-live"])


class PerformingRoleTests(unittest.TestCase):
    def setUp(self):
        self.entity = Entity(entity_id="E-1", run_id="R-1", track=Track.ACADEMIC,
                             canonical_name="冯国瑞", primary_unit="太原理工大学")
        self.opportunity = Opportunity(opportunity_id="O-1", run_id="R-1", entity_id="E-1",
                                       track=Track.ACADEMIC, execution_unit="太原理工大学", experiment_stage="现场试验")
        self.internal = "冯国瑞课题组利用万能试验机完成了试样抗压测试。"
        self.external = "冯国瑞课题组的试样由独立检测机构完成了抗压测试。"

    def claim(self, quote, doc="D-role"):
        return Claim("C-role", "R-1", "O-1", "E-1", "DIR-TASK", Dimension.DIRECTION, quote, quote, "第1段", doc,
                     applicable_unit="太原理工大学", status=ClaimStatus.ACCEPTED)

    def infer(self, claims, texts):
        return infer_performing_role(claims, opportunity=self.opportunity, entity=self.entity, texts=texts)

    def test_scoped_original_identifies_internal_or_external_testing(self):
        for quote, expected in ((self.internal, "internal"), (self.external, "external")):
            self.assertEqual(self.infer([self.claim(quote)], {"D-role": quote}), expected)

    def test_absent_literal_scope_tentative_language_and_mixed_work_do_not_assign_role(self):
        base = self.claim(self.internal)
        examples = [
            (replace(base, opportunity_id="O-other"), self.internal),
            (replace(base, applicable_unit="另一院校"), self.internal),
            (replace(base, status=ClaimStatus.GAP), self.internal),
            (replace(base, support=Support.BACKGROUND), self.internal),
            (base, "这里只提到署名，没有该句。"),
        ]
        for assertion, original in examples:
            self.assertEqual(self.infer([assertion], {"D-role": original}), "unknown")
        for quote in ("冯国瑞等是文章的共同作者。", "冯国瑞课题组拟委托第三方完成抗压测试。",
                      "冯国瑞课题组完成了设备检测方案。", "冯国瑞课题组完成测试设备采购。",
                      "冯国瑞课题组完成西曲煤矿14307工作面的工业性试验。"):
            self.assertEqual(self.infer([self.claim(quote)], {"D-role": quote}), "unknown")
        self.assertEqual(self.infer([base, self.claim(self.external, "D-2")],
                                    {"D-role": self.internal, "D-2": self.external}), "unknown")


if __name__ == "__main__":
    unittest.main()
