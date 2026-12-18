"""Fixed, synthetic selectors. Expected URLs label leads, never verified facts."""

from dataclasses import replace
from types import SimpleNamespace

from mca_harness.config import Thresholds
from mca_harness.domain import (
    DocType,
    Entity,
    ObservationItem,
    Opportunity,
    QueryTask,
    ToolObservation,
    Track,
)
from mca_harness.runtime.read_ranking import (
    ReadPreference,
    read_preference,
    reorder_read_candidates,
)
from mca_harness.runtime.runner import ResearchRunner
from tests.test_acceptance import NOW, AcceptanceBase


def _item(key: str, title: str, **ids: str) -> ObservationItem:
    return ObservationItem(
        key,
        title,
        url=f"https://baishi.edu.cn/records/{key}.htm",
        source_id="S29",
        publish_date="2026-09-01",
        identifiers=ids,
    )


class GapReadTests(AcceptanceBase):
    def _select(
        self,
        card: str,
        track: Track,
        items: tuple[ObservationItem, ...],
        mode: str | None,
        **params: object,
    ) -> str:
        entity, opp = self.add_entity(
            name="林秋实" if track == Track.ACADEMIC else "砾星材料",
            unit="白石大学" if track == Track.ACADEMIC else "砾星东基地",
            track=track,
        )
        key = f"{card}-{mode}-{opp.opportunity_id}"
        search = QueryTask(
            key,
            self.run.run_id,
            opp.opportunity_id,
            card,
            self.config.cards[card].target_gap,
            "search_records",
            params=params,
            idempotency_key=key,
        )
        self.ledger.add_task(search)
        obs = ToolObservation(
            f"obs-{key}", self.run.run_id, opp.opportunity_id, key, search.tool, items=items
        )
        options = {"read_ranking": mode} if mode else {}
        runner = ResearchRunner(config=self.config, store=self.ledger, registry=object(), **options)
        runner.reads_per_observation = runner.reads_per_round = 1
        reads = runner._auto_read_tasks(
            [SimpleNamespace(observation=obs, documents=())], self.run, opp, entity, now=NOW
        )
        self.assertEqual(len(reads), 1)
        self.assertEqual(reads[0].params["search_task_id"], key)
        self.assertFalse(self.ledger.list_claims(opp.opportunity_id, self.run.run_id))
        return reads[0].params["url"]

    def test_fixed_pairs_at_one_slot_per_round(self) -> None:
        pairs = (
            ("Q05", Track.ACADEMIC, "项目经费申报指南", "正式立项名单 负责人及核定经费"),
            ("Q14", Track.INDUSTRY, "采购意向公开", "实验室招标公告 投标截止2026年12月1日"),
            ("Q24", Track.ACADEMIC, "仪器宣传册 数据导出", "接口手册 只读权限与本地部署"),
            ("Q27", Track.INDUSTRY, "实验室发展规划", "实验室改造方案与立项批复"),
            ("Q28", Track.ACADEMIC, "样品预约须知", "样品上机记录和排队时间"),
            ("Q29", Track.INDUSTRY, "在用设备产品介绍", "在用软件版本与现场权限联调记录"),
        )
        for card, track, decoy, target in pairs:
            with self.subTest(card=card):
                prefix = "白石大学林秋实" if track == Track.ACADEMIC else "砾星东基地"
                items = (_item(card + "-1", prefix + decoy), _item(card + "-2", prefix + target))
                self.assertEqual(self._select(card, track, items, "baseline"), items[0].url)
                self.assertEqual(self._select(card, track, items, None), items[1].url)
                self.assertEqual(self._select(card, track, items, "rules"), items[1].url)

    def test_dedicated_and_uninformative_reads_keep_order(self) -> None:
        items = (_item("a", "通知"), _item("b", "砾星东基地样品运行台账"))
        for params in (
            {"evidence_followup": True},
            {"academic_discovery": True},
            {"filters": {"origin_document_id": "D"}},
        ):
            self.assertEqual(
                self._select("Q28", Track.INDUSTRY, items, "rules", **params), items[0].url
            )
        empty = (items[0], _item("z", "公告"))
        self.assertEqual(self._select("Q28", Track.INDUSTRY, empty, "rules"), empty[0].url)

    def test_candidate_permutation_preserves_reserved_slots_and_old_payload(self) -> None:
        entity, opp = self.add_entity(track=Track.INDUSTRY, name="砾星材料", unit="砾星东基地")
        query = QueryTask(
            "q", self.run.run_id, opp.opportunity_id, "Q28", "上机记录", "search_records"
        )
        old = ObservationItem.from_dict({"item_id": "a", "title": "通知", "url": "old"})
        doi = replace(_item("doi", "论文", doi="10.1000/1"), source_id="S39")
        fixed = _item("site", "目录")
        target = _item("b", "砾星东基地上机记录")
        ordered = [
            (-2, False, 0, fixed, "html"),
            (-1, False, 0, old, "html"),
            (-1, False, 0, doi, "paper"),
            (0, False, 1, old, "html"),
            (0, False, 0, target, "html"),
        ]
        result, audit = reorder_read_candidates(
            ordered, {0: query}, entity=entity, opportunity=opp, cutoff=self.run.cutoff_date
        )
        self.assertEqual(result, [ordered[i] for i in (0, 4, 2, 3, 1)])
        self.assertEqual(len(audit), 2)
        self.assertEqual(audit[0, "S29", target.url].audit()["gap_signal"], "requested_field")
        self.assertNotIn("gap_signal", audit[0, "", old.url].audit())

    def _assess(
        self,
        item: ObservationItem,
        card: str = "Q14",
        *,
        pair: tuple[Entity, Opportunity] | None = None,
        gap: str = "",
        filters: dict[str, str] | None = None,
        thresholds: Thresholds | None = None,
    ) -> ReadPreference:
        entity, opp = pair or self.add_entity(
            track=Track.INDUSTRY, name="砾星材料", unit="砾星东基地"
        )
        task = QueryTask(
            "q",
            self.run.run_id,
            opp.opportunity_id,
            card,
            gap,
            "search_records",
            params={"filters": filters or {}},
        )
        return read_preference(
            item,
            "html",
            task=task,
            entity=entity,
            opportunity=opp,
            cutoff=self.run.cutoff_date,
            thresholds=thresholds or self.config.thresholds,
        )

    def test_project_and_lot_conflicts_override_positive_mentions(self) -> None:
        entity, opp = self.add_entity(
            track=Track.INDUSTRY, name="砾星材料", unit="砾星东基地", project_ref="LX-2026-001"
        )
        pair = entity, replace(opp, site="砾星东基地", buyer="砾星材料", lot_ref="02")
        good = _item(
            "a", "砾星东基地招标公告", buyer="砾星材料", project_ref=opp.project_ref, lot_ref="02"
        )
        exact = self._assess(good, pair=pair)
        self.assertEqual(exact.reference_match, "same_project")
        for changes in (
            {"project_ref": "LX-2026-0019"},
            {"lot_ref": "03"},
            {"site": "砾星西基地"},
            {"execution_unit": "砾星西基地"},
            {"buyer": "异地材料"},
            {"package_no": "03"},
        ):
            wrong = replace(good, identifiers=good.identifiers | changes)
            self.assertGreater(self._assess(wrong, pair=pair).adjustment, 0)
        for weak in (
            replace(good, identifiers={}),
            replace(good, title="砾星材料招标公告"),
            replace(good, identifiers={"project_ref": opp.project_ref}),
        ):
            self.assertGreater(self._assess(weak, pair=pair).adjustment, exact.adjustment)
        update = replace(good, title="砾星东基地采购终止公告", snippet="投标截止2026-09-20")
        self.assertLess(self._assess(update, pair=pair).adjustment, exact.adjustment)

    def test_grant_identity_and_query_echo_are_distinct(self) -> None:
        entity, opp = self.add_entity(name="林秋实", unit="白石大学")
        pair = replace(entity, group_name="林秋实课题组"), opp

        def assess(item: ObservationItem) -> ReadPreference:
            return self._assess(
                item, "Q05", pair=pair, filters={"verified_grant_reference": "12345678"}
            )

        same = _item("a", "白石大学林秋实立项名单 批准号12345678")
        self.assertEqual(assess(same).reference_match, "same_project")
        echo = _item("b", "白石大学林秋实立项名单", grant_reference="12345678")
        echo.identifiers["grant_reference_in_snippet"] = False
        self.assertEqual(assess(echo).reference_match, "unspecified")
        self.assertGreater(assess(echo).adjustment, assess(same).adjustment)
        for wrong in (
            replace(same, title=same.title + "9"),
            replace(same, identifiers={"matched_institution": "青石大学"}),
            replace(same, identifiers={"group_name": "另一课题组"}),
        ):
            self.assertGreater(assess(wrong).adjustment, 0)
        self.assertEqual(assess(_item("c", "白石大学立项名单")).adjustment, 0)

    def test_time_windows_deadlines_and_indirect_sources(self) -> None:
        good = _item("a", "砾星东基地采购公告 投标截止2026-11-26")
        expired = replace(good, title="砾星东基地采购公告 投标截止日期：2026年11月24日")
        self.assertEqual(self._assess(expired).date_status, "expired")
        self.assertEqual(self._assess(good).date_status, "future_deadline")
        undetermined = replace(good, title="砾星东基地采购公告")
        self.assertLess(self._assess(good).adjustment, self._assess(undetermined).adjustment)
        conflict = replace(good, identifiers={"deadline": "2026-11-24"})
        self.assertEqual(self._assess(conflict).date_status, "dated")
        old = replace(good, publish_date="2022-11-25")
        self.assertEqual(self._assess(old).date_status, "future_deadline")
        self.assertEqual(self._assess(old, "Q24").date_status, "outside_window")
        short = Thresholds("test", {"time_windows": {"project_months": 1}})
        self.assertEqual(self._assess(good, thresholds=short).date_status, "outside_window")
        for weak in (
            expired,
            replace(good, publish_date="2026-12-01"),
            replace(good, title="转载 " + good.title),
            replace(good, identifiers={"read_access": "domain_restricted"}),
        ):
            self.assertGreater(self._assess(weak).adjustment, 0)
        manual = _item("b", "砾星东基地接口手册 软件版本与只读权限")
        manual = replace(manual, doc_type=DocType.PRODUCT_MANUAL)
        self.assertLess(self._assess(manual, "Q24").adjustment, 0)
        self.assertGreater(self._assess(manual, "Q29").adjustment, 0)

    def test_new_number_is_a_lead_and_does_not_identify_the_project(self) -> None:
        generic = _item("a", "砾星东基地采购公告")
        numbered = replace(generic, identifiers={"project_ref": "LX-2026-001"})
        known = self._assess(numbered, filters={"project_ref": "LX-2026-001"})
        notice = replace(numbered, doc_type=DocType.PROCUREMENT_NOTICE)
        self.assertEqual(self._assess(numbered).reference_match, "candidate_reference")
        self.assertLess(self._assess(numbered).adjustment, self._assess(generic).adjustment)
        self.assertLess(self._assess(notice).adjustment, self._assess(numbered).adjustment)
        self.assertLess(known.adjustment, self._assess(numbered).adjustment)

    def test_team_procurement_precedes_campus_only_and_conflicting_buyer(self) -> None:
        pair = self.add_entity(name="林秋实", unit="白石大学")
        campus = _item("a", "白石大学实验室采购公告")
        campus = replace(campus, doc_type=DocType.PROCUREMENT_NOTICE)
        team = replace(campus, title="白石大学林秋实课题组实验室采购公告")
        self.assertLess(
            self._assess(team, pair=pair).adjustment, self._assess(campus, pair=pair).adjustment
        )
        other = replace(team, identifiers={"buyer": "青石大学"})
        self.assertEqual(self._assess(other, pair=pair).scope, "other_unit")

    def test_requested_field_changes_preference_for_same_candidates(self) -> None:
        export = _item("a", "砾星东基地仪器数据导出")
        deployment = _item("b", "砾星东基地仪器本地部署")
        for gap, preferred, other in (
            ("数据导出", export, deployment),
            ("本地部署", deployment, export),
        ):
            self.assertLess(
                self._assess(preferred, "Q24", gap=gap).adjustment,
                self._assess(other, "Q24", gap=gap).adjustment,
            )
