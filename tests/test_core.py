"""Tests for the shared core layer (Lead-owned).

Covers the deterministic helpers every score depends on (inclusive time
windows, month arithmetic, digests), the domain validators, config cross
validation and the SQLite ledger guarantees (idempotency, atomic observation
writes, sequences, checkpoints, content-addressed documents).
"""

from __future__ import annotations

import datetime as _dt
import json
import tempfile
import unittest
from pathlib import Path

from mca_harness import config as config_mod
from mca_harness import domain, store, util
from mca_harness.errors import ConfigError, StoreError

ROOT = Path(__file__).resolve().parent.parent


class DateWindowTests(unittest.TestCase):
    def test_add_months_clamps_day(self):
        self.assertEqual(util.add_months(_dt.date(2026, 3, 31), -1), _dt.date(2026, 2, 28))
        self.assertEqual(util.add_months(_dt.date(2024, 3, 31), -1), _dt.date(2024, 2, 29))
        self.assertEqual(util.add_months(_dt.date(2026, 11, 25), -36), _dt.date(2023, 11, 25))
        self.assertEqual(util.add_months(_dt.date(2026, 11, 25), -60), _dt.date(2021, 11, 25))

    def test_window_is_inclusive_on_both_ends(self):
        cutoff = _dt.date(2026, 11, 25)
        self.assertTrue(util.in_window(_dt.date(2023, 11, 25), cutoff, 36))
        self.assertFalse(util.in_window(_dt.date(2023, 11, 24), cutoff, 36))
        self.assertTrue(util.in_window(cutoff, cutoff, 36))
        self.assertFalse(util.in_window(_dt.date(2026, 11, 26), cutoff, 36))

    def test_parse_dates_from_common_formats(self):
        for value in ("2026-06-24", "2026/6/24", "2026.06.24", "2026年6月24日"):
            self.assertEqual(util.parse_date(value), _dt.date(2026, 6, 24), value)
        self.assertIsNone(util.parse_date(""))
        self.assertIsNone(util.parse_date("not a date"))


class TextNormalisationTests(unittest.TestCase):
    def test_quote_match_ignores_whitespace_and_width(self):
        text = "送样请至少提前3天预约，并说明测试条件；\n联系人：某某"
        for quote in ("送样请至少提前3天预约", "送样请至少提前 3 天预约", "送样请至少提前３天预约"):
            self.assertTrue(util.find_quote(quote, text).found, quote)

    def test_quote_match_does_not_invent_content(self):
        self.assertFalse(util.find_quote("实际平均排队三天", "送样请至少提前3天预约").found)

    def test_clip_and_norm_are_stable(self):
        self.assertEqual(util.norm_text("  a\n\tb  "), "a b")
        self.assertTrue(util.clip("x" * 100, 20).endswith("…"))


class DomainValidationTests(unittest.TestCase):
    def test_action_validation_rejects_unknown_tool_and_card(self):
        proposal = domain.ActionProposal(
            action=domain.ActionName.SEARCH, card_id="Q99", target_gap="方向",
            tool="search_everything",
            params={"query": "x", "sources": ["S03"]})
        errors = domain.validate_action(proposal, allowed_tools=["search_papers"],
                                        allowed_cards=["Q01"])
        self.assertTrue(any("tool not registered" in e for e in errors))
        self.assertTrue(any("card not available" in e for e in errors))

    def test_finish_requires_stop_reason(self):
        errors = domain.validate_action(
            domain.ActionProposal(action=domain.ActionName.FINISH),
            allowed_tools=["search_papers"], allowed_cards=["Q01"])
        self.assertIn("finish requires stop_reason", errors)

    def test_rebuttal_and_zero_anchor_are_coupled(self):
        key_spec = {"DIR-EXCLUDED": object()}
        proposal = domain.ClaimProposal(
            judgment_key="DIR-EXCLUDED", dimension=domain.Dimension.DIRECTION,
            fact="f", quote="q", locator="p1", document_id="D-1",
            support=domain.Support.SUPPORT, proposed_anchor=0)
        errors = domain.validate_claim_proposal(proposal, judgment_keys=key_spec)
        self.assertTrue(any("support claims cannot anchor at 0" in e for e in errors))

    def test_entity_and_opportunity_ids_required(self):
        entity = domain.Entity(entity_id="", run_id="R", track=domain.Track.ACADEMIC,
                               canonical_name="")
        self.assertTrue(domain.validate_entity(entity))
        opportunity = domain.Opportunity(
            opportunity_id="O-1", run_id="R", entity_id="E-1",
            track=domain.Track.ACADEMIC, execution_unit="U", experiment_stage="S")
        self.assertEqual(domain.validate_opportunity(opportunity), [])


class ConfigTests(unittest.TestCase):
    def test_repository_config_loads_and_is_complete(self):
        cfg = config_mod.load_config(ROOT / "config")
        self.assertEqual(len(cfg.cards), 30)
        self.assertEqual(len(cfg.sources), 36)
        self.assertEqual(cfg.sources["S08"].connector, "shared_instrument")
        self.assertEqual(cfg.sources["S40"].connector, "lab_operations")
        self.assertEqual(cfg.sources["S36"].connector, "company_site_directory")
        self.assertEqual(cfg.sources["S33"].connector, "institution_directory")
        self.assertIn("S34", cfg.sources)
        for track in ("academic", "industry"):
            self.assertEqual(sum(cfg.rubric.weights[track].values()), 100)
            for dimension in domain.DIMENSIONS:
                self.assertIsNotNone(cfg.rubric.anchor(dimension.value, 5))
        self.assertTrue(cfg.digest)
        self.assertIn("academic", cfg.playbooks)
        self.assertIn("SC17", cfg.scenarios)

    def test_config_digest_changes_with_content(self):
        cfg = config_mod.load_config(ROOT / "config")
        raw = dict(cfg.raw)
        mutated = json.loads(json.dumps(raw["thresholds"]))
        mutated["tiers"]["priority_min"] = 71
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            _copy_config(ROOT / "config", target)
            (target / "thresholds.v1.json").write_text(
                json.dumps(mutated, ensure_ascii=False), encoding="utf-8")
            cfg2 = config_mod.load_config(target)
            self.assertNotEqual(cfg.digest, cfg2.digest)
            self.assertEqual(cfg2.thresholds.priority_min, 71)

    def test_missing_card_fails_loudly(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            _copy_config(ROOT / "config", target)
            cards = json.loads((target / "cards" / "cards.v1.json").read_text(encoding="utf-8"))
            cards["cards"] = [c for c in cards["cards"] if c["card_id"] != "Q26"]
            (target / "cards" / "cards.v1.json").write_text(
                json.dumps(cards, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ConfigError):
                config_mod.load_config(target)

    def test_weight_sum_must_be_100(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            _copy_config(ROOT / "config", target)
            rubric = json.loads((target / "rubric.v1.json").read_text(encoding="utf-8"))
            rubric["weights"]["industry"]["pain"] = 24
            (target / "rubric.v1.json").write_text(
                json.dumps(rubric, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ConfigError):
                config_mod.load_config(target)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = store.open_store(Path(self.tmp.name) / "ledger.sqlite")
        self.run = domain.Run(run_id="R-T", cutoff_date="2026-11-25",
                              config_digest="cfg", created_at="2026-11-25T00:00:00Z")
        self.store.create_run(self.run)
        self.store.add_entity(domain.Entity(
            entity_id="E-ACA-00001", run_id="R-T", track=domain.Track.ACADEMIC,
            canonical_name="测试学者", primary_unit="测试大学"))
        self.store.add_opportunity(domain.Opportunity(
            opportunity_id="O-ACA-00001-01", run_id="R-T", entity_id="E-ACA-00001",
            track=domain.Track.ACADEMIC, execution_unit="测试大学材料学院",
            experiment_stage="XRD 表征"))

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _document(self, fingerprint="fp1", url="https://example.com/a"):
        return domain.DocumentVersion(
            document_id=store.document_id_for("R-T", fingerprint, url),
            run_id="R-T", source_id="S08", url=url, publisher="P",
            title="T", doc_type=domain.DocType.FACILITY_NOTICE,
            publish_date="2025-02-06", fetched_at="2026-11-25T00:00:00Z",
            content_fingerprint=fingerprint, access_level=domain.AccessLevel.FULL_TEXT,
            source_family="fam")

    def test_sequences_are_monotonic(self):
        self.assertEqual(self.store.next_seq("R-T", "claim", "O-1"), 1)
        self.assertEqual(self.store.next_seq("R-T", "claim", "O-1"), 2)
        self.assertEqual(self.store.next_seq("R-T", "claim", "O-2"), 1)

    def test_idempotency_key_claimed_once(self):
        self.assertTrue(self.store.claim_idempotency("R-T", "k1", "task"))
        self.assertFalse(self.store.claim_idempotency("R-T", "k1", "task"))

    def test_budget_counters(self):
        self.assertEqual(self.store.add_budget("R-T", "O-ACA-00001-01", "requests", 2), 2)
        self.assertEqual(self.store.add_budget("R-T", "O-ACA-00001-01", "requests", 1), 3)
        self.assertEqual(self.store.budget_used("R-T", "O-ACA-00001-01")["requests"], 3)

    def test_record_observation_is_atomic_with_document_and_checkpoint(self):
        doc = self._document()
        obs = domain.ToolObservation(
            observation_id="TO-1", run_id="R-T", opportunity_id="O-ACA-00001-01",
            task_id="QT-1", tool="search_records", status=domain.ObsStatus.OK,
            items=(domain.ObservationItem(item_id="i1", title="通知", url=doc.url),),
            document_ids=(doc.document_id,), created_at="2026-11-25T00:00:00Z")
        checkpoint = domain.Checkpoint(
            checkpoint_id="CP-1", run_id="R-T", opportunity_id="O-ACA-00001-01",
            stage="executing", state={"round": 1}, created_at="2026-11-25T00:00:00Z")
        self.store.record_observation(obs, [doc], {doc.document_id: "通知正文"}, checkpoint)
        self.assertEqual(self.store.counts("R-T")["observations"], 1)
        self.assertEqual(self.store.counts("R-T")["documents"], 1)
        self.assertEqual(self.store.get_document_text(doc.document_id), "通知正文")
        self.assertEqual(self.store.get_last_checkpoint("R-T", "O-ACA-00001-01")["state"]["round"], 1)

    def test_same_url_new_content_creates_new_version(self):
        doc1 = self._document("fp1")
        doc2 = self._document("fp2")
        self.assertNotEqual(doc1.document_id, doc2.document_id)
        self.store.upsert_document(doc1, "v1")
        self.store.upsert_document(doc2, "v2")
        versions = self.store.find_documents_by_url("R-T", doc1.url)
        self.assertEqual(len(versions), 2)

    def test_claim_dedupe_by_evidence(self):
        doc = self._document()
        self.store.upsert_document(doc, "正文")
        claim = domain.Claim(
            claim_id="C-1", run_id="R-T", opportunity_id="O-ACA-00001-01",
            entity_id="E-ACA-00001", judgment_key="PAIN-RULE-ONLY",
            dimension=domain.Dimension.PAIN, fact="f", quote="q", locator="p1",
            document_id=doc.document_id, status=domain.ClaimStatus.ACCEPTED)
        self.assertTrue(self.store.add_claim(claim))
        claim2 = domain.Claim.from_dict({**claim.to_dict(), "claim_id": "C-2"})
        self.assertFalse(self.store.add_claim(claim2))
        self.assertEqual(self.store.counts("R-T")["claims"], 1)

    def test_gap_lifecycle(self):
        gap = domain.Gap(gap_id="G-1", run_id="R-T", opportunity_id="O-ACA-00001-01",
                         reason_code=domain.RC.R_ANCHOR_UNSUPPORTED, description="缺意愿",
                         dimension=domain.Dimension.WILLINGNESS,
                         suggested_cards=("Q14",), priority=10.0)
        self.store.save_gaps([gap])
        self.assertEqual(len(self.store.list_gaps("O-ACA-00001-01", status="open")), 1)
        self.assertEqual(self.store.close_gaps("O-ACA-00001-01"), 1)
        self.assertEqual(len(self.store.list_gaps("O-ACA-00001-01", status="open")), 0)

    def test_integrity_and_evidence_digest(self):
        integrity = self.store.integrity_check()
        self.assertEqual(integrity["quick_check"], "ok")
        digest = self.store.evidence_digest("R-T")
        self.assertTrue(digest)
        self.assertEqual(digest, self.store.evidence_digest("R-T"))

    def test_legacy_evidence_digest_survives_removing_the_runtime_field(self):
        doc = self._document()
        self.store.upsert_document(doc, "正文")
        claim = domain.Claim(
            claim_id="C-1", run_id="R-T", opportunity_id="O-ACA-00001-01",
            entity_id="E-ACA-00001", judgment_key="PAIN-RULE-ONLY",
            dimension=domain.Dimension.PAIN, fact="事实", quote="正文", locator="第1页",
            document_id=doc.document_id, status=domain.ClaimStatus.ACCEPTED,
        )
        self.assertTrue(self.store.add_claim(claim))
        fields = ("claim_id", "document_id", "judgment_key", "fact_class", "status", "quote")
        digest_entry = {field: claim.to_dict()[field] for field in fields}
        self.assertEqual(self.store.evidence_digest("R-T"), util.digest_obj([digest_entry]))

        self.store.conn.execute("UPDATE claims SET confidence=?, payload=? WHERE claim_id=?",
                                ("low", json.dumps({**claim.to_dict(), "confidence": "low"}), claim.claim_id))
        self.assertEqual(self.store.evidence_digest("R-T"), util.digest_obj([{**digest_entry, "confidence": "low"}]))
        self.assertEqual(self.store.get_claim(claim.claim_id), claim)


def _copy_config(source: Path, target: Path) -> None:
    for path in source.rglob("*"):
        if path.is_file() and path.suffix in {".json"}:
            relative = path.relative_to(source)
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
