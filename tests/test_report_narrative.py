"""Exercise the report writer through the same publication entry point used in deployment."""

import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from mca_harness import app
from mca_harness.errors import ConfigError, ContractError
from mca_harness.reporting import narrative
from mca_harness.store import open_store
from mca_harness.tools.async_http import AsyncHttpResponse


_ROOT = Path(__file__).resolve().parents[1]
_RADAR = re.compile(r"!\[七维 Q 卡核验雷达图\]\((q-radar-[0-9a-f]{16}\.png)\)")
_MODEL_ENV = {
    "MCA_LLM_BASE_URL": "https://open.bigmodel.cn/api/paas/v4",
    "MCA_LLM_MODEL": "fixture-model",
    "MCA_LLM_API_KEY": "fixture-key",
}


def _reply(brief):
    rows = {}
    for topic, block in brief["topics"].items():
        refs, manual_review = block["refs"], block.get("manual_review_required")
        rows[topic] = {"findings": "接口测试正文。" if refs else "",
                       "gaps": "本轮尚缺对应的核验资料。" if manual_review or not refs else "", "refs": refs,
                       "review": "请使用方提供运行台账，并核对台账对应的设备。" if manual_review else ""}
    if "assessment" in rows and (tier := brief["case"].get("分档")):
        rows["assessment"]["findings"] += f"冻结分档为{tier}。"
    if "procurement" in rows and (status := brief["case"].get("采购状态")):
        field = "gaps" if status == "未知" else "findings"
        rows["procurement"][field] += f"采购窗口为{status}。"
    if "followup" in rows:
        rows["followup"]["review"] = "先向实验室确认执行单位，再决定是否对接。"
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
        bad["funding"].update(findings="S15 表明获批预算 777777 元。", gaps="", review="")
        bad["equipment"]["refs"] = ["REF_1"]
        bad["procurement"].update(findings="已经开放征集。", gaps="仍缺采购公告。")
        with self.assertRaises(ContractError) as failure:
            narrative._validate(bad, brief)
        for missing in ("777777", "内部编号", "人工复核", "funding/gaps", "equipment", "procurement/gaps", "未知"):
            self.assertIn(missing, str(failure.exception))

    def test_empty_evidence_topics_cannot_add_references_or_publish_unsupported_findings(self):
        brief = {
            "case": {}, "evidence": {"REF_1": {"status": "已核且适用于本机会", "quotes": ["获批项目"]}},
            "topics": {
                **{key: {"refs": [], "manual_review_required": True} for key in ("operations", "equipment", "pilot")},
                "funding": {"refs": ["REF_1"], "manual_review_required": False},
            },
        }
        calls = []

        def model(_, payload, **_kwargs):
            calls.append(json.loads(payload))
            return {
                "operations": {"findings": "已部署传送线。", "refs": ["REF_1"],
                               "gaps": "仍需核实目标团队的运行日志。", "review": "向实验室调取运行记录。"},
                "equipment": {"findings": "已采购设备。", "refs": None, "gaps": "请查设备 87878。"},
                "pilot": {"gaps": "case未给出试点判定。"},
                "funding": {"findings": "原件记载项目已获批。", "refs": "REF_1"},
            }

        writer = narrative._ReportWriter(model, "fixture", 5, max_tokens=3000)
        result = writer.draft(brief)
        self.assertEqual(len(calls), 1)
        for key in ("operations", "equipment", "pilot"):
            self.assertEqual(result[key]["refs"], [])
            self.assertEqual(result[key]["findings"], "")
            self.assertTrue(result[key]["gaps"] and result[key]["review"])
        self.assertIn("运行日志", result["operations"]["gaps"])
        self.assertNotIn("87878", result["equipment"]["gaps"])
        self.assertEqual(result["pilot"]["gaps"], "本次评估未给出试点判定。")
        self.assertEqual(result["funding"]["refs"], ["REF_1"])

    def test_malformed_model_response_gets_one_structured_retry(self):
        brief = {"case": {}, "topics": {"assessment": {"refs": []}}, "evidence": {}}
        calls = []

        def model(_, payload, **_kwargs):
            calls.append(json.loads(payload))
            if len(calls) == 1:
                raise ConfigError("LLM message contains no valid JSON object", detail={"llm_output_format": True})
            return {"assessment": {"gaps": "尚待核实实际执行单位。"}}

        writer = narrative._ReportWriter(model, "fixture", 5, max_tokens=3000)
        self.assertEqual(writer.draft(brief)["assessment"]["refs"], [])
        self.assertEqual(len(calls), 2)
        self.assertIn("上次未通过的校验", calls[-1])


class NarrativeFundingPublicationTests(unittest.TestCase):
    def test_unverified_funding_is_reported_as_a_gap(self):
        async def zhipu_response(_client, _url, payload, **_kwargs):
            brief = json.loads(payload["messages"][1]["content"])
            self.assertEqual(brief["topics"]["funding"]["refs"], [])
            self.assertEqual(brief["case"]["评估范围"], "首轮研究机会")
            self.assertNotIn("项目名称", brief["case"])
            response = _reply(brief)
            response["funding"]["gaps"] = "现有材料未披露任何金额。"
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
            intent = detail.split("## 实验室建设意愿与采购条件\n\n", 1)[1].split("\n## ", 1)[0]
            scope = detail.split("## 评估范围与依据\n\n", 1)[1].split("\n## ", 1)[0]
            self.assertIn("**核验概况**", scope)
            self.assertIn("测试学者", scope)
            followup = detail.split("## 后续核实与推进条件", 1)[1].split("## 证据回查", 1)[0]
            self.assertIn("售前待核问题", followup)
            self.assertIn("课题任务书", followup)
            found, gaps = intent.split("**尚未核实**", 1)
            self.assertNotIn("本轮尚无相关发现", found)
            self.assertNotIn("**已披露经费与专项预算**", found)
            self.assertIn("**已披露经费与专项预算** 截至本轮，本机会仍缺能核实经费金额、用途和预算归口的对应原件", gaps)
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
                response["funding"]["findings"] = "已批准建设经费 888889 万元。"
                self.assertNotIn("scope", brief["topics"])
                response["pilot"]["findings"] += "未见任何试点权限或部署证据。"
                response["followup"]["findings"] += "最优先核实动作是向实验室核对所用设备。"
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
        radar = Path(published["files"]["q_radar_1"])
        with Image.open(radar) as chart:
            self.assertEqual(chart.format, "PNG")
            chart.verify()
        for markdown in (detail, (radar.parent / "summary.md").read_text(encoding="utf-8")):
            intro = markdown.split("\n## ", 1)[0]
            self.assertEqual(_RADAR.findall(intro), [radar.name])
        self.assertIn("接口测试正文", detail)
        self.assertIn("**采购窗口与使用归属**", detail)
        self.assertIn("**实施权限与试点条件**", detail)
        self.assertIn("**人工复核**", detail)
        self.assertIn("](<https://", detail)
        self.assertIn("**评估对象与范围**", detail)
        self.assertIn("**核验概况**", detail)
        needs = detail.split("## 自主实验室需求与试点可行性\n\n", 1)[1].split("\n## ", 1)[0]
        findings, rest = needs.split("**尚未核实**", 1)
        gaps, _ = rest.split("**人工复核**", 1)
        self.assertTrue(findings.startswith("**本轮找到**"))
        self.assertIn("**在用设备、自动化与数据交接** 接口测试正文。", findings)
        self.assertIn("**实施权限与试点条件** 接口测试正文。", findings)
        self.assertIn("](<https://", findings)
        self.assertIn("**实际流程、工作量与瓶颈** 本轮尚缺对应的核验资料。", gaps)
        self.assertIn("未见任何试点权限或部署证据。", gaps)
        self.assertNotIn("本轮尚缺对应的核验资料。", findings)
        self.assertNotIn("未见任何试点权限或部署证据。", findings)
        self.assertIn("**优先核实动作** 先向实验室确认执行单位，再决定是否对接。最优先核实动作是向实验室核对所用设备。", detail)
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
        with open_store(self.run_dir / "ledger.sqlite") as store:
            failed = store.list_events(self.run_id, event_type="reports_failed")
            self.assertEqual([event["payload"]["phase"] for event in failed], ["report_service", "report_service"])
            for event in failed:
                self.assertNotIn("detailed_report_generation", event["payload"])

    def test_report_connection_retry_is_charged_only_to_the_report(self) -> None:
        with open_store(self.run_dir / "ledger.sqlite") as store:
            initial = store.budget_used(self.run_id)
        with (
            patch.dict(os.environ, _MODEL_ENV),
            patch.object(narrative, "load_dotenv"),
            patch(
                "mca_harness.runtime.planner.AsyncHttpClient.post_json",
                side_effect=ConnectionError("private response"),
            ) as post,
            self.assertRaises(ConfigError),
        ):
            app.generate_reports(self.run_dir)
        self.assertEqual(post.await_count, 2)
        with open_store(self.run_dir / "ledger.sqlite") as store:
            self.assertEqual(store.budget_used(self.run_id), initial)
            failed, = store.list_events(self.run_id, event_type="reports_failed")
            self.assertEqual(failed["payload"]["detailed_report_generation"]["calls"], 2)
            self.assertNotIn("private response", json.dumps(failed))

    def test_publishes_validated_summary_after_targeted_draft_repairs_fail(self):
        calls = []

        async def zhipu_response(_client, _url, payload, **_kwargs):
            brief = json.loads(payload["messages"][1]["content"])
            calls.append(set(brief["topics"]))
            response = _reply(brief)
            response["association"]["findings"] = "原件记载采购预算 888889 万元。"
            body = {"choices": [{"message": {"content": json.dumps(response, ensure_ascii=False)}}]}
            return AsyncHttpResponse(200, body=json.dumps(body, ensure_ascii=False).encode("utf-8"))

        with open_store(self.run_dir / "ledger.sqlite") as store:
            digest = store.evidence_digest(self.run_id)
        with patch.dict(os.environ, _MODEL_ENV), patch.object(narrative, "load_dotenv"), \
                patch("mca_harness.runtime.planner.AsyncHttpClient.post_json", new=zhipu_response):
            with self.assertRaisesRegex(ContractError, "888889") as caught:
                app.generate_reports(self.run_dir)
        summary = self.run_dir / "reports/summary.md"
        self.assertEqual(calls[1:], [{"association"}, {"association"}])
        self.assertEqual(Path(caught.exception.detail["summary_file"]), summary)
        brief = summary.read_text(encoding="utf-8")
        self.assertIn("简洁版", brief)
        charts = _RADAR.findall(brief.split("\n## ", 1)[0])
        self.assertEqual(len(charts), 1)
        self.assertTrue((summary.parent / charts[0]).is_file())
        self.assertFalse((self.run_dir / "reports/report.md").exists())
        with open_store(self.run_dir / "ledger.sqlite") as store:
            self.assertEqual(store.evidence_digest(self.run_id), digest)
            failed, = store.list_events(self.run_id, event_type="reports_failed")
            self.assertEqual(failed["payload"]["phase"], "report_draft")
            self.assertEqual(
                failed["payload"]["detailed_report_generation"],
                {"provider": "zhipu", "model": "fixture-model", "calls": 3},
            )
            self.assertNotIn("888889", json.dumps(failed))
