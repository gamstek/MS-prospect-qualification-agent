"""Regression tests for the six retrieval, TLS, budget, and CoT-planning fixes."""

from __future__ import annotations

import ssl
import unittest
import urllib.error
from types import SimpleNamespace
from unittest.mock import patch

from mca_harness import config as cfg_mod
from mca_harness.domain import (
    Claim,
    ClaimStatus,
    Dimension,
    DocType,
    Entity,
    ObservationItem,
    ObsStatus,
    Opportunity,
    Run,
    Support,
    ToolObservation,
    Track,
)
from mca_harness.runtime.context import build_planning_context
from mca_harness.runtime.context_budget import ContextBudget, pack_planning_context
from mca_harness.runtime.q_coverage import coverage_blocker
from mca_harness.runtime.query_guard import clean_rendered_query, sanitize_search_query
from mca_harness.runtime.retrieval_relevance import (
    extract_anchored_departments,
    is_cross_department_hit,
)
from mca_harness.tools.academic_identity import (
    author_name_keys,
    discovery_pinyin_variants,
    latin_name_variants,
)
from mca_harness.tools.base import (
    HttpRequest,
    _compatible_ssl_context,
    _is_tls_compat_error,
    urllib_transport,
)
from mca_harness.tools.connectors.openalex import OpenAlexConnector


def _sample_entity(
    name: str = "陈明远",
    unit: str = "示范理工大学",
    direction: str = "",
) -> Entity:
    return Entity(
        entity_id="E-ACA-90001",
        run_id="R-TEST",
        track=Track.ACADEMIC,
        canonical_name=name,
        primary_unit=unit,
        material_direction=direction,
    )


def _sample_opportunity(entity: Entity) -> Opportunity:
    return Opportunity(
        opportunity_id="O-ACA-90001-01",
        run_id=entity.run_id,
        entity_id=entity.entity_id,
        track=Track.ACADEMIC,
        execution_unit=entity.primary_unit,
        experiment_stage="research",
    )


class QueryHygieneTests(unittest.TestCase):
    def test_cleans_empty_quotes_fullwidth_slashes_and_duplicate_names(self) -> None:
        raw = "“陈明远” “陈明远” “示范理工大学” “” 任职／更名／研发中心"
        cleaned, tags = clean_rendered_query(raw)
        self.assertNotIn("“”", cleaned)
        self.assertNotIn("／", cleaned)
        self.assertEqual(cleaned.count("陈明远"), 1)
        self.assertIn("fullwidth_slash_removed", tags)
        self.assertIn("duplicate_term_removed", tags)
        self.assertIn("empty_slot_removed", tags)

    def test_sanitize_restores_subject_when_only_empty_slot_remained(self) -> None:
        raw = "“” 接口手册／SDK／导出／审计"
        cleaned, tags = sanitize_search_query(raw, names=("陈明远",), unit="示范理工大学")
        self.assertNotIn("“”", cleaned)
        self.assertNotIn("／", cleaned)
        self.assertIn("陈明远", cleaned)
        self.assertIn("示范理工大学", cleaned)
        self.assertIn("subject_prepended", tags)


class GeneralizedAuthorVariantsTests(unittest.TestCase):
    def test_pinyin_variants_generalize_without_hardcoding(self) -> None:
        variants = discovery_pinyin_variants("陈明远")
        self.assertGreaterEqual(len(variants), 3)
        self.assertIn("Mingyuan Chen", variants)
        self.assertIn("Ming-Yuan Chen", variants)
        self.assertIn("Ming Yuan Chen", variants)

    def test_compound_surname_and_latin_variants_and_keys(self) -> None:
        variants = discovery_pinyin_variants("欧阳建国")
        self.assertIn("Jianguo Ouyang", variants)
        self.assertIn("Jian-Guo Ouyang", variants)
        self.assertIn("Mingyuan Chen", latin_name_variants("Ming-Yuan Chen"))
        self.assertTrue(
            author_name_keys("Ming Yuan Chen") & author_name_keys("Ming-Yuan Chen")
        )

    def test_openalex_profile_aggregates_variants_by_institution_and_works_count(self) -> None:
        payload = {
            "results": [
                {
                    "id": "https://openalex.org/A111",
                    "display_name": "Mingyuan Chen",
                    "display_name_alternatives": ["M. Chen"],
                    "works_count": 3,
                    "last_known_institutions": [{"id": "https://openalex.org/I999"}],
                },
                {
                    "id": "https://openalex.org/A222",
                    "display_name": "Ming-Yuan Chen",
                    "display_name_alternatives": ["Mingyuan Chen", "Ming Yuan Chen"],
                    "works_count": 180,
                    "last_known_institutions": [{"id": "https://openalex.org/I999"}],
                },
            ]
        }
        best, discovered = OpenAlexConnector._top_author_profile_with_variants(
            payload, ("Mingyuan Chen", "Ming-Yuan Chen"), "I999",
        )
        self.assertEqual(best, "A222")
        self.assertIn("Ming-Yuan Chen", discovered)
        self.assertIn("Mingyuan Chen", discovered)


class AnchorFirstDepartmentFilterTests(unittest.TestCase):
    def test_extract_anchored_departments_and_filter_cross_department(self) -> None:
        entity = _sample_entity()
        claim = Claim(
            claim_id="C-1",
            run_id="R-TEST",
            opportunity_id="O-ACA-90001-01",
            entity_id=entity.entity_id,
            dimension=Dimension.DIRECTION,
            judgment_key="DIR-IDENTITY",
            fact="陈明远为示范理工大学材料科学与工程学院教授",
            quote="材料科学与工程学院教授陈明远",
            locator="正文",
            document_id="D-1",
            source_id="S29",
            status=ClaimStatus.ACCEPTED,
            support=Support.SUPPORT,
        )
        depts = extract_anchored_departments(entity, (claim,))
        self.assertIn("材料科学与工程学院", depts)

        unrelated_proc = ObservationItem(
            item_id="I-1",
            title="示范理工大学计算机学院多源数据接口软件采购公告",
            url="https://zbcg.example.edu.cn/1",
            source_id="S29",
            doc_type=DocType.PROCUREMENT_NOTICE,
            snippet="预算95万元，计算机学院采购软件。",
        )
        same_dept_proc = ObservationItem(
            item_id="I-2",
            title="示范理工大学材料科学与工程学院热电测试系统采购公告",
            url="https://zbcg.example.edu.cn/2",
            source_id="S29",
            doc_type=DocType.PROCUREMENT_NOTICE,
            snippet="材料科学与工程学院采购热电表征仪器。",
        )
        named_hit = ObservationItem(
            item_id="I-3",
            title="示范理工大学计算机学院与陈明远课题组联合研讨会",
            url="https://news.example.edu.cn/3",
            source_id="S29",
            doc_type=DocType.NEWS,
            snippet="陈明远教授出席跨学科研讨。",
        )
        self.assertTrue(is_cross_department_hit(unrelated_proc, entity, anchored_departments=depts))
        self.assertFalse(is_cross_department_hit(same_dept_proc, entity, anchored_departments=depts))
        self.assertFalse(is_cross_department_hit(named_hit, entity, anchored_departments=depts))


class TlsCompatTransportTests(unittest.TestCase):
    def test_compatible_ssl_context_keeps_verification_and_enables_legacy_flags(self) -> None:
        ctx = _compatible_ssl_context()
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        self.assertTrue(ctx.options & getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4))
        self.assertTrue(ctx.options & getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0x80))

    def test_urllib_transport_retries_with_compat_ssl_on_unexpected_eof(self) -> None:
        calls: list[str] = []

        class _FakeResp:
            status = 200
            headers = {"Content-Type": "text/html"}

            def read(self, *_args):
                return b"<html>ok</html>"

            def geturl(self):
                return "https://mse.example.edu.cn/xygk.htm"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def fake_urlopen(_req, timeout=10.0):
            calls.append("default")
            raise urllib.error.URLError(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING"))

        class _FakeOpener:
            def open(self, _req, timeout=10.0):
                calls.append("compat")
                return _FakeResp()

        self.assertTrue(_is_tls_compat_error(ssl.SSLEOFError(8, "UNEXPECTED_EOF_WHILE_READING")))
        with patch("urllib.request.urlopen", side_effect=fake_urlopen), patch(
            "urllib.request.build_opener", return_value=_FakeOpener(),
        ):
            resp = urllib_transport(HttpRequest(url="https://mse.example.edu.cn/xygk.htm"))
        self.assertEqual(resp.status, 200)
        self.assertEqual(calls, ["default", "compat"])


class SubdomainCardBudgetGateTests(unittest.TestCase):
    def test_q17_to_q23_gated_by_material_direction(self) -> None:
        config = cfg_mod.load_config("config")
        entity_unknown = _sample_entity(direction="")
        opp_unknown = _sample_opportunity(entity_unknown)
        blocker = coverage_blocker(config.cards["Q17"], entity_unknown, opp_unknown, config)
        self.assertIsNotNone(blocker)
        self.assertEqual(blocker[0], "pending")

        entity_te = _sample_entity(direction="热电材料与相变散热")
        opp_te = _sample_opportunity(entity_te)
        blocker_q17 = coverage_blocker(config.cards["Q17"], entity_te, opp_te, config)
        self.assertIsNotNone(blocker_q17)
        self.assertEqual(blocker_q17[0], "not_applicable")

        entity_bat = _sample_entity(direction="固态电池与硫化物电解质")
        opp_bat = _sample_opportunity(entity_bat)
        self.assertIsNone(coverage_blocker(config.cards["Q17"], entity_bat, opp_bat, config))


class CotToPlanningBridgeTests(unittest.TestCase):
    def test_planning_context_surfaces_cot_insights_and_anchored_departments(self) -> None:
        config = cfg_mod.load_config("config")
        entity = _sample_entity(direction="热电材料")
        opp = _sample_opportunity(entity)
        run = Run(
            run_id="R-TEST",
            cutoff_date="2026-12-18",
            config_digest="digest",
            config_versions={},
        )
        claim = Claim(
            claim_id="C-1",
            run_id="R-TEST",
            opportunity_id=opp.opportunity_id,
            entity_id=entity.entity_id,
            dimension=Dimension.DIRECTION,
            judgment_key="DIR-IDENTITY",
            fact="陈明远为示范理工大学材料科学与工程学院院长",
            quote="材料科学与工程学院院长陈明远",
            locator="正文",
            document_id="D-1",
            source_id="S29",
            status=ClaimStatus.ACCEPTED,
            support=Support.SUPPORT,
        )
        obs = ToolObservation(
            observation_id="TO-1",
            run_id="R-TEST",
            task_id="QT-1",
            opportunity_id=opp.opportunity_id,
            tool="read_document",
            status=ObsStatus.OK,
            document_ids=("D-1",),
            article_reading={
                "decision_summary": "已确认所属材料学院，下一步应查课题组设备清单与立项公告。",
                "missing_fields": [
                    {
                        "document_id": "D-1",
                        "field": "funding",
                        "reason": "未披露经费",
                        "verify_next": "示范理工大学材料科学与工程学院立项与设备采购公告",
                    }
                ],
            },
        )
        ctx = build_planning_context(
            run=run,
            opportunity=opp,
            entity=entity,
            stage="planning",
            round_index=1,
            gaps=(),
            claims=(claim,),
            documents=(),
            observations=(obs,),
            tasks=(),
            config=config,
            cards_remaining=5,
            rounds_remaining=2,
            requests_remaining=40,
            requests_used=10,
            model_calls_used=2,
        )
        payload = pack_planning_context(ctx, ContextBudget())
        self.assertIn("recent_cot_insights", payload)
        self.assertIn("材料学院", payload["recent_cot_insights"][0]["summary"])
        self.assertIn("anchored_departments", payload)
        self.assertIn("材料科学与工程学院", payload["anchored_departments"])


class PollutedWebAndProgressDisplayTests(unittest.TestCase):
    def test_polluted_web_hits_filtered_while_official_and_named_kept(self) -> None:
        from mca_harness.runtime.retrieval_relevance import is_polluted_web_hit

        polluted_cases = [
            ("https://www.kyzs.com/article/16.html", "北京航空航天大学_考研招生网"),
            ("https://www.hbzkw.com/gk/dxpm/838.html", "北京航空航天大学概况"),
            ("https://www.163.com/edu/article/H5PDUEJB00297VGM.html", "换帅!北京两所985高校党委书记调整_网易教育"),
            ("https://36kr.com/p/2555846680205697", "北京985,专业做VC-36氪"),
            ("https://www.afzhan.com/company_news/detail/413406.html", "赛思与北航合作建设专业学位研究生实习实践基地_智慧城市网"),
        ]
        for url, title in polluted_cases:
            self.assertTrue(
                is_polluted_web_hit(url, title, person_names=("陈明远",)),
                msg=f"Expected polluted: {url}",
            )
        # Official .edu.cn pages and articles explicitly naming the target scholar are preserved.
        self.assertFalse(
            is_polluted_web_hit("https://xszx.buaa.edu.cn/info/1028/2337.htm", "北航课题组获奖", person_names=("陈明远",))
        )
        self.assertFalse(
            is_polluted_web_hit("https://36kr.com/p/999", "陈明远团队热电材料突破", person_names=("陈明远",))
        )

    def test_directory_listing_pages_filtered_while_article_pages_kept(self) -> None:
        from mca_harness.runtime.retrieval_relevance import is_directory_listing_url

        self.assertTrue(is_directory_listing_url("https://news.buaa.edu.cn/zhxw/869.htm"))
        self.assertTrue(is_directory_listing_url("https://sysc.buaa.edu.cn/xwgg/xwdt/3.htm"))
        self.assertTrue(is_directory_listing_url("https://igx.buaa.edu.cn/Equipment/ShowList?XPath=000"))
        self.assertFalse(is_directory_listing_url("https://sysc.buaa.edu.cn/info/1013/3856.htm"))
        self.assertFalse(is_directory_listing_url("https://xszx.buaa.edu.cn/info/1028/2337.htm"))

    def test_chainlit_progress_shows_active_analysis_and_fallback_summary(self) -> None:
        from mca_harness.chainlit_progress import ProgressLog
        from mca_harness.events import Event, EventType

        log = ProgressLog()
        log.on_event(Event(
            "", "batch", "", EventType.MODEL_CALL_STARTED,
            {"kind": "reading", "document_refs": ["D-12345678 热电材料新闻"]}, task_id="t1",
        ))
        active_stage, = log.changes(running=True)
        self.assertEqual(active_stage.title, "模型分析中")
        self.assertIn("正在执行模型回读", active_stage.content)
        self.assertIn("热电材料新闻", active_stage.content)

        log.on_event(Event(
            "", "batch", "", EventType.MODEL_CALL_FINISHED,
            {"kind": "planning", "actions": 2}, task_id="t2",
        ))
        done_stage, = log.changes(running=False)
        self.assertIn("模型规划完成，生成 2 项后续行动", done_stage.content)


if __name__ == "__main__":
    unittest.main()
