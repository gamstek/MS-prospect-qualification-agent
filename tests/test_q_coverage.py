from __future__ import annotations

import unittest
from dataclasses import replace

from mca_harness.domain import (
    RC,
    Dimension,
    ObsStatus,
    QueryTask,
    Support,
    ToolObservation,
    Track,
    WindowStatus,
)
from mca_harness.reporting.q_radar import q_card_axis_counts
from mca_harness.runtime.q_coverage import (
    coverage_blocker,
    coverage_cards,
    coverage_receipt,
)
from tests.test_scoring import CFG, make_claim, make_entity, make_opp


class QCoverageTests(unittest.TestCase):
    def test_order_covers_the_track_and_every_playbook_scene(self) -> None:
        for track, other_only in ((Track.ACADEMIC, "Q09"), (Track.INDUSTRY, "Q05")):
            with self.subTest(track=track):
                playbook = CFG.playbooks[track.value]
                ids = [card.card_id for card in coverage_cards(CFG, track)]
                self.assertEqual(len(set(ids)), len(ids))
                self.assertEqual(ids[:len(playbook.first_round)], list(playbook.first_round))
                self.assertEqual([card for card in ids if card in playbook.targeted_rounds],
                                 [card for card in dict.fromkeys((*playbook.first_round,
                                                                 *playbook.targeted_rounds))
                                  if card in playbook.targeted_rounds])
                self.assertNotIn(other_only, ids)
                scenes = [f"Q{i}" for i in range(17, 24)]
                self.assertEqual([card for card in ids if card in scenes], scenes)
                self.assertLess(ids.index("Q24"), ids.index("Q25"))

    def test_legacy_stage_only_cards_are_inserted_at_their_playbook_positions(self) -> None:
        track = Track.ACADEMIC
        playbook = CFG.playbooks[track.value]
        scenes = [f"Q{i}" for i in range(17, 24)]
        targets = tuple(card for card in playbook.targeted_rounds if card not in (*scenes, "Q25"))
        legacy = replace(CFG, playbooks={**CFG.playbooks,
                                         track.value: replace(playbook, targeted_rounds=targets)})
        ids = [card.card_id for card in coverage_cards(legacy, track)]
        self.assertEqual(ids[ids.index("Q17"):ids.index("Q24")], scenes)
        self.assertLess(ids.index("Q25"), ids.index("Q26"))

    def test_unknown_direction_keeps_scene_cards_ready_to_check(self) -> None:
        entity = make_entity(track=Track.ACADEMIC, material_direction=None, attrs={})
        opp = make_opp(track=Track.ACADEMIC)
        for scenario in CFG.scenarios.values():
            for card_id in scenario.cards:
                self.assertIsNone(coverage_blocker(CFG.cards[card_id], entity, opp, CFG))

    def test_scoped_prerequisites_can_unblock_when_evidence_arrives(self) -> None:
        entity = make_entity(attrs={"instrument": "设备甲"})
        opp = make_opp(window_status=WindowStatus.UNKNOWN)
        result = {card_id: coverage_blocker(CFG.cards[card_id], entity, opp, CFG)
                  for card_id in ("Q15", "Q16", "Q25")}
        self.assertEqual({key: state[0] for key, state in result.items() if state},
                         {"Q15": "pending", "Q16": "pending", "Q25": "pending"})
        anchored = replace(opp, buyer="示例采购主体", project_ref="公开编号")
        self.assertIsNone(coverage_blocker(CFG.cards["Q15"], entity, anchored, CFG))
        self.assertIsNone(coverage_blocker(CFG.cards["Q25"], entity, anchored, CFG))
        key = CFG.rubric.judgment_keys["AUT-IN-USE"]
        evidence = make_claim("C-equipment", key.fact_class, key.base_anchor, judgment_key=key.key)
        self.assertIsNone(coverage_blocker(CFG.cards["Q16"], entity, opp, CFG, claims=[evidence]))
        self.assertIsNotNone(coverage_blocker(CFG.cards["Q16"], entity, opp, CFG,
                                             claims=[replace(evidence, opportunity_id="O-other")]))

    def test_receipt_uses_linked_original_and_keeps_empty_and_blocked_separate(self) -> None:
        entity = make_entity()
        opp = make_opp()

        def task(task_id, card_id, tool="search_records", **params):
            return QueryTask(task_id, opp.run_id, opp.opportunity_id, card_id, "核验", tool,
                             params=params)

        def observation(task_id, status, *documents, reason=None, requests=1):
            return ToolObservation("OBS-" + task_id, opp.run_id, opp.opportunity_id, task_id,
                                   "fixture", status=status, document_ids=documents,
                                   stop_reason=reason, request_count=requests)

        tasks = [task("T09", "Q09"),
                 task("T09-read", "READ", "read_document", search_task_id="T09"),
                 task("T10", "Q10"), task("T11", "Q11"), task("T12", "Q12"),
                 task("T13", "Q13")]
        observations = [observation("T09", ObsStatus.OK),
                        observation("T09-read", ObsStatus.OK, "D-1", requests=0),
                        observation("T10", ObsStatus.EMPTY),
                        observation("T11", ObsStatus.BLOCKED,
                                    reason=RC.P_TOOL_NOT_ALLOWED, requests=0),
                        observation("T13", ObsStatus.EMPTY, reason=RC.P_DUPLICATE_TASK, requests=0)]
        key = CFG.rubric.judgment_keys["PUR-GROUP-REVENUE"]
        claim = make_claim("C1", key.fact_class, key.base_anchor, judgment_key=key.key)
        claims = [claim, replace(claim, claim_id="C2", support=Support.BACKGROUND),
                  replace(claim, claim_id="C3", opportunity_id="O-other")]
        receipt = coverage_receipt(CFG, opp, entity, tasks=tasks, observations=observations,
                                   claims=claims, stop_reason=RC.S_BUDGET,
                                   sent_by_task={"T09": 1, "T10": 1},
                                   unavailable_first_sources={"Q11": "当前没有可用的来源。"})
        by_card = {record["card_id"]: record for record in receipt["cards"]}
        self.assertEqual(receipt["attempted"], 2)
        self.assertEqual(by_card["Q09"]["status"], "verified")
        self.assertEqual(by_card["Q09"]["supporting_claims"], 1)
        self.assertEqual(by_card["Q09"]["observations"], 2)
        self.assertEqual(by_card["Q10"]["status"], "no_support")
        self.assertEqual(by_card["Q10"]["first_probe_status"], "sent")
        self.assertEqual(by_card["Q11"]["status"], "unavailable")
        self.assertEqual(by_card["Q11"]["first_probe_status"], "no_source")
        self.assertEqual(by_card["Q11"]["requests"], 0)
        self.assertEqual(by_card["Q12"]["status"], "pending")
        self.assertIn("预算", by_card["Q12"]["reason"])
        self.assertEqual(by_card["Q13"]["status"], "pending")
        self.assertEqual(by_card["Q13"]["first_probe_status"], "pending")
        self.assertEqual(by_card["Q15"]["first_probe_status"], "prerequisite")
        self.assertIn("去重记录", by_card["Q13"]["reason"])

    def test_radar_counts_only_supported_dimensions_of_each_card_once(self) -> None:
        opp = make_opp()
        tasks = [
            QueryTask("T04", opp.run_id, opp.opportunity_id, "Q04", "核验", "search_records"),
            QueryTask("T26", opp.run_id, opp.opportunity_id, "Q26", "核验", "search_records"),
        ]
        observations = [
            ToolObservation("OBS-04", opp.run_id, opp.opportunity_id, "T04", "fixture",
                            ObsStatus.OK, document_ids=("D-1",)),
            ToolObservation("OBS-26", opp.run_id, opp.opportunity_id, "T26", "fixture",
                            ObsStatus.OK, document_ids=("D-2",)),
        ]
        pain = CFG.rubric.judgment_keys["PAIN-PARTIAL-METRIC"]
        automation = CFG.rubric.judgment_keys["AUT-IN-USE"]
        blocked = CFG.rubric.judgment_keys["COM-BLOCKED"]
        claim = make_claim("C1", pain.fact_class, pain.base_anchor, judgment_key=pain.key)
        claims = [
            claim,
            replace(claim, claim_id="C2"),
            make_claim("C3", automation.fact_class, automation.base_anchor,
                       judgment_key=automation.key, support=Support.BACKGROUND),
            make_claim("C4", blocked.fact_class, 0, judgment_key=blocked.key, document_id="D-2",
                       support=Support.REBUTTAL),
            make_claim("C5", automation.fact_class, automation.base_anchor,
                       judgment_key=automation.key, opportunity_id="O-other"),
        ]
        receipt = coverage_receipt(
            CFG, opp, make_entity(), tasks=tasks, observations=observations, claims=claims,
        )
        counts, totals = q_card_axis_counts(CFG, receipt)
        self.assertEqual(len(counts), 7)
        self.assertGreater(totals[Dimension.AUTOMATION], 0)
        self.assertEqual({axis: value for axis, value in counts.items() if value},
                         {Dimension.PAIN: 1})

    def test_direct_and_retained_reads_use_the_host_card(self) -> None:
        opp = make_opp(track=Track.ACADEMIC)
        entity = make_entity(track=Track.ACADEMIC)
        tasks = [
            QueryTask("T-paper", opp.run_id, opp.opportunity_id, "", "核论文", "read_document",
                      params={"retrieval_depth": {"card_id": "Q02"}}),
            QueryTask("T-methods", opp.run_id, opp.opportunity_id, "", "核操作", "read_document",
                      params={"evidence_followup": {"card_id": "Q03"}}),
        ]
        observations = [
            ToolObservation(
                "OBS-paper", opp.run_id, opp.opportunity_id, "T-paper", "read_document",
                status=ObsStatus.OK, document_ids=("D-paper",), request_count=2,
            ),
            ToolObservation(
                "OBS-methods", opp.run_id, opp.opportunity_id, "T-methods", "read_document",
                status=ObsStatus.OK, document_ids=("D-methods",), request_count=0,
            ),
        ]
        claims = [
            make_claim("C-paper", "direction.partial", 2,
                       judgment_key="DIR-PARTIAL", document_id="D-paper"),
            make_claim("C-methods", "automation.mention", 1,
                       judgment_key="AUT-MENTION", document_id="D-methods"),
        ]
        result = coverage_receipt(CFG, opp, entity, tasks=tasks, observations=observations,
                                   claims=claims, sent_by_task={"T-paper": 2})
        verified = {row["card_id"] for row in result["cards"] if row["status"] == "verified"}
        self.assertEqual(result["attempted"], 1)
        self.assertEqual(verified, {"Q02", "Q03"})
