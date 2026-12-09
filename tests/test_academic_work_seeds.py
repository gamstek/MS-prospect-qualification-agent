from __future__ import annotations

import unittest
from dataclasses import replace
from pathlib import Path

from mca_harness.config import load_config
from mca_harness.domain import AccessLevel, DocType, DocumentVersion, Entity, Opportunity, Track
from mca_harness.evidence.academic_originals import academic_profile_has_subject
from mca_harness.runtime.academic_seeds import (
    academic_work_seeds, funded_research_owner, paper_funding_seeds, paper_grant_publisher,
    paper_instrument_topic, profile_funding_seeds,
)


class AcademicWorkSeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config(Path(__file__).resolve().parents[1] / "config")

    def setUp(self):
        self.entity = Entity("E1", "R1", Track.ACADEMIC, "林晓明", primary_unit="北京大学",
                             attrs={"profile_url": "https://mech.pku.edu.cn/faculty/example.htm"})
        self.opportunity = Opportunity("O1", "R1", "E1", Track.ACADEMIC, "北京大学", "中试")
        self.document = DocumentVersion("D1", "R1", "S29", "https://mech.pku.edu.cn/news/100.htm",
                                        doc_type=DocType.NEWS, publish_date="2026-11-14",
                                        access_level=AccessLevel.ARTICLE_TEXT)

    def seeds(self, text, *, document=None, entity=None):
        return academic_work_seeds(document or self.document, text, entity=entity or self.entity,
                                   opportunity=self.opportunity, config=self.config, cutoff="2026-11-30")

    def test_personal_profile_recovers_dated_funding_after_long_menu_and_contacts(self):
        funded = "(1) 国家自然科学基金委员会，面上项目，62518003，材料测量，2024-01 至 2027-12，在研，主持。"
        original = "北京大学公开导航\n" * 86 + "\n".join((
            "林晓明", "职称：教授", "邮箱：contact@example.edu.cn", "承担科研项目情况", funded,
            "团队成员", "(2) 面上项目，62518004，另一项研究，主持。",
        ))
        document = replace(self.document, title="林晓明 ---- 北京大学材料学院", publish_date=None)
        self.assertTrue(academic_profile_has_subject(document, original, self.entity))
        grant, = profile_funding_seeds(document, original, entity=self.entity,
                                       config=self.config, cutoff="2026-11-30")
        self.assertEqual((grant.identifier, grant.quote), ("62518003", funded))
        program_only = replace(document, title="研究团队 ---- 北京大学材料学院")
        other_profile = original.replace("林晓明\n", "章礼明\n").replace("团队成员\n", "团队成员\n林晓明\n")
        self.assertEqual(profile_funding_seeds(program_only, other_profile, entity=self.entity,
                                               config=self.config, cutoff="2026-11-30"), ())

    def test_project_title_and_receiving_person_ignore_general_grant_amount(self):
        text = (
            "学院公告\n"
            "林晓明教授主持的国家杰出青年科学基金项目《复合表面材料的成形与检测》,2025年经专家评审,"
            "并获得青年科学基金项目A类延续资助,用于进一步开展《表面纹理的自主优化》方面的研究。\n"
            "评审办法规定资助强度加倍达到800万元。"
        )
        seed, = self.seeds(text)
        self.assertEqual((seed.kind, seed.identifier, seed.person, seed.award_year, seed.line),
                         ("official_project", "复合表面材料的成形与检测", "林晓明", "2025", 2))
        self.assertEqual(seed.grant_program, "青年科学基金项目A类延续资助")
        self.assertIn(seed.quote, text)
        self.assertNotIn("800万元", seed.quote)

    def test_regional_grant_uses_government_row_with_literal_unit(self):
        document = replace(self.document, url="https://kw.beijing.gov.cn/notice/01.html")
        text = "北京大学林晓明牵头的北京市重点研发计划项目《复合材料过程监测验证》获立项，批准年度为2025年。"
        seed, = self.seeds(text, document=document)
        self.assertEqual((seed.project_title, seed.grant_program, seed.award_year),
                         ("复合材料过程监测验证", "北京市重点研发计划", "2025"))
        self.assertEqual(self.seeds(text.replace("北京大学", "其他大学"), document=document), ())
        self.assertEqual(self.seeds(text.replace("林晓明", "另一位负责人"), document=document), ())

    def test_field_trial_needs_literal_site_code_and_named_participant(self):
        text = ("华北某集团青石选矿厂具备中试条件。林晓明带队选定A03-7中试线验证方案。"
                "青石选矿厂中试验证结果已归档。另一位专家团队随后选定C03-1中试线。")
        seed, = self.seeds(text)
        self.assertEqual((seed.kind, seed.identifier, seed.site, seed.field_code),
                         ("field_trial", "A03-7中试线", "青石选矿厂", "A03-7中试线"))
        self.assertIn(seed.quote, text)
        self.assertIn("林晓明", seed.quote)
        self.assertIn("中试验证结果已归档", seed.quote)
        future = "林晓明带队前往青石选矿厂选定A03-7中试线，计划在下个月开展中试验证。"
        self.assertEqual(self.seeds(future), ())
        self.assertEqual(self.seeds(text.replace("A03-7", "")), ())

    def test_unapproved_publisher_and_nonoriginal_cannot_seed(self):
        text = "林晓明教授主持的项目《复合材料过程监测验证》获得正式资助。"
        non_original = replace(self.document, access_level=AccessLevel.METADATA)
        non_publisher = replace(self.document, url="https://other.edu.cn/reposted-news.html")
        future = replace(self.document, publish_date="2026-12-01")
        for doc in (non_original, non_publisher, future):
            with self.subTest(doc=doc):
                self.assertEqual(self.seeds(text, document=doc), ())
        self.assertEqual(self.seeds(text.replace("获得正式资助", "进入例行核查")), ())

    def test_uncatalogued_campus_uses_publisher_and_attributed_passage_together(self):
        entity = replace(self.entity, primary_unit="南方科技大学")
        document = replace(self.document, url="https://new-campus.edu.cn/news/01.html",
                           title="实验材料项目获资助—南方科技大学新闻网")
        text = "南方科技大学林晓明教授主持的项目《复合材料过程监测验证》获得正式资助。"
        seed, = self.seeds(text, document=document, entity=entity)
        self.assertEqual(seed.institution, "南方科技大学")
        self.assertEqual(self.seeds(text.replace("南方科技大学", "我校"), document=document, entity=entity), ())
        self.assertEqual(self.seeds(text, document=replace(document, title="转载新闻"), entity=entity), ())

    def test_funding_acknowledgments_restore_ids_wrapped_in_pdf_and_keep_locator(self):
        text = ("Electron microscopy of a doped ceramic\nAcknowledgments\n"
                "This work was funded by the National Foundation (No.22322203and2\n2275110), "
                "and by the provincial research program (Center-KJ-202603-\n01,Center-KJ-202506).\n"
                "Author contributions\nThe corresponding author's device serial is 12000654.\n"
                "References\nThe identifier 70123456 does not name a grant.")
        page_start = text.index("Acknowledgments")
        paper = replace(self.document, title="Electron microscopy of a doped ceramic", doc_type=DocType.PAPER,
                        identifiers={"pdf_page_ranges": [[0, page_start], [page_start, len(text)]]})
        leads = paper_funding_seeds(paper, text)
        self.assertEqual([lead.identifier for lead in leads],
                         ["22322203", "22275110", "Center-KJ-202603-01", "Center-KJ-202506"])
        for lead in leads:
            self.assertIn(lead.quote, text)
            self.assertEqual(lead.locator, "PDF 第 2 页 · Acknowledgments")
            self.assertNotIn("Author contributions", lead.quote)
        self.assertEqual(paper_funding_seeds(replace(paper, access_level=AccessLevel.ABSTRACT), text), ())
        self.assertEqual(paper_funding_seeds(paper, "Acknowledgments\nWe thank the Lab (PN-334455)."), ())
        self.assertEqual(paper_instrument_topic(paper, text), ("电子显微镜", paper.title))
        self.assertIsNone(paper_instrument_topic(paper, text.replace("Electron", "Optical")))

    def test_paper_instrument_uses_pdf_method_across_a_wrap_without_exact_metadata_title(self):
        citation = ("Transmission electron microscopy (TEM) was performed using a Hitachi 7800\n"
                    "electron microscope operated at 80 kV.")
        heading = "Supporting Information\nHydrated CO2 samples\n\nEXPERIMENTAL SECTION\n"
        body = f"Characterizations. {citation}\n\nReferences\nElectron microscopy was measured."
        text = heading + body
        paper = replace(
            self.document, title="Hydrated CO<sub>2</sub> samples", doc_type=DocType.PAPER,
            identifiers={"paper_sections": [
                {"start": len(heading), "end": len(text), "role": "methods"},
            ]},
        )
        self.assertEqual(paper_instrument_topic(paper, text), ("电子显微镜", citation))
        archived_line = citation.splitlines()[0]
        self.assertEqual(paper_instrument_topic(paper, text, expected_quote=archived_line),
                         ("电子显微镜", archived_line))
        self.assertIsNone(paper_instrument_topic(paper, text,
                                                expected_quote=citation.replace("7800", "7700")))
        for cited in (
            "Electron microscopy could be performed using the same instrument.",
            "By Liu et al. electron microscopy was performed using a microscope.",
            "Characterizations.\n\nReferences\nElectron microscopy was performed using a microscope.",
        ):
            with self.subTest(cited=cited):
                other = heading + cited
                document = replace(paper, identifiers={})
                self.assertIsNone(paper_instrument_topic(document, other))

    def test_grant_destination_requires_same_number_person_and_unit_in_one_record(self):
        reference = "Center-KJ-202603-01"
        doc = replace(self.document, identifiers={"grant_followup_reference": reference})
        exact = f"项目编号：{reference}，依托单位：北京大学，项目负责人：林晓明。"
        other_owner = exact.replace("林晓明", "王老师")
        self.assertEqual(funded_research_owner(doc, exact, reference, self.entity), exact)
        for text in (other_owner + "另一项目负责人：林晓明。", exact.replace("北京大学", "外单位"),
                     exact.replace(reference, reference + "9")):
            self.assertFalse(funded_research_owner(doc, text, reference, self.entity))
        quote = f"{reference} 材料项目 林晓明 北京大学"
        row = {"number": reference, "title": "材料项目", "leader": "林晓明", "institution": "北京大学", "quote": quote}
        table = replace(doc, identifiers={**doc.identifiers, "project_rows": [row]})
        self.assertEqual(funded_research_owner(table, quote.replace(" ", "\n"), reference, self.entity), quote)
        self.assertFalse(funded_research_owner(table, quote.replace("北京大学", "外单位"), reference, self.entity))

    def test_grant_publisher_stays_local_to_each_funding_clause(self):
        text = ("Acknowledgments\nThis work was supported by the National Natural Science Foundation of China "
                "(22322203), the Key Research and Development Program of Inner Mongolia and Ordos (Ordos-KJ-2026), "
                "北京市重点研发计划 (BJ-RD-2026), 北京大学校级创新基金 (PKU-RD-2026), "
                "and a Central Universities Young Faculty Research Program (UNI-RD-2026).")
        paper = replace(self.document, doc_type=DocType.PAPER)
        seeds = paper_funding_seeds(paper, text)
        self.assertEqual({seed.identifier: paper_grant_publisher(seed, self.config, self.entity) for seed in seeds}, {
            "22322203": "nsfc.gov.cn", "Ordos-KJ-2026": "ordos.gov.cn", "BJ-RD-2026": "kw.beijing.gov.cn",
            "PKU-RD-2026": "mech.pku.edu.cn", "UNI-RD-2026": "",
        })

    def test_wrapped_grant_issuer_preserves_separate_clauses_and_original_quotes(self):
        text = ("Acknowledgments\nThis work was funded by the municipal science program (CITY-5510), "
                "the NationalNaturalScienc\neFoun-\ndationofChina (No. 52650103 and 52322212), "
                "and the materials research foundation (MMRF-9911).\n"
                "Author contributions\nThe device identifier is (ABC-00999).")
        page_start = text.index("Acknowledgments")
        paper = replace(self.document, doc_type=DocType.PAPER,
                        identifiers={"pdf_page_ranges": [[0, page_start], [page_start, len(text)]]})
        seeds = paper_funding_seeds(paper, text)
        self.assertEqual({seed.identifier: paper_grant_publisher(seed, self.config, self.entity) for seed in seeds}, {
            "CITY-5510": "", "52650103": "nsfc.gov.cn", "52322212": "nsfc.gov.cn", "MMRF-9911": "",
        })
        for seed in seeds:
            self.assertIn(seed.quote, text)
            self.assertIn("NationalNaturalScienc\neFoun-\ndationofChina", seed.quote)
            self.assertEqual(seed.locator, "PDF 第 2 页 · Acknowledgments")


if __name__ == "__main__":
    unittest.main()
