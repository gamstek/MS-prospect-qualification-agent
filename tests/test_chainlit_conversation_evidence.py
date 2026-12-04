from datetime import datetime
import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mca_harness.chainlit_conversation_evidence import answer_followup, compare_research_runs
from mca_harness.chainlit_conversation_index import SavedFollowup, load_conversation_index
from mca_harness.chainlit_followup import answer_question
from mca_harness.domain import (
    AccessLevel, Claim, ClaimStatus, Confidence, Conflict, Dimension, DimensionScore, DocumentVersion, Gap,
    Entity, Opportunity, OpportunityScore, Run, RunStatus, Snapshot, Support, Tier, Track,
)
from mca_harness.errors import ConfigError, InputError
from mca_harness.runtime.async_runtime import CancellationToken
from mca_harness.runtime.planner import LlmPlanner
from mca_harness.store import Store


class ConversationEvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.academic = self._create_batch("academic", "示例学者", Track.ACADEMIC, "示例大学")
        self.industry = self._create_batch("industry", "示例企业", Track.INDUSTRY, "示例中试基地")

    def _create_batch(self, run_id, name, track, unit):
        path = self.root / run_id
        fact = ("示例学者主持创新研究群体项目。" if track == Track.ACADEMIC else "示例企业中试基地提供批次质检设备。")
        dimension = Dimension.PURCHASING_POWER if track == Track.ACADEMIC else Dimension.DIRECTION
        claim_id, doc_id = f"C-{run_id}", "D-public"
        with Store(path / "ledger.sqlite") as ledger:
            run = Run(run_id, "2026-12-01", tracks=(track.value,), status=RunStatus.REPORTED)
            ledger.create_run(run)
            ledger.add_entity(Entity("entity", run_id, track, name, primary_unit=unit))
            ledger.add_opportunity(Opportunity("opportunity", run_id, "entity", track, unit, "试制"))
            ledger.upsert_document(DocumentVersion(doc_id, run_id, "S-test", f"https://example.org/{run_id}.pdf",
                                                    title=f"{name}公告", access_level=AccessLevel.FULL_TEXT,
                                                    publish_date="2026-11-20", locator_kind="page"), fact)
            ledger.add_claim(Claim(claim_id, run_id, "opportunity", "entity", "TEST-1", dimension,
                                  fact, fact, "第1页", doc_id, status=ClaimStatus.ACCEPTED, confidence=Confidence.HIGH,
                                  applicable_unit=unit, fact_class="purchase.unit_project_fund"))
            if track == Track.ACADEMIC:
                false_fact = "示例学者获未采信的生造经费。"
                disputed = "示例学者获仍未解决冲突的资助。"
                ledger.upsert_document(DocumentVersion("D-false", run_id, "S-test", "https://example.org/disputed",
                                                        publish_date="2026-11-29", locator_kind="section",
                                                        access_level=AccessLevel.FULL_TEXT), false_fact + disputed)
                ledger.add_claim(Claim("C-rejected", run_id, "opportunity", "entity", "TEST-2", dimension, false_fact,
                                       false_fact, "说明第1段", "D-false", status=ClaimStatus.REJECTED))
                ledger.add_claim(Claim("C-disputed", run_id, "opportunity", "entity", "TEST-3", dimension, disputed,
                                       disputed, "说明第1段", "D-false", status=ClaimStatus.ACCEPTED, support=Support.SUPPORT))
                ledger.add_conflict(Conflict("F-open", run_id, "opportunity", "TEST-3", ("C-disputed",)))
            score = OpportunityScore("score", run_id, "opportunity", track,
                                     dimensions={dimension.value: DimensionScore(dimension, 3, claim_ids=(claim_id,)),
                                                 Dimension.COMPLIANCE.value: DimensionScore(Dimension.COMPLIANCE, 0)},
                                     l=6, u=85, coverage=0.1, tier=Tier.VERIFY, qualification={"status": "pass"})
            ledger.save_score(score)
            ledger.save_gaps([Gap("G-funding", run_id, "opportunity", "G_MISSING_DIMENSION", "项目金额仍待核实",
                                  dimension=Dimension.PURCHASING_POWER)])
            ledger.save_snapshot(Snapshot("snapshot", run_id, "2026-12-01T01:00:00Z", run.config_digest,
                                             ledger.evidence_digest(run_id), {"scores": [score.to_dict()]}))
        return path, run_id

    def test_follows_question_with_frozen_evidence_and_preserves_ledger(self):
        ledger = self.academic[0] / "ledger.sqlite"
        before = hashlib.sha256(ledger.read_bytes()).digest()
        reply = answer_followup(*self.academic, "创新研究群体的经费情况如何？")
        self.assertIn("示例学者主持创新研究群体项目", reply)
        self.assertIn("项目金额仍待核实", reply)
        self.assertIn("https://example.org/academic.pdf#page=1", reply)
        self.assertNotIn("示例企业", reply)
        self.assertNotIn("生造经费", reply)
        self.assertNotIn("仍未解决冲突的资助", reply)
        self.assertEqual(before, hashlib.sha256(ledger.read_bytes()).digest())
        unrelated = answer_followup(*self.academic, "篮球冠军是谁？")
        self.assertIn("未找到能直接回答", unrelated)
        self.assertNotIn("示例学者主持创新研究群体", unrelated)

    def test_comparison_preserves_track_columns_unknown_and_real_zero(self):
        reply = compare_research_runs([self.academic, self.industry])
        self.assertIn("学术与产业的权重和资格口径不同", reply)
        self.assertIn("| 方向契合度 | 未知 | 3/5 |", reply)
        self.assertIn("| 购买力 | 3/5 | 未知 |", reply)
        self.assertIn("| 合规与数据安全 | 0/5 | 0/5 |", reply)
        scholarly, company = reply.split("#### 示例企业", 1)
        self.assertIn("https://example.org/academic.pdf", scholarly)
        self.assertNotIn("https://example.org/industry.pdf", scholarly)
        self.assertIn("https://example.org/industry.pdf", company)
        self.assertNotIn("https://example.org/academic.pdf", company)

    def test_unavailable_original_and_wrong_run_are_handled_conservatively(self):
        (self.academic[0] / "documents" / "D-public.txt").write_text("篡改", encoding="utf-8")
        answer = answer_followup(*self.academic, "创新研究群体的经费？")
        self.assertIn("未找到能直接回答", answer)
        self.assertNotIn("example.org", answer)
        with self.assertRaises(InputError):
            answer_followup(self.academic[0], "industry", "经费")

    def test_question_rereads_linked_project_original_and_keeps_another_project_out(self):
        path, run_id = self.academic
        pact = "示例大学与示例市围绕当地激光材料产业共建共享检测平台。市级财政专项金额以另行下达的预算为准。"
        other = "其他项目有一笔仅适用于该项目的专项财政奖励。"
        with Store(path / "ledger.sqlite") as ledger:
            for key, title, body in (("PH-2025A1", "示例共建协议", pact), ("PH-2025B2", "其他共建协议", other)):
                doc_id = f"D-{key}"
                ledger.upsert_document(DocumentVersion(
                    doc_id, run_id, "S-test", f"https://example.org/{key}.pdf", title=title,
                    publish_date="2026-11-22", access_level=AccessLevel.FULL_TEXT, locator_kind="page",
                    identifiers={"pdf_page_ranges": [[0, len(body)]]},
                ), body)
                ledger.add_opportunity(Opportunity(
                    key, run_id, "entity", Track.ACADEMIC, "示例大学", "筹建", opportunity_type="project_research",
                    project_ref=key, parent_opportunity_id="opportunity", title=title, origin_document_id=doc_id,
                ))
            run = ledger.get_run(run_id)
            previous = ledger.latest_snapshot(run_id)
            ledger.save_snapshot(Snapshot("followup-snapshot", run_id, "2026-12-01T03:00:00Z", run.config_digest,
                                          ledger.evidence_digest(run_id), previous.payload))
        selected = load_conversation_index(self.root, [run_id]).resolve("示例学者")
        before = (path / "ledger.sqlite").read_bytes()
        prior = SavedFollowup(run_id, "先看 PH-2025A1 是什么项目？", "聚焦共建协议。",
                              datetime.fromisoformat("2026-12-02T12:00:00+08:00"))

        def model(_planner, _system, message, **kwargs):
            packet = json.loads(message)
            self.assertIn("PH-2025A1", packet["assessment"]["scope"])
            self.assertIn(prior.question, packet["history"][0]["question"])
            self.assertNotIn("仅适用于该项目的专项财政奖励", message)
            ref = next(key for key, value in packet["evidence"].items() if value["title"] == "示例共建协议")
            return {"items": [
                {"kind": "fact", "text": "协议把共建任务定位在激光材料的共享检测。",
                 "citations": [{"ref": ref, "quote": "围绕当地激光材料产业共建共享检测平台"}]},
                {"kind": "inference", "text": "共享检测可能服务于当地产业的检测需求。",
                 "citations": [{"ref": ref, "quote": "围绕当地激光材料产业共建共享检测平台"}]},
                {"kind": "gap", "text": "财政承诺金额待查该市对应专项预算及实际拨付记录。", "citations": []},
            ]}

        with self._model_environment(), patch.object(LlmPlanner, "_chat", model):
            reply = answer_question("这个项目为什么共建？学科与地方财政有什么影响？", selected, [prior],
                                    offline=False, token=CancellationToken())
        self.assertIn("原件记载", reply)
        self.assertIn("据此推断", reply)
        self.assertIn("财政承诺金额待查", reply)
        self.assertIn("https://example.org/PH-2025A1.pdf#page=1", reply)
        self.assertEqual(before, (path / "ledger.sqlite").read_bytes())

    def test_fabricated_numbers_and_citations_are_withheld_after_failed_repair(self):
        _, run_id = self.academic
        selected = load_conversation_index(self.root, [run_id]).resolve("示例学者")
        with self._model_environment(), patch.object(LlmPlanner, "_chat", side_effect=[
            {"items": [{"kind": "fact", "text": "拨款 600 万元。",
                        "citations": [{"ref": "E1", "quote": "示例学者主持创新研究群体项目"}]}]},
            {"items": [{"kind": "fact", "text": "已获拨款。",
                        "citations": [{"ref": "E999", "quote": "虚构的财政拨付原文内容"}]}]},
        ]) as model:
            reply = answer_question("创新研究群体的经费情况如何？", selected, [],
                                    offline=False, token=CancellationToken())
        self.assertEqual(model.call_count, 2)
        self.assertIn("账本中可复核", reply)
        self.assertIn("项目金额仍待核实", reply)
        self.assertNotIn("600 万元", reply)
        self.assertNotIn("已获拨款", reply)

    def test_model_unavailable_is_explicit_for_general_questions(self):
        with self._model_environment(), patch.object(LlmPlanner, "_chat", side_effect=ConfigError("HTTP 429")):
            with self.assertRaisesRegex(InputError, "请稍后重试"):
                answer_question("什么是取样误差？", None, [], offline=False, token=CancellationToken())

    @staticmethod
    def _model_environment():
        return patch.dict(os.environ, {"MCA_LLM_BASE_URL": "http://127.0.0.1:1/v1", "MCA_LLM_API_KEY": "fake",
                                       "MCA_LLM_MODEL": "glm-5.3-flash"})

    def test_partial_frozen_ledger_is_labeled_and_stale_snapshot_is_refused(self):
        path, run_id = self.academic
        with Store(path / "ledger.sqlite") as ledger:
            ledger.set_run_status(run_id, RunStatus.PARTIAL.value)
        self.assertIn("阶段性结果", answer_followup(*self.academic, "经费"))
        self.assertIn("| 评估完成状态 | 部分完成 | 已出报告 |", compare_research_runs([self.academic, self.industry]))

        with Store(path / "ledger.sqlite") as ledger:
            claim = ledger.get_claim("C-academic", run_id)
            claim.quote = "冻结后变更了摘记。"
            ledger.update_claim(claim)
        with self.assertRaises(InputError):
            answer_followup(*self.academic, "经费")
