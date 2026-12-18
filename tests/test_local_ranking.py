"""Exercise the default retrieval path without requiring a model download."""

import os
from unittest import TestCase
from unittest.mock import patch

from mca_harness.domain import Track
from mca_harness.runtime.local_embedding import local_embedding
from mca_harness.runtime.passage_ranking import rerank_passages
from mca_harness.runtime.read_ranking import reorder_read_candidates
from mca_harness.runtime.reading_passages import Passage, select_passages
from tests.test_hybrid_retrieval import scenario
from tests.test_retrieval_dag import TOPIC, trial


class LocalRankingTests(TestCase):
    def test_default_runner_keeps_ranked_choice_after_review_failure(self) -> None:
        outcome = trial("semantic", model="error")
        self.assertEqual(outcome["bodies"], [TOPIC])
        self.assertEqual((outcome["external"], outcome["model"]), (2, 2))
        self.assertEqual(outcome["coverage"], 0)

    def test_disable_and_fallback(self) -> None:
        with patch.dict(os.environ, MCA_READ_EMBEDDING="off"):
            self.assertIsNone(local_embedding())
            entity, opp, task, pool = scenario(Track.INDUSTRY)
            args = dict(entity=entity, opportunity=opp, cutoff="2026-12-17")
            self.assertEqual(
                reorder_read_candidates(pool, {0: task}, **args),
                reorder_read_candidates(pool, {0: task}, use_local_embedding=True, **args),
            )

    def test_document_embedding_is_audited(self) -> None:
        entity, opp, task, pool = scenario(Track.ACADEMIC)
        with patch("mca_harness.runtime.read_ranking.local_embedding") as loader:
            loader.return_value.return_value = [[1, 0], [0, 1], [1, 0], [0, 1], [0, 1]]
            _, prefs = reorder_read_candidates(
                pool,
                {0: task},
                entity=entity,
                opportunity=opp,
                cutoff="2026-12-17",
                use_local_embedding=True,
            )
            self.assertTrue(
                any(p.audit().get("embedding_status") == "provided" for p in prefs.values())
            )

    def test_passage_selection_preserves_offsets_and_limit(self) -> None:
        spans = [Passage(str(i), "", i * 4, i * 4 + 4) for i in range(3)]
        text = "对象介绍行政例会数周等待"
        with patch("mca_harness.runtime.passage_ranking.local_embedding") as loader:
            loader.return_value.return_value = [[1, 0], [0, 1], [1, 0]]
            order = rerank_passages(spans, text, "检测积压", 8)
            self.assertEqual(select_passages(order, text, "检测积压", 8), [spans[0], spans[2]])
            self.assertEqual(rerank_passages(spans, text, "检测积压", 12), spans)
            loader.return_value.side_effect = RuntimeError()
            self.assertEqual(rerank_passages(spans, text, "检测积压", 8), spans)
