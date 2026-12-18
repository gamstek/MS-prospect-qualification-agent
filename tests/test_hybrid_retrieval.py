"""Fixed-budget offline tests for hybrid original-read ordering."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from mca_harness.domain import Entity, ObservationItem, Opportunity, QueryTask, Track
from mca_harness.runtime.hybrid_retrieval import _RRF_K, HybridScore, score_hybrid
from mca_harness.runtime.read_ranking import ReadCandidate, reorder_read_candidates

_RANKER = "mca_harness.runtime.read_ranking.score_hybrid"


def candidate(
    name: str,
    title: str,
    priority: float = 0.0,
    **metadata: object,
) -> ReadCandidate:
    item = ObservationItem(
        name, title, url=f"https://example.invalid/{name}", source_id="S29", **metadata
    )
    return priority, False, 0, item, "other"


def scenario(
    track: Track,
) -> tuple[Entity, Opportunity, QueryTask, list[ReadCandidate]]:
    if track is Track.ACADEMIC:
        name, unit = "研究者甲", "示例甲大学"
        scope = {"author_affiliation_status": "matched", "matched_institution": unit}
        card, query = "Q02", "微观结构分析 晶界谱系"
        lexical, concept, joint = "晶界谱系", "characterization", "晶界谱系 characterization"
        wrong_scope = {"author_affiliation_status": "mismatch"}
    else:
        name, unit = "示例甲公司", "示例甲基地"
        scope = {"execution_unit": unit}
        card, query = "Q28", "运行记录 真空烧结"
        lexical, concept, joint = "真空烧结", "运行流水", "真空烧结 operating log"
        wrong_scope = {"execution_unit": "示例乙基地"}
    entity = Entity("e", "r", track, name, primary_unit=unit)
    opportunity = Opportunity("o", "r", "e", track, unit, "sample")
    task = QueryTask("t", "r", "o", card, query, "search_records")
    pool = [
        candidate("lexical", f"{lexical} {lexical} {lexical}", identifiers=scope),
        candidate("concept", concept, 0.02, identifiers=scope),
        candidate("joint", joint, 0.04, identifiers=scope),
        candidate("unrelated", "图书编目", 0.1, identifiers=scope),
        candidate("wrong", query, 0.11, identifiers=wrong_scope),
    ]
    return entity, opportunity, task, pool


class HybridRetrievalTests(TestCase):
    def test_chinese_aliases_cross_language_and_distinct_features(self):
        synonyms, english, lexical, unrelated = score_hybrid(
            "运行记录 QX17",
            ["运行流水", "operating log", "QX17", "节日安排 catalog"],
        )
        self.assertEqual(english.bm25, 0)
        self.assertEqual(english.text_cosine, 0)
        self.assertEqual(english.concept_cosine, 1)
        self.assertEqual(synonyms.matched_concepts, english.matched_concepts)
        self.assertGreater(lexical.bm25, 0)
        self.assertGreater(lexical.text_cosine, 0)
        self.assertEqual(lexical.concept_cosine, 0)
        self.assertEqual(unrelated.rrf_score, 0)
        self.assertIsNone(unrelated.vector_rank)
        self.assertEqual(score_hybrid("SDK", []), [])
        self.assertEqual(score_hybrid("", ["operating log"])[0].rrf_score, 0)
        self.assertEqual(score_hybrid("SDK", ["hSDK"])[0].rrf_score, 0)

    def test_provider_batch_and_invalid_or_failed_batches(self):
        docs = ["说明甲", "记录乙"]
        embed = Mock(return_value=[[1, 0], [0, 1], [1, 0]])
        scores = score_hybrid("薄膜", docs, embed=embed)
        embed.assert_called_once_with(("薄膜", *docs))
        self.assertEqual(scores[1].embedding_status, "provided")
        self.assertEqual(scores[1].embedding_cosine, 1)
        self.assertEqual(scores[1].vector_rank, 1)
        offline = score_hybrid("薄膜", docs)
        providers = (
            Mock(side_effect=RuntimeError("unavailable")),
            Mock(return_value=[[1, 0]]),
            Mock(return_value=[[1, 0], [1], [1, 0]]),
            Mock(return_value=[[1, 0], [0, 0], [1, 0]]),
            Mock(return_value=[[1, 0], [float("nan"), 0], [1, 0]]),
        )
        for provider in providers:
            with self.subTest(provider=provider):
                actual = score_hybrid("薄膜", docs, embed=provider)
                self.assertEqual(
                    actual,
                    [replace(score, embedding_status="fallback_offline") for score in offline],
                )

    def test_fixed_budget_old_rules_and_ablation_both_tracks(self):
        # Zeroing the fusion restores the old rules. Each ablation keeps one RRF term.
        def ablate(query: str, documents: list[str], arm: str) -> list[HybridScore]:
            scores = score_hybrid(query, documents)
            ranks = {
                "old_rules": [None] * len(scores),
                "bm25": [score.bm25_rank for score in scores],
                "vector": [score.vector_rank for score in scores],
            }
            return [
                replace(score, rrf_score=(_RRF_K + 1) / (2 * (_RRF_K + rank)) if rank else 0)
                for score, rank in zip(scores, ranks[arm], strict=True)
            ]

        read_limit = 1
        for track in (Track.ACADEMIC, Track.INDUSTRY):
            entity, opp, task, pool = scenario(track)
            for arm, selected, failure in (
                ("old_rules", "lexical", True),
                ("bm25", "lexical", True),
                ("vector", "concept", False),
                ("hybrid", "joint", False),
            ):
                with self.subTest(track=track, arm=arm):
                    scorer = (
                        score_hybrid
                        if arm == "hybrid"
                        else (lambda query, documents, mode=arm: ablate(query, documents, mode))
                    )
                    with patch(_RANKER, side_effect=scorer) as scoring:
                        ranked, preferences = reorder_read_candidates(
                            pool, {0: task}, entity=entity, opportunity=opp, cutoff="2026-12-17"
                        )
                    self.assertCountEqual(
                        [r[3].item_id for r in ranked], [r[3].item_id for r in pool]
                    )
                    self.assertNotIn(task.target_gap, scoring.call_args.args[1])
                    chosen = [entry[3] for entry in ranked[:read_limit]]
                    self.assertEqual([item.item_id for item in chosen], [selected])
                    transport = Mock(
                        side_effect=lambda url: None if url.endswith("/lexical") else "fixture body"
                    )
                    responses = [transport(item.url) for item in chosen]
                    self.assertEqual(transport.call_count, read_limit)
                    self.assertEqual(responses.count(None), int(failure))
                    self.assertEqual(
                        sum(
                            body is not None and item.item_id == "joint"
                            for item, body in zip(chosen, responses)
                        ),
                        int(arm == "hybrid"),
                    )
                    wrong = preferences[0, "S29", pool[-1][3].url]
                    self.assertIsNone(wrong.hybrid)
                    self.assertEqual(wrong.hybrid_skip_reason, "other_unit")
                    if arm == "hybrid":
                        audit = preferences[0, "S29", chosen[0].url].audit()
                        self.assertGreater(audit["bm25_score"], 0)
                        self.assertGreater(audit["concept_cosine"], 0)
                        self.assertGreater(audit["hybrid_boost"], 0)

    def test_protected_positions_penalties_and_no_cross_task_pooling(self):
        entity, opp, task, pool = scenario(Track.INDUSTRY)
        opp = replace(opp, project_ref="PRJ-001", lot_ref="02")
        scope = {"execution_unit": opp.execution_unit, "project_ref": "PRJ-001", "lot_ref": "02"}
        regular = [(*item[:3], replace(item[3], identifiers=scope), item[4]) for item in pool[:4]]
        pinned = candidate("pinned", task.target_gap, -2)
        doi = candidate("doi", task.target_gap, identifiers={"doi": "opaque"})
        doi = (*doi[:3], replace(doi[3], source_id="S39"), doi[4])
        unassigned = (*regular[0][:2], 7, *regular[0][3:])
        stale = candidate("stale", task.target_gap, publish_date="2000-01-01", identifiers=scope)
        cutoff = candidate("future", task.target_gap, publish_date="2027-01-01", identifiers=scope)
        wrong_project = candidate(
            "wrong-project", task.target_gap, identifiers={**scope, "project_ref": "PRJ-002"}
        )
        wrong_lot = candidate("wrong-lot", task.target_gap, identifiers={**scope, "lot_ref": "03"})
        restricted = candidate(
            "restricted", task.target_gap, identifiers={**scope, "read_access": "domain_restricted"}
        )
        leads = [
            pinned,
            regular[0],
            doi,
            regular[1],
            unassigned,
            *regular[2:],
            stale,
            cutoff,
            wrong_project,
            wrong_lot,
            restricted,
        ]
        ranked, preferences = reorder_read_candidates(
            leads, {0: task}, entity=entity, opportunity=opp, cutoff="2026-12-17"
        )
        for index in (0, 2, 4):
            self.assertIs(ranked[index], leads[index])
        for slot, reason in (
            (stale, "time_window"),
            (cutoff, "time_window"),
            (wrong_project, "project_or_lot"),
            (wrong_lot, "project_or_lot"),
            (restricted, "restricted_or_indirect"),
        ):
            preference = preferences[0, "S29", slot[3].url]
            self.assertEqual(preference.hybrid_skip_reason, reason)
            self.assertEqual(preference.adjustment, 1.5)
            self.assertEqual(preference.hybrid_boost, 0)

    def test_small_disjoint_pools_and_equal_scores_keep_stable_order(self):
        entity, opp, task, _ = scenario(Track.ACADEMIC)
        first = candidate("first", "characterization")
        second = (0.0, False, 1, candidate("second", "unrelated")[3], "other")
        for leads, tasks in (
            ([first], {0: task}),
            ([first, second], {0: task, 1: replace(task, task_id="t2")}),
            ([first, candidate("tie", "characterization")], {0: task}),
            ([first, candidate("zero", "none")], {0: replace(task, target_gap="ZZ99")}),
        ):
            with self.subTest(leads=leads):
                ranked, preferences = reorder_read_candidates(
                    leads, tasks, entity=entity, opportunity=opp, cutoff="2026-12-17"
                )
                self.assertEqual(ranked, leads)
                self.assertTrue(all(pref.hybrid_boost == 0 for pref in preferences.values()))
