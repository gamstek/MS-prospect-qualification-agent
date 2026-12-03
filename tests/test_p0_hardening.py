"""P0 硬化回归：查询卫生、卡池预留、补查停止条件、单位级线索口径。

对应 2026-11-30 批次 R-AGENT-20261130-133402-b8471850 的诊断结论：
查询丢了对象名、首轮打卡池、补查轮一次空查询就收工、单位级官方页面被
"必须命中人名"的闸门整批拒绝。这些用例锁住修复后的行为。
"""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from mca_harness import app
from mca_harness.runtime.context import first_round_issue_limit
from mca_harness.runtime.query_guard import sanitize_search_query
from mca_harness.runtime.stop_rules import (
    made_progress, reached_no_new_fact, stale_rounds_after,
)
from mca_harness.tools.base import SearchRequest
from mca_harness.tools.connectors.bocha import BochaSearchConnector, UNIT_SCOPE_CARDS

NAME = "姚裕贵"
UNIT = "北京理工大学"


def _request(card_id: str, *, track: str = "academic") -> SearchRequest:
    return SearchRequest(
        query=f"{NAME} {UNIT} 采购", sources=("S29",), card_id=card_id, track=track,
        entity={"canonical_name": NAME, "primary_unit": UNIT},
        opportunity={"execution_unit": UNIT},
    )


def _hit(title: str, url: str = "https://www.bit.edu.cn/tzgg/a.htm", snippet: str = ""):
    return SimpleNamespace(title=title, url=url, snippet=snippet)


class QueryGuardTests(unittest.TestCase):
    def test_empty_slot_is_removed_and_subject_restored(self):
        # 真实事故查询：模板的 {instrument} 渲染成空串后原样发出。
        query = "“北京理工大学” “” 预约／送样／收费／停机／试运行"
        cleaned, tags = sanitize_search_query(query, names=(NAME,), unit=UNIT)
        self.assertIn("subject_prepended", tags)
        self.assertIn("empty_slot_removed", tags)
        self.assertNotIn("“”", cleaned)
        self.assertIn(NAME, cleaned)
        self.assertIn(UNIT, cleaned)

    def test_unfilled_placeholder_is_removed(self):
        cleaned, tags = sanitize_search_query("“北京理工大学” {sample} 自动进样", names=(NAME,), unit=UNIT)
        self.assertIn("unfilled_slot_removed", tags)
        self.assertNotIn("{sample}", cleaned)
        self.assertIn(NAME, cleaned)

    def test_english_query_uses_latin_alias_instead_of_chinese_name(self):
        query = "Yugui Yao Beijing Institute of Technology materials"
        cleaned, tags = sanitize_search_query(query, names=(NAME, "Yugui Yao"), unit=UNIT)
        self.assertEqual(tags, ())
        self.assertEqual(cleaned, query)

    def test_blank_query_is_rejected(self):
        for blank in ("", "   ", "“”"):
            with self.subTest(blank=blank):
                cleaned, tags = sanitize_search_query(blank, names=(NAME,), unit=UNIT)
                self.assertEqual(cleaned, "")
                self.assertIn("empty", tags)


class CardReserveTests(unittest.TestCase):
    def test_limit_respects_reserve(self):
        stub = SimpleNamespace(thresholds=SimpleNamespace(budgets={
            "cards_per_opportunity_first_round": 6, "first_round_reserve_cards": 2}))
        self.assertEqual(first_round_issue_limit(stub), 4)

    def test_limit_never_drops_below_one(self):
        stub = SimpleNamespace(thresholds=SimpleNamespace(budgets={
            "cards_per_opportunity_first_round": 6, "first_round_reserve_cards": 9}))
        self.assertEqual(first_round_issue_limit(stub), 1)


class StopRuleTests(unittest.TestCase):
    def test_first_round_is_never_stale(self):
        self.assertEqual(stale_rounds_after(progress=False, round_index=0,
                                            had_executions=True, stale_before=0, limit=2), 0)

    def test_progress_resets_the_streak(self):
        self.assertEqual(stale_rounds_after(progress=True, round_index=1,
                                            had_executions=True, stale_before=1, limit=2), 0)

    def test_two_stale_rounds_are_needed_with_limit_two(self):
        first = stale_rounds_after(progress=False, round_index=1,
                                   had_executions=True, stale_before=0, limit=2)
        self.assertEqual(first, 1)
        self.assertFalse(reached_no_new_fact(first, 2))
        second = stale_rounds_after(progress=False, round_index=2,
                                    had_executions=True, stale_before=first, limit=2)
        self.assertEqual(second, 2)
        self.assertTrue(reached_no_new_fact(second, 2))

    def test_new_lead_counts_as_progress(self):
        self.assertTrue(made_progress(accepted_delta=0, new_leads=3))
        self.assertTrue(made_progress(accepted_delta=1, new_leads=0))
        self.assertFalse(made_progress(accepted_delta=0, new_leads=0))

    def test_round_without_executions_does_not_count(self):
        self.assertEqual(stale_rounds_after(progress=False, round_index=1,
                                            had_executions=False, stale_before=1, limit=2), 1)


class InstitutionScopeRelevanceTests(unittest.TestCase):
    def test_unit_level_procurement_page_passes_for_unit_scope_cards(self):
        request = _request("Q04")
        hit = _hit("北京理工大学2024年仪器设备采购中标公告")
        score = BochaSearchConnector._relevance_score(hit, request, "S29")
        self.assertIsNotNone(score)
        self.assertEqual(BochaSearchConnector._candidate_scope(hit, request), "institution_lead")

    def test_same_page_still_rejected_for_identity_card(self):
        request = _request("Q01")
        hit = _hit("北京理工大学2024年仪器设备采购中标公告")
        self.assertIsNone(BochaSearchConnector._relevance_score(hit, request, "S29"))

    def test_unit_page_without_topic_terms_is_rejected(self):
        request = _request("Q04")
        hit = _hit("北京理工大学新闻网")
        self.assertIsNone(BochaSearchConnector._relevance_score(hit, request, "S29"))

    def test_person_page_is_tagged_as_named_lead(self):
        request = _request("Q04")
        hit = _hit(f"{NAME}教授课题组共享仪器预约说明")
        self.assertEqual(BochaSearchConnector._candidate_scope(hit, request), "named_group_lead")

    def test_unit_scope_cards_are_the_documented_set(self):
        self.assertEqual(set(UNIT_SCOPE_CARDS),
                         {"Q03", "Q04", "Q05", "Q14", "Q15", "Q16", "Q24", "Q26", "Q27", "Q28", "Q29", "Q30"})


class ConfigWiringTests(unittest.TestCase):
    def test_repository_config_enables_the_new_knobs(self):
        config = app.load_rules()
        budgets = config.thresholds.budgets
        self.assertGreaterEqual(int(budgets.get("first_round_reserve_cards", 0)), 1)
        self.assertGreaterEqual(int(budgets.get("card_attempts_max", 1)), 2)
        self.assertGreaterEqual(int(config.thresholds.stop_conditions.get("no_new_fact_rounds", 1)), 2)
        self.assertNotIn("max_empty_rounds", config.thresholds.stop_conditions)
        self.assertEqual(config.thresholds.version, config.manifest["versions"]["thresholds"])
        self.assertEqual(config.thresholds.version, config.manifest["thresholds"])


if __name__ == "__main__":
    unittest.main()
