import unittest
from types import SimpleNamespace

from mca_harness.app import load_rules
from mca_harness.domain import (AccessLevel, ClaimStatus, DocType, ObsStatus, QueryTask,
                                Support, ToolObservation, Track, WindowStatus)
from mca_harness.evidence.procurement import official_lot_event
from mca_harness.evidence.project_trace import annual_project_budget_facts, project_trace_facts
from mca_harness.evidence.verifier import verify_claim
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.annual_project_rows import construction_budget_rows
from mca_harness.tools.base import ConnectorContext, HttpResponse, SearchRequest, build_document
from mca_harness.tools.connectors.project_trace import (ProjectTraceConnector, declared_project_scope,
                                                         project_in, project_titles)
from mca_harness.tools.project_scope import disclosed_project_scopes, project_scope
from mca_harness.tools.web_search import SearchHit, make_provider
from tests.test_verifier import make_ctx, make_doc, make_entity, make_opp
from tests.test_acceptance import AcceptanceBase, NOW


class ProjectTraceTests(unittest.TestCase):
    def test_capacity_and_phase_are_kept_in_exact_scope(self):
        title = "神鹰西宁14000吨高性能碳纤维及配套原丝项目"
        scope = {"titles": project_titles(title, budget_row=True)}
        self.assertTrue(project_in("西宁年产1.4万吨高性能碳纤维及配套原丝项目通过环保验收", scope))
        self.assertFalse(project_in("西宁年产1万吨高性能碳纤维及配套原丝项目通过环保验收", scope))
        self.assertFalse(project_in("西宁年产1.4万吨高性能碳纤维及配套原丝项目（二期）通过环保验收", scope))

    def test_budget_name_alias_only_drops_the_verified_owner_prefix(self):
        title = "某地材料碳纤维航空应用研发及制造项目"
        scope = {"titles": project_titles(title, budget_row=True, owner_alias="某地材料")}
        self.assertTrue(project_in("碳纤维航空应用研发及制造项目已结项", scope))
        self.assertFalse(project_in("玻璃纤维航空应用研发及制造项目已结项", scope))

    def test_source_declared_short_title_does_not_include_another_phase(self):
        title = "某地年产14000吨高性能碳纤维及配套原丝项目"
        scope = {"titles": project_titles(title, budget_row=True), "kind": "budget", "title": title, "bound": True}
        text = (f"公司实施'{title}'（以下简称'某地1.4万\n吨碳纤维项目'）。"
                f'另有“{title}（二期）”（以下简称“某基地碳纤维后续扩建项目”）。'
                '某地1.4万吨碳纤维项目的卷绕机在部分生产线启用。')
        scope = declared_project_scope(text, scope)
        self.assertTrue(project_in("某地1.4万吨碳纤维项目", scope))
        self.assertNotIn("某基地碳纤维后续扩建项目", scope["titles"])
        doc = build_document(run_id="R-PROJ", source_id="S41", text=text, publish_date="2026-08-30",
                             identifiers={"project_trace": scope})
        result, = project_trace_facts(doc, text, SimpleNamespace(execution_unit="某基地"))
        self.assertIs(result.support, Support.BACKGROUND)
        self.assertIn("卷绕机", result.quote)

    def test_status_in_the_adjacent_project_cannot_be_copied(self):
        title = "某冶炼厂合金材料提纯与表征中试平台"
        scope = {"title": title, "titles": (title,), "bound": True, "kind": "site"}
        text = f"本厂另外的稀散金属项目投入运行；{title}正开展转产前的准备。{title}项目自主开发实施智能化控制系统。"
        doc = build_document(run_id="R-PROJ", source_id="S41", url="https://www.nonfemet.com/info/1800",
                             text=text, doc_type=DocType.PROJECT_RECORD, publish_date="2026-05-01",
                             identifiers={"project_trace": scope})
        facts = project_trace_facts(doc, text, SimpleNamespace(execution_unit="某冶炼厂"))
        self.assertEqual([(f.judgment_key, f.support) for f in facts],
                         [("WIL-TASK", Support.BACKGROUND), ("AUT-PARTIAL", Support.SUPPORT)])
        self.assertEqual(facts[1].fact_class, "automation.partial")
        self.assertNotIn("稀散金属项目", facts[0].quote)

    def test_company_archive_collects_an_official_candidate_whose_title_lacks_project(self):
        rules = load_rules()
        page = '<a href="/info/1800">某集团上半年经营业绩</a><a href="https://example.com/info/1900">经营业绩</a>'
        connector = ProjectTraceConnector(provider=make_provider("bocha"), transport=lambda request: HttpResponse(
            200, page.encode(), headers={"Content-Type": "text/html; charset=utf-8"}, url=request.url))
        result = connector._archive({"search_url": "https://www.nonfemet.com/info/search",
                                     "article_path": r"/info/\d+"}, "经营业绩", "S41", ConnectorContext(policy=rules.policy))
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual([item.url for item in result.items], ["https://www.nonfemet.com/info/1800"])
        self.assertEqual(result.items[0].access_level, AccessLevel.METADATA.value)

    def test_site_queries_acceptance_metrology_operations_and_new_procurement_separately(self):
        title = "某冶炼厂合金材料提纯与表征中试平台"
        keywords = ("验收报告", "校准证书", "运行台账", "采购意向")
        queries = []

        class Provider:
            name = "bocha"

            def search(self, query, **kwargs):
                queries.append(query)
                index = len(queries) - 1
                return [SearchHit(f"{title} {keywords[index]}", f"https://example.gov.cn/project/{index}"),
                        SearchHit(f"{title}二期 {keywords[index]}", f"https://example.gov.cn/wrong/{index}")]

        rules = load_rules()
        request = SearchRequest("该项目", card_id="Q26", track="industry", sources=("S41",),
                                filters={"verified_project_scope": {"kind": "site", "titles": (title,)}})
        result = ProjectTraceConnector(provider=Provider()).search(
            request, ConnectorContext(policy=rules.policy, reserve_request=lambda: True))
        self.assertEqual(result.request_count, 4)
        self.assertTrue(all(f'"{title}"' in query and keyword in query for query, keyword in zip(queries, keywords)))
        self.assertEqual([item.identifiers["evidence_topic"] for item in result.items],
                         ["acceptance", "calibration", "operation", "procurement"])
        self.assertTrue(all("/project/" in item.url for item in result.items))

    def test_two_historical_deadlines_close_only_the_quoted_lot(self):
        buyer, ref = "示例材料有限公司", "CNBM2026091500217001001"
        text = f"采购人：{buyer}\n项目编号：CNBM2026091500217\n标段编号：{ref}"
        identifiers = {"buyer": buyer, "project_ref": ref, "verified_project_subject": buyer, "notice_id": "N229213",
                       "publisher_phase": "PROCUREMENT_ANNOUNCEMENT", "body_deadline": "2026-09-18T15:00:00+08:00",
                       "platform_deadline": "2026-09-17 15:30:00", "deadline_conflict": True}
        document = build_document(run_id="R-PROJ", source_id="S42",
            url="https://c.cnbm.com.cn/cnbm-portal-view/#/procurementDetail?noticeCode=N229213",
            text=text, title="仪器询比采购", doc_type=DocType.PROCUREMENT_NOTICE, publish_date="2026-09-16",
            access_level=AccessLevel.ARTICLE_TEXT, identifiers=identifiers)
        anchor, fact = official_lot_event(document, text, None, None, cutoff="2026-11-29")
        self.assertEqual((anchor.project_ref, fact.judgment_key), (ref, "WIL-PROC-CLOSED-PENDING"))
        self.assertIsNone(official_lot_event(document, text, None, None, cutoff="2026-09-18"))

    def test_cnbm_lot_states_require_explicit_winner_or_termination(self):
        buyer, ref = "示例材料有限公司", "CNBM2026091500217001001"
        examples = (
            ("RESULT_ANNOUNCEMENT", "检测设备采购结果公告", "评审结果详见附件。", None),
            ("RESULT_ANNOUNCEMENT", "检测设备采购结果公告", "中标人：无有效响应。", None),
            ("BID_ANNOUNCEMENT", "检测设备采购招标公告", "若本项目流标，将重新发布采购公告。", None),
            ("BID_ANNOUNCEMENT", "检测设备采购中标公告", "中标人：示例仪器有限公司。", "WIL-PROC-AWARDED"),
            ("RESULT_ANNOUNCEMENT", "检测设备采购结果公告", "成交供应商：示例仪器有限公司。", "WIL-PROC-AWARDED"),
            ("RESULT_ANNOUNCEMENT", "检测设备采购结果公告", "因有效响应不足三家，本次采购作流标处理。", "WIL-PROC-TERMINATED"),
            ("RESULT_ANNOUNCEMENT", "检测设备采购终止公告", "采购联系人见原采购公告。", "WIL-PROC-TERMINATED"),
            ("RESULT_ANNOUNCEMENT", "采购中标候选人公示", "中标人：示例仪器有限公司。", "WIL-PROC-CLOSED-PENDING"),
        )
        for phase, title, body, judgment in examples:
            with self.subTest(title=title, body=body):
                text = f"{title}\n采购人：{buyer}\n标段编号：{ref}\n{body}"
                document = build_document(run_id="R-PROJ", source_id="S42",
                    url="https://c.cnbm.com.cn/cnbm-portal-view/#/procurementDetail?noticeCode=N229213",
                    text=text, title=title, doc_type=DocType.PROCUREMENT_NOTICE, publish_date="2026-09-16",
                    access_level=AccessLevel.ARTICLE_TEXT, identifiers={"buyer": buyer, "project_ref": ref,
                        "verified_project_subject": buyer, "notice_id": "N229213", "publisher_phase": phase})
                event = official_lot_event(document, text, None, None, cutoff="2026-11-29")
                if judgment is None:
                    self.assertIsNone(event)
                    continue
                anchor, fact = event
                self.assertEqual((anchor.project_ref, fact.judgment_key), (ref, judgment))
                self.assertIn(ref, fact.quote)
                self.assertTrue(fact.quote in text and (title in fact.quote or body in fact.quote))


class AnnualProjectBudgetFactsTests(unittest.TestCase):
    def setUp(self):
        self.title = "材料嘉兴检验研发及制造项目"
        self.company = "测试材料集团股份有限公司"
        self.subsidiary = "测试材料嘉兴有限责任公司"
        self.glossary = f"材料嘉兴 指 {self.subsidiary},系公司全资子公司"
        self.page = (f"{self.company}2025 年年度报告\n{self.glossary}\n重要在建工程项目本期变动情况\n"
                     "单位:元 币种:人民币\n项目名称 预算数 期初余额 期末余额\n"
                     f"{self.title} 12,000,000.00 1,000,000.00 1,400,000.00\n"
                     "其他验证平台建设项目 92,000,000.00 3,000,000.00 3,500,000.00")
        self.entity = make_entity(canonical_name=self.company, primary_unit=self.company)
        self.document = make_doc("D-YEAR", source_id="S11", doc_type=DocType.ANNUAL_REPORT,
                                 url="https://static.cninfo.com.cn/finalpage/2026-03-26/123.PDF",
                                 publish_date="2026-03-26", locator_kind="page",
                                 identifiers={"pdf_page_ranges": [[0, len(self.page)]], "pdf_budget_pages": [1]})
        self.opportunity = make_opp(self.entity, project_ref=None, opportunity_type="project_research",
                                    parent_opportunity_id="O-BASE", origin_document_id=self.document.document_id,
                                    execution_unit=self.subsidiary, title=self.title)
        self.scope = {"kind": "budget", "title": self.title, "subject": self.subsidiary,
                      "issuer": self.company, "origin_document_id": self.document.document_id,
                      "subject_relation_quote": self.glossary}

    def test_exact_same_subsidiary_produces_only_project_budget_anchor(self):
        fact, = annual_project_budget_facts(self.document, self.page, self.opportunity, scope=self.scope)
        self.assertIs(fact.support, Support.SUPPORT)
        self.assertEqual(fact.judgment_key, "PUR-PROJECT-FUND")
        self.assertEqual(fact.proposed_anchor, 2)
        self.assertIn("工程预算数为人民币12,000,000.00元", fact.fact)
        self.assertNotIn("专项", fact.fact)
        self.assertIn(fact.quote, self.page)
        self.assertNotIn("92,000,000.00", fact.quote)
        self.assertEqual(fact.locator, "PDF 第 1 页")
        context = make_ctx(entity=self.entity, opportunity=self.opportunity,
                           documents={self.document.document_id: self.document},
                           texts={self.document.document_id: self.page})
        decision = verify_claim(fact, context)
        self.assertIs(decision.status, ClaimStatus.ACCEPTED)
        self.assertEqual(decision.claim.validated_anchor, 2)

    def test_issuer_only_or_closed_project_budget_is_background(self):
        self.opportunity.execution_unit = self.company
        fact, = annual_project_budget_facts(self.document, self.page, self.opportunity)
        self.assertIs(fact.support, Support.BACKGROUND)
        self.assertIsNone(fact.proposed_anchor)
        self.opportunity.execution_unit = self.subsidiary
        self.opportunity.window_status = WindowStatus.ACCEPTED
        closed, = annual_project_budget_facts(self.document, self.page, self.opportunity, scope=self.scope)
        self.assertIs(closed.support, Support.BACKGROUND)

    def test_ambiguous_or_reassigned_source_is_not_transferred(self):
        different_scope = {**self.scope, "subject": "另一个法定主体有限公司"}
        self.assertEqual(annual_project_budget_facts(self.document, self.page, self.opportunity,
                                                     scope=different_scope), [])
        counterfeit_glossary = {**self.scope, "subject_relation_quote": self.glossary.replace("全资", "控股")}
        background, = annual_project_budget_facts(self.document, self.page, self.opportunity, scope=counterfeit_glossary)
        self.assertIs(background.support, Support.BACKGROUND)
        self.opportunity.title = f"{self.title}二期"
        self.assertEqual(annual_project_budget_facts(self.document, self.page, self.opportunity), [])


class BudgetProjectDiscoveryTests(AcceptanceBase):
    def test_project_notice_requires_implementer_as_legal_buyer(self):
        from mca_harness.evidence.procurement import official_lot_event

        issuer = "测试材料集团股份有限公司"
        unit = "测试材料新技术有限公司"
        entity, project = self.add_entity(track=Track.INDUSTRY, name=issuer, unit=unit)
        project.opportunity_type = "project_research"
        project.origin_document_id = "D-PROJECT"
        title = "高性能专用化学材料制造项目检测仪器采购公告"
        text = f"{title}\n采购人：{unit}\n项目编号：A-2026-017\n开标时间：2026-11-29 09:00"
        document = build_document(run_id=self.run.run_id, source_id="S41", text=text,
            url="https://chengezhao.com/notice/17", title=title, doc_type=DocType.PROCUREMENT_NOTICE,
            access_level=AccessLevel.ARTICLE_TEXT, publish_date="2026-03-26", identifiers={"project_trace": {
                "bound": True, "evidence_topic": "procurement", "origin_document_id": project.origin_document_id,
                "subject": unit, "titles": ("高性能专用化学材料制造项目",),
            }})
        anchor, proposal = official_lot_event(document, text, entity, project)
        self.assertEqual(anchor.buyer, unit)
        self.assertEqual(proposal.judgment_key, "WIL-PROC-OPEN")
        self.assertTrue(any(citation.quote == title for citation in proposal.citations))
        self.assertIsNone(official_lot_event(document, text.replace(unit, issuer), entity, project))

    def test_original_permit_and_annual_implementer_create_separate_scopes(self):
        issuer = "测试材料集团股份有限公司"
        unit = "测试材料新技术有限公司"
        entity, parent = self.add_entity(track=Track.INDUSTRY, name=issuer, unit=issuer)
        permit = (f"建设工程项目规划核实证明书\n许可证号:\n4405112023HY0023343\n建设单位(个人):\n{issuer}\n"
                  "建设项目名称:\n废旧材料高效综合利用暨高性能材料扩建项目F2(丁类厂房)\n建设位置:\n大学路295号")
        report = (f"{issuer} 2025 年年度报告\n测试材料 指 {unit},公司 的全资子公司\n"
                  '董事会同意增加全资子公司测试材料为公司募投项目"高性能专用化学材料制造项目"实施主体。')
        urls = ("https://www.shantou.gov.cn/permit.html", "https://static.cninfo.com.cn/finalpage/2026-03-26/123.PDF")
        for text, url, doc_type in zip((permit, report), urls, (DocType.PROJECT_RECORD, DocType.ANNUAL_REPORT)):
            document = build_document(run_id=self.run.run_id, source_id="S11", text=text, url=url,
                                      doc_type=doc_type, publish_date="2026-03-26", access_level=AccessLevel.FULL_TEXT)
            rows = disclosed_project_scopes(document, text, issuer)
            self.assertEqual(len(rows), 1)
            task = QueryTask(task_id=f"QT-{doc_type.value}", run_id=self.run.run_id, opportunity_id=parent.opportunity_id,
                             card_id="READ", tool="read_document", target_gap="核对原件", idempotency_key=url)
            self.ledger.add_task(task)
            observation = ToolObservation(f"OBS-{doc_type.value}", self.run.run_id, parent.opportunity_id,
                                          task.task_id, "read_document", document_ids=(document.document_id,))
            self.ledger.record_observation(observation, (document,), {document.document_id: text})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace(offline_only=False))
        runner._discover_budget_projects(self.run, parent, entity, now=NOW)
        children = [item for item in self.ledger.list_opportunities(self.run.run_id) if item.parent_opportunity_id]
        self.assertEqual({item.execution_unit for item in children}, {issuer, unit})
        for child in children:
            specs = list(runner._industry_evidence_specs(self.run, child, entity))
            self.assertEqual({spec[4]["stage"] for spec in specs}, {"acceptance", "equipment", "equipment_budget", "procurement"})
            self.assertTrue(all(child.execution_unit in spec[3] for spec in specs))
            self.assertEqual(self.ledger.list_claims(child.opportunity_id, self.run.run_id), [])

    def test_read_annual_budget_spawns_two_independent_research_scopes_after_parent_cap(self):
        issuer = "测试材料集团股份有限公司"
        unit = "测试材料嘉兴有限公司"
        entity, parent = self.add_entity(track=Track.INDUSTRY, name=issuer, unit=issuer)
        text = (
            f"{issuer} 2025 年年度报告\n"
            f"材料嘉兴 指 {unit},系公司全资子公司\n"
            "重要在建工程项目本期变动情况\n单位:元 币种:人民币\n项目名称 预算数 期初余额 期末余额\n"
            "材料嘉兴检验研发及制造项目 12,000,000.00 1,000,000.00 1,400,000.00\n"
            "其他验证平台建设项目 92,000,000.00 3,000,000.00 3,500,000.00"
        )
        bounds = [[0, len(text)]]
        document = build_document(
            run_id=self.run.run_id, source_id="S11", text=text, doc_type=DocType.ANNUAL_REPORT,
            publish_date="2026-03-26", url="https://static.cninfo.com.cn/finalpage/2026-03-26/123.PDF",
            access_level=AccessLevel.FULL_TEXT, locator_kind="page",
            identifiers={"pdf_page_ranges": bounds, "pdf_budget_pages": [1],
                         "construction_budget_rows": construction_budget_rows(text, bounds, [1])},
        )
        task = QueryTask(task_id="QT-YEAR", run_id=self.run.run_id, opportunity_id=parent.opportunity_id,
                         card_id="READ", tool="read_document", target_gap="复核年报原件")
        self.ledger.add_task(task)
        observation = ToolObservation("OBS-YEAR", self.run.run_id, parent.opportunity_id, task.task_id,
                                      "read_document", document_ids=(document.document_id,))
        self.ledger.record_observation(observation, (document,), {document.document_id: text})
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=SimpleNamespace(offline_only=False))
        self.ledger.add_budget(self.run.run_id, parent.opportunity_id, "cards", 8)
        for _ in range(2):
            runner._discover_budget_projects(self.run, parent, entity, now=NOW)
        children = [o for o in self.ledger.list_opportunities(self.run.run_id) if o.parent_opportunity_id]
        self.assertEqual({(o.opportunity_type, o.execution_unit) for o in children},
                         {("project_research", unit), ("project_research", issuer)})
        self.assertEqual(len(children), 2)
        child = next(o for o in children if o.execution_unit == unit)
        scope = project_scope(self.ledger, self.config, self.run, child, entity, document.document_id, child.title)
        self.assertEqual(scope["subject"], unit)
        self.assertEqual(runner.enforcer.budget(self.run.run_id, child.opportunity_id).requests_remaining,
                         int(self.config.thresholds.budgets["requests_per_opportunity"]))
        self.assertEqual(self.ledger.list_claims(child.opportunity_id, self.run.run_id)[0].validated_anchor, 2)
        self.assertIsNone(project_scope(self.ledger, self.config, self.run, child, entity, document.document_id,
                                       "其他验证平台建设项目"))
