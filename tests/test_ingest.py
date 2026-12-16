"""Unit tests for mca_harness.ingest.

Fixed workbooks cover row-level decisions, including the legacy 100/20/4
configuration. Available local workbooks exercise invariants with current rules.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mca_harness import app
from mca_harness.config import Thresholds, load_config  # noqa: E402  (core layer, read-only)
from mca_harness.domain import Opportunity, Track  # noqa: E402
from mca_harness.errors import InputError  # noqa: E402
from mca_harness.ingest import (  # noqa: E402
    IngestResult,
    SamplingConfig,
    detect_track,
    ingest_text,
    ingest_workbook,
)
from mca_harness.store import Store  # noqa: E402

DATASET = ROOT / "dataset"
ROSTER = DATASET / "materials_talent_roster.xlsx"
ROSTER_UPDATED = DATASET / "materials_talent_roster_更新版.xlsx"
ACADEMIC_TEAM_LIST = DATASET / "中国材料科学院士团队列表.xlsx"
ENTERPRISE = DATASET / "材料领域主要企业名单.xlsx"

LEGACY_SAMPLING = SamplingConfig(threshold=100)


def _config_stub(batch: dict | None = None) -> object:
    thresholds_raw = {
        "version": "1.0.0",
        "batch": batch or {
            "large_batch_threshold": 100,
            "first_check": 20,
            "low_publicity_quota": 4,
            "sampling_seed": 20261125,
        },
        "tiers": {"priority_min": 70, "verify_min": 40},
        "report": {"empty_marker": "无／不适用", "min_quote_chars": 8},
    }

    class _StubConfig:
        thresholds = Thresholds(version="1.0.0", raw=thresholds_raw)
        versions = {"config": "1.0.0-test"}
        digest = "cfg-digest-ingest-tests"

    return _StubConfig()


def _run(run_id: str = "R-ING-0001"):
    from mca_harness.domain import Run
    return Run(
        run_id=run_id,
        cutoff_date="2026-11-25",
        tracks=("academic", "industry"),
        material_scope=("电池正极与固态电解质", "高分子与工程塑料"),
        roster_version="roster-ingest-tests",
        config_digest="cfg-digest-ingest-tests",
        created_at="2026-11-25T00:00:00",
    )


def _available(paths: tuple[Path, ...]) -> list[Path]:
    present = [path for path in paths if path.is_file()]
    if not present:
        raise unittest.SkipTest("未提供该类本地名单")
    return present


def _make_workbook(path: Path, sheets: list[tuple[str, list[list[object]]]]) -> Path:
    import openpyxl
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for title, rows in sheets:
        worksheet = workbook.create_sheet(title=title)
        for row in rows:
            worksheet.append(row)
    workbook.save(str(path))
    return path


def _entity_by_name(result: IngestResult, name: str):
    for entity in result.entities:
        if entity.canonical_name == name:
            return entity
    raise AssertionError(f"entity not found: {name}")


# --------------------------------------------------------------------------- #
# detect_track
# --------------------------------------------------------------------------- #
class DetectTrackTests(unittest.TestCase):
    def test_real_academic_rosters(self) -> None:
        for path in _available((ROSTER, ROSTER_UPDATED, ACADEMIC_TEAM_LIST)):
            self.assertEqual("academic", detect_track(path), msg=str(path))

    def test_real_enterprise_roster(self) -> None:
        for path in _available((ENTERPRISE,)):
            self.assertEqual("industry", detect_track(path))

    def test_missing_file_raises(self) -> None:
        with self.assertRaises(InputError):
            detect_track(DATASET / "不存在的名单.xlsx")

    def test_unsupported_suffix_raises(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mca_ingest_") as tmp:
            path = Path(tmp) / "names.pdf"
            path.write_text("dummy", encoding="utf-8")
            with self.assertRaises(InputError):
                detect_track(path)

    def test_mixed_workbook(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mca_ingest_") as tmp:
            path = _make_workbook(Path(tmp) / "mixed.xlsx", [
                ("企业名录", [["企业全称", "主材料方向", "证券代码"],
                             ["A股份有限公司", "电池", "600001"]]),
                ("院士名单", [["姓名", "单位", "研究方向"],
                             ["张三", "清华大学", "高分子材料"]]),
            ])
            self.assertEqual("mixed", detect_track(path))


# --------------------------------------------------------------------------- #
# Synthetic workbooks preserve the original edge cases without storing private rows.
# --------------------------------------------------------------------------- #
def _sample_file(cls: type[unittest.TestCase]) -> Path:
    directory = tempfile.TemporaryDirectory()
    cls.addClassCleanup(directory.cleanup)
    return Path(directory.name) / "sample.xlsx"


def _academic_sample(path: Path) -> Path:
    """Build four sheets with 49 duplicates, six affiliations and four ambiguous names."""
    header = [
        "姓名", "单位", "研究领域", "称号", "出生年", "入选年", "单位口径", "主来源", "补充来源",
    ]
    rows = [
        [f"样例学者{i}", "示例大学", f"方向{i}", "院士", 1970, 2025, "履历任职",
         "两院官方简介", "补充资料" if i >= 8 else ""]
        for i in range(382)
    ]
    rows[0][2] = "先进金属材料"
    extra = [[row[0], "示例研究院", row[2], "", 1970 if i <= 6 else ""]
             for i, row in enumerate(rows[1:11], 1)]
    return _make_workbook(path, [
        ("材料领域院士", [header, *rows[:100]]),
        ("大杰青", [header, *rows[100:200], *rows[:49]]),
        ("大长江", [header, *rows[200:300], *extra[:6]]),
        ("大千人", [header, *rows[300:], *extra[6:]]),
    ])


class AcademicIngestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.path = _academic_sample(_sample_file(cls))
        cls.config = _config_stub()
        cls.batch_run = _run("R-ING-ACADEMIC")
        cls.result = ingest_workbook(cls.path, run=cls.batch_run, config=cls.config,
                                     track="academic", sampling=LEGACY_SAMPLING)
        cls.receipt = cls.result.receipt

    def test_receipt_closure_and_counts(self) -> None:
        receipt = self.receipt
        self.assertEqual(441, receipt["raw_rows"])
        self.assertEqual(382, receipt["valid_entities"])
        self.assertEqual(59, receipt["duplicate_rows"])
        self.assertEqual(0, receipt["clarify_rows"])
        self.assertEqual(0, receipt["unsupported_rows"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(
            receipt["raw_rows"],
            receipt["valid_entities"] + receipt["duplicate_rows"]
            + receipt["clarify_rows"] + receipt["unsupported_rows"])
        self.assertIn("原始行 441", receipt["closure_equation"])
        json.dumps(receipt)  # receipt must be JSON serialisable for the ledger

    def test_receipt_fields_required_by_report_map(self) -> None:
        required = {
            "run_id", "cutoff_date", "cutoff_tz", "tracks", "material_scope",
            "roster_version", "config_digest", "device_table_version", "raw_rows",
            "valid_entities", "duplicate_rows", "clarify_rows", "unsupported_rows",
            "not_sampled_rows", "opportunity_splits", "sampling_note", "closure_ok",
        }
        self.assertTrue(required.issubset(set(self.receipt)), required - set(self.receipt))

    def test_per_sheet_counts_sum_to_totals(self) -> None:
        sheets = self.receipt["sheets"]
        self.assertEqual(4, len(sheets))
        self.assertEqual(self.receipt["raw_rows"], sum(item["raw_rows"] for item in sheets))
        self.assertEqual(self.receipt["valid_entities"], sum(item["valid"] for item in sheets))
        self.assertEqual(self.receipt["duplicate_rows"], sum(item["duplicates"] for item in sheets))
        self.assertEqual(self.receipt["clarify_rows"], sum(item["clarify"] for item in sheets))

    def test_entity_ids_and_academic_attrs(self) -> None:
        self.assertEqual(382, len(self.result.entities))
        first = self.result.entities[0]
        self.assertEqual("E-ACA-00001", first.entity_id)
        self.assertEqual("样例学者0", first.canonical_name)
        self.assertEqual("示例大学", first.primary_unit)
        self.assertEqual(Track.ACADEMIC, first.track)
        self.assertEqual("pending", first.identity_status)
        attrs = first.attrs
        self.assertEqual(1970, attrs["birth_year"])
        self.assertEqual(2025, attrs["selected_year"])
        self.assertEqual("先进金属材料", attrs["research_direction"])
        self.assertEqual("履历任职", attrs["unit_scope"])
        self.assertEqual("两院官方简介", attrs["primary_source"])
        self.assertIn("院士", first.title_label or "")
        self.assertEqual([entity.entity_id for entity in self.result.entities],
                         sorted(entity.entity_id for entity in self.result.entities))

    def test_merged_multi_affiliation_entity(self) -> None:
        entity = _entity_by_name(self.result, "样例学者1")
        self.assertEqual("示例大学", entity.primary_unit)
        self.assertEqual(["示例大学", "示例研究院"],
                         entity.attrs["affiliations"])
        merged_rows = [row for row in self.result.duplicate_rows
                       if "同名同出生年" in row["reason"]]
        self.assertEqual(6, len(merged_rows))
        self.assertIn("样例学者1", {row["name"] for row in merged_rows})

    def test_same_name_candidates_select_one_record_each(self) -> None:
        discarded = [row for row in self.result.duplicate_rows if row["reason"].startswith("同名候选")]
        self.assertEqual({row["name"] for row in discarded}, {f"样例学者{i}" for i in range(7, 11)})
        self.assertEqual(len(discarded), 4)
        for row in discarded:
            selected = [entity for entity in self.result.entities if entity.canonical_name == row["name"]]
            self.assertEqual([entity.raw_row_no for entity in selected], [row["duplicate_of_row_no"]])

    def test_sampling_counts_and_determinism(self) -> None:
        receipt = self.receipt
        self.assertEqual(20, receipt["sampled_entities"])
        self.assertEqual(20, len(self.result.opportunities))
        self.assertEqual(362, len(self.result.not_sampled))
        self.assertEqual(362, receipt["not_sampled_rows"])
        self.assertEqual(20, receipt["opportunity_splits"])
        self.assertEqual(1, receipt["sampling"]["applied"])
        self.assertEqual(100, receipt["sampling"]["threshold"])
        self.assertEqual(20261125, receipt["sampling"]["seed"])

        again = ingest_workbook(self.path, run=self.batch_run, config=self.config,
                                track="academic", sampling=LEGACY_SAMPLING)
        self.assertEqual(
            [(entity.entity_id, entity.canonical_name) for entity in self.result.entities],
            [(entity.entity_id, entity.canonical_name) for entity in again.entities])
        self.assertEqual([opp.opportunity_id for opp in self.result.opportunities],
                         [opp.opportunity_id for opp in again.opportunities])
        self.assertEqual(self.result.not_sampled, again.not_sampled)
        self.assertEqual(self.receipt, again.receipt)

    def test_low_publicity_quota(self) -> None:
        sampling = self.receipt["sampling"]
        self.assertGreaterEqual(sampling["low_publicity_available"], 4)
        self.assertGreaterEqual(sampling["low_publicity_sampled"], 4)
        self.assertIn("低公开度", self.receipt["sampling_note"])
        sampled_ids = {opp.entity_id for opp in self.result.opportunities}
        low_sampled = [entity for entity in self.result.entities
                       if entity.entity_id in sampled_ids and entity.attrs.get("low_publicity")]
        self.assertGreaterEqual(len(low_sampled), 4)

    def test_strata_cover_all_entities(self) -> None:
        strata = self.receipt["sampling"]["strata"]
        self.assertEqual(382, sum(item["total"] for item in strata))
        self.assertEqual(20, sum(item["sampled"] for item in strata))
        self.assertEqual(20, len([item for item in strata if item["sampled"] > 0]))
        expected_strata = {f"academic×{entity.material_direction or '未标注方向'}"
                           for entity in self.result.entities}
        self.assertEqual({item["stratum"] for item in strata}, expected_strata)
        self.assertTrue(all(item["uncovered_reason"] for item in strata
                            if item["sampled"] == 0))

    def test_opportunities_only_for_sampled_entities(self) -> None:
        sampled_ids = {opp.entity_id for opp in self.result.opportunities}
        self.assertEqual(20, len(sampled_ids))
        for opportunity in self.result.opportunities:
            entity = next(entity for entity in self.result.entities
                          if entity.entity_id == opportunity.entity_id)
            sequence = int(entity.entity_id.rsplit("-", 1)[1])
            self.assertEqual(f"O-ACA-{sequence:05d}-01", opportunity.opportunity_id)
            self.assertEqual("待定位", opportunity.experiment_stage)
            self.assertEqual("research_task", opportunity.opportunity_type)
            self.assertEqual("unknown", opportunity.window_status.value)
            self.assertEqual("queued", opportunity.research_status.value)
            self.assertEqual(entity.primary_unit, opportunity.execution_unit)
            self.assertIsNone(opportunity.buyer)
        for entity in self.result.entities:
            if entity.entity_id in sampled_ids:
                self.assertTrue(entity.attrs["sampled"])
            else:
                self.assertFalse(entity.attrs["sampled"])
                self.assertIn("not_sampled_reason", entity.attrs)

    def test_sampling_seed_changes_selection(self) -> None:
        other = ingest_workbook(self.path, run=self.batch_run, config=self.config, track="academic",
                                sampling=SamplingConfig(seed=7))
        self.assertNotEqual(self.result.not_sampled, other.not_sampled)
        self.assertEqual(20, len(other.opportunities))

    def test_sampling_disabled_researches_everyone(self) -> None:
        disabled = ingest_workbook(self.path, run=self.batch_run, config=self.config,
                                   track="academic",
                                   sampling=SamplingConfig(enabled=False))
        self.assertEqual(0, len(disabled.not_sampled))
        self.assertEqual(len(disabled.entities), len(disabled.opportunities))
        self.assertFalse(disabled.receipt["sampling"]["applied"])

    def test_threshold_not_exceeded_skips_sampling(self) -> None:
        big_threshold = SamplingConfig(threshold=10000)
        result = ingest_workbook(self.path, run=self.batch_run, config=self.config,
                                 track="academic", sampling=big_threshold)
        self.assertEqual([], result.not_sampled)
        self.assertEqual(len(result.entities), len(result.opportunities))

    def test_sampling_defaults_come_from_config_thresholds(self) -> None:
        config = _config_stub({
            "large_batch_threshold": 5,
            "first_check": 2,
            "low_publicity_quota": 1,
            "sampling_seed": 99,
        })
        result = ingest_workbook(self.path, run=self.batch_run, config=config, track="academic")
        sampling = result.receipt["sampling"]
        self.assertEqual(5, sampling["threshold"])
        self.assertEqual(2, sampling["first_check"])
        self.assertEqual(1, sampling["low_publicity_quota"])
        self.assertEqual(99, sampling["seed"])
        self.assertTrue(sampling["applied"])
        self.assertEqual(2, len(result.opportunities))

    def test_receipt_persists_in_ledger(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mca_ingest_store_") as tmp:
            store = Store(Path(tmp) / "ledger.sqlite").connect()
            try:
                store.save_receipt(self.batch_run.run_id, self.receipt)
                loaded = store.get_receipt(self.batch_run.run_id)
                self.assertEqual(self.receipt["raw_rows"], loaded["raw_rows"])
                self.assertEqual(self.receipt["closure_ok"], loaded["closure_ok"])
                store.add_entities(self.result.entities)
                self.assertEqual(len(self.result.entities),
                                 store.counts(self.batch_run.run_id)["entities"])
                for opportunity in self.result.opportunities:
                    store.add_opportunity(opportunity)
                self.assertEqual(len(self.result.opportunities),
                                 store.counts(self.batch_run.run_id)["opportunities"])
            finally:
                store.close()


class UpdatedRosterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        rows = [["姓名", "单位", "研究方向", "核验状态"]]
        rows.extend([f"样例学者{i}", "示例大学", "陶瓷", "已核实"] for i in range(101))
        rows.extend([
            ["样例学者0", "其他大学", "陶瓷", "待复核"],
            ["待核样例", "示例大学", "陶瓷", "待复核"],
            ["争议样例", "示例大学", "陶瓷", "存疑"],
        ])
        path = _make_workbook(_sample_file(cls), [("更新名单", rows)])
        cls.config = _config_stub()
        cls.batch_run = _run("R-ING-UPDATED")
        cls.result = ingest_workbook(path, run=cls.batch_run, config=cls.config,
                                     track="academic", sampling=LEGACY_SAMPLING)

    def test_closure_and_counts(self) -> None:
        receipt = self.result.receipt
        self.assertEqual(0, receipt["unsupported_rows"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(20, receipt["sampled_entities"])
        self.assertEqual(len(self.result.entities) - 20, receipt["not_sampled_rows"])
        self.assertEqual(len(self.result.duplicate_rows), receipt["duplicate_rows"])
        candidates = [row for row in self.result.duplicate_rows if row["reason"].startswith("同名候选")]
        self.assertTrue(candidates)
        selected = {(entity.attrs["raw_sheet"], entity.raw_row_no) for entity in self.result.entities}
        self.assertTrue(all((row["duplicate_of_sheet"], row["duplicate_of_row_no"]) in selected
                            for row in candidates))
        self.assertTrue(all("同名不同单位" not in row["reason"] for row in self.result.clarify_rows))

    def test_verification_status_and_disputed_row(self) -> None:
        verified_entities = [entity for entity in self.result.entities
                             if entity.identity_status == "verified"]
        self.assertGreater(len(verified_entities), 100)
        disputed = [row for row in self.result.clarify_rows if "存疑" in row["reason"]]
        self.assertEqual(["争议样例"], [row["name"] for row in disputed])
        statuses = {entity.attrs.get("verification_status") for entity in self.result.entities}
        self.assertIn("已核实", statuses)
        self.assertIn("待复核", statuses)

    def test_entity_sequence_stable(self) -> None:
        self.assertEqual("E-ACA-00001", self.result.entities[0].entity_id)
        self.assertEqual(
            [f"E-ACA-{index:05d}" for index in range(1, len(self.result.entities) + 1)],
            [entity.entity_id for entity in self.result.entities])


# --------------------------------------------------------------------------- #
# enterprise roster under the legacy sampling configuration
# --------------------------------------------------------------------------- #
class IndustryIngestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        directions = ["半导体与电子材料", "光伏硅材料", *[f"方向{i}" for i in range(10)]]
        rows = [
            ["企业全称", "主材料方向", "细分方向", "企业所在地", "证券代码",
             "2025合并营收（亿元）", "规模口径", "年报或规模依据"],
            ["样例企业甲", "高分子与工程塑料", "聚合物", "示例市", "600001",
             "12.35", "上市企业 ≥10亿元", "2025年报摘要"],
        ]
        rows.extend([f"样例企业{i}", directions[i % 12], "", "", "", None if i < 8 else 12,
                     "", "规模依据"] for i in range(138))
        cls.path = _make_workbook(_sample_file(cls), [("企业名录", rows)])
        cls.config = _config_stub()
        cls.batch_run = _run("R-ING-INDUSTRY")
        cls.result = ingest_workbook(cls.path, run=cls.batch_run, config=cls.config,
                                     track="industry", sampling=LEGACY_SAMPLING)
        cls.receipt = cls.result.receipt

    def test_closure_and_sampling(self) -> None:
        receipt = self.receipt
        self.assertEqual(139, receipt["raw_rows"])
        self.assertEqual(139, receipt["valid_entities"])
        self.assertEqual(0, receipt["duplicate_rows"])
        self.assertEqual(0, receipt["clarify_rows"])
        self.assertEqual(0, receipt["unsupported_rows"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(20, receipt["sampled_entities"])
        self.assertEqual(119, receipt["not_sampled_rows"])
        self.assertEqual(20, len(self.result.opportunities))
        self.assertEqual("group", receipt["revenue_scope"])

    def test_enterprise_attrs_support_qualification(self) -> None:
        entity = _entity_by_name(self.result, "样例企业甲")
        attrs = entity.attrs
        self.assertEqual(Track.INDUSTRY, entity.track)
        self.assertEqual("E-IND-00001", self.result.entities[0].entity_id)
        self.assertEqual("高分子与工程塑料", attrs["main_direction"])
        self.assertEqual("聚合物", attrs["sub_direction"])
        self.assertEqual("示例市", attrs["location"])
        self.assertEqual("600001", attrs["stock_code"])
        self.assertAlmostEqual(12.35, attrs["revenue_cny_100m"])
        self.assertEqual("CNY", attrs["revenue_currency"])
        self.assertEqual("2025", attrs["fiscal_year"])
        self.assertEqual("group", attrs["revenue_scope"])
        self.assertEqual("上市企业 ≥10亿元", attrs["scale_basis"])
        self.assertIn("2025年报摘要", attrs["revenue_basis"])
        self.assertEqual("verified", entity.identity_status)

    def test_disclosed_revenue_missing_is_low_publicity(self) -> None:
        entity = _entity_by_name(self.result, "样例企业0")
        self.assertIsNone(entity.attrs["revenue_cny_100m"])
        self.assertTrue(entity.attrs["low_publicity"])
        self.assertEqual("pending", entity.identity_status)
        self.assertTrue(entity.attrs["revenue_basis"])
        receipt = self.receipt
        self.assertEqual(8, receipt["sampling"]["low_publicity_available"])
        self.assertGreaterEqual(receipt["sampling"]["low_publicity_sampled"], 4)

    def test_strata_are_material_directions(self) -> None:
        strata = self.receipt["sampling"]["strata"]
        self.assertEqual(13, len(strata))
        self.assertEqual(139, sum(item["total"] for item in strata))
        self.assertEqual(20, sum(item["sampled"] for item in strata))
        directions = {item["stratum"].split("×", 1)[1] for item in strata}
        self.assertIn("半导体与电子材料", directions)
        self.assertIn("光伏硅材料", directions)

    def test_industry_opportunity_fields(self) -> None:
        first = self.result.opportunities[0]
        self.assertTrue(first.opportunity_id.startswith("O-IND-"))
        entity = next(entity for entity in self.result.entities
                      if entity.entity_id == first.entity_id)
        self.assertEqual(entity.primary_unit, first.execution_unit)
        sequence = int(first.entity_id.rsplit("-", 1)[1])
        self.assertEqual(f"O-IND-{sequence:05d}-01", first.opportunity_id)
        self.assertEqual(entity.canonical_name, first.buyer)

    def test_wrong_track_raises(self) -> None:
        with self.assertRaises(InputError):
            ingest_workbook(self.path, run=self.batch_run, config=self.config, track="academic")


class TeamListIngestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        rows = [["姓名", "单位", "研究方向"]]
        rows.extend([f"样例成员{i}", "示例研究院", "航空材料（钛合金）"] for i in range(65))
        path = _make_workbook(_sample_file(cls), [("团队列表", rows)])
        cls.config = _config_stub()
        cls.batch_run = _run("R-ING-TEAMLIST")
        cls.result = ingest_workbook(path, run=cls.batch_run, config=cls.config,
                                     track="academic", sampling=LEGACY_SAMPLING)

    def test_single_table_is_accepted_and_fully_researched(self) -> None:
        receipt = self.result.receipt
        self.assertEqual(65, receipt["raw_rows"])
        self.assertEqual(65, receipt["valid_entities"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(65, len(self.result.opportunities))
        self.assertEqual([], self.result.not_sampled)
        self.assertEqual(65, receipt["sampling"]["low_publicity_available"])

    def test_minimal_columns_are_kept(self) -> None:
        entity = _entity_by_name(self.result, "样例成员0")
        self.assertEqual("示例研究院", entity.primary_unit)
        self.assertEqual("航空材料（钛合金）", entity.material_direction)
        self.assertTrue(entity.attrs["low_publicity"])
        self.assertEqual("E-ACA-00001", self.result.entities[0].entity_id)


# --------------------------------------------------------------------------- #
# synthetic workbooks: clarify / unsupported / duplication / mixed / sampling
# --------------------------------------------------------------------------- #
class SyntheticWorkbookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="mca_ingest_syn_")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.config = _config_stub()
        self.batch_run = _run("R-ING-SYNTHETIC")

    def test_ranked_candidates_merges_and_roster_closure(self) -> None:
        path = _make_workbook(self.dir / "academic_edge.xlsx", [
            ("材料领域院士", [
                ["材料领域院士"],
                ["姓名", "单位", "出生年", "研究领域", "主来源", "补充来源", "官方主页"],
                ["张三", "清华大学", "1970", "高分子", "官网", "校友录"],
                ["张三", "清华大学", "1970", "高分子", "官网", "校友录"],
                ["李四", "北京大学", "", "金属", "", ""],
                ["李四", "复旦大学", "", "复合材料", "", "", "https://example.edu.cn/li"],
                ["李四", "北京大学", "", "金属", "高校官网", "", "https://sample.edu.cn/li"],
                ["王五", "浙江大学", "1975", "陶瓷", "官网", "名录"],
                ["王五", "上海交通大学", "1975", "陶瓷", "官网", "名录"],
                ["赵六", "南京大学", "1960", "电池", "官网", ""],
                ["钱同", "甲大学", "1965", "金属", "", ""],
                ["钱同", "乙大学", "1972", "陶瓷", "", ""],
            ]),
            ("供应商合作客户名单", [
                ["供应商名单"],
                ["名称", "备注"],
                ["某设备公司", "供应商"],
            ]),
            ("口径说明", [["工作表"], ["材料领域院士"]]),
        ])
        result = ingest_workbook(path, run=self.batch_run, config=self.config, track="academic",
                                 sampling=SamplingConfig(threshold=10000))
        receipt = result.receipt
        self.assertEqual(11, receipt["raw_rows"])
        self.assertEqual(6, receipt["valid_entities"])
        self.assertEqual(4, receipt["duplicate_rows"])
        self.assertEqual(0, receipt["clarify_rows"])
        self.assertEqual(1, receipt["unsupported_rows"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual(1, len(result.unsupported_rows))
        selected = _entity_by_name(result, "李四")
        self.assertEqual(selected.primary_unit, "北京大学")
        self.assertEqual(selected.attrs["profile_url"], "https://sample.edu.cn/li")
        discarded = [row for row in result.duplicate_rows if row["name"] == "李四"]
        self.assertEqual(len(discarded), 2)
        self.assertEqual({row["duplicate_of_row_no"] for row in discarded}, {selected.raw_row_no})
        self.assertEqual({entity.primary_unit for entity in result.entities if entity.canonical_name == "钱同"},
                         {"甲大学", "乙大学"})
        merged = _entity_by_name(result, "王五")
        self.assertEqual(["浙江大学", "上海交通大学"], merged.attrs["affiliations"])
        self.assertEqual(6, len(result.opportunities))

    def test_industry_synthetic_attrs_and_duplicate(self) -> None:
        path = _make_workbook(self.dir / "industry_edge.xlsx", [
            ("企业名录", [
                ["企业名单"],
                ["企业全称", "主材料方向", "细分方向", "企业所在地", "证券代码",
                 "2025合并营收（亿元）", "规模口径", "年报或规模依据"],
                ["A股份有限公司", "电池正极与前驱体", "三元正极", "北京市", "600001",
                 "10.5", "上市企业 ≥10亿元", "2025年报"],
                ["B有限公司", "电池负极材料", "石墨", "上海市", "", "", "产线或项目规模", "项目披露"],
                ["B有限公司", "电池负极材料", "石墨", "上海市", "", "", "产线或项目规模", "项目披露"],
                ["", "光伏硅材料", "", "", "", "", "", ""],
            ]),
        ])
        result = ingest_workbook(path, run=self.batch_run, config=self.config, track="industry",
                                 sampling=SamplingConfig(threshold=10000))
        receipt = result.receipt
        self.assertEqual(4, receipt["raw_rows"])
        self.assertEqual(2, receipt["valid_entities"])
        self.assertEqual(1, receipt["duplicate_rows"])
        self.assertEqual(1, receipt["clarify_rows"])
        self.assertTrue(receipt["closure_ok"])
        entity = _entity_by_name(result, "A股份有限公司")
        self.assertAlmostEqual(10.5, entity.attrs["revenue_cny_100m"])
        self.assertEqual("group", entity.attrs["revenue_scope"])
        self.assertEqual("2025", entity.attrs["fiscal_year"])
        low = _entity_by_name(result, "B有限公司")
        self.assertIsNone(low.attrs["revenue_cny_100m"])
        self.assertTrue(low.attrs["low_publicity"])
        self.assertEqual("O-IND-00001-01", result.opportunities[0].opportunity_id)

    def test_low_publicity_quota_is_enforced(self) -> None:
        rows = [["姓名", "单位", "研究领域", "主来源", "补充来源"]]
        directions = ["高分子", "金属", "陶瓷"]
        low_count = 0
        for index in range(30):
            if index % 5 == 0:
                primary, supplementary = "", ""
                low_count += 1
            else:
                primary, supplementary = "官网", "名录"
            rows.append([f"学者{index:02d}", f"大学{index % 7}", directions[index % 3],
                         primary, supplementary])
        path = _make_workbook(self.dir / "large.xlsx", [("材料领域院士", rows)])
        sampling = SamplingConfig(threshold=10, first_check=6, low_publicity_quota=2, seed=42)
        result = ingest_workbook(path, run=self.batch_run, config=self.config, track="academic",
                                 sampling=sampling)
        receipt = result.receipt
        self.assertEqual(30, receipt["raw_rows"])
        self.assertEqual(6, receipt["sampled_entities"])
        self.assertEqual(24, receipt["not_sampled_rows"])
        self.assertEqual(low_count, receipt["sampling"]["low_publicity_available"])
        self.assertGreaterEqual(receipt["sampling"]["low_publicity_sampled"], 2)
        again = ingest_workbook(path, run=self.batch_run, config=self.config, track="academic",
                                sampling=sampling)
        self.assertEqual(receipt, again.receipt)
        self.assertEqual([opp.opportunity_id for opp in result.opportunities],
                         [opp.opportunity_id for opp in again.opportunities])

    def test_mixed_workbook_ingest_per_track_ignores_other(self) -> None:
        path = _make_workbook(self.dir / "mixed.xlsx", [
            ("企业名录", [["企业全称", "主材料方向", "证券代码"],
                         ["A股份有限公司", "电池", "600001"]]),
            ("院士名单", [["姓名", "单位", "研究方向"],
                         ["张三", "清华大学", "高分子材料"]]),
        ])
        industry = ingest_workbook(path, run=self.batch_run, config=self.config,
                                   track="industry", sampling=SamplingConfig())
        self.assertEqual(1, industry.receipt["valid_entities"])
        self.assertIn("院士名单", industry.receipt["ignored_sheets"])
        academic = ingest_workbook(path, run=self.batch_run, config=self.config,
                                   track="academic", sampling=SamplingConfig())
        self.assertEqual(1, academic.receipt["valid_entities"])
        self.assertIn("企业名录", academic.receipt["ignored_sheets"])

    def test_unrecognised_workbook_raises(self) -> None:
        path = _make_workbook(self.dir / "notes.xlsx", [
            ("口径说明", [["工作表", "记录数"], ["材料领域院士", "140"]])])
        with self.assertRaises(InputError):
            ingest_workbook(path, run=self.batch_run, config=self.config, track="academic")

    def test_unsupported_only_workbook_is_reported_not_researched(self) -> None:
        path = _make_workbook(self.dir / "suppliers.xlsx", [
            ("供应商合作客户名单", [["名称", "备注"], ["某供应商", "供应商"]])])
        result = ingest_workbook(path, run=self.batch_run, config=self.config, track="academic")
        self.assertEqual(1, result.receipt["raw_rows"])
        self.assertEqual(1, result.receipt["unsupported_rows"])
        self.assertTrue(result.receipt["closure_ok"])
        self.assertEqual([], result.entities)
        self.assertEqual([], result.opportunities)

    def test_non_workbook_suffix_raises(self) -> None:
        path = self.dir / "names.txt"
        path.write_text("张三 清华大学 高分子\n", encoding="utf-8")
        with self.assertRaises(InputError):
            ingest_workbook(path, run=self.batch_run, config=self.config, track="academic")


# --------------------------------------------------------------------------- #
# pasted text / CSV
# --------------------------------------------------------------------------- #
class TextIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = _config_stub()
        self.batch_run = _run("R-ING-TEXT")

    def test_tsv_header(self) -> None:
        text = "姓名\t单位\t研究领域\n张三\t清华大学\t高分子\n李四\t北京大学\t金属\n"
        result = ingest_text(text, run=self.batch_run, config=self.config, track="academic",
                             sampling=SamplingConfig())
        receipt = result.receipt
        self.assertEqual(2, receipt["raw_rows"])
        self.assertEqual(2, receipt["valid_entities"])
        self.assertTrue(receipt["closure_ok"])
        self.assertEqual("text", receipt["input_kind"])
        self.assertEqual(["O-ACA-00001-01", "O-ACA-00002-01"],
                         [opp.opportunity_id for opp in result.opportunities])
        self.assertEqual("清华大学", result.entities[0].primary_unit)

    def test_explicit_required_modules_are_validated_and_frozen_per_opportunity(self) -> None:
        config = load_config(ROOT / "config")
        required = [
            {"name": "物相", "device_version": config.device_table.version, "device_row": 25},
            {"name": "比表面积", "device_version": config.device_table.version, "device_row": 26},
        ]
        bad_version = [{**required[0], "device_version": "旧版"}]
        bad_row = [{**required[0], "device_row": 9999}]
        text = "姓名\t单位\t一期必需模块\n" + "\n".join((
            f"张三\t清华大学\t{json.dumps(required, ensure_ascii=False)}",
            f"李四\t北京大学\t{json.dumps(bad_version, ensure_ascii=False)}",
            f"余五\t清华大学\t{json.dumps(bad_row, ensure_ascii=False)}",
            "吴六\t浙江大学\t",
        ))
        result = ingest_text(text, run=self.batch_run, config=config, track="academic")
        self.assertTrue(result.receipt["closure_ok"])
        self.assertEqual(result.receipt["clarify_rows"], 2)
        planned, unplanned = result.opportunities
        self.assertEqual(planned.to_dict()["required_modules"], required)
        self.assertEqual(Opportunity.from_dict(planned.to_dict()), planned)
        self.assertNotIn("required_modules", unplanned.to_dict())
        self.assertEqual(Opportunity.from_dict(unplanned.to_dict()).required_modules, ())

    def test_headerless_academic_lines(self) -> None:
        text = "张三 清华大学 高分子\n李四 北京大学 金属\n"
        result = ingest_text(text, run=self.batch_run, config=self.config, track="academic",
                             sampling=SamplingConfig())
        self.assertEqual(2, result.receipt["valid_entities"])
        self.assertEqual(("张三", "清华大学", "高分子"),
                         (result.entities[0].canonical_name, result.entities[0].primary_unit,
                          result.entities[0].material_direction))

    def test_headerless_enterprise_names(self) -> None:
        text = "TCL中环新能源科技股份有限公司\n万华化学集团股份有限公司\n"
        result = ingest_text(text, run=self.batch_run, config=self.config, track="industry",
                             sampling=SamplingConfig())
        self.assertEqual(2, result.receipt["valid_entities"])
        self.assertEqual(["TCL中环新能源科技股份有限公司", "万华化学集团股份有限公司"],
                         [entity.canonical_name for entity in result.entities])
        self.assertEqual(["O-IND-00001-01", "O-IND-00002-01"],
                         [opp.opportunity_id for opp in result.opportunities])

    def test_csv_enterprise_header_with_revenue(self) -> None:
        text = ("企业全称,主材料方向,证券代码,2025合并营收（亿元）,规模口径,年报或规模依据\n"
                "A股份有限公司,电池正极与前驱体,600001,10.5,上市企业 ≥10亿元,2025年报\n")
        result = ingest_text(text, run=self.batch_run, config=self.config, track="industry",
                             sampling=SamplingConfig())
        self.assertEqual(1, result.receipt["valid_entities"])
        entity = result.entities[0]
        self.assertAlmostEqual(10.5, entity.attrs["revenue_cny_100m"])
        self.assertEqual("600001", entity.attrs["stock_code"])
        self.assertEqual("group", entity.attrs["revenue_scope"])

    def test_name_only_header_list(self) -> None:
        text = "姓名\n张三\n李四\n"
        result = ingest_text(text, run=self.batch_run, config=self.config, track="academic",
                             sampling=SamplingConfig())
        self.assertEqual(2, result.receipt["raw_rows"])
        self.assertEqual(2, result.receipt["valid_entities"])
        self.assertTrue(result.receipt["closure_ok"])
        self.assertEqual(["张三", "李四"],
                         [entity.canonical_name for entity in result.entities])
        self.assertEqual(2, len(result.opportunities))

    def test_text_candidates_with_equal_fields_use_input_order(self) -> None:
        text = "姓名,单位,研究领域\n张三,清华大学,高分子\n张三,复旦大学,复合材料\n"
        result = ingest_text(text, run=self.batch_run, config=self.config, track="academic",
                             sampling=SamplingConfig())
        self.assertEqual(2, result.receipt["raw_rows"])
        self.assertEqual(1, result.receipt["valid_entities"])
        self.assertEqual(0, result.receipt["clarify_rows"])
        self.assertEqual(1, result.receipt["duplicate_rows"])
        self.assertTrue(result.receipt["closure_ok"])
        opportunity, = result.opportunities
        self.assertEqual(opportunity.execution_unit, "清华大学")

    def test_empty_text_raises(self) -> None:
        with self.assertRaises(InputError):
            ingest_text("   \n\n", run=self.batch_run, config=self.config, track="academic")

    def test_invalid_track_raises(self) -> None:
        with self.assertRaises(InputError):
            ingest_text("姓名\n张三\n", run=self.batch_run, config=self.config, track="mixed")


# --------------------------------------------------------------------------- #
# Real workbooks may change independently of the software.
# --------------------------------------------------------------------------- #
class RealDatasetSummaryTests(unittest.TestCase):
    def test_real_receipts_close_with_current_rules(self) -> None:
        rules = load_config(ROOT / "config").thresholds
        paths = _available((ROSTER, ROSTER_UPDATED, ACADEMIC_TEAM_LIST, ENTERPRISE))
        for path in paths:
            with self.subTest(input_file=path.name), tempfile.TemporaryDirectory() as tmp:
                batch = app.create_run(inputs=[path], out_dir=tmp, cutoff="2026-11-25")
                receipt = batch["receipt"]
                plan = receipt["sampling"]
                valid = receipt["valid_entities"]
                self.assertGreater(valid, 0)
                self.assertTrue(receipt["closure_ok"])
                self.assertEqual(
                    receipt["raw_rows"], valid + receipt["duplicate_rows"]
                    + receipt["clarify_rows"] + receipt["unsupported_rows"],
                )
                sampled = valid if valid <= rules.large_batch_threshold else rules.first_check
                self.assertEqual(receipt["sampled_entities"], sampled)
                self.assertEqual(receipt["not_sampled_rows"], valid - sampled)
                with Store(Path(batch["run_dir"]) / "ledger.sqlite", read_only=True) as ledger:
                    entities = ledger.list_entities(batch["run_id"])
                    opportunities = ledger.list_opportunities(batch["run_id"])
                    self.assertEqual(ledger.get_receipt(batch["run_id"]), receipt)
                by_id = {e.entity_id: e for e in entities}
                selected = {o.entity_id for o in opportunities}
                low = {e.entity_id for e in entities if e.attrs["low_publicity"]}
                self.assertEqual(len(by_id), valid)
                self.assertEqual(len(opportunities), sampled)
                self.assertEqual(len(selected), sampled)
                self.assertCountEqual(receipt["not_sampled"], by_id.keys() - selected)
                self.assertEqual(plan["low_publicity_available"], len(low))
                self.assertEqual(plan["low_publicity_sampled"], len(low & selected))
                self.assertGreaterEqual(
                    len(low & selected), min(sampled, rules.low_publicity_quota, len(low)),
                )
                if plan["applied"]:
                    self.assertEqual(sum(row["total"] for row in plan["strata"]), valid)
                    self.assertEqual(sum(row["sampled"] for row in plan["strata"]), sampled)


if __name__ == "__main__":
    unittest.main(verbosity=2)
