import unittest
from dataclasses import replace
from unittest.mock import patch

from mca_harness import app
from mca_harness.domain import Opportunity, Track
from mca_harness.evidence.project_trace import (annual_project_capital_facts, annual_project_capital_matches,
                                               annual_project_progress_facts, annual_project_progress_matches)
from mca_harness.tools.annual_project_rows import (construction_budget_rows, construction_progress_row,
                                                  has_construction_budget_continuation,
                                                  has_positive_closing_book_value)
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest
from mca_harness.tools.project_scope import _has_cited_continuation
from mca_harness.tools.reader import DocumentReader


def _pages(*values):
    text = "\n".join(values)
    cursor = 0
    bounds = []
    for page in values:
        bounds.append([cursor, cursor + len(page)])
        cursor += len(page) + 1
    return text, bounds


_HEADING = "(2).重要在建工程项目本期变动情况"
_HEADER = "项目\n名称 预算数 期初余额 本期增加金额 本期转入固定资产金额 期末余额\n资金\n来源"
_BALANCE_HEADER = ("(1) 在建工程情况\n单位:元\n项目\n期末余额 期初余额\n"
                   "账面余额 减值准备 账面价值 账面余额 减值准备 账面价值")
_BALANCE_LAYOUT_HEADER = ("(1) 在建工程情况\n单位:元\n"
                          "    项目             期末余额                       期初余额\n"
                          "                  账面余额          减值准备           账面价值          账面余额           减值准备          账面价值\n")


class ConstructionProgressTests(unittest.TestCase):
    def setUp(self):
        self.issuer = "样本股份有限公司"
        self.masthead = f"{self.issuer} 2026年半年度报告全文"
        self.title = "样本研发车间技改转产智能检测建设项目"
        self.first = (f"{self.masthead}\n108\n{_BALANCE_HEADER}\n样本研发车间\n技改转产智能\n"
                      "26,025,269.2\n4 26,025,269.2 4 17,740,066.4 7")
        self.second = f"{self.masthead}\n109\n检测建设项目\n另一工序改造项目 5,502,080.00 5,502,080.00"

    def test_rejects_ambiguous_title_followthrough_and_generic_chapter(self):
        def find(first, second):
            return construction_progress_row(*_pages(first, second), self.title)

        self.assertIsNotNone(find(self.first, self.second))
        self.assertIsNone(find(self.first, self.second.replace("样本股份", "另一股份")))
        self.assertIsNone(find(self.first, self.second.replace("检测建设项目\n", "检测建设项目\n二期\n")))
        self.assertIsNone(find(self.first.replace(_BALANCE_HEADER, "第八节 在建工程"), self.second))
        self.assertIsNone(find(self.first.replace("26,025,269.2\n4 26,025,269.2 4 17,740,066.4 7", "0.00 - 9.00"),
                               self.second))

    def test_project_trace_read_preserves_both_pages_and_only_the_bounded_weak_fact(self):
        config = app.load_rules()
        url = "https://static.cninfo.com.cn/finalpage/2026-08-08/123456.PDF"
        scope = {"kind": "budget", "title": self.title, "titles": (self.title,), "issuer": self.issuer,
                 "issuer_labels": (self.issuer,), "subject": self.issuer, "origin_document_id": "D-origin"}
        context = ConnectorContext(config=config, policy=config.policy, run_id="R-example",
                                   now="2026-11-30T12:00:00+08:00")
        reader = DocumentReader(transport=lambda _: HttpResponse(200, b"%PDF-fixture",
                                {"Content-Type": "application/pdf"}, url), policy=config.policy)
        layout = _BALANCE_LAYOUT_HEADER + "样本研发车间\n技改转产智能" + " " * 38 + "26,025,269.2"
        with (patch("mca_harness.tools.reader._extract_pdf_pages",
                    return_value=[self.masthead, "说明" * 3000, self.first, self.second]),
              patch("mca_harness.tools.reader._construction_balance_layout", return_value={"3": layout})):
            result = reader.read(ReadRequest(url=url, source_id="S41", max_chars=2000,
                                             expected_type="project_record", project_scope=scope), context)
        item, = result.documents
        document, text = item.document, item.text
        self.assertTrue(document.identifiers["project_trace"]["bound"])
        opportunity = Opportunity("O-child", "R-example", "E-example", Track.INDUSTRY, self.issuer, "待核",
                                  opportunity_type="project_research", title=self.title,
                                  parent_opportunity_id="O-parent", origin_document_id="D-origin")
        claim, = annual_project_progress_facts(document, text, opportunity, issuer=self.issuer)
        self.assertEqual((claim.judgment_key, claim.proposed_anchor), ("WIL-NEWS", 1))
        self.assertEqual([reference.locator for reference in claim.citations], ["PDF 第 3 页", "PDF 第 3 页", "PDF 第 4 页"])

        def matches(fact, citations):
            return annual_project_progress_matches(document, text, opportunity, issuer=self.issuer,
                                                   fact=fact, citations=citations)

        self.assertTrue(matches(claim.fact, claim.citations))
        self.assertFalse(matches(claim.fact + "该项目已公开采购。", claim.citations))
        self.assertFalse(matches(claim.fact, claim.citations[:-1]))
        self.assertFalse(annual_project_progress_facts(document, text, replace(opportunity, title="另一工序改造项目"),
                                                        issuer=self.issuer))
        self.assertFalse(annual_project_progress_facts(document, text, replace(opportunity, parent_opportunity_id=None),
                                                        issuer=self.issuer))
        capital, = annual_project_capital_facts(document, text, opportunity, issuer=self.issuer)
        self.assertEqual((capital.judgment_key, capital.proposed_anchor), ("PUR-WEAK", 1))
        self.assertTrue(annual_project_capital_matches(document, text, opportunity, issuer=self.issuer,
                                                       fact=capital.fact, citations=capital.citations))
        self.assertFalse(annual_project_capital_matches(document, text, opportunity, issuer=self.issuer,
                                                        fact=capital.fact + "可用于检测设备采购。", citations=capital.citations))
        no_layout = {key: value for key, value in document.identifiers.items() if key != "pdf_construction_balance_layout"}
        self.assertFalse(annual_project_capital_facts(replace(document, identifiers=no_layout), text, opportunity,
                                                       issuer=self.issuer))

    def test_requires_closing_value_cell_instead_of_opening_or_another_project(self):
        text, ranges = _pages(self.first, self.second)
        row = construction_progress_row(text, ranges, self.title)
        project = "样本研发车间\n技改转产智能"
        layout = _BALANCE_LAYOUT_HEADER + project + " " * 38 + "26,025,269.2"
        self.assertTrue(has_positive_closing_book_value(layout, row))
        only_opening = _BALANCE_LAYOUT_HEADER + project + " " * 80 + "26,025,269.2"
        self.assertFalse(has_positive_closing_book_value(only_opening, row))
        balance_only = _BALANCE_LAYOUT_HEADER + project + " " * 10 + "26,025,269.2"
        self.assertFalse(has_positive_closing_book_value(balance_only, row))
        zero_closing = _BALANCE_LAYOUT_HEADER + project + " " * 38 + "0.00" + " " * 38 + "26,025,269.2"
        self.assertFalse(has_positive_closing_book_value(zero_closing, row))
        self.assertFalse(has_positive_closing_book_value(layout.replace("样本研发车间", "另一个研发车间"), row))
        later_table = _BALANCE_LAYOUT_HEADER + "合计\n(2) 另一张表\n" + project + " " * 38 + "26,025,269.2"
        self.assertFalse(has_positive_closing_book_value(later_table, row))


class ConstructionBudgetRowsTests(unittest.TestCase):
    def test_split_name_keeps_cititable_page_pair_without_guessing_split_amounts(self):
        masthead = "样本股份有限公司 2025 年半年度财务报告"
        header = f"{_HEADING}\n单位:元 币种:人民币\n{_HEADER}"
        head = "F2 退\n役锂\n电池\n综合\n40,52\n0,000\n.00\n2,908\n,612.\n73\n4.21 7.18% 在建 中 其他"
        tail = "利用\n车间\n技改\n转产\n项目"
        first = f"{masthead}\n57\n{header}\n{head}"
        second = f"{masthead}\n58\n{tail}\n合计\n80,520,000.00"
        text, bounds = _pages(first, second)
        self.assertTrue(has_construction_budget_continuation(second, previous_page=first))
        row, = construction_budget_rows(text, bounds, [1])
        self.assertEqual(row["project_title"], "F2退役锂电池综合利用车间技改转产项目")
        self.assertEqual((row["page"], row["continuation_page"]), (1, 2))
        self.assertEqual((row["row_quote"], row["continuation_quote"]), (head, tail))
        self.assertEqual(row["budget_status"], "columns_need_verification")
        self.assertNotIn("budget_amount", row)
        self.assertTrue(_has_cited_continuation(row, text, bounds))
        self.assertFalse(_has_cited_continuation({**row, "continuation_quote": "其他车间建设项目"}, text, bounds))

        other_title = second.replace(masthead, "另一家公司股份有限公司 2025 年半年度财务报告")
        text, other_bounds = _pages(first, other_title)
        self.assertEqual(construction_budget_rows(text, other_bounds, [1]), [])

    def test_financial_excerpt_keeps_split_project_name_on_two_pages(self):
        config = app.load_rules()
        url = "https://static.cninfo.com.cn/finalpage/2026-04-22/123457.PDF"
        def transport(_request):
            return HttpResponse(200, b"%PDF-fixture", {"Content-Type": "application/pdf"}, url)

        masthead = "样本股份有限公司 2025 年半年度财务报告"
        head = "F2 退\n役锂\n电池\n综合\n40,52\n0,000\n.00\n28,79\n4.21 7.18% 在建 中 其他"
        tail = "利用\n车间\n技改\n转产\n项目"
        budget = f"{masthead}\n3\n{_HEADING}\n单位:元\n{_HEADER}\n{head}"
        continued = f"{masthead}\n4\n{tail}\n合计\n80,520,000.00"
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=["公司年报" * 10000, "目录", budget, continued]):
            reader = DocumentReader(transport=transport, policy=config.policy)
            context = ConnectorContext(config=config, policy=config.policy)
            result = reader.read(ReadRequest(url=url, source_id="S11", max_chars=3000,
                                             expected_type="annual_report"), context)
        document, text = result.documents[0].document, result.documents[0].text
        row, = document.identifiers["construction_budget_rows"]
        self.assertEqual((row["page"], row["continuation_page"]), (3, 4))
        self.assertTrue(_has_cited_continuation(row, text, document.identifiers["pdf_page_ranges"]))
        self.assertNotIn("budget_amount", row)

    def test_wrapped_project_names_keep_complete_exact_rows_and_budget_column(self):
        previous = "其他在建工程情况\n普通建设项目 24,000.00 20,000.00"
        first = "星辰\n西安\n航材实\n验中心\n项目\n31,450,000.00 6,700,000.00 100.00"
        second = "星辰\n宁波\n1200\n0 吨\n产业线改\n造项目\n29,400,000.00 10,600,000.00 200.00 自筹资金"
        header = f"{_HEADING}\n单位:元 币种:人民币\n{_HEADER}"
        text, page_ranges = _pages(f"{previous}\n{header}\n{first}\n自筹\n及募\n股资\n金\n{second}\n合 计 60,850,000.00")

        rows = construction_budget_rows(text, page_ranges, [1])

        self.assertEqual([row["project_title"] for row in rows], ["星辰西安航材实验中心项目", "星辰宁波12000吨产业线改造项目"])
        for row, quote, amount in zip(rows, (first, second), ("31450000.00", "29400000.00")):
            self.assertEqual(row["row_quote"], quote)
            self.assertEqual(row["header_quote"], header)
            self.assertEqual(row["budget_amount"], amount)
            self.assertEqual(row["budget_unit"], "元")
            self.assertEqual(row["currency"], "人民币")
            self.assertNotIn("stated_entity", row)
            self.assertNotIn("stated_location", row)

    def test_site_id_and_progress_require_explicit_labels_and_bare_amount_has_no_unit(self):
        literal = "示例产业验证建设项目 (项目代码:9012-033001-02-12-345678) 9,000.00 1,000.00 500.00"
        later = "试制研发建设项目 21,500.00 300.00 700.00"
        source = f"{_HEADING}\n项目名称 预算金额 期初余额 期末余额\n{literal}\n{later}\n合计 30,500.00"
        text, page_ranges = _pages(source)

        rows = construction_budget_rows(text, page_ranges)

        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["project_title"], "示例产业验证建设项目")
        self.assertEqual(rows[0]["project_id"], "9012-033001-02-12-345678")
        self.assertEqual(rows[0]["row_quote"], literal)
        self.assertNotIn("reported_progress", rows[0])
        self.assertNotIn("budget_unit", rows[0])
        self.assertNotIn("budget_amount", rows[0])

    def test_retained_adjacent_budget_page_and_interest_only_continuation_remain_distinct(self):
        header = f"{_HEADING}\n单位:万元 币种:人民币\n{_HEADER}"
        valid, bounds = _pages(header, "样本镁合金中试平台项目\n1,420.00 50.00 30.00", "附注：其他事项")
        rows = construction_budget_rows(valid, bounds, [1])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["header_page"], 1)
        self.assertEqual(rows[0]["page"], 2)
        self.assertEqual(rows[0]["budget_unit"], "万元")

        wrong, bounds = _pages(header, "（续）\n项目名称 工程进度 利息资本化累计金额 资金来源\n样本镁合金中试平台项目 50.00 30.00 20.00")
        self.assertEqual(construction_budget_rows(wrong, bounds, [1]), [])

    def test_missing_budget_column_never_uses_opening_balance(self):
        literal = "示例产线建设项目 - 13,420.00 1,200.00 14,620.00"
        source = f"{_HEADING}\n单位:元 币种:人民币\n项目名称 预算数 期初余额 期末余额\n{literal}"
        text, bounds = _pages(source)
        row, = construction_budget_rows(text, bounds)
        self.assertEqual(row["project_title"], "示例产线建设项目")
        self.assertNotIn("budget_amount", row)
        self.assertEqual(row["row_quote"], literal)

    def test_wrapped_amount_cells_leave_only_a_project_discovery_seed(self):
        first = "专用\n化学\n品扩\n产项\n目\n156,\n580,\n000.\n00\n9,57\n8,28\n7.65"
        second = "示例后续工程项目 31,450,000.00 6,700,000.00 100.00"
        text, bounds = _pages(f"{_HEADING}\n单位:元\n{_HEADER}\n{first}\n{second}")
        ambiguous, clear = construction_budget_rows(text, bounds)
        self.assertEqual(ambiguous["project_title"], "专用化学品扩产项目")
        self.assertEqual(ambiguous["row_quote"], first)
        self.assertNotIn("budget_amount", ambiguous)
        self.assertEqual(clear["budget_amount"], "31450000.00")

    def test_cninfo_reader_attaches_only_cited_rows_from_a_retained_original_pdf_page(self):
        config = app.load_rules()
        url = "https://static.cninfo.com.cn/finalpage/2026-04-22/123456.PDF"
        def transport(_request):
            return HttpResponse(200, b"%PDF-fixture", {"Content-Type": "application/pdf"}, url)

        budget = f"{_HEADING}\n单位:元 币种:人民币\n项目名称 预算数\n示例仪器建设项目 1,000,000.00"
        with patch("mca_harness.tools.reader._extract_pdf_pages", return_value=["公司年报" * 140, "目录" * 90, budget]):
            reader = DocumentReader(transport=transport, policy=config.policy)
            context = ConnectorContext(config=config, policy=config.policy)
            result = reader.read(ReadRequest(url=url, source_id="S11", max_chars=450,
                                             expected_type="annual_report"), context)

        document, text = result.documents[0].document, result.documents[0].text
        row, = document.identifiers["construction_budget_rows"]
        self.assertEqual(row["page"], 3)
        start, end = document.identifiers["pdf_page_ranges"][2]
        self.assertIn(row["row_quote"], text[start:end])
        self.assertIn(row["header_quote"], text[start:end])
        self.assertEqual(row["budget_amount"], "1000000.00")
