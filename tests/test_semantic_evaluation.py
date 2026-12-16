"""All model and transport responses here are synthetic, including HTTP errors."""

from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock, patch

from mca_harness.domain import DIMENSIONS, Dimension, DimensionScore, OpportunityScore
from mca_harness.reporting.information_types import InformationProfile, ReviewLead
from mca_harness.reporting.semantic_evaluation import (
    _permitted,
    create_semantic_client,
    evaluate_semantic_once,
)
from mca_harness.reporting.semantic_trial import SemanticTrial, build_semantic_trial
from mca_harness.runtime.async_runtime import ModelBudgetExceeded
from mca_harness.runtime.planner import LlmConfig
from mca_harness.runtime.scheduling import request_scope
from mca_harness.tools.async_http import AsyncHttpClient, AsyncHttpError, AsyncHttpResponse
from tests.test_scoring import CFG, CUTOFF, make_entity, make_opp
from tests.test_semantic_trial import ITERATION, PAIR, QUALITY, _answer, _lead

_CONFIG = LlmConfig(
    "https://model.invalid/v1", "synthetic-only", "fixture", temperature=1, stream=True
)


def _trial(*leads: ReviewLead, opp_id: str = "private-opportunity") -> SemanticTrial:
    opp = make_opp(opportunity_id=opp_id)
    score = OpportunityScore(
        "score", opp.run_id, opp_id, opp.track, {d.value: DimensionScore(d) for d in DIMENSIONS}
    )
    profile = InformationProfile(opp_id, {Dimension.PAIN: 1}, 25, "合成", leads or (_lead(),))
    return build_semantic_trial(
        CFG, make_entity(), opp, profile, score, claims={}, conflicts=set(), cutoff=CUTOFF
    )


def _text(trial: SemanticTrial, **changes: object) -> str:
    return json.dumps({"case": trial.case, "answers": {"pain": _answer(trial, **changes)}})


def _http(text: str, finish: str = "stop") -> AsyncHttpResponse:
    choice = {"message": {"content": text}, "finish_reason": finish}
    return AsyncHttpResponse(200, body=json.dumps({"choices": [choice]}).encode())


class EvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.trial = _trial()
        for name in (
            "asyncio.open_connection",
            "sqlite3.connect",
            "mca_harness.runtime.planner.LlmConfig.from_env",
        ):
            guard = patch(name, side_effect=AssertionError("unexpected I/O"))
            self.addCleanup(guard.stop)
            self.addCleanup(guard.start().assert_not_called)

    def test_offline_defaults_and_no_candidates_never_call(self) -> None:
        self.assertEqual(evaluate_semantic_once(self.trial)["error"], "disabled")
        for value in (False, 1, "true"):
            with self.assertRaises(PermissionError):
                create_semantic_client(_CONFIG, allow_network=value)
        for limit in (0, -1, True):
            with self.assertRaises(ValueError):
                create_semantic_client(_CONFIG, allow_network=True, max_requests=limit)
        with self.assertRaises(ValueError):
            create_semantic_client(
                replace(_CONFIG, base_url="https://name@model.invalid"), allow_network=True
            )
        for trial in (_trial(_lead("无依据")), _trial(_lead("署名为甲乙，" + PAIR))):
            fake = Mock()
            result = evaluate_semantic_once(trial, client=fake)
            fake.assert_not_called()
            self.assertEqual(result["error"], "no_candidates")
            self.assertFalse(any(result["requests"].values()))
            self.assertFalse(result["lookup"])

    def test_fixture_matches_pair_and_returns_only_indexes(self) -> None:
        trial = _trial(replace(_lead(), separate=True), _lead())
        original = deepcopy(trial)
        fake = Mock(return_value=_text(trial, reason="虚构模型说明"))
        result = evaluate_semantic_once(trial, client=fake)
        self.assertEqual(trial, original)
        self.assertEqual(result["requests"], {"started": 0, "responded": 0, "simulated": 1})
        self.assertFalse(result["formal"])
        self.assertFalse(result["error"])
        self.assertEqual(result["summary"]["review_only"], 1)
        row = result["axes"]["pain"]
        self.assertEqual((row["single_sentence"], row["estimate"], row["cited"]), (3, 4, [1]))
        self.assertEqual(result["lookup"], {"1": {"dimension": "pain", "lead_index": 1}})
        serialized = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("虚构模型说明", serialized)
        self.assertNotIn(PAIR, serialized)
        self.assertEqual(json.loads(serialized), result)
        fake.assert_called_once()
        system, user = fake.call_args.args
        payload = json.loads(user)
        self.assertNotIn("离线模拟", system)
        self.assertEqual(set(payload), {"case", "axes"})
        self.assertEqual(set(payload["axes"]), {"pain"})
        self.assertEqual(set(payload["axes"]["pain"]), {"name", "allowed", "rubric", "evidence"})
        self.assertNotIn("lead_index", user)
        for private in (
            "synthetic.invalid",
            "私有标题",
            "private-opportunity",
            "p1",
            "D-1",
            make_entity().canonical_name,
            trial.opportunity_key,
        ):
            self.assertNotIn(private, user + serialized)

    def test_seven_axes_and_method_text_remain_reviewable_without_byline(self) -> None:
        trial = _trial(
            _lead(
                "The powder samples were prepared and characterized by XRD.", Dimension.DIRECTION
            ),
            _lead(),
            _lead("研发中心获批实验设备预算40万元", Dimension.PURCHASING_POWER),
            _lead(
                "测试部已上线LIMS管理样品编号、仪器状态、数据回传和维护责任", Dimension.AUTOMATION
            ),
            _lead("本单位拟建检测中心", Dimension.WILLINGNESS),
            _lead("实验室完成样品制备和送样，测试后通过接口协议数据回传", Dimension.INTEGRATION),
            _lead("实验室实施质量管理体系", Dimension.COMPLIANCE),
        )
        fake = Mock(return_value=_text(trial))
        result = evaluate_semantic_once(trial, client=fake)
        self.assertEqual(result["summary"]["eligible_axes"], 7)
        self.assertEqual(result["summary"]["unanswered"], 6)
        self.assertEqual(result["summary"]["review_only"], 1)
        self.assertFalse(result["summary"]["withheld"])
        fake.assert_called_once()

    def test_withheld_text_cannot_be_cited_or_supply_an_anchor(self) -> None:
        trial = _trial(_lead("基金号123456，" + PAIR), _lead("测试部样品排队"))
        self.assertEqual(trial.prompt()["axes"]["pain"]["allowed"], [3, 4])
        hidden = trial.prompt()["axes"]["pain"]["evidence"][:1]
        fake = Mock(return_value=_text(trial, estimate=3, evidence=hidden))
        result = evaluate_semantic_once(trial, client=fake)
        self.assertEqual(result["axes"]["pain"]["rejected"], "citation_mismatch")
        self.assertEqual(result["summary"]["withheld"], 1)
        self.assertEqual(result["lookup"], {"2": {"dimension": "pain", "lead_index": 1}})
        user = fake.call_args.args[1]
        self.assertEqual(json.loads(user)["axes"]["pain"]["allowed"], [3])
        self.assertNotIn("123456", user + json.dumps(result))

    def test_cleaned_citations_require_exact_visible_text_and_punctuation(self) -> None:
        quality = QUALITY.replace("公司", "本公\n司")
        iteration = ITERATION.replace("流程", "流\r\n程")
        trial = _trial(
            replace(_lead(), separate=True),
            _lead(quality, Dimension.COMPLIANCE),
            _lead(iteration, Dimension.INTEGRATION),
        )
        clean = QUALITY.replace("公司", "[匿名]")
        for quote in (clean, quality, QUALITY, clean.replace("：", ":"), clean.rstrip("。")):
            with self.subTest(quote=quote):
                reply = {
                    "case": trial.case,
                    "answers": {
                        "integration": _answer(
                            trial, 2, evidence=[{"index": 1, "quote": ITERATION}]
                        ),
                        "compliance": _answer(trial, 1, evidence=[{"index": 2, "quote": quote}]),
                    },
                }
                fake = Mock(return_value=json.dumps(reply))
                result = evaluate_semantic_once(trial, client=fake)
                fake.assert_called_once()
                payload = json.loads(fake.call_args.args[1])
                self.assertEqual(payload["axes"]["compliance"]["evidence"][0]["quote"], clean)
                self.assertEqual(payload["axes"]["integration"]["evidence"][0]["quote"], ITERATION)
                self.assertEqual(result["lookup"]["2"]["lead_index"], 1)
                self.assertEqual(result["lookup"]["1"]["lead_index"], 2)
                self.assertEqual(result["axes"]["integration"]["estimate"], 2)
                row = result["axes"]["compliance"]
                if quote == clean:
                    self.assertEqual(row["estimate"], 1)
                else:
                    self.assertEqual(row["rejected"], "citation_mismatch")
                self.assertNotIn(
                    "公司", fake.call_args.args[1] + json.dumps(result, ensure_ascii=False)
                )

    def test_only_generic_subjects_and_business_headings_pass(self) -> None:
        for prefix in ("公司", "本公司", "我公司", "质量管理: 本公司", "质量控制方面：公司"):
            fake = Mock(return_value="{}")
            trial = _trial(_lead(prefix + "已建立质量管理体系", Dimension.COMPLIANCE))
            evaluate_semantic_once(trial, client=fake)
            fake.assert_called_once()
            self.assertIn("[匿名]已建立", fake.call_args.args[1])
        for private in (
            "某甲科技公\n司",
            "某乙有限公司",
            "某市科创路8号",
            "项目编号2026Y123",
            "公司地址：研发大道8号",
            "基金号123456",
            "作者：张某",
            "张某负责",
            "Wang Li",
            "John Doe",
            "https://example.invalid",
            "资料路径/内部/文件",
            "测试联系人",
            "李某",
            "作者单位",
            "项目代码",
            "张某等人",
            "测试部：张某",
        ):
            with self.subTest(private=private):
                fake = Mock()
                trial = _trial(_lead(f"{private}：本公司已建立质量管理体系", Dimension.COMPLIANCE))
                self.assertEqual(
                    evaluate_semantic_once(trial, client=fake)["error"], "no_candidates"
                )
                fake.assert_not_called()
                text = QUALITY.replace("检测中心", f"检测中心（{private}）")
                trial = _trial(_lead(text, Dimension.COMPLIANCE))
                self.assertEqual(
                    evaluate_semantic_once(trial, client=fake)["error"], "no_candidates"
                )
                fake.assert_not_called()

    def test_business_modifiers_and_first_person_keep_verbatim_evidence(self) -> None:
        self.assertTrue(
            _permitted("严格测试：针对材料改进需求，我们建立了多轮测试、验证、优化流程。")
        )
        self.assertTrue(_permitted("质量控制特点：[匿名]建立了符合ISO标准的质量管理体系。"))
        for dim, text in (
            (
                Dimension.INTEGRATION,
                "严谨的工艺验证：针对客户试样，我们建立了多轮试验、验证和优化流程。",
            ),
            (Dimension.COMPLIANCE, "检验优势：我们实施质量管理体系。"),
            (Dimension.COMPLIANCE, "工艺控制的优势：我们已经建立质量管理体系。"),
            (Dimension.COMPLIANCE, "检测特色：针对原料，我们已建立质量管理体系。"),
            (Dimension.COMPLIANCE, "严格的流程控制特点: [匿名]已建立质量管理体系。"),
        ):
            with self.subTest(text=text):
                trial = _trial(_lead(text, dim))
                fake = Mock(return_value=json.dumps({"case": trial.case, "answers": {}}))
                result = evaluate_semantic_once(trial, client=fake)
                fake.assert_called_once()
                self.assertFalse(result["error"])
                payload = json.loads(fake.call_args.args[1])
                self.assertEqual(payload["axes"][dim.value]["evidence"][0]["quote"], text)

    def test_business_heading_does_not_exempt_people_or_contacts(self) -> None:
        for prefix in (
            "严谨优势：我们",
            "内部介绍特点：我们",
            "测试王某优势：我们",
            "检测特色：陈某",
            "严格检测：[匿名]李某",
            "检验优势：本单位吴某某",
            "质量管理特点：针对原料，赵某",
            "质量管理特点：针对原料，我们赵某某",
            "严格测试：针对原料，我们，李某",
            "技术特点：针对原料，Wang Li",
            "技术特点：针对原料，邮箱test@example.invalid，我们",
            "工艺优势：针对原料，电话13800000000，我们",
            "流程特色：针对原料，https://example.invalid，我们",
            "检验优势：本单位：我们",
        ):
            with self.subTest(prefix=prefix):
                text = prefix + "建立了质量管理体系。"
                self.assertFalse(_permitted(text))
                fake = Mock()
                trial = _trial(_lead(text, Dimension.COMPLIANCE))
                self.assertEqual(
                    evaluate_semantic_once(trial, client=fake)["error"], "no_candidates"
                )
                fake.assert_not_called()

    def test_conservative_full_passage_suppression(self) -> None:
        for prefix in (
            "署 名张某",
            "张某、李某",
            "Authors John Doe",
            "Wang Li",
            "NSFC12345",
            "负责人甲乙",
            "基金项目",
            "项目批准号",
            "123456",
            "2025YZ45",
            "Ａ１２３",
            "path.invalid",
            "参考/私有/文件",
            "凭据",
            "x@y",
            "ID=xyz",
            "王某负责",
        ):
            with self.subTest(prefix=prefix):
                fake = Mock()
                report = evaluate_semantic_once(_trial(_lead(prefix + "，" + PAIR)), client=fake)
                self.assertEqual(report["error"], "no_candidates")
                fake.assert_not_called()
        trial = self.trial
        axis = next(a for a in trial.axes if a.candidates)
        for changed in (
            replace(axis, rules=((4, "secret/path"),)),
            replace(axis, candidates=(replace(axis.candidates[0], kind="论文资助索引"),)),
        ):
            result = evaluate_semantic_once(replace(trial, axes=(changed,)), client=Mock())
            self.assertEqual(result["error"], "no_candidates")

    def test_json_must_be_unique_strict_and_bound_to_active_axes(self) -> None:
        valid = _text(self.trial)
        for text in (
            "prefix" + valid,
            valid + valid,
            "~~~json\n" + valid + "\n~~~",
            valid.replace('"estimate": 4', '"estimate": 1, "estimate": 4'),
            valid.replace('"index": 1', '"index": NaN, "index": 1'),
            valid.replace('"estimate": 4', '"estimate": Infinity'),
            valid.replace('"estimate": 4', '"estimate": NaN'),
            "x" * 65537,
            {"not": "text"},
        ):
            reply = evaluate_semantic_once(self.trial, client=Mock(return_value=text))
            self.assertEqual(reply["error"], "invalid_json")
            self.assertEqual(reply["summary"]["review_only"], 0)
        for text in (
            "null",
            "[]",
            "{}",
            valid.replace(self.trial.case, "bad"),
            valid.replace("pain", "direction"),
        ):
            reply = evaluate_semantic_once(self.trial, client=Mock(return_value=text))
            self.assertEqual(reply["error"], "invalid_envelope")

    def test_existing_citation_and_anchor_checks_are_binding(self) -> None:
        trial = self.trial
        for change in (
            {"estimate": True},
            {"estimate": 5},
            {"reason": " "},
            {"evidence": [{"index": 1, "quote": PAIR[:-1]}]},
            {"evidence": [{"index": 2, "quote": PAIR}]},
            {"evidence": trial.prompt()["axes"]["pain"]["evidence"] * 2},
        ):
            result = evaluate_semantic_once(trial, client=Mock(return_value=_text(trial, **change)))
            self.assertEqual(result["summary"]["rejected"], 1)
            self.assertIsNone(result["axes"]["pain"]["estimate"])
            self.assertEqual(result["axes"]["pain"]["cited"], [])
        result = evaluate_semantic_once(
            trial, client=Mock(return_value=_text(trial, estimate=None, evidence=[]))
        )
        self.assertEqual(result["summary"]["abstained"], 1)

    def test_transport_once_fixed_temperature_and_scoped_budget(self) -> None:
        hook = Mock()
        client = create_semantic_client(
            _CONFIG, allow_network=True, max_requests=2, before_send=hook
        )
        other = _trial(opp_id="other")
        changed = _trial(_lead("测试部样品排队"))
        self.assertNotEqual(changed.case, self.trial.case)
        self.assertEqual(changed.opportunity_key, self.trial.opportunity_key)
        with patch.object(
            AsyncHttpClient,
            "post_json",
            side_effect=[_http(_text(self.trial)), _http(_text(other))],
        ) as post:
            first = evaluate_semantic_once(self.trial, client=client)
            duplicate = evaluate_semantic_once(changed, client=client)
            second = evaluate_semantic_once(other, client=client)
            exhausted = evaluate_semantic_once(_trial(opp_id="another"), client=client)
        self.assertEqual(post.await_count, 2)
        self.assertEqual(hook.call_count, 2)
        self.assertEqual(duplicate["error"], "already_attempted")
        self.assertEqual(exhausted["error"], "budget")
        self.assertFalse(any(duplicate["requests"].values()))
        self.assertFalse(any(exhausted["requests"].values()))
        self.assertEqual(first["instruction_sha256"], second["instruction_sha256"])
        self.assertNotEqual(first["input_sha256"], second["input_sha256"])
        self.assertEqual(_CONFIG.temperature, 1)
        self.assertTrue(_CONFIG.stream)
        for result, call in zip((first, second), post.await_args_list, strict=True):
            self.assertFalse(result["error"])
            self.assertEqual(result["summary"]["review_only"], 1)
            self.assertEqual(result["requests"], {"started": 1, "responded": 1, "simulated": 0})
            self.assertEqual(
                [x["event"] for x in result["audit"]],
                [
                    "upstream_request_queued",
                    "upstream_request_started",
                    "upstream_request_finished",
                ],
            )
            _, payload = call.args
            self.assertFalse(payload["stream"])
            self.assertEqual(payload["temperature"], 0)
            self.assertLessEqual(call.kwargs["timeout"], _CONFIG.timeout)
            for private in (_CONFIG.base_url, _CONFIG.api_key, "model.invalid", "Authorization"):
                self.assertNotIn(private, json.dumps([result, payload]))

    def test_bad_response_timeout_and_connection_never_retry_or_leak(self) -> None:
        private = "private-message"
        for response, error, count in (
            (TimeoutError(private), "timeout", 0),
            (ConnectionError(private), "connection", 0),
            (RuntimeError(private), "client_error", 0),
            (AsyncHttpError(private), "protocol", 0),
            (AsyncHttpError(private, status=503, body=private.encode()), "http", 1),
            (AsyncHttpResponse(200, body=private.encode()), "invalid_response", 1),
            (_http(_text(self.trial), "length"), "invalid_response", 1),
            (_http(private), "invalid_json", 1),
        ):
            client = create_semantic_client(_CONFIG, allow_network=True)
            with (
                self.subTest(error=error),
                patch.object(AsyncHttpClient, "post_json", side_effect=[response]) as post,
            ):
                report = evaluate_semantic_once(self.trial, client=client)
                repeated = evaluate_semantic_once(self.trial, client=client)
                self.assertEqual(report["error"], error)
                self.assertEqual(report["requests"]["started"], 1)
                self.assertEqual(report["requests"]["responded"], count)
                self.assertNotIn(private, json.dumps(report))
                self.assertEqual(repeated["error"], "already_attempted")
                post.assert_awaited_once()

    def test_host_veto_and_existing_research_scope_never_start(self) -> None:
        hook = Mock(side_effect=ModelBudgetExceeded(1, 1))
        client = create_semantic_client(_CONFIG, allow_network=True, before_send=hook)
        with patch.object(AsyncHttpClient, "post_json") as post:
            token = request_scope.set(Mock())
            try:
                self.assertEqual(
                    evaluate_semantic_once(self.trial, client=client)["error"], "invalid_scope"
                )
            finally:
                request_scope.reset(token)
            result = evaluate_semantic_once(self.trial, client=client)
            self.assertEqual(result["error"], "budget")
            self.assertFalse(any(result["requests"].values()))
            post.assert_not_called()
            hook.assert_called_once()

    def test_concurrent_duplicate_blocks_before_send(self) -> None:
        client = create_semantic_client(_CONFIG, allow_network=True, max_requests=2)
        with (
            patch.object(
                AsyncHttpClient, "post_json", return_value=_http(_text(self.trial))
            ) as post,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            futures = [
                pool.submit(evaluate_semantic_once, self.trial, client=client) for _ in range(2)
            ]
            results = [future.result() for future in futures]
        self.assertCountEqual([r["error"] for r in results], ["", "already_attempted"])
        post.assert_awaited_once()
