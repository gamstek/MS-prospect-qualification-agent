"""Tests for public procurement evidence bound to the exact buyer and lot."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from mca_harness import util
from mca_harness.app import load_rules
from mca_harness.domain import AccessLevel, DocType, ObsStatus, Support
from mca_harness.evidence.lot_dossier import is_lot_interface_requirement_fact, lot_dossier_facts, lot_interface_requirement_fact
from mca_harness.tools.base import ConnectorContext, SearchRequest, build_document
from mca_harness.tools.connectors.guangdong_trading import GuangdongPublicTradingConnector
from tests.test_guangdong_trading import NODE, REF, RESULT_ID, PublicTransport, index_row, public_link
from tests.test_procurement_attachments import BUYER, FILE


class LotDossierTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_rules()

    def _facts(self, text, *, role=None, identifiers=None, publish_date="2026-09-25",
               access=AccessLevel.ARTICLE_TEXT, title="公开标包原件", ref=REF, buyer=BUYER):
        metadata = dict(identifiers or {})
        if role:
            metadata.update(procurement_attachment=True, attachment_role=role,
                            buyer=buyer, project_ref=ref, pdf_page_ranges=[[0, len(text)]])
        document = build_document(
            run_id="TEST", source_id="S37", url=FILE if role else public_link(RESULT_ID, "3C61"),
            title=title, text=text, doc_type=DocType.PROCUREMENT_NOTICE, access_level=access,
            publish_date=publish_date, identifiers=metadata,
        )
        opportunity = SimpleNamespace(opportunity_type="procurement_lot", execution_unit=BUYER,
                                      buyer=BUYER, project_ref=REF)
        facts = lot_dossier_facts(document, text, opportunity, self.config,
                                  documents=[document], text_for=lambda _: text)
        for fact in facts:
            self.assertIs(fact.support, Support.BACKGROUND)
            self.assertIn(fact.quote, text)
            self.assertEqual(fact.document_id, document.document_id)
            self.assertEqual(fact.applicable_unit, BUYER)
        return facts

    def test_contract_amount_is_distinct_from_bid_limit_funding_and_interface_requirements(self):
        contract_text = f"项目编号：{REF}\n招标人名称：{BUYER}\n合同金额：4168223.00元"
        contract_fact, = self._facts(contract_text, identifiers={"trading_process": "3C61"}, title="合同信息")
        self.assertEqual(contract_fact.quote, "合同金额：4168223.00元")
        self.assertEqual(contract_fact.judgment_key, "PUR-PROJECT-FUND")

        tender = ("最高投标限价：4,259,970.00元\n"
                  "资金落实情况 资金已落实\n"
                  "通讯：标配4-20mA+ HART输出，相关仪器仪表支持RS485/Modbus。\n"
                  "合同金额：5000000元\n"
                  "技术服务须提供有效校准证书，验收合格后支付款项。")
        facts = self._facts(tender, role="tender_specification", title="招标文件")
        self.assertEqual([fact.judgment_key for fact in facts],
                         ["PUR-PROJECT-FUND", "PUR-PROJECT-FUND", "INT-PARTIAL"])
        self.assertEqual([fact.quote for fact in facts[:2]],
                         ["最高投标限价：4,259,970.00元", "资金落实情况 资金已落实"])
        for token in ("4-20mA", "HART", "RS485", "Modbus"):
            self.assertIn(token, facts[-1].quote)
        self.assertEqual({fact.locator for fact in facts}, {"PDF 第 1 页"})

    def test_neither_planned_conditions_nor_templates_assert_a_performance_event(self):
        examples = (
            ("delivery_acceptance", "到货验收报告", "要求到货验收结论：合格，设备方可投入使用。"),
            ("delivery_acceptance", "设备验收报告", "示例：设备验收结果：通过。"),
            ("calibration", "校准证书", "须提供计量校准证书编号：SG2026-1105。"),
            ("operating_log", "试运行记录", "计划连续运行：168小时。"),
        )
        for role, title, text in examples:
            with self.subTest(role=role, text=text):
                self.assertEqual(self._facts(text, role=role, title=title), [])

    def test_bound_lot_specification_supports_only_the_requirements_anchor(self):
        text = "接口与通讯:标配4-20mA+ HART输出，相关仪器仪表支持RS485/Modbus。"
        opportunity = SimpleNamespace(run_id="TEST", opportunity_id="LOT", opportunity_type="procurement_lot",
                                      execution_unit=BUYER, buyer=BUYER, project_ref=REF)
        document = build_document(
            run_id="TEST", source_id="S37", url=FILE, title="仪器设备招标文件", text=text,
            doc_type=DocType.PROCUREMENT_NOTICE, access_level=AccessLevel.ARTICLE_TEXT, publish_date="2026-09-25",
            identifiers={"procurement_attachment": True, "attachment_role": "tender_specification",
                         "buyer": BUYER, "project_ref": REF},
        )

        def extract(body, target=opportunity):
            return lot_interface_requirement_fact(document, body, target, self.config,
                                                 documents=[document], text_for=lambda _: body)

        proposal = extract(text)
        self.assertEqual((proposal.judgment_key, proposal.support, proposal.proposed_anchor),
                         ("INT-GENERIC", Support.SUPPORT, 1))
        self.assertIn("技术文件列明的接口要求", proposal.fact)
        self.assertIsNone(extract("投标产品资料列出支持Modbus的品牌型号。"))
        self.assertIsNone(extract("示例接口:Modbus，不作为投标要求。"))
        self.assertIsNone(extract(text, SimpleNamespace(**(vars(opportunity) | {"project_ref": "OTHER"}))))
        proposal.fact = "该标包已对接Modbus并正在运行。"
        self.assertFalse(is_lot_interface_requirement_fact(proposal, document, text, opportunity,
                                                           self.config, documents=[document], text_for=lambda _: text))

    def test_actual_records_remain_separate_from_acceptance_terms(self):
        examples = (
            ("delivery_acceptance", "到货验收报告", "交付验收结论：合格，现场验收组已签署。",
             "WIL-TASK", "willingness.owned_task"),
            ("calibration", "检定证书", "检定证书编号：GD-SG2026-1105，设备序列号：SG-63805。",
             "COM-GENERIC", "compliance.generic"),
            ("operating_log", "设备运行台账", "设备序列号 SG-63805，实际运行时长：168小时。",
             "AUT-PARTIAL", "automation.partial"),
        )
        for role, title, text, key, fact_class in examples:
            with self.subTest(role=role):
                fact, = self._facts(text, role=role, title=title)
                self.assertEqual((fact.judgment_key, fact.fact_class), (key, fact_class))

    def test_other_buyer_or_lot_and_unread_or_undated_originals_do_not_supply_evidence(self):
        text = "交付验收结论：合格，现场验收组已签署。"
        for scope in ({"ref": REF[:-1] + "7"}, {"buyer": BUYER + "分公司"},
                      {"publish_date": None}, {"access": AccessLevel.METADATA}):
            with self.subTest(scope=scope):
                self.assertEqual(self._facts(text, role="delivery_acceptance", **scope), [])


class GuangdongLotDossierSearchTests(unittest.TestCase):
    def _request(self):
        return SearchRequest(
            query=f"{REF} 履约验收", card_id="Q15", track="industry", sources=("S37",),
            opportunity={"project_ref": REF, "title": "在线仪器中试平台"},
            filters={"verified_lot_scope": {"origin_date": "2025-07-24", "contract_date": "2025-10-13"},
                     "cutoff_date": "2026-11-29", "trade_site_code": "440200", "trade_classify": "A99"},
        )

    def _nodes(self):
        return 200, {"errcode": 0, "data": [
            {"nodeId": NODE, "dsList": [{"3C61@项目合同": [RESULT_ID]}]},
        ]}

    def test_reads_exact_node_then_searches_contract_date_through_cutoff(self):
        unrelated = index_row("3C52", "115103ab-9ad9-4a81-824b-b35e6ff8df96", ref=REF[:-1] + "7")
        transport = PublicTransport(self._nodes(), (200, {"errcode": 0, "data": {"pageData": [unrelated]}}))
        reserve_calls = []
        result = GuangdongPublicTradingConnector(transport=transport).search(
            self._request(), ConnectorContext(reserve_request=lambda: reserve_calls.append(True) or True))
        self.assertEqual((result.status, result.request_count), (ObsStatus.OK, 2))
        self.assertEqual(len(reserve_calls), 1)
        node = urlsplit(transport.calls[0].url)
        self.assertTrue(node.path.endswith("/new/nodeList"))
        self.assertEqual(parse_qs(node.query)["projectCode"], [REF])
        self.assertEqual(parse_qs(node.query)["siteCode"], ["440200"])
        catalog = json.loads(transport.calls[1].body)
        self.assertEqual((catalog["keyword"], catalog["publishStartTime"], catalog["publishEndTime"]),
                         (REF, "20251013000000", "20261129235959"))
        item, = result.items
        self.assertEqual(item.identifiers["notice_id"], RESULT_ID)
        self.assertEqual(util.guangdong_trade_notice_url(item.url)["nodeId"], NODE)

    def test_unavailable_request_allowance_preserves_the_exact_node_items(self):
        transport = PublicTransport(self._nodes())
        result = GuangdongPublicTradingConnector(transport=transport).search(
            self._request(), ConnectorContext(reserve_request=lambda: False))
        self.assertEqual((result.status, result.request_count), (ObsStatus.OK, 1))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(result.items[0].identifiers["notice_id"], RESULT_ID)
