from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from mca_harness.domain import Entity, ObservationItem, ObsStatus, QueryTask, ToolObservation, Track
from mca_harness.runtime.author_retry import choose_author_retry
from mca_harness.tools.academic_identity import discovery_pinyin_name


class AcademicAuthorRetryTests(unittest.TestCase):
    def setUp(self):
        self.entity = Entity("E-1", "R-1", Track.ACADEMIC, "沈志远", primary_unit="示例大学")
        self.task = QueryTask("QT-SEARCH", "R-1", "O-1", "Q02", "核实论文测试", "search_papers",
                              params={"query": "示例大学 沈志远", "filters": {"author_name": "沈志远"}})
        self.observation = ToolObservation("TO-SEARCH", "R-1", "O-1", self.task.task_id, "search_papers",
                                           status=ObsStatus.UNKNOWN_EMPTY, request_count=2)

    def test_grounded_name_outranks_romanization_and_maps_deduped_order(self):
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name") as derive:
            retry = choose_author_retry(self.entity, [self.task], [self.observation],
                                       [("Chih-Yuan Shen", "D-FACULTY"), ("Shen Chih-Yuan", "D-RECORD")])
        derive.assert_not_called()
        self.assertEqual((retry.author_name, retry.origin_document_id, retry.method, retry.retry_of),
                         ("Chih-Yuan Shen", "D-FACULTY", "official_alias", "QT-SEARCH"))

    def test_derivation_records_no_evidence_and_leaves_entity_unchanged(self):
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name", return_value="Zhiyuan Shen"):
            retry = choose_author_retry(self.entity, [self.task], [self.observation])
        self.assertEqual((retry.author_name, retry.origin_document_id, retry.method),
                         ("Zhiyuan Shen", "", "pinyin_hint"))
        self.assertEqual(self.entity.aliases, ())
        self.assertEqual(self.entity.identity_evidence, ())
        self.assertEqual(self.entity.primary_unit, "示例大学")

    def test_does_not_repeat_existing_results_or_auth_failed_or_pending_query(self):
        alias = [("Chih-Yuan Shen", "D-FACULTY")]
        for observation in (
                replace(self.observation, items=(ObservationItem("I-HIT", title="原候选"),)),
                replace(self.observation, status=ObsStatus.BLOCKED, stop_reason="SEARCH_AUTH_REQUIRED"),
                replace(self.observation, request_count=0),
        ):
            with self.subTest(observation=observation):
                self.assertIsNone(choose_author_retry(self.entity, [self.task], [observation], alias))
        queued = replace(self.task, task_id="QT-QUEUED")
        self.assertIsNone(choose_author_retry(self.entity, [self.task, queued], [self.observation], alias,
                                              attempts_max=3))
        self.assertIsNone(choose_author_retry(self.entity, [self.task], [self.observation], alias,
                                              attempts_max=1))
        marked = replace(self.task, params={**self.task.params, "author_retry": {"method": "official_alias"}})
        self.assertIsNone(choose_author_retry(self.entity, [marked], [self.observation], alias))

    def test_already_queried_latin_name_is_not_a_chinese_empty_case(self):
        returned = replace(self.observation, status=ObsStatus.EMPTY,
                           actual_params={"filters": {"author_name": "Zhiyuan Shen"}})
        self.assertIsNone(choose_author_retry(self.entity, [self.task], [returned], [("Zhiyuan Shen", "D-1")]))

    def test_system_transliterator_handles_name_order_and_compound_surname(self):
        if discovery_pinyin_name("冯国瑞") is None:
            self.skipTest("host has no system ICU transliterator")
        self.assertEqual(discovery_pinyin_name("冯国瑞"), "Guorui Feng")
        self.assertEqual(discovery_pinyin_name("欧阳海"), "Hai Ouyang")
        self.assertEqual(discovery_pinyin_name("曾宇"), "Yu Zeng")
        self.assertIsNone(discovery_pinyin_name("Shen Zhiyuan"))


if __name__ == "__main__":
    unittest.main()
