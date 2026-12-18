"""Offline passage-ranking acceptance through the actual reading context packer."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from dataclasses import replace
from unittest.mock import patch

from mca_harness import domain
from mca_harness.runtime.context import ReadingContext
from mca_harness.runtime.context_budget import ContextBudget, pack_reading_context
from mca_harness.runtime.passage_ranking import rerank_passages
from mca_harness.runtime.reading_passages import document_passages, rank_passages
from tests.test_acceptance import AcceptanceBase

_QUESTION = (
    "核对方向契合度、购买力、实际痛点、自动化基础、意愿与紧迫度、集成可行性、合规与数据安全。"
)
_BUDGET = ContextBudget(max_chars=3200, max_document_chars=700)
_NOTES = (
    "样例试验室烧结了碳化硅坯体，留有工艺曲线。",
    "样例试验室获批专项拨款七十万元。",
    "样例试验室待检单元有三十批，放行延误。",
    "样例试验室扫码登记每批试样的编号。",
    "样例试验室已发布试点排期，验收在秋季。",
    "样例试验室用 OPC UA 发送状态消息。",
    "样例试验室对运行数据分级授权，并禁止外传。",
)
_HEADER = "【正文节：" + _QUESTION.removeprefix("核对").removesuffix("。") + "】\n"
_DISTRACTOR = _HEADER + "栏目导航：" + _QUESTION + "\n"
_LONG = (
    _DISTRACTOR * 28
    + "".join(f"【正文节：记录{index:02d}】\n{quote}\n" for index, quote in enumerate(_NOTES))
    + "【正文节：参考文献】\n审计日志、OPC UA、试点排期、扫码登记、放行延误、专项拨款、烧结。\n"
)


def _fake_embedding(inputs: Sequence[str]) -> list[list[float]]:
    return [[1.0, 0.0]] + [
        [1.0, 0.0] if any(quote in body for quote in _NOTES) else [0.0, 1.0] for body in inputs[1:]
    ]


def _visible(payload: dict) -> str:
    return "\n".join(span["text"] for doc in payload["documents"] for span in doc["passages"])


class PassageSemanticRecallTests(AcceptanceBase):
    def context(self, text: str = _LONG) -> ReadingContext:
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY, unit="样例试验室")
        doc = self.add_document(text=text, doc_type=domain.DocType.OTHER)
        observation = domain.ToolObservation(
            "OBS",
            self.run.run_id,
            opportunity.opportunity_id,
            "T",
            "read_document",
            document_ids=(doc.document_id,),
        )
        return ReadingContext(
            self.run,
            opportunity,
            entity,
            observation,
            (),
            {doc.document_id: doc},
            {doc.document_id: text},
        )

    def test_default_recalls_seven_late_dimensions_at_same_budget(self) -> None:
        ctx = self.context()
        with patch.dict(os.environ, MCA_PASSAGE_RANKING="off"):
            baseline = pack_reading_context(ctx, _BUDGET, question=_QUESTION)
        with (
            patch.dict(os.environ),
            patch("mca_harness.runtime.passage_ranking.local_embedding") as loader,
        ):
            os.environ.pop("MCA_PASSAGE_RANKING", None)
            loader.return_value.side_effect = _fake_embedding
            improved = pack_reading_context(ctx, _BUDGET, question=_QUESTION)
        self.assertEqual(sum(quote in _visible(baseline) for quote in _NOTES), 0)
        self.assertEqual(sum(quote in _visible(improved) for quote in _NOTES), 7)
        self.assertNotIn("参考文献", _visible(improved))
        self.assertLess(_visible(improved).count("栏目导航"), _visible(baseline).count("栏目导航"))
        loader.return_value.assert_called_once()
        inputs = loader.return_value.call_args.args[0]
        self.assertLessEqual(len(inputs), 17)
        self.assertTrue(all(any(quote in body for body in inputs) for quote in _NOTES))
        for payload in (baseline, improved):
            self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False)), _BUDGET.max_chars)
            for doc in payload["documents"]:
                self.assertLessEqual(
                    sum(len(s["text"]) for s in doc["passages"]), _BUDGET.max_document_chars
                )
                for span in doc["passages"]:
                    self.assertEqual(span["document_id"], doc["document_id"])
                    self.assertEqual(span["text"], _LONG[span["start"] : span["end"]])
                    self.assertEqual(
                        span["passage_id"], f"{doc['document_id']}:{span['start']}-{span['end']}"
                    )

    def test_one_dimension_does_not_expand_the_model_pool_to_seven(self) -> None:
        ctx = self.context()
        with (
            patch.dict(os.environ, MCA_PASSAGE_RANKING="hybrid"),
            patch("mca_harness.runtime.passage_ranking.local_embedding") as loader,
        ):
            loader.return_value.side_effect = _fake_embedding
            payload = pack_reading_context(ctx, _BUDGET, question="核对合规")
        loader.return_value.assert_called_once()
        inputs = loader.return_value.call_args.args[0]
        self.assertIn(_NOTES[-1], _visible(payload))
        self.assertTrue(all(not any(quote in body for body in inputs) for quote in _NOTES[:-1]))

    def test_absent_failed_or_invalid_embedding_uses_original_selection(self) -> None:
        ctx = self.context()
        with patch.dict(os.environ, MCA_PASSAGE_RANKING="off"):
            baseline = pack_reading_context(ctx, _BUDGET, question=_QUESTION)
        with patch.dict(os.environ, MCA_PASSAGE_RANKING="hybrid"):
            for provider in (None, lambda _: [[float("nan")]]):
                with (
                    self.subTest(provider=provider),
                    patch(
                        "mca_harness.runtime.passage_ranking.local_embedding", return_value=provider
                    ),
                ):
                    self.assertEqual(
                        pack_reading_context(ctx, _BUDGET, question=_QUESTION), baseline
                    )
            with patch("mca_harness.runtime.passage_ranking.local_embedding") as loader:
                loader.return_value.side_effect = RuntimeError("test")
                self.assertEqual(pack_reading_context(ctx, _BUDGET, question=_QUESTION), baseline)
                loader.return_value.assert_called_once()

    def test_embedding_breaks_tie_between_concrete_candidates_without_losing_quote(self) -> None:
        strong = "样品制备完成后，逐批记录尺寸偏差。"
        early = "入库数据应保留审计日志。"
        late = _NOTES[-1]
        text = (
            f"【正文节：样品制备】\n{strong}\n"
            f"【正文节：一般记录】\n{early}\n"
            + _DISTRACTOR * 28
            + f"【正文节：末尾记录】\n{late}\n"
        )
        ctx = self.context(text)
        with (
            patch.dict(os.environ, MCA_PASSAGE_RANKING="hybrid"),
            patch("mca_harness.runtime.passage_ranking.local_embedding") as loader,
        ):
            for favored, other in ((early, late), (late, early)):

                def embed(inputs: Sequence[str], favored: str = favored) -> list[list[float]]:
                    return [[1.0, 0.0]] + [
                        [1.0, 0.0] if favored in body else [0.0, 1.0] for body in inputs[1:]
                    ]

                loader.return_value.side_effect = embed
                payload = pack_reading_context(
                    ctx,
                    ContextBudget(max_chars=1750, max_document_chars=120),
                    question="样品制备与合规",
                )
                self.assertIn(strong, _visible(payload))
                self.assertIn(favored, _visible(payload))
                self.assertNotIn(other, _visible(payload))
                self.assertLessEqual(len(json.dumps(payload, ensure_ascii=False)), 1750)

    def test_pack_bypasses_specialized_sources_and_explicit_passage_requests(self) -> None:
        ctx = self.context()
        doc = next(iter(ctx.documents.values()))
        spans = document_passages(doc.document_id, _LONG, {}, _BUDGET.max_document_chars)
        with (
            patch.dict(os.environ, MCA_PASSAGE_RANKING="hybrid"),
            patch("mca_harness.runtime.passage_ranking.local_embedding") as loader,
        ):
            for doc_type in (domain.DocType.PAPER, domain.DocType.ANNUAL_REPORT):
                pack_reading_context(
                    replace(ctx, documents={doc.document_id: replace(doc, doc_type=doc_type)}),
                    _BUDGET,
                    question=_QUESTION,
                )
            payload = pack_reading_context(
                ctx,
                _BUDGET,
                question=_QUESTION,
                requested_passages=(spans[-2].passage_id,),
            )
            self.assertEqual(
                [span["passage_id"] for span in payload["documents"][0]["passages"]],
                [spans[-2].passage_id],
            )
            loader.assert_not_called()

    def test_mixed_original_offsets_are_refused(self) -> None:
        spans = document_passages("D1", _LONG, {}, _BUDGET.max_document_chars)
        ranked = rank_passages(spans, _LONG, _QUESTION)
        ranked[-1] = replace(ranked[-1], passage_id=ranked[-1].passage_id.replace("D1:", "D2:"))
        with patch("mca_harness.runtime.passage_ranking.local_embedding") as loader:
            self.assertIs(rerank_passages(ranked, _LONG, _QUESTION, 700, document_id="D1"), ranked)
            loader.assert_not_called()
