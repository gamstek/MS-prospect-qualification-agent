"""Synthetic offline checks for scoped, non-scoring source passages."""

from __future__ import annotations

import unittest
from dataclasses import replace

from mca_harness.domain import Dimension, DocType, DocumentVersion, Entity, Opportunity, Track
from mca_harness.reporting.information_signals import (
    document_scope,
    extract_signals,
    review_guidance,
    review_keys,
)
from mca_harness.reporting.information_types import InformationSignal

_SCHOLAR = Entity(
    "a", "r", Track.ACADEMIC, "示例甲", aliases=("Alpha Example",), primary_unit="示例大学"
)
_FIRM = Entity("b", "r", Track.INDUSTRY, "示例材料有限公司", aliases=("示例材料",))
_PAPER = DocumentVersion(
    "p", "r", "S39", "https://example.org/paper", title="示例大学示例甲", doc_type=DocType.PAPER
)
_REPORT = DocumentVersion(
    "d",
    "r",
    "S11",
    "https://example.org/report",
    title="示例材料有限公司年报",
    doc_type=DocType.ANNUAL_REPORT,
)


def _extract(
    text: str,
    entity: Entity = _FIRM,
    document: DocumentVersion | None = _REPORT,
    *,
    snippet: bool = False,
) -> tuple[InformationSignal, ...]:
    opportunity = Opportunity(
        "o",
        entity.run_id,
        entity.entity_id,
        entity.track,
        entity.primary_unit or entity.canonical_name,
        "待定位",
    )
    return extract_signals(
        text,
        entity=entity,
        opportunity=opportunity,
        document=document,
        snippet=snippet,
    )


def _dimensions(signals: tuple[InformationSignal, ...]) -> set[Dimension]:
    return {signal.dimension for signal in signals}


class InformationSignalsTests(unittest.TestCase):
    def test_adjacent_lab_cannot_supply_another_teams_review_estimates(self) -> None:
        doc = replace(_PAPER, doc_type=DocType.NEWS)
        other = (
            "示例大学示例甲教授介绍会议。示例大学示例乙课题组制备了钛合金试样。"
            "试样排队等候上机。示例乙教授团队获批设备购置费30万元。"
        )
        target = "示例大学示例甲课题组制备了三批陶瓷试样，并用XRD完成了表征。"
        self.assertFalse(_extract(other, _SCHOLAR, doc))
        rows = _extract(other + target, _SCHOLAR, doc)
        self.assertEqual(_dimensions(rows), {Dimension.DIRECTION, Dimension.INTEGRATION})
        self.assertEqual({row.excerpt for row in rows}, {target})
        for prefix in ("同校", "该校", "我院"):
            with self.subTest(prefix=prefix):
                text = other.replace("示例大学示例乙", prefix + "示例乙")
                self.assertFalse(_extract(text, _SCHOLAR, doc))
        pronoun = "我们课题组完成了陶瓷样品测试。"
        rows = _extract("示例大学示例甲主持。" + pronoun, _SCHOLAR, doc)
        self.assertIn(pronoun, {row.excerpt for row in rows})

    def test_manual_sample_handling_and_equipment_fee_are_independent_leads(self) -> None:
        manual = "每批试样均需逐件手动装样。"
        fee = "课题组获批设备购置费30万元。"
        results = _extract(manual + fee, _SCHOLAR, _PAPER)
        self.assertEqual(
            {(s.dimension, s.excerpt) for s in results},
            {(Dimension.PAIN, manual), (Dimension.PURCHASING_POWER, fee)},
        )
        self.assertEqual(review_keys(Dimension.PAIN, manual), ("PAIN-RULE-ONLY",))
        self.assertEqual(review_keys(Dimension.PAIN, "试样无需逐件手动装样。"), ())
        self.assertEqual(review_keys(Dimension.PAIN, "试样逐件手动装样，余量充足。"), ())
        self.assertEqual(review_keys(Dimension.WILLINGNESS, fee), ())
        self.assertTrue(review_keys(Dimension.WILLINGNESS, "课题组拟购置衍射仪。"))
        self.assertFalse(_extract("每批试样均制备三份。", _SCHOLAR, _PAPER))

    def test_review_guidance_and_document_scope(self) -> None:
        for dimension in Dimension:
            reason, next_step = review_guidance(dimension)
            self.assertTrue(reason and next_step)
        opportunity = Opportunity("o", "r", "a", _SCHOLAR.track, "示例大学", "待定位")
        doc = replace(_PAPER, title="校内通知", doc_type=DocType.NEWS)
        for text, expected in (
            ("示例大学示例甲团队完成粉体制备。", "main"),
            ("另一大学示例甲团队完成粉体制备。", "unknown"),
            ("示例大学校级公共测试平台提供电镜送样服务。", "separate"),
        ):
            with self.subTest(text=text):
                self.assertEqual(
                    document_scope(text, entity=_SCHOLAR, opportunity=opportunity, document=doc),
                    expected,
                )
        public = "示例大学校级公共测试平台提供电镜送样服务。"
        results = _extract(public, _SCHOLAR, doc)
        self.assertTrue(results)
        self.assertTrue(all(s.separate for s in results))
        platform = replace(doc, title="示例大学大型仪器共享平台")
        self.assertEqual(
            document_scope(
                "电镜送样须提前预约。", entity=_SCHOLAR, opportunity=opportunity, document=platform
            ),
            "separate",
        )

    def test_adjacent_speakers_do_not_inherit_the_target_profile(self) -> None:
        doc = replace(_PAPER, title="示例大学学术报告安排", doc_type=DocType.NEWS)
        text = (
            "示例大学示例甲教授学术报告：采用拉曼光谱测量薄膜样品\n"
            "示例乙教授学术报告：陶瓷样品的制备与烧结。"
            "主持科研项目，项目编号为XYZ-12345。"
            "示例甲主持，示例乙教授学术报告：陶瓷实验室新建工程。"
            "报告人：示例丙教授。课题组已购置测试仪器。"
            "示例甲教授作学术报告，演示电镜自动采集样品数据。"
        )
        results = _extract(text, _SCHOLAR, doc)
        self.assertIn(Dimension.DIRECTION, _dimensions(results))
        self.assertIn(Dimension.AUTOMATION, _dimensions(results))
        self.assertTrue(all("示例甲" in s.excerpt for s in results))
        self.assertFalse(any("陶瓷" in s.excerpt for s in results))

    def test_honorifics_and_dates_are_not_award_identifiers(self) -> None:
        for text in (
            "2025年10月8日，科学基金获得者示例甲教授作报告。",
            "2024-06-15 示例甲教授，青年科学基金获得者，主持会议。",
            "示例甲教授，科学基金获得者，2023年起任教。",
        ):
            with self.subTest(text=text):
                self.assertNotIn(
                    Dimension.PURCHASING_POWER, _dimensions(_extract(text, _SCHOLAR, _PAPER))
                )
        for text in (
            "致谢：本研究获科学基金资助，项目编号为XY-1234。",
            "致谢：基金项目编号：12345678。",
            "致谢：本研究受科技计划项目（2024AB123）支持。",
        ):
            with self.subTest(text=text):
                self.assertIn(
                    Dimension.PURCHASING_POWER, _dimensions(_extract(text, _SCHOLAR, _PAPER))
                )

    def test_industry_background_does_not_claim_projects_or_workflows(self) -> None:
        for text in (
            "动力电池市场需求呈结构性升级，对循环性能的要求不断提高。",
            "积极推动锂电池产业链升级，提高材料循环性能。",
            "行业政策鼓励建设电池生产线，推动设备升级。",
            "《陶瓷行业技术改造指南》提出建设智能化生产线。",
            "本公司集中采购锂盐、正极粉体及其他原材料。",
            "正极材料是指用于电池生产并影响循环性能的材料。",
            "术语释义：电化学测试指通过电镜检测样品的过程。",
            "客户对电池的循环性能和硬度提出更高的要求。",
            "公司通过集中采购降低陶瓷原料成本。",
        ):
            with self.subTest(text=text):
                self.assertFalse(
                    _dimensions(_extract(text))
                    & {
                        Dimension.INTEGRATION,
                        Dimension.WILLINGNESS,
                    }
                )

    def test_specific_industry_work_survives_context_filters(self) -> None:
        for text in (
            "公司拟新建合金生产车间。",
            "在建工程包括粉体烧结中试线。",
            "本公司拟采购电化学测试仪。",
            "市场需求增长，公司计划新建电池实验室。",
        ):
            with self.subTest(text=text):
                self.assertIn(Dimension.WILLINGNESS, _dimensions(_extract(text)))
        for text in (
            "将粉体样品混料、压片后烧结制样。",
            "使用电化学工作站测试电池循环性能。",
            "测试部按照行业标准使用电化学工作站测量样品循环性能。",
            "测试部负责取样、送检和复测，核对记录后放行。",
        ):
            with self.subTest(text=text):
                self.assertIn(Dimension.INTEGRATION, _dimensions(_extract(text)))

    def test_operating_quality_controls_survive_performance_language(self) -> None:
        for text in (
            "公司已建立质量管理体系，配备检测中心，确保不同批次产品一致并达到性能要求。",
            "本公司建有质量控制体系，设有分析实验室，监控各批次稳定性和性能指标。",
            "公司建立质量体系并配置检验中心，保证批次间的一致性。",
        ):
            with self.subTest(text=text):
                results = _extract(text)
                self.assertIn(Dimension.COMPLIANCE, _dimensions(results))
                self.assertNotIn(Dimension.WILLINGNESS, _dimensions(results))
                self.assertTrue(all(not s.separate and s.excerpt in text for s in results))

    def test_repeated_validation_is_a_workload_question(self) -> None:
        for text in (
            "公司与客户反复测试、验证和优化配方，直至达到性能要求。",
            "对试样进行多轮试验，根据验证结果优化工艺参数。",
            "针对客户反馈，研发人员多次开展检测与验证，随后调整配方。",
        ):
            with self.subTest(text=text):
                results = _extract(text)
                self.assertIn(Dimension.INTEGRATION, _dimensions(results))
                self.assertIn(Dimension.PAIN, _dimensions(results))
                lead = next(s for s in results if s.dimension is Dimension.PAIN)
                self.assertIn("正常迭代", lead.reason)
                self.assertIn("工时", lead.reason)
                self.assertIn("频次", lead.next_step)
                self.assertIn("负担", lead.reason)
                self.assertEqual(lead.excerpt, text)

    def test_generic_targets_standards_and_incomplete_loops_stay_out(self) -> None:
        for text in (
            "公司以批次一致性为质量目标，持续优化以满足客户性能要求。",
            "公司计划建立质量体系并配备检测中心，目标是保持批次稳定，符合性能要求。",
            "行业标准要求建立质量管理体系并配置检测中心保证批次一致性。",
            "公司质量目标是建立质量体系，配备检测中心以确保批次一致。",
            "闭环验证是指针对试样反复测试、验证并优化配方。",
            "行业标准要求对试样反复测试、验证并优化。",
            "行业标准规定对试样进行多轮测试，根据验证结果优化工艺参数。",
            "针对客户产品持续优化配方，提升性能。",
            "对客户产品进行一次测试和验证后优化方案。",
            "本公司反复开展测试、验证和优化。",
        ):
            with self.subTest(text=text):
                self.assertFalse(
                    _dimensions(_extract(text))
                    & {
                        Dimension.COMPLIANCE,
                        Dimension.PAIN,
                        Dimension.INTEGRATION,
                    }
                )

    def test_cycle_performance_and_measured_delays_have_distinct_context(self) -> None:
        text = (
            "根据客户需求开展电池循环性能测试、验证和优化。"
            "实验室样品积压，送检等待时间延长。"
            "公司同客户反复测试、验证并优化配方。"
        )
        pain = [s for s in _extract(text) if s.dimension is Dimension.PAIN]
        self.assertEqual(len(pain), 2)
        self.assertIn("积压", pain[0].excerpt)
        self.assertNotIn("正常迭代", pain[0].reason)
        self.assertIn("反复", pain[1].excerpt)
        self.assertIn("正常迭代", pain[1].reason)

    def test_new_process_leads_respect_carried_scope(self) -> None:
        practices = (
            "建立质量管理体系并配备检测中心保证批次一致，达到性能要求。"
            "按客户需要反复测试、验证并优化，达到性能要求。"
        )
        self.assertFalse(_extract("其他企业披露相关制度。" + practices))
        results = _extract("子公司披露试验流程。" + practices + "本公司测试部负责合金检测。")
        scoped = [
            s
            for s in results
            if s.dimension
            in {
                Dimension.COMPLIANCE,
                Dimension.PAIN,
                Dimension.INTEGRATION,
            }
        ]
        self.assertEqual(
            _dimensions(tuple(scoped)),
            {
                Dimension.COMPLIANCE,
                Dimension.PAIN,
                Dimension.INTEGRATION,
            },
        )
        self.assertTrue(all(s.separate and "另查" in s.reason for s in scoped))
        self.assertTrue(any(not s.separate and "本公司" in s.excerpt for s in results))

    def test_paper_methods_controls_grant_and_data_terms(self) -> None:
        paper = (
            "Materials and methods\nThin films were prepared by sputtering. "
            "The samples were measured using XRD. "
            "A Python script controlled the sample stage during measurements. "
            "Acknowledgements\nThis work was supported by the Science Foundation "
            "(Grant No.\nABC-1234). "
            "Data access is restricted to authorized users."
        )
        results = _extract(paper, _SCHOLAR, _PAPER)
        self.assertEqual(
            _dimensions(results),
            {
                Dimension.DIRECTION,
                Dimension.AUTOMATION,
                Dimension.INTEGRATION,
                Dimension.PURCHASING_POWER,
                Dimension.COMPLIANCE,
            },
        )
        grant = next(s for s in results if s.dimension is Dimension.PURCHASING_POWER)
        self.assertIn("No.\nABC-1234", grant.excerpt)
        self.assertTrue(all(s.excerpt in paper and s.next_step and s.reason for s in results))

    def test_academic_shared_facility_and_queue(self) -> None:
        text = (
            "课题组通过共享平台预约电镜进行薄膜表征。"
            "送样后需排队等待上机，平均耗时两天。"
            "课题组拟新建薄膜表征实验室并购置衍射仪。"
            "课题组科研经费获批用于设备更新。"
        )
        self.assertEqual(
            _dimensions(_extract(text, _SCHOLAR, _PAPER)),
            {
                Dimension.DIRECTION,
                Dimension.PAIN,
                Dimension.PURCHASING_POWER,
                Dimension.WILLINGNESS,
                Dimension.INTEGRATION,
            },
        )
        shared = "示例大学共享仪器平台开放电镜预约使用。实验室科研经费获批用于扩建。"
        results = _extract(shared, _SCHOLAR, replace(_PAPER, title="校级仪器管理"))
        self.assertTrue(results)
        self.assertTrue(all(s.separate for s in results))
        self.assertNotIn(Dimension.PURCHASING_POWER, _dimensions(results))

    def test_industry_seven_dimensions_are_local(self) -> None:
        text = (
            "本公司拟扩建陶瓷中试生产线及检测实验室。"
            "测试部负责粉体粒度检测、压片和烧结试样制备。"
            "检验异常后需复测，样品积压导致批次放行延迟。"
            "测试部经费预算为十万元，用于购置检测设备。"
            "实验室使用LIMS记录样品编号、自动采集测试数据并导出CSV。"
            "检测记录须在内网保存，按批次追溯，放行前必须双人复核。"
        )
        results = _extract(text)
        self.assertEqual(_dimensions(results), set(Dimension))
        self.assertTrue(
            all("经费" in s.excerpt for s in results if s.dimension is Dimension.PURCHASING_POWER)
        )
        self.assertTrue(all("积压" in s.excerpt for s in results if s.dimension is Dimension.PAIN))

    def test_no_repurposing_capacity_or_generic_words(self) -> None:
        for text in (
            "集团营业收入一亿元，合并利润创新高。集团研发投入预算达百万元。",
            "设计产能 产量 销量 产能利用率 电池生产线 扩建项目。",
            "研发 检测 实验室 仪器 采购意愿 自动化 合规 购买力。",
            "检索词：示例材料有限公司 扩建陶瓷测试实验室。",
            "请填写测试部经费预算及拟购置设备用途。",
            "通用模板：实验室样品制备检测记录必须留存。",
            "示例材料有限公司拟扩建实验室。请完成人机验证。",
            "测试结果符合要求，产品质量稳定。公司开展管理数字化转型。",
            "公司新建职工食堂和办公楼，年度预算一百万元。",
            "本网站提示用户遵守数据安全要求。",
            "市场出现合金供应延迟，集团总体营收上升。",
            "公司合并报表研发投入为120万元。",
        ):
            with self.subTest(text=text):
                self.assertFalse(_extract(text))

    def test_snippets_require_subject_and_affiliation(self) -> None:
        for subject in ("其他大学示例甲", "示例大学示例乙", "示例甲", "示例大学"):
            with self.subTest(subject=subject):
                self.assertFalse(
                    _extract(
                        subject + "课题组采用电镜表征陶瓷样品。",
                        _SCHOLAR,
                        None,
                        snippet=True,
                    )
                )
        for subject in ("示例大学示例甲", "Alpha Example，示例大学"):
            results = _extract(
                subject + "团队通过溅射制备薄膜样品。",
                _SCHOLAR,
                None,
                snippet=True,
            )
            self.assertIn(Dimension.DIRECTION, _dimensions(results))
        self.assertFalse(_extract("其他企业拟扩建陶瓷中试生产线。", document=None, snippet=True))
        matched = _extract("示例材料拟扩建陶瓷中试生产线。", document=None, snippet=True)
        self.assertIn(Dimension.WILLINGNESS, _dimensions(matched))

    def test_wrong_author_row_and_references_are_excluded(self) -> None:
        text = (
            "署名：示例甲 | 作者单位：另一大学\n"
            "署名：示例乙 | 作者单位：示例大学\n摘要：采用光谱表征合金样品。"
        )
        self.assertFalse(_extract(text, _SCHOLAR, _PAPER))
        paper = text.replace("另一大学", "示例大学") + "\nReferences\n基金项目编号 EX-9876。"
        result = _extract(paper, _SCHOLAR, _PAPER)
        self.assertIn(Dimension.DIRECTION, _dimensions(result))
        self.assertNotIn(Dimension.PURCHASING_POWER, _dimensions(result))

    def test_independent_entities_and_scope_resets(self) -> None:
        text = (
            "示例材料有限公司测试部负责陶瓷样品表征。"
            "控股子公司计划扩建电池中试线。测试部预算为30万元。"
            "本公司实验室使用LIMS记录进样结果。"
            "其他企业独自建设新材料检测中心。"
            "本公司合作方负责合金样品的拉伸测试。"
        )
        results = _extract(text)
        separate = tuple(s for s in results if s.separate)
        main = tuple(s for s in results if not s.separate)
        self.assertIn(Dimension.AUTOMATION, _dimensions(main))
        self.assertIn(Dimension.WILLINGNESS, _dimensions(separate))
        self.assertIn(Dimension.PURCHASING_POWER, _dimensions(separate))
        self.assertTrue(all("另查" in s.reason for s in separate))
        self.assertTrue(all("其他企业" not in s.excerpt for s in results))
        self.assertFalse(any("预算" in s.excerpt or "合作方" in s.excerpt for s in main))

    def test_department_funds_and_site_projects_stay_distinct(self) -> None:
        text = (
            "示例材料有限公司年度披露\n测试部经费\n12,300.80 10,200.70\n"
            "示例材料有限公司北区基地二期工程扩建粉体生产线。"
            "本公司测试部负责合金样品检测。"
        )
        results = _extract(text)
        power = next(s for s in results if s.dimension is Dimension.PURCHASING_POWER)
        self.assertIn("测试部经费\n12,300.80", power.excerpt)
        self.assertFalse(power.separate)
        project = next(s for s in results if s.dimension is Dimension.WILLINGNESS)
        self.assertTrue(project.separate)
        self.assertTrue(any("测试部负责" in s.excerpt and not s.separate for s in results))

    def test_acknowledgements_after_references_keep_original_offset(self) -> None:
        text = (
            "示例大学示例甲\nReferences\n[1] A study of thin film synthesis.\n"
            "Acknowledgments\nProject No. XX-12345 was funded by the research council."
        )
        results = _extract(text, _SCHOLAR, _PAPER)
        self.assertEqual(_dimensions(results), {Dimension.PURCHASING_POWER})
        self.assertIn("XX-12345", results[0].excerpt)
        self.assertIn(f"字符 {text.index('Acknowledgments') + 1}–", results[0].locator)

    def test_mixed_subjects_and_unrelated_paper_are_rejected(self) -> None:
        wrong = "其他大学示例甲团队采用光谱分析薄膜样品。"
        self.assertFalse(_extract("示例大学新闻 | " + wrong, _SCHOLAR, None, snippet=True))
        self.assertFalse(_extract(wrong, _SCHOLAR, _PAPER))
        self.assertFalse(
            _extract("示例材料 + 实验室 + 扩建 + 测试设备", document=None, snippet=True)
        )
        self.assertFalse(_extract("This work was supported by our colleagues.", _SCHOLAR, _PAPER))

    def test_scope_restrictions_and_automation_in_chinese(self) -> None:
        text = (
            "示例大学示例甲团队采用溅射方法制备陶瓷薄膜。"
            "温度由计算机自动控制，仪器自动采集数据。"
            "合作方承担薄膜样品的衍射测试。"
            "本课题组将测量数据导出为CSV，原始数据不得外传。"
        )
        results = _extract(text, _SCHOLAR, _PAPER)
        self.assertIn(Dimension.AUTOMATION, _dimensions(results))
        self.assertTrue(any(s.separate and "合作方" in s.excerpt for s in results))
        self.assertTrue(
            any(not s.separate and s.dimension is Dimension.COMPLIANCE for s in results)
        )
        self.assertFalse(_extract(text, _SCHOLAR, replace(_PAPER, run_id="other")))

    def test_known_site_and_unrelated_company_in_one_report(self) -> None:
        text = (
            "北区基地拟扩建陶瓷中试生产线。南区基地新建粉体实验室。无关制造有限公司建设合金试验线。"
        )
        opportunity = Opportunity("o", "r", "b", _FIRM.track, "北区基地", "待定位")
        results = extract_signals(text, entity=_FIRM, opportunity=opportunity, document=_REPORT)
        self.assertTrue(any(not s.separate and "北区基地" in s.excerpt for s in results))
        self.assertTrue(any(s.separate and "南区基地" in s.excerpt for s in results))
        self.assertFalse(any("无关制造" in s.excerpt for s in results))

    def test_long_report_exact_offsets_dedup_and_tail(self) -> None:
        sentence = "实验室负责合金试样的硬度测定。"
        prefix = "设计产能 产量 产能利用率。" * 4000 + sentence * 200
        text = prefix + "附" * 2100 + "测试部专项经费为250万元，拟用于购置仪器。"
        report = replace(
            _REPORT,
            identifiers={
                "pdf_page_ranges": [
                    [0, len(prefix)],
                    [len(prefix), len(text)],
                ]
            },
        )
        results = _extract(text, document=report)
        self.assertLessEqual(len(results), 2 * len(Dimension))
        self.assertEqual(sum(s.dimension is Dimension.DIRECTION for s in results), 1)
        power = next(s for s in results if s.dimension is Dimension.PURCHASING_POWER)
        self.assertIn("第 2 页", power.locator)
        for signal in results:
            first, last = signal.locator.split("字符 ")[1].split("–")
            self.assertEqual(text[int(first) - 1 : int(last)], signal.excerpt)
            self.assertLessEqual(len(signal.excerpt), 220)


if __name__ == "__main__":
    unittest.main()
