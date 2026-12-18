"""Offline document reranking contracts and an optional pinned-weight smoke test."""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock, patch

from mca_harness.domain import Entity, Opportunity, QueryTask, Track
from mca_harness.runtime.cross_encoder import (
    FILES,
    MAX_PAIRS,
    local_cross_encoder,
    model_directory,
)
from mca_harness.runtime.read_ranking import ReadCandidate, reorder_read_candidates
from tests.test_hybrid_retrieval import candidate

LOADER = "mca_harness.runtime.read_ranking.local_cross_encoder"
CUTOFF = "2026-12-17"


class CrossEncoderTests(TestCase):
    def setUp(self) -> None:
        self.entity = Entity("e", "r", Track.INDUSTRY, "示例材料组织")
        self.opp = Opportunity("o", "r", "e", Track.INDUSTRY, "试验单元甲", "sample")
        self.task = QueryTask("q", "r", "o", "Q28", "运行记录 复测等待", "search_records")
        self.pool = [
            candidate("a", "试验单元甲 运行记录 停机清单"),
            candidate("b", "试验单元甲 运行记录 逐批复测等待"),
        ]

    def rank(
        self,
        pool: list[ReadCandidate],
        *,
        enabled: bool,
        tasks: dict[int, QueryTask] | None = None,
        use_local_embedding: bool = False,
    ):
        with patch.dict("os.environ", MCA_READ_RERANKER="on" if enabled else ""):
            return reorder_read_candidates(
                pool,
                tasks or {0: self.task},
                entity=self.entity,
                opportunity=self.opp,
                cutoff=CUTOFF,
                use_local_embedding=use_local_embedding,
            )

    def test_default_off_and_tied_scores_keep_hybrid_order(self) -> None:
        with patch(LOADER) as loader:
            baseline, _ = self.rank(self.pool, enabled=False)
            loader.assert_not_called()
            loader.return_value.return_value = [0.0, 0.0]
            tied, prefs = self.rank(self.pool, enabled=True)
        self.assertEqual(tied, baseline)
        self.assertEqual({p.reranker_status for p in prefs.values()}, {"scored"})

    def test_scorer_can_change_order_but_cannot_change_candidate_metadata(self) -> None:
        baseline, prefs = self.rank(self.pool, enabled=False)
        before = [entry[3].to_dict() for entry in self.pool]
        with patch(LOADER, return_value=Mock(return_value=[-2.0, 3.0])) as loader:
            ranked, scored = self.rank(self.pool, enabled=True)
        self.assertEqual(ranked, baseline[::-1])
        self.assertIs(ranked[0][3], baseline[1][3])
        self.assertEqual([entry[3].to_dict() for entry in self.pool], before)
        model_query, documents = loader.return_value.call_args.args
        self.assertEqual(model_query, self.task.target_gap)
        self.assertEqual(documents, [f"{entry[3].title} " for entry in baseline])
        for key, preference in prefs.items():
            self.assertEqual(
                {k: v for k, v in scored[key].audit().items() if not k.startswith("reranker_")},
                preference.audit(),
            )

    def test_unavailable_failed_and_invalid_scores_keep_hybrid_order(self) -> None:
        baseline, _ = self.rank(self.pool, enabled=False)
        scorers = (
            (None, "unavailable"),
            (Mock(side_effect=RuntimeError), "fallback_hybrid"),
            (Mock(return_value=[0.0]), "fallback_hybrid"),
            (Mock(return_value=[0.0, float("nan")]), "fallback_hybrid"),
            (Mock(return_value=[0.0, float("inf")]), "fallback_hybrid"),
        )
        for scorer, status in scorers:
            with self.subTest(status=status), patch(LOADER, return_value=scorer):
                ranked, prefs = self.rank(self.pool, enabled=True)
                self.assertEqual(ranked, baseline)
                self.assertEqual({p.reranker_status for p in prefs.values()}, {status})
                self.assertTrue(all(p.reranker_logit is None for p in prefs.values()))

    def test_scope_and_dedicated_slots_exclude_pairs_before_inference(self) -> None:
        unscored = [
            candidate(
                "restricted", "受限 运行记录", identifiers={"read_access": "domain_restricted"}
            ),
            candidate("future", "未来 运行记录", publish_date="2027-01-01"),
            candidate("other", "其他 运行记录", identifiers={"execution_unit": "试验单元乙"}),
            candidate("dedicated", "专用 运行记录", priority=-2),
            candidate(
                "faculty",
                "师资入口 运行记录",
                identifiers={"discovery_route": "official_faculty_directory"},
            ),
            candidate("different_rule", "试验单元甲 运行记录", priority=1),
        ]
        pool = [*self.pool, *unscored]
        baseline, _ = self.rank(pool, enabled=False)
        scorer = Mock(return_value=[-1.0, 1.0])
        with patch(LOADER, return_value=scorer):
            ranked, _ = self.rank(pool, enabled=True)
        self.assertCountEqual(
            scorer.call_args.args[1], [f"{entry[3].title} " for entry in self.pool]
        )
        for entry in unscored:
            self.assertIs(ranked[baseline.index(entry)][3], entry[3])

    def test_top_eight_per_task_and_no_cross_opportunity_pairs(self) -> None:
        pool = [candidate(str(i), f"试验单元甲 运行记录 编号 {i}") for i in range(MAX_PAIRS + 2)]
        for index in (1, 2):
            pool.extend(
                (priority, window, index, replace(item, title=f"{index}组 {item.title}"), kind)
                for priority, window, _, item, kind in self.pool
            )
        tasks = {
            0: self.task,
            1: replace(self.task, task_id="q2", target_gap="运行记录 节拍"),
            2: replace(self.task, task_id="q3", opportunity_id="other"),
        }
        baseline, _ = self.rank(pool, enabled=False, tasks=tasks)
        scorer = Mock(side_effect=lambda query, docs: list(range(len(docs))))
        with patch(LOADER, return_value=scorer):
            ranked, _ = self.rank(pool, enabled=True, tasks=tasks)
        self.assertEqual(
            {query: len(docs) for query, docs in (call.args for call in scorer.call_args_list)},
            {self.task.target_gap: MAX_PAIRS, tasks[1].target_gap: 2},
        )
        task_zero = [entry for entry in baseline if entry[2] == 0]
        self.assertEqual(
            [entry for entry in ranked if entry[2] == 0],
            task_zero[:MAX_PAIRS][::-1] + task_zero[MAX_PAIRS:],
        )
        self.assertEqual([entry[2] for entry in ranked], [entry[2] for entry in baseline])

    def test_installed_model_offline_bilingual_and_same_input_ranker(self) -> None:
        if not all((model_directory() / name.rsplit("/", 1)[-1]).is_file() for name in FILES):
            self.skipTest("pinned reranker assets are not installed")
        scorer = local_cross_encoder()
        self.assertIsNotNone(scorer)
        for query, documents in (
            ("真空烧结炉的操作温度是多少？", ["展厅周一关闭。", "炉温设定为 1250 摄氏度。"]),
            ("What is the furnace temperature?", ["The lobby is closed.", "炉温设定为 1250℃。"]),
        ):
            with self.subTest(query=query):
                scores = scorer(query, documents)
                self.assertGreater(scores[1], scores[0])
        baseline, _ = self.rank(self.pool, enabled=False, use_local_embedding=True)
        ranked, prefs = self.rank(self.pool, enabled=True, use_local_embedding=True)
        self.assertCountEqual(ranked, baseline)
        self.assertEqual({p.reranker_status for p in prefs.values()}, {"scored"})
