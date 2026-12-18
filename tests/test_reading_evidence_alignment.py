"""Synthetic academic original reading through the bounded reader and verifier."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from mca_harness import domain
from mca_harness.runtime.context import ReadingContext, build_reading_context
from mca_harness.runtime.context_budget import ContextBudget, pack_reading_context
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ArticleReading, ReActPlanner
from mca_harness.runtime.reading_citations import align_news_citation
from mca_harness.runtime.reading_passages import Passage, select_passages
from tests.test_acceptance import AcceptanceBase

_NAME = "样例甲"
_UNIT = "样例材料学院"
_QUESTION = "核对样例甲课题组的材料实物实验任务、制备工艺、样品批次与仪器表征测量记录"
_BUDGET = ContextBudget(max_chars=9000, max_document_chars=480)
_MAIN = "样例材料学院样例甲课题组制备了三批多孔陶瓷试样，并用XRD完成了表征。"
_EXTRA = "样例材料学院样例甲课题组对三批陶瓷试样完成了实物测试。"
_NEIGHBOR = (
    "样例甲教授介绍了交流安排。样例材料学院样例乙课题组制备了钛合金试样，并记录了实际疲劳测试数据。"
)
_NAV = f"栏目导航：{_QUESTION}；作者贡献、设备仪器、制样测试、归属操作方与运行记录。"
_BIO = f"人物头衔：{_QUESTION}。样例甲教授受邀担任专题交流主持人。"


def _legacy_news_selection(
    ranked: list[Passage], text: str, question: str, limit: int, *, required_prefix: int, **_: Any
) -> list[Passage]:
    return select_passages(ranked, text, question, limit, required_prefix=required_prefix)


def _shown(payload: dict) -> list[dict]:
    document = payload["documents"][0]
    return document.get("passages", [{"start": 0, "text": document["text"]}])


class ReadingEvidenceAlignmentTests(AcceptanceBase):
    def _context(
        self, text: str, *, access: domain.AccessLevel = domain.AccessLevel.FULL_TEXT
    ) -> ReadingContext:
        entity, opportunity = self.add_entity(name=_NAME, unit=_UNIT)
        doc = self.add_document(
            text=text,
            title="样例学院技术交流新闻",
            publisher=_UNIT,
            doc_type=domain.DocType.NEWS,
            source_id="S33",
            url="https://sample.invalid/research/news",
            access_level=access,
        )
        observation = domain.ToolObservation(
            "OBS",
            self.run.run_id,
            opportunity.opportunity_id,
            "T",
            "read_document",
            document_ids=(doc.document_id,),
        )
        return replace(
            build_reading_context(
                run=self.run,
                opportunity=opportunity,
                entity=entity,
                observation=observation,
                documents={doc.document_id: doc},
                texts={doc.document_id: text},
                claims=(),
            ),
            question=_QUESTION,
        )

    def _read(
        self, ctx: ReadingContext, reply: dict, *, budget: ContextBudget = _BUDGET
    ) -> tuple[ArticleReading, dict]:
        planner = ReActPlanner(
            self.config,
            LlmConfig("https://model.invalid", "", "test"),
            budget=budget,
        )
        self.addCleanup(planner.close)
        with patch.object(planner, "_chat_claims", return_value=reply) as model:
            result = planner.inspect_document(ctx, allow_additional_read=False)
        model.assert_called_once()
        user = model.call_args.args[1]
        self.assertLessEqual(len(user), budget.max_chars)
        self.assertEqual(result.additional_reads, 0)
        return result, json.loads(user)

    def _claim(self, ctx: ReadingContext, quote: str, *, fact: str = _MAIN, **kwargs: Any) -> dict:
        return dict(
            judgment_key="DIR-MATERIAL-TASK",
            document_id=next(iter(ctx.documents)),
            fact=fact,
            quote=quote,
            locator="模型给出的错误位置",
            **kwargs,
        )

    def test_same_news_and_budget_recovers_direction_without_another_read(self) -> None:
        original = "\n".join([*([_NAV, _BIO, _NEIGHBOR] * 10), _MAIN, _EXTRA])
        ctx = self._context(original)
        reply = {
            "claims": [
                self._claim(
                    ctx,
                    _MAIN.replace("陶瓷", "陶\n瓷"),
                    additional_citations=[{"quote": _EXTRA.replace("试样", "试 样")}],
                )
            ]
        }
        with (
            patch(
                "mca_harness.runtime.context_budget.select_academic_news_passages",
                _legacy_news_selection,
            ),
            patch("mca_harness.runtime.react.academic_news_original", return_value=False),
        ):
            before, old_payload = self._read(ctx, reply)
        after, new_payload = self._read(ctx, reply)
        old, new = _shown(old_payload), _shown(new_payload)
        self.assertFalse(any(_MAIN in part["text"] for part in old))
        self.assertEqual(dict(before.claim_rejections), {"main_quote_not_visible": 1})
        self.assertFalse(before.claims)
        self.assertLessEqual(len(new), len(old))
        self.assertLessEqual(sum(len(part["text"]) for part in new), _BUDGET.max_document_chars)
        self.assertEqual({part["passage_id"] for part in new}, set(after.inspected_passages))
        for part in new:
            self.assertEqual(part["text"], original[part["start"] : part["end"]])

        self.assertEqual(len(after.claims), 1)
        proposal = after.claims[0]
        for cite, raw in zip(proposal.citations, (_MAIN, _EXTRA), strict=True):
            self.assertEqual(cite.quote, raw)
            self.assertEqual(cite.locator, f"正文字符 {original.index(raw) + 1}")
        score_before, _, _ = self.evaluate(ctx.entity, ctx.opportunity)
        self.assertIsNone(score_before.dimensions["direction"].anchor)
        decisions = self.verify(ctx.entity, ctx.opportunity, after.claims, ctx.documents, ctx.texts)
        self.assertEqual(decisions[0].reason_code, "OK_ACCEPTED")
        score_after, _, _ = self.evaluate(ctx.entity, ctx.opportunity)
        self.assertEqual(score_after.dimensions["direction"].anchor, 3)

    def test_close_person_and_fabricated_quotes_do_not_score(self) -> None:
        denial = "样例材料学院样例甲课题组没有进行实物实验，相关制备过程仅用数值模拟分析。"
        original = "\n".join((_MAIN, _NEIGHBOR, _EXTRA, denial))
        ctx = self._context(original)
        other = _NEIGHBOR.split("。", maxsplit=1)[1]
        borrowed = self._claim(ctx, other.replace("疲劳", "疲\n劳"))
        exact_borrowed = self._claim(ctx, other)
        recovered_unattributed = self._claim(ctx, "并用XRD完成了表\n征。")
        borrowed_extra = self._claim(ctx, _MAIN, additional_citations=[{"quote": other}])
        invented = self._claim(ctx, _MAIN.replace("三批", "五批"))
        cross_line = self._claim(ctx, _MAIN + _NEIGHBOR)
        wrong_extra = self._claim(ctx, _MAIN, additional_citations=[{"quote": _EXTRA[:-1] + "！"}])
        cross_document = self._claim(
            ctx,
            _MAIN,
            additional_citations=[
                {
                    "document_id": "D-OTHER",
                    "quote": _EXTRA,
                }
            ],
        )
        result, _ = self._read(
            ctx,
            {
                "claims": [
                    borrowed,
                    exact_borrowed,
                    recovered_unattributed,
                    borrowed_extra,
                    invented,
                    cross_line,
                    wrong_extra,
                    cross_document,
                    self._claim(ctx, denial, fact="样例甲课题组完成了试样的实际制备。"),
                ]
            },
        )
        self.assertEqual(
            dict(result.claim_rejections),
            {
                "main_quote_not_visible": 2,
                "additional_quote_not_visible": 1,
                "additional_citation_wrong_document": 1,
                "main_quote_subject_mismatch": 2,
                "main_quote_subject_unconfirmed": 1,
                "additional_quote_subject_mismatch": 1,
            },
        )
        self.assertEqual([proposal.quote for proposal in result.claims], [denial])
        decisions = self.verify(
            ctx.entity, ctx.opportunity, result.claims, ctx.documents, ctx.texts
        )
        self.assertIsNone(decisions[0].claim.validated_anchor)
        score, _, _ = self.evaluate(ctx.entity, ctx.opportunity)
        self.assertIsNone(score.dimensions["direction"].anchor)

    def test_alignment_uses_only_unique_real_offsets_of_shown_parts(self) -> None:
        quote = "材料样品由实验室制备，使用 XRD 实测。"
        raw = "材料样品由实验室制备，使用\u00a0 XRD 实测。"
        part = {"start": 12, "text": "前文" + raw}
        overlap = {"start": 14, "text": raw}
        aligned, reason = align_news_citation([part, overlap], quote.replace("料样", "料\n样"))
        self.assertEqual((aligned, reason), ({"quote": raw, "locator": "正文字符 15"}, ""))
        result, reason = align_news_citation([part, {**overlap, "start": 40}], quote)
        self.assertEqual((result, reason), (None, "ambiguous"))
        self.assertEqual(align_news_citation([part], raw)[0]["quote"], raw)
        split = raw.index("制备")
        self.assertEqual(
            align_news_citation(
                [
                    {"start": 14, "text": raw[:split]},
                    {"start": 14 + split, "text": raw[split:]},
                ],
                quote,
            ),
            (None, "not_visible"),
        )
        self.assertEqual(
            align_news_citation([part], quote.replace("XRD", "XR D")), (None, "not_visible")
        )

    def test_ambiguous_primary_and_additional_citations_are_auditable(self) -> None:
        ctx = self._context("\n".join((_MAIN, _EXTRA, _EXTRA)))
        ambiguous = _EXTRA.replace("试样", "试\n样")
        result, _ = self._read(
            ctx,
            {
                "claims": [
                    self._claim(ctx, ambiguous),
                    self._claim(ctx, _MAIN, additional_citations=[{"quote": ambiguous}]),
                ]
            },
        )
        self.assertEqual(
            dict(result.claim_rejections),
            {
                "main_quote_ambiguous": 1,
                "additional_quote_ambiguous": 1,
            },
        )
        self.assertFalse(result.claims)

    def test_abstract_does_not_enter_academic_news_promotion(self) -> None:
        ctx = self._context(_NAV * 10 + _MAIN, access=domain.AccessLevel.ABSTRACT)
        with patch("mca_harness.runtime.context_budget.select_academic_news_passages") as picker:
            payload = pack_reading_context(ctx, _BUDGET, question=ctx.question)
        picker.assert_not_called()
        self.assertEqual(payload["documents"][0]["access_level"], "abstract")
        self.assertNotIn(_MAIN, payload["documents"][0]["text"])

    def test_requested_passage_and_shown_prior_excerpt_keep_separate_offsets(self) -> None:
        extra = "三批试样的衍射数据分别编入 A1、A2、A3 号记录。"
        original = "\n".join([_MAIN, *([_NAV, _BIO, _NEIGHBOR] * 6), extra])
        ctx = self._context(original)
        doc_id = next(iter(ctx.documents))
        planner = ReActPlanner(
            self.config,
            LlmConfig("https://model.invalid", "", "test"),
            budget=_BUDGET,
        )
        self.addCleanup(planner.close)
        requests = []

        def reply(_system: str, user: str) -> dict:
            payload = json.loads(user)
            requests.append(payload)
            if len(requests) == 1:
                self.assertTrue(any(_MAIN in part["text"] for part in _shown(payload)))
                self.assertFalse(any(extra in part["text"] for part in _shown(payload)))
                ref = next(
                    part["passage_id"]
                    for part in payload["unread_passages"]
                    if extra in original[part["start"] : part["end"]]
                )
                return {
                    "claims": [],
                    "read_passages": [ref],
                    "retain_quotes": [{"document_id": doc_id, "quote": _MAIN}],
                }
            self.assertTrue(any(_MAIN in part["text"] for part in payload["prior_passages"]))
            self.assertTrue(any(extra in part["text"] for part in _shown(payload)))
            self.assertFalse(any(_MAIN in part["text"] for part in _shown(payload)))
            return {
                "claims": [
                    self._claim(
                        ctx,
                        _MAIN.replace("陶瓷", "陶\n瓷"),
                        additional_citations=[{"quote": extra}],
                    )
                ]
            }

        with patch.object(planner, "_chat_claims", side_effect=reply):
            result = planner.inspect_document(ctx)
        self.assertEqual(len(requests), 2)
        self.assertEqual(result.additional_reads, 1)
        self.assertEqual(len(result.claims), 1)
        self.assertEqual([cite.quote for cite in result.claims[0].citations], [_MAIN, extra])
        self.assertEqual(
            [cite.locator for cite in result.claims[0].citations],
            [
                "正文字符 1",
                f"正文字符 {original.index(extra) + 1}",
            ],
        )
