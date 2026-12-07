from __future__ import annotations

import unittest
from dataclasses import replace
from unittest.mock import patch

from mca_harness.domain import (
    DocType,
    Entity,
    ObservationItem,
    ObsStatus,
    QueryTask,
    ToolObservation,
    Track,
)
from mca_harness.runtime.author_retry import choose_author_retry
from mca_harness.tools.academic_identity import author_name_keys, discovery_pinyin_name
from mca_harness.tools.connectors.openalex import OpenAlexConnector


class AcademicAuthorRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.entity = Entity("E-1", "R-1", Track.ACADEMIC, "沈志远", primary_unit="示例大学")
        self.task = QueryTask(
            "QT-SEARCH", "R-1", "O-1", "Q02", "核实论文测试", "search_papers",
            params={"query": "示例大学 沈志远", "filters": {"author_name": "沈志远"}},
        )
        self.observation = ToolObservation(
            "TO-SEARCH", "R-1", "O-1", self.task.task_id, "search_papers",
            status=ObsStatus.UNKNOWN_EMPTY, request_count=2,
        )

    def test_grounded_name_outranks_romanization_and_maps_deduped_order(self) -> None:
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name") as derive:
            retry = choose_author_retry(
                self.entity, [self.task], [self.observation],
                [("Chih-Yuan Shen", "D-FACULTY"), ("Shen Chih-Yuan", "D-RECORD")],
            )
        derive.assert_not_called()
        self.assertEqual(
            (retry.author_name, retry.origin_document_id, retry.method, retry.retry_of),
            ("Chih-Yuan Shen", "D-FACULTY", "official_alias", "QT-SEARCH"),
        )

    def test_derivation_records_no_evidence_and_leaves_entity_unchanged(self) -> None:
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name",
                   return_value="Zhiyuan Shen"):
            retry = choose_author_retry(self.entity, [self.task], [self.observation])
        self.assertEqual((retry.author_name, retry.origin_document_id, retry.method),
                         ("Zhiyuan Shen", "", "pinyin_hint"))
        self.assertEqual(self.entity.aliases, ())
        self.assertEqual(self.entity.identity_evidence, ())
        self.assertEqual(self.entity.primary_unit, "示例大学")

    def test_does_not_repeat_existing_results_or_auth_failed_or_pending_query(self) -> None:
        alias = [("Chih-Yuan Shen", "D-FACULTY")]
        for observation in (
                replace(self.observation, items=(ObservationItem("I-HIT", title="原候选"),)),
                replace(self.observation, status=ObsStatus.BLOCKED,
                        stop_reason="SEARCH_AUTH_REQUIRED"),
                replace(self.observation, request_count=0),
        ):
            with self.subTest(observation=observation):
                self.assertIsNone(choose_author_retry(
                    self.entity, [self.task], [observation], alias,
                ))
        queued = replace(self.task, task_id="QT-QUEUED")
        self.assertIsNone(choose_author_retry(
            self.entity, [self.task, queued], [self.observation], alias, attempts_max=3,
        ))
        self.assertIsNone(choose_author_retry(self.entity, [self.task], [self.observation], alias,
                                              attempts_max=1))
        params = {**self.task.params, "author_retry": {"method": "official_alias"}}
        marked = replace(self.task, params=params)
        self.assertIsNone(choose_author_retry(self.entity, [marked], [self.observation], alias))

    def test_already_queried_latin_name_is_not_a_chinese_empty_case(self) -> None:
        returned = replace(self.observation, status=ObsStatus.EMPTY,
                           actual_params={"filters": {"author_name": "Zhiyuan Shen"}})
        self.assertIsNone(choose_author_retry(
            self.entity, [self.task], [returned], [("Zhiyuan Shen", "D-1")],
        ))

    def test_inconclusive_romanization_retries_original_name_after_empty_or_weak_hits(self) -> None:
        task = replace(self.task, params={"query": "Zhiyuan Shen", "filters": {
            "author_name": "Zhiyuan Shen", "institution": self.entity.primary_unit,
        }})
        unrelated = ObservationItem(
            "I-UNVERIFIED", "A note on public communication", "https://doi.org/10.9999/example",
            doc_type=DocType.PAPER, identifiers={"author_affiliation_status": "unverified"},
        )
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name",
                   return_value="Zhiyuan Shen"):
            for status, items in ((ObsStatus.EMPTY, ()), (ObsStatus.OK, (unrelated,)),
                                  (ObsStatus.PARTIAL, (unrelated,))):
                with self.subTest(status=status):
                    returned = replace(self.observation, status=status, items=items)
                    retry = choose_author_retry(self.entity, [task], [returned])
                    self.assertIsNotNone(retry)
                    self.assertEqual((retry.author_name, retry.origin_document_id, retry.method),
                                     (self.entity.canonical_name, "", "input_name"))
                    self.assertEqual(retry.retry_of, task.task_id)
        self.assertEqual(self.entity.identity_evidence, ())

    def test_inconclusive_romanization_prefers_untried_literal_institution_name(self) -> None:
        task = replace(self.task, params={"filters": {"author_name": "Zhiyuan Shen"}})
        returned = replace(self.observation, status=ObsStatus.EMPTY)
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name") as derive:
            retry = choose_author_retry(self.entity, [task], [returned],
                                        [("Chih-Yuan Shen", "D-FACULTY")])
        derive.assert_not_called()
        self.assertIsNotNone(retry)
        self.assertEqual((retry.author_name, retry.origin_document_id, retry.method),
                         ("Chih-Yuan Shen", "D-FACULTY", "official_alias"))

    def test_official_hyphenated_form_can_retry_semantically_same_romanization(self) -> None:
        task = replace(self.task, params={"filters": {"author_name": "Zhiyuan Shen"}})
        returned = replace(self.observation, status=ObsStatus.EMPTY)
        aliases = [("Shen Zhiyuan", "D-ONE"), ("Zhi-Yuan Shen", "D-TWO")]
        with patch("mca_harness.runtime.author_retry.discovery_pinyin_name") as derive:
            retry = choose_author_retry(self.entity, [task], [returned], aliases)
        derive.assert_not_called()
        self.assertIsNotNone(retry)
        self.assertEqual((retry.author_name, retry.origin_document_id, retry.method),
                         ("Zhi-Yuan Shen", "D-TWO", "official_alias"))

    def test_keeps_matched_or_topical_papers_without_repeating_search(self) -> None:
        matched = ObservationItem(
            "I-MATCHED", "An unrelated title", doc_type=DocType.PAPER,
            identifiers={"author_affiliation_status": "matched"},
        )
        topical = ObservationItem(
            "I-TOPICAL", "Synthesis on lead halide perovskite crystals",
            "https://doi.org/10.9999/topic", doc_type=DocType.PAPER,
            identifiers={"author_affiliation_status": "unverified"},
        )
        experimental = replace(topical, title="Thin films measured by X-ray diffraction",
                               snippet="Measurements revealed a crystalline phase.")
        alias = [("Chih-Yuan Shen", "D-FACULTY")]
        for entity, items in ((self.entity, (matched,)), (self.entity, (experimental,)),
                              (replace(self.entity, material_direction="钙钛矿"), (topical,))):
            with self.subTest(items=items):
                returned = replace(self.observation, status=ObsStatus.OK, items=items)
                self.assertIsNone(choose_author_retry(entity, [self.task], [returned], alias))

    def test_does_not_repeat_earlier_literal_name_with_another_name_order(self) -> None:
        task = replace(self.task, params={"filters": {"author_name": "Zhiyuan Shen"}})
        returned = replace(self.observation, status=ObsStatus.EMPTY)
        alias = [("Shen Zhiyuan", "D-FACULTY")]
        self.assertIsNone(choose_author_retry(self.entity, [task], [returned], alias))

    def test_full_hyphenated_segments_keep_their_literal_and_joined_keys(self) -> None:
        self.assertEqual(author_name_keys("Ming‑Yuan Zhao"),
                         {"ming-yuanzhao", "zhaoming-yuan", "mingyuanzhao", "zhaomingyuan"})
        self.assertEqual(author_name_keys("Ming‑Yuan Zhao", fold_hyphens=False),
                         {"ming-yuanzhao", "zhaoming-yuan"})
        self.assertFalse(author_name_keys("M.-Y. Zhao") & author_name_keys("Mingyuan Zhao"))
        self.assertNotIn("myzhao", author_name_keys("M-Y Zhao"))
        self.assertNotIn("mingyzhao", author_name_keys("Ming-Y Zhao"))

    def test_hyphen_matching_does_not_borrow_a_coauthor_institution(self) -> None:
        work = {"authorships": [
            {"raw_author_name": "Ming-Yuan Zhao",
             "institutions": [{"id": "https://openalex.org/I100"}]},
            {"raw_author_name": "Wei Sun",
             "institutions": [{"id": "https://openalex.org/I200"}]},
        ]}
        self.assertTrue(OpenAlexConnector._matched_authorship(work, "Mingyuan Zhao", "I100"))
        self.assertFalse(OpenAlexConnector._matched_authorship(work, "Mingyuan Zhao", "I200"))
        self.assertFalse(OpenAlexConnector._matched_authorship(work, "M.-Y. Zhao", "I100"))

    def test_system_transliterator_handles_name_order_and_compound_surname(self) -> None:
        if discovery_pinyin_name("冯国瑞") is None:
            self.skipTest("host has no system ICU transliterator")
        self.assertEqual(discovery_pinyin_name("冯国瑞"), "Guorui Feng")
        self.assertEqual(discovery_pinyin_name("欧阳海"), "Hai Ouyang")
        self.assertEqual(discovery_pinyin_name("曾宇"), "Yu Zeng")
        self.assertIsNone(discovery_pinyin_name("Shen Zhiyuan"))


if __name__ == "__main__":
    unittest.main()
