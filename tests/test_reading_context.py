"""Offline original-text comparisons through the real bounded reading packer."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from unittest.mock import patch

from mca_harness import domain
from mca_harness.runtime.context import ReadingContext, build_reading_context
from mca_harness.runtime.context_budget import ContextBudget, pack_reading_context
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.react import ReActPlanner
from mca_harness.runtime.reading_passages import (
    _select_by_fields,
    document_passages,
    rank_passages,
    select_passages,
)
from mca_harness.runtime.reading_passages import table_passages
from tests.test_acceptance import AcceptanceBase

_CAP = ContextBudget(max_chars=8000, max_document_chars=480)
_PREFACE = "本年度常规事项的说明。\n" * 80
_HEADER = "合并利润表\n2025年1-12月\n单位：万元 币种：人民币\n项目 附注 2025年度 2024年度\n"
_ROWS = "管理费用 10,010.00 8,880.00\n" * 40
_KEY = "研发费用 18,234.00 12,345.00"
_PROJECT = "重要在建工程项目本期变动情况\n单位：元\n项目名称 预算数 期初余额 期末余额\n"
_QUERY = "核对研发费用"
_PARENT = "4、母公司利润表\n单位:元\n项目 2025年度 2024年度\n"
_COST_ROWS = (
    "一、营业收入 98,765,432.10 87,654,321.00\n"
    "减:营业成本 76,543,210.00 65,432,100.00\n"
    "税金及附加 567,890.00 456,780.00\n"
    "销售费用 345,678.00 234,567.00\n"
    "管理费用 123,456.00 112,345.00\n"
)


def _source(*pages: str) -> tuple[str, dict]:
    bounds = []
    pos = 0
    for page in pages:
        bounds.append([pos, pos + len(page)])
        pos += len(page) + 1
    return "\n".join(pages), {"pdf_page_ranges": bounds}


def _group(question: str, *pages: str) -> list[str]:
    text, metadata = _source(*pages)
    spans = document_passages("D", text, metadata, _CAP.max_document_chars)
    ranked = rank_passages(spans, text, question)
    return [text[p.start : p.end] for p in table_passages(ranked, text, question, [])]


class ReadingContextTests(AcceptanceBase):
    def _context(self, *pages: str) -> ReadingContext:
        text, metadata = _source(*pages)
        entity, opportunity = self.add_entity(track=domain.Track.INDUSTRY)
        doc = self.add_document(text=text, doc_type=domain.DocType.ANNUAL_REPORT)
        doc = replace(doc, identifiers=metadata, locator_kind="page")
        observation = domain.ToolObservation(
            "OBS",
            self.run.run_id,
            opportunity.opportunity_id,
            "T",
            "read_document",
            document_ids=(doc.document_id,),
        )
        return build_reading_context(
            run=self.run,
            opportunity=opportunity,
            entity=entity,
            observation=observation,
            documents={doc.document_id: doc},
            texts={doc.document_id: text},
            claims=(),
        )

    def test_same_budget_packs_header_and_row_as_distinct_source_passages(self) -> None:
        ctx = self._context(_PREFACE + _HEADER + _ROWS + _KEY)
        doc = next(iter(ctx.documents.values()))
        original = ctx.text_for(doc.document_id)
        fingerprint = sha256(original.encode()).hexdigest()
        with patch("mca_harness.runtime.context_budget.select_passages", _select_by_fields):
            before = pack_reading_context(ctx, _CAP, question=_QUERY)
        after = pack_reading_context(ctx, _CAP, question=_QUERY)
        old, new = (p["documents"][0]["passages"] for p in (before, after))
        self.assertTrue(any(_KEY in s["text"] for s in old))
        self.assertFalse(any("单位：万元" in s["text"] for s in old))
        self.assertTrue(any(_HEADER in s["text"] for s in new))
        self.assertTrue(any(_KEY in s["text"] for s in new))
        self.assertLessEqual(len(new), len(old))
        self.assertLessEqual(sum(len(s["text"]) for s in new), _CAP.max_document_chars)
        self.assertEqual(doc.content_fingerprint, fingerprint)
        self.assertEqual(ctx.text_for(doc.document_id), original)
        for span in new:
            start, end = span["start"], span["end"]
            self.assertEqual(span["text"], original[start:end])
            self.assertEqual(span["passage_id"], f"{doc.document_id}:{start}-{end}")
            self.assertEqual(span["pdf_page"], 1)
            self.assertFalse(_KEY in span["text"] and _HEADER in span["text"])

    def test_parent_statement_deductions_keep_adjacent_header_and_expense(self) -> None:
        earlier = "母公司研发费用相关说明见财务报表附注。\n" * 40
        for prefix in ("减:", "减：", "减 ： "):
            with self.subTest(prefix=prefix):
                page = _PARENT + _COST_ROWS.replace("减:", prefix) + _KEY
                ctx = self._context(earlier, page)
                payload = pack_reading_context(ctx, _CAP, question="母公司研发费用")
                selected = payload["documents"][0]["passages"]
                parts = [span for span in selected if span["pdf_page"] == 2]
                self.assertEqual(len(parts), 2)
                self.assertIn(_PARENT, parts[0]["text"])
                self.assertIn(_KEY, parts[1]["text"])
                self.assertEqual(parts[0]["end"], parts[1]["start"])
                for part in parts:
                    self.assertEqual(
                        part["text"], (earlier + "\n" + page)[part["start"] : part["end"]]
                    )
                self.assertLessEqual(sum(len(s["text"]) for s in selected), _CAP.max_document_chars)

    def test_explicit_parent_expense_precedes_generic_revenue_in_header(self) -> None:
        question = "核对母公司研发费用，另查营业收入"
        page = _PARENT + _COST_ROWS + _KEY
        found = _group(question, page)
        self.assertTrue(any(_PARENT in s for s in found))
        self.assertTrue(any(_KEY in s for s in found))
        costs = _group("核对母公司营业成本", page)
        self.assertTrue(any("减:营业成本 76,543,210.00 65,432,100.00" in s for s in costs))

    def test_deduction_does_not_bridge_statements_or_page_breaks(self) -> None:
        question = "母公司研发费用"
        parent = _PARENT + _COST_ROWS
        group = _HEADER + _COST_ROWS + "研发费用 999,999.00 888,888.00"
        self.assertFalse(_group(question, parent + group))
        self.assertFalse(_group(question, parent.rstrip(), _KEY))
        self.assertFalse(_group(question, parent.replace("减:", "附注:") + _KEY))
        self.assertFalse(_group(question, parent + "合并利润表\n" + _KEY))
        self.assertFalse(_group("合并研发费用", parent + _KEY))
        found = _group("核对母公司研发费用，另核实合并口径", group, parent + _KEY)
        self.assertTrue(any(_PARENT in s for s in found))
        self.assertTrue(any(_KEY in s for s in found))
        self.assertFalse(any("999,999.00" in s or "合并利润表" in s for s in found))

    def test_adjacent_page_requires_explicit_matching_continuation(self) -> None:
        first = _PREFACE + _HEADER + _ROWS.rstrip()
        second = "合并利润表（续）\n" + _ROWS + _KEY
        ctx = self._context(first, second)
        payload = pack_reading_context(ctx, _CAP, question=_QUERY)
        spans = payload["documents"][0]["passages"]
        for quote, page in ((_HEADER, 1), ("合并利润表（续）", 2), (_KEY, 2)):
            part = next(s for s in spans if quote in s["text"])
            self.assertEqual(part["pdf_page"], page)
            self.assertEqual(part["text"], (first + "\n" + second)[part["start"] : part["end"]])
        self.assertFalse(_group(_QUERY, first, _KEY))
        self.assertFalse(_group(_QUERY, first, "", second))
        self.assertFalse(_group(_QUERY, first, second.replace("合并", "母公司")))
        self.assertFalse(_group(_QUERY, first, "合并利润表（续）\n单位：元\n" + _KEY))

    def test_document_reader_receives_separately_citable_header_and_row(self) -> None:
        revenue = "营业收入 98,234.00 82,345.00"
        ctx = replace(self._context(_PREFACE + _HEADER + _ROWS + revenue), question="核对营业收入")
        planner = ReActPlanner(
            self.config, LlmConfig("https://model.invalid", "", "test"), budget=_CAP
        )
        self.addCleanup(planner.close)
        proposal = {
            "judgment_key": "PUR-GROUP-REVENUE",
            "document_id": next(iter(ctx.documents)),
            "fact": "2025 年度合并营业收入为 98,234.00 万元。",
            "quote": revenue,
            "locator": "第1页",
            "additional_citations": [{"quote": _HEADER.strip(), "locator": "第1页"}],
        }
        with patch.object(planner, "_chat_claims", return_value={"claims": [proposal]}) as model:
            result = planner.inspect_document(ctx, allow_additional_read=False)
        model.assert_called_once()
        sent = json.loads(model.call_args.args[1])["documents"][0]["passages"]
        self.assertEqual({s["passage_id"] for s in sent}, set(result.inspected_passages))
        self.assertTrue(any(_HEADER in p["text"] for p in sent))
        self.assertTrue(any(revenue in p["text"] for p in sent))
        self.assertEqual(result.claims[0].quote, revenue)
        self.assertEqual(result.claims[0].additional_citations[0].quote, _HEADER.strip())

    def test_different_table_section_or_scope_does_not_supply_header(self) -> None:
        for boundary in (
            "母公司利润表",
            "表2 费用明细",
            "表2 2025 2024",
            "四、其他事项",
            "单位：元",
            "合计 100",
        ):
            with self.subTest(boundary=boundary):
                self.assertFalse(_group(_QUERY, _HEADER + _ROWS + boundary + "\n" + _KEY))
        self.assertFalse(_group("核实母公司研发费用", _HEADER + _ROWS + _KEY))
        parent = _HEADER.replace("合并", "母公司").replace("万元", "元")
        found = _group(_QUERY, _HEADER + _ROWS + parent + _ROWS + _KEY)
        # The title and the unit fall on opposite sides of the original chunk boundary.
        self.assertTrue(any("母公司利润表" in span for span in found))
        self.assertTrue(any("单位：元" in span for span in found))
        self.assertFalse(any("单位：万元" in span for span in found))

    def test_chapter_and_share_row_stay_together_without_pdf_metadata(self) -> None:
        title = "第四节 研发投入情况\n单位：万元\n项目 | 2025年度 | 2024年度\n"
        share = "研发投入占营业收入比例 | 5.00% | 4.00%"
        text = _PREFACE + title + _ROWS + "研发投入金额 850.00 760.00\n" + _ROWS + share
        question = "核对研发投入比例"
        spans = document_passages("D", text, {}, _CAP.max_document_chars)
        ranked = rank_passages(spans, text, question)
        result = table_passages(ranked, text, question, [])
        self.assertTrue(any(title in text[p.start : p.end] for p in result))
        self.assertTrue(any(share in text[p.start : p.end] for p in result))
        self.assertTrue(all(p.section == "第四节 研发投入情况" for p in result))
        self.assertFalse(_group(question, title + _ROWS + "甲项目" + share))

    def test_compound_q09_prefers_share_and_keeps_expense_context_if_also_requested(self) -> None:
        question = "优先核对研发投入比例，另核实研发费用率与研发投入、集团或单体披露口径"
        parent = _PARENT + _COST_ROWS + _KEY
        found = _group(question, parent)
        self.assertTrue(any(_PARENT in part for part in found))
        self.assertTrue(any(_KEY in part for part in found))
        self.assertFalse(_group("仅核实研发投入占营业收入比例", parent))
        self.assertFalse(_group("查合并研发费用率和研发投入比例", parent))
        share = "研发投入占营业收入比例 5.00% 4.00%"
        disclosure = "研发投入情况\n单位：元\n项目 2025年度 2024年度\n" + share
        direct = _group(question, parent, disclosure)
        self.assertTrue(any(share in part for part in direct))
        self.assertFalse(any(_KEY in part for part in direct))

    def test_named_project_must_have_its_own_budget_cell(self) -> None:
        question = "核对甲区改造工程的预算"
        base = _PROJECT + "乙区改造工程 250,000.00 20.00 35.00\n" * 30
        own = "甲区改造工程 100,000.00 10.00 30.00"
        result = _group(question, base + own)
        self.assertTrue(any(_PROJECT in span for span in result))
        self.assertTrue(any(own in span for span in result))
        for row in (
            "甲区改造工程 - 20.00 40.00",
            "甲区改造工程 | | 20.00 | 40.00",
            "甲区改造工程\n乙区改造工程 100.00",
            "改造工程 50",
        ):
            self.assertFalse(_group(question, base + row))
        self.assertFalse(_group(question, base.replace("预算数", "期末余额") + own))

    def test_explicit_reads_seen_passages_and_papers_keep_original_selection(self) -> None:
        ctx = self._context(_PREFACE + _HEADER + _ROWS + _KEY)
        doc = next(iter(ctx.documents.values()))
        text = ctx.text_for(doc.document_id)
        spans = document_passages(doc.document_id, text, doc.identifiers, _CAP.max_document_chars)
        row = next(p for p in spans if _KEY in text[p.start : p.end])
        head = next(p for p in spans if "单位：万元" in text[p.start : p.end])
        with patch("mca_harness.runtime.reading_passages.table_passages") as helper:
            only = pack_reading_context(
                ctx, _CAP, question=_QUERY, requested_passages=[row.passage_id]
            )
            self.assertEqual(
                [s["passage_id"] for s in only["documents"][0]["passages"]], [row.passage_id]
            )
            seen = pack_reading_context(ctx, _CAP, question=_QUERY, seen_passages=[head.passage_id])
            self.assertFalse(
                any("单位：万元" in p["text"] for p in seen["documents"][0]["passages"])
            )
            paper = replace(doc, doc_type=domain.DocType.PAPER)
            pack_reading_context(
                replace(ctx, documents={doc.document_id: paper}), _CAP, question=_QUERY
            )
            helper.assert_not_called()

    def test_required_prefix_leaves_no_slot_for_a_partial_group(self) -> None:
        text, meta = _source(_PREFACE + _HEADER + _ROWS + _KEY)
        ranked = document_passages("D", text, meta, _CAP.max_document_chars)
        prior = _select_by_fields(ranked, text, _QUERY, _CAP.max_document_chars, required_prefix=2)
        actual = select_passages(ranked, text, _QUERY, _CAP.max_document_chars, required_prefix=2)
        self.assertEqual(actual, prior)
