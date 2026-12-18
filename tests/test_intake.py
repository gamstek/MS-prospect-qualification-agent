"""Offline checks at the application boundary, using temporary batch ledgers."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from mca_harness import app, cli, util
from mca_harness.store import Store


def _companies(count: int) -> str:
    return "企业全称,主材料方向\n" + "".join(f"样例企业{i},陶瓷\n" for i in range(count))


class IntakeTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def _cli(self, *flags: str, count: int = 1) -> dict:
        output = io.StringIO()
        with redirect_stdout(output), patch.object(cli, "load_dotenv"):
            code = cli.main(
                [
                    "ingest",
                    "--track",
                    "industry",
                    "--text",
                    _companies(count),
                    "--out",
                    str(self.root),
                    *flags,
                ]
            )
        self.assertEqual(code, 0)
        return json.loads(output.getvalue())

    def test_new_runs_use_shanghai_day_at_intake(self) -> None:
        for hour, minute, second, expected in (
            (15, 59, 59, "2026-12-31"),
            (16, 0, 0, "2027-01-01"),
        ):
            now = datetime(2026, 12, 31, hour, minute, second, tzinfo=timezone.utc)
            with self.subTest(now=now), patch.object(util, "utc_now", return_value=now):
                direct = app.create_run(
                    text=_companies(1),
                    out_dir=self.root,
                    run_id=f"direct-{hour}",
                )
                for batch in (direct, self._cli()):
                    self.assertEqual(batch["receipt"]["cutoff_date"], expected)
                    self.assertEqual(batch["receipt"]["cutoff_tz"], "Asia/Shanghai")
                    with Store(Path(batch["run_dir"]) / "ledger.sqlite", read_only=True) as db:
                        self.assertEqual(db.get_run(batch["run_id"]).cutoff_date, expected)

    def test_historical_cutoff_survives_partial_run_and_resume(self) -> None:
        day = "2025-02-28"
        self.assertEqual(self._cli("--cutoff", day)["receipt"]["cutoff_date"], day)
        batch = app.create_run(text=_companies(2), out_dir=self.root, cutoff=day)
        directory = Path(batch["run_dir"])
        run_id = batch["run_id"]
        options = {"offline": True, "use_react": False, "use_mcp": False}
        first = app.run_batch(directory, max_opportunities=1, **options)
        self.assertEqual(len(first["pending_opportunities"]), 1)
        later = datetime(2027, 1, 2, tzinfo=timezone.utc)
        with patch.object(util, "utc_now", return_value=later):
            resumed = app.run_batch(directory, resume=True, **options)
        self.assertFalse(resumed["pending_opportunities"])
        with Store(directory / "ledger.sqlite", read_only=True) as db:
            self.assertEqual(db.get_run(run_id).cutoff_date, day)
            self.assertEqual(db.get_receipt(run_id), batch["receipt"])
            for snapshot in (db.get_snapshot(first["snapshot_id"]), db.latest_snapshot(run_id)):
                self.assertEqual(snapshot.payload["run"]["cutoff_date"], day)
                self.assertEqual(snapshot.config_digest, batch["config_digest"])

    def test_sampling_boundaries_and_unassessed_ledger(self) -> None:
        for count, target in ((149, 149), (150, 150), (151, 20), (361, 20)):
            with self.subTest(size=count):
                batch = app.create_run(text=_companies(count), out_dir=self.root)
                receipt = batch["receipt"]
                plan = receipt["sampling"]
                self.assertTrue(receipt["closure_ok"])
                self.assertEqual(
                    (plan["threshold"], plan["first_check"], plan["low_publicity_quota"]),
                    (150, 20, 4),
                )
                self.assertEqual(receipt["sampled_entities"], target)
                self.assertEqual(receipt["not_sampled_rows"], count - target)
                self.assertEqual(plan["applied"], count > 150)
                with Store(Path(batch["run_dir"]) / "ledger.sqlite", read_only=True) as db:
                    entities = db.list_entities(batch["run_id"])
                    selected = {o.entity_id for o in db.list_opportunities(batch["run_id"])}
                    self.assertFalse(db.list_scores(batch["run_id"]))
                self.assertEqual(len(selected), target)
                self.assertCountEqual(
                    receipt["not_sampled"],
                    {e.entity_id for e in entities} - selected,
                )
                for entity in entities:
                    self.assertEqual(entity.attrs["sampled"], entity.entity_id in selected)
                    if entity.entity_id not in selected:
                        self.assertIn("未评估", entity.attrs["not_sampled_reason"])

    def test_mixed_track_quota_stays_within_target(self) -> None:
        for scholars, companies in ((150, 1), (147, 4), (1, 150), (76, 75)):
            with self.subTest(scholars=scholars, companies=companies):
                roster = self.root / "academic.csv"
                roster.write_text(
                    "姓名,单位,主来源,补充来源\n"
                    + "".join(f"样例学者{i},示例大学,简介,记录\n" for i in range(scholars)),
                    encoding="utf-8",
                )
                batch = app.create_run(
                    inputs=[roster], text=_companies(companies), out_dir=self.root
                )
                receipt = batch["receipt"]
                self.assertEqual((batch["opportunities"], receipt["not_sampled_rows"]), (20, 131))
                self.assertEqual(receipt["sampling"]["low_publicity_available"], companies)
                selected = receipt["sampling"]["low_publicity_sampled"]
                self.assertGreaterEqual(selected, min(4, companies))
                self.assertLess(selected, 20)

    def test_repeated_track_local_ids_do_not_reassign_buyers(self) -> None:
        first = self.root / "first.csv"
        first.write_text("企业全称,主材料方向\n示例甲,聚合物", encoding="utf-8")
        for limit in (None, 1):
            with self.subTest(limit=limit):
                batch = app.create_run(
                    inputs=[first],
                    text="企业全称,主材料方向\n示例乙,陶瓷",
                    track="industry",
                    out_dir=self.root,
                    run_id=f"mixed-{limit}",
                    max_objects=limit,
                )
                with Store(Path(batch["run_dir"]) / "ledger.sqlite", read_only=True) as db:
                    opportunities = db.list_opportunities(batch["run_id"])
                expected = [("E-IND-00001", "示例甲"), ("E-IND-00002", "示例乙")][:limit]
                self.assertCountEqual([(o.entity_id, o.buyer) for o in opportunities], expected)
                self.assertTrue(batch["receipt"]["closure_ok"])

    def test_explicit_limit_is_separate_from_sampling(self) -> None:
        for flags, target in (([], 20), (["--no-sampling"], 151)):
            with self.subTest(flags=flags):
                batch = self._cli(
                    "--max-objects",
                    "151",
                    *flags,
                    "--run-id",
                    f"limited-{target}",
                    count=155,
                )
                receipt = batch["receipt"]
                self.assertTrue(receipt["closure_ok"])
                self.assertEqual(receipt["limited_out_rows"], 4)
                self.assertEqual(
                    receipt["raw_rows"],
                    receipt["valid_entities"] + receipt["limited_out_rows"],
                )
                self.assertEqual(receipt["sampled_entities"], target)
                self.assertEqual(len(receipt["not_sampled"]), 151 - target)
                self.assertIn("4 个未评估", receipt["sampling_note"])
