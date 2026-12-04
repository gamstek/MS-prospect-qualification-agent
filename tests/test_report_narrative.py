"""Exercise the report writer through the same publication entry point used in deployment."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mca_harness import app
from mca_harness.errors import ConfigError, ContractError
from mca_harness.reporting import narrative
from mca_harness.store import open_store
from mca_harness.tools.async_http import AsyncHttpResponse


_ROOT = Path(__file__).resolve().parents[1]
_MODEL_ENV = {
    "MCA_LLM_BASE_URL": "https://open.bigmodel.cn/api/paas/v4",
    "MCA_LLM_MODEL": "fixture-model",
    "MCA_LLM_API_KEY": "fixture-key",
}


def _reply(brief):
    rows = {}
    for topic, block in brief["topics"].items():
        rows[topic] = {"text": "接口测试正文。", "refs": block["refs"],
                       "review": "请使用方提供运行台账，并核对台账对应的设备。" if block.get("manual_review_required") else ""}
    if "assessment" in rows and (tier := brief["case"].get("分档")):
        rows["assessment"]["text"] += f"冻结分档为{tier}。"
    if "procurement" in rows and (status := brief["case"].get("采购状态")):
        rows["procurement"]["text"] += f"采购窗口为{status}。"
    return rows


class NarrativeContractTests(unittest.TestCase):
    def test_rejects_nonlocal_reference_unfounded_number_and_missing_review(self):
        brief = {"case": {"采购状态": "未知"}, "evidence": {
            "REF_1": {"status": "资助编号线索", "quotes": ["项目号 443322"]},
            "REF_2": {"status": "已核且适用于本机会", "quotes": ["设备型号 A600"]},
        }, "topics": {topic: {"refs": [], "manual_review_required": False} for topic in narrative._TOPICS}}
        brief["topics"]["funding"] = {"refs": ["REF_1"], "manual_review_required": True}
        brief["topics"]["equipment"]["refs"] = ["REF_2"]
        good = _reply(brief)
        self.assertEqual(narrative._validate(good, brief), good)

        bad = _reply(brief)
        bad["funding"].update(text="S15 表明获批预算 777777 元。", review="")
        bad["equipment"]["refs"] = ["REF_1"]
        bad["procurement"]["text"] = "已经开放征集。"
        with self.assertRaises(ContractError) as failure:
            narrative._validate(bad, brief)
        for missing in ("777777", "内部编号", "人工复核", "equipment", "未知"):
            self.assertIn(missing, str(failure.exception))


class NarrativeFundingPublicationTests(unittest.TestCase):
    def test_unverified_funding_is_reported_as_a_gap(self):
        async def zhipu_response(_client, _url, payload, **_kwargs):
            brief = json.loads(payload["messages"][1]["content"])
            self.assertEqual(brief["topics"]["funding"]["refs"], [])
            response = _reply(brief)
            response["funding"]["text"] = "现有材料未披露任何金额。"
            body = {"choices": [{"message": {"content": json.dumps(response, ensure_ascii=False)}}]}
            return AsyncHttpResponse(200, body=json.dumps(body, ensure_ascii=False).encode("utf-8"))

        with tempfile.TemporaryDirectory() as directory:
            run = app.create_run(text="姓名,单位\n测试学者,示例大学", track="academic",
                                 cutoff="2026-12-03", out_dir=directory)
            run_dir = Path(run["run_dir"])
            app.run_batch(run_dir, offline=True, use_react=False)
            with open_store(run_dir / "ledger.sqlite") as store:
                digest = store.evidence_digest(run["run_id"])
            with patch.dict(os.environ, _MODEL_ENV), patch.object(narrative, "load_dotenv"), \
                    patch("mca_harness.runtime.planner.AsyncHttpClient.post_json", new=zhipu_response):
                app.generate_reports(run_dir)
            detail = (run_dir / "reports/report.md").read_text(encoding="utf-8")
            self.assertIn("本机会仍缺能核实经费金额、用途和预算归口的对应原件", detail)
            self.assertNotIn("现有材料未披露任何金额", detail)
            with open_store(run_dir / "ledger.sqlite") as store:
                self.assertEqual(store.evidence_digest(run["run_id"]), digest)


class NarrativePublicationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        run = app.create_run(inputs=[_ROOT / "fixtures/demo_industry.csv"], track="industry",
                             cutoff="2026-11-30", out_dir=directory.name)
        self.run_dir = Path(run["run_dir"])
        self.run_id = run["run_id"]
        app.run_batch(self.run_dir, offline=True, use_react=False)

    def test_model_response_publishes_with_originals_and_audit_after_repair(self):
        requests = []

        async def zhipu_response(_client, url, payload, *, headers, **_kwargs):
            self.assertEqual(url, "https://open.bigmodel.cn/api/paas/v4/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer fixture-key")
            self.assertEqual(payload["model"], "fixture-model")
            brief = json.loads(payload["messages"][1]["content"])
            self.assertIn("采购状态", brief["case"])
            requests.append(brief)
            response = _reply(brief)
            if len(requests) == 1:
                self.assertTrue(brief["topics"]["association"]["refs"])
                response["funding"]["text"] = "已批准建设经费 888889 万元。"
            else:
                self.assertEqual(set(brief["topics"]), {"funding"})
                self.assertIn("888889", brief["上次未通过的校验"])
            body = {"choices": [{"message": {"content": json.dumps(response, ensure_ascii=False)}}]}
            return AsyncHttpResponse(200, body=json.dumps(body, ensure_ascii=False).encode("utf-8"))

        with open_store(self.run_dir / "ledger.sqlite") as store:
            snapshot = store.latest_snapshot(self.run_id)
            digest = store.evidence_digest(self.run_id)
        with patch.dict(os.environ, _MODEL_ENV), patch.object(narrative, "load_dotenv"), \
                patch.object(app, "run_batch", side_effect=AssertionError("report restarted research")), \
                patch("mca_harness.runtime.planner.AsyncHttpClient.post_json", new=zhipu_response):
            published = app.generate_reports(self.run_dir)
        manifest = published["manifest"]
        self.assertTrue(manifest["validation"]["ok"])
        self.assertEqual(manifest["detailed_report_generation"], {"provider": "zhipu", "model": "fixture-model", "calls": 2})
        self.assertEqual(manifest["snapshot_id"], snapshot.snapshot_id)
        detail = (self.run_dir / "reports/report.md").read_text(encoding="utf-8")
        self.assertIn("接口测试正文", detail)
        self.assertIn("**采购窗口与使用归属**", detail)
        self.assertIn("**实施权限与试点条件**", detail)
        self.assertIn("**人工复核**", detail)
        self.assertIn("](<https://", detail)
        self.assertNotIn("REF_", detail)
        self.assertNotIn("888889", detail)
        with open_store(self.run_dir / "ledger.sqlite") as store:
            self.assertEqual(store.evidence_digest(self.run_id), digest)

    def test_missing_or_foreign_provider_does_not_replace_existing_report(self):
        prior = self.run_dir / "reports/report.md"
        prior.parent.mkdir(exist_ok=True)
        prior.write_text("上一次已发布的详细报告", encoding="utf-8")
        overrides = ({"MCA_LLM_API_KEY": ""}, {"MCA_LLM_BASE_URL": "https://other.example/v1"})
        for settings in overrides:
            with self.subTest(settings=settings), patch.dict(os.environ, _MODEL_ENV | settings), \
                    patch.object(narrative, "load_dotenv"), patch("mca_harness.runtime.planner.AsyncHttpClient.post_json") as post:
                with self.assertRaisesRegex(ConfigError, "详细报告需要智谱 API"):
                    app.generate_reports(self.run_dir)
                post.assert_not_called()
                self.assertEqual(prior.read_text(encoding="utf-8"), "上一次已发布的详细报告")
