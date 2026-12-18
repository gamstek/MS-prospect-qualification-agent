"""Synthetic Q-card discovery, budgeted review and exact original reads."""

import json
from dataclasses import replace
from typing import Any
from unittest.mock import patch

from mca_harness import domain
from mca_harness.events import EventType
from mca_harness.runtime.candidate_review import KIND, POOL, SOURCE, selected_index
from mca_harness.runtime.planner import LlmConfig, LlmPlanner
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import dispatch_request
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import BOCHA_ENDPOINT
from tests.test_acceptance import NOW, AcceptanceBase

UNIT = "合成大学"
PERSON = "测试研究者"
ISSUER = "合成材料股份有限公司"
CAMPUS_URL = "https://synthetic.edu.cn/news/notice.html"
ISSUER_URL = "https://ghtech.com/news/notice.html"
STRONG_URL = "https://synthetic.edu.cn/news/laboratory.html"
PUBLISHED = "2026-05-06"


def page(url: str, title: str, summary: str, *, site: str = UNIT) -> dict[str, str]:
    return {
        "url": url,
        "name": title,
        "summary": summary,
        "siteName": site,
        "datePublished": PUBLISHED,
    }


class CandidateReviewTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.pages = [
            page(
                CAMPUS_URL,
                "重要进展",
                (
                    "表征仪器进入试点运行，样品准备和复测。"
                    "代号仅本地保留，联系 fake.user@example.invalid。"
                ),
            )
        ]
        self.reply: object = {"selected": 1}
        self.failure = False
        self.redirect = ""
        transport = scheduled_transport(self.http)
        self.registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "search": BochaSearchConnector(api_key="local-fixture", transport=transport),
                "reader": DocumentReaderConnector(policy=self.config.policy, transport=transport),
            },
            transport_accounting=True,
            sleep=lambda _: None,
        )
        self.planner = LlmPlanner(self.config, LlmConfig("https://model.invalid/v1", "", "fixture"))
        self.runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=self.registry,
            planner=self.planner,
            clock=lambda: NOW,
            max_workers=1,
        )
        mock = patch.object(self.planner, "_chat", self.model)
        mock.start()
        self.addCleanup(mock.stop)
        self.entity, self.opp = self.add_entity(name=PERSON, unit=UNIT)
        self.runner._install_model_budget_hook(self.run.run_id, self.opp.opportunity_id)

    def http(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        if request.url == BOCHA_ENDPOINT:
            return HttpResponse(
                200, json.dumps({"data": {"webPages": {"value": self.pages}}}).encode()
            )
        self.assertIn(request.url, {CAMPUS_URL, ISSUER_URL, STRONG_URL})
        if self.redirect:
            self.assertIsNotNone(request.redirect_allowed)
            self.assertFalse(request.redirect_allowed(self.redirect))
            return HttpResponse(302, b"", {"Location": self.redirect}, request.url)
        topic = "材料表征仪器试点运行"
        publisher = UNIT if request.url != ISSUER_URL else ISSUER
        text = (
            f"<html><title>{topic} - {publisher}</title><body>"
            f"<article><h1>{topic}</h1><p>{publisher}</p>"
            + "<p>试点运行期间对合成陶瓷样品做重复表征并跟踪结果。</p>" * 15
            + f"<p>发布日期：{PUBLISHED}</p></article></body></html>"
        )
        return HttpResponse(200, text.encode(), {"Content-Type": "text/html"}, request.url)

    def model(self, system: str, payload: str, *, max_tokens: int, timeout: float) -> Any:
        self.assertLessEqual(max_tokens, 128)
        self.assertNotIn(PERSON, system + payload)
        self.assertNotIn(UNIT, payload)
        self.assertNotIn(ISSUER, payload)
        self.assertNotIn("fake.user", payload)
        self.assertNotIn("仅本地保留", payload)
        self.assertNotIn("http", payload)
        self.requests.append(json.loads(payload))

        def respond(_: float | None) -> object:
            if self.failure:
                raise ConnectionError("fixture")
            return self.reply

        return dispatch_request(
            self.planner._request_scope,
            "model.invalid",
            respond,
            resource="model",
            before_send=self.planner._model_call_hook,
        )

    def search(self, card: str = "Q27") -> Any:
        task = domain.QueryTask(
            f"T-{self.opp.opportunity_id}-{card}",
            self.run.run_id,
            self.opp.opportunity_id,
            card,
            "核对实验室建设",
            "search_records",
            (SOURCE,),
            params={"query": "样品检测 能力提升", "max_results": 8},
            idempotency_key=f"fixture-{self.opp.opportunity_id}-{card}",
            created_at=NOW,
            updated_at=NOW,
        )
        self.ledger.add_task(task)
        errors: list[str] = []
        (result,) = self.runner._execute_tasks(
            [task],
            self.run,
            self.opp,
            self.entity,
            0,
            now=NOW,
            errors=errors,
        )
        self.assertEqual(errors, [])
        return result

    def read_tasks(self, *executions: Any, limit: int = 1) -> list[domain.QueryTask]:
        return self.runner._auto_read_tasks(
            executions,
            self.run,
            self.opp,
            self.entity,
            now=NOW,
            max_reads=limit,
        )

    def read(self, task: domain.QueryTask) -> Any:
        errors: list[str] = []
        (result,) = self.runner._execute_tasks(
            [task],
            self.run,
            self.opp,
            self.entity,
            0,
            now=NOW,
            errors=errors,
        )
        self.assertEqual(errors, [])
        return result

    def audit(self) -> list[dict[str, Any]]:
        return [
            entry["payload"]
            for entry in self.ledger.list_events(
                self.run.run_id,
                opportunity_id=self.opp.opportunity_id,
                event_type=EventType.SEMANTIC_REVIEW,
            )
            if entry["payload"].get("kind") == KIND
        ]

    def bind_issuer(self) -> None:
        self.entity, self.opp = self.add_entity(
            track=domain.Track.INDUSTRY,
            name=ISSUER,
            unit=ISSUER,
        )
        original = self.add_document(
            text=f"{ISSUER}2025年年度报告\n公司网址 ghtech.com\n证券代码 600100\n",
            title=f"{ISSUER}2025年年度报告",
            doc_type=domain.DocType.ANNUAL_REPORT,
            source_id="S11",
            url="https://static.cninfo.com.cn/finalpage/report.PDF",
        )
        prior = domain.QueryTask(
            "T-prior",
            self.run.run_id,
            self.opp.opportunity_id,
            "READ",
            "",
            "read_document",
            ("S11",),
            idempotency_key="prior-read",
            created_at=NOW,
            updated_at=NOW,
        )
        self.ledger.add_task(prior)
        self.ledger.record_observation(
            domain.ToolObservation(
                "O-prior",
                self.run.run_id,
                self.opp.opportunity_id,
                prior.task_id,
                prior.tool,
                document_ids=(original.document_id,),
                request_count=1,
                created_at=NOW,
            )
        )
        self.runner._install_model_budget_hook(self.run.run_id, self.opp.opportunity_id)

    def test_batch_reopens_one_original_without_adding_hits_or_claims(self) -> None:
        neighbor = "https://synthetic.edu.cn/news/alternate.html"
        self.pages.insert(0, page(neighbor, "动态", "样品检测培训及参观"))
        self.reply = {"selected": 2}
        search = self.search()
        obs = search.observation
        self.assertEqual(obs.items, ())
        self.assertEqual(obs.per_source[SOURCE]["count"], 0)
        self.assertEqual(obs.request_count, 1)
        self.assertEqual(len(obs.actual_params[POOL]), 2)
        (task,) = self.read_tasks(search)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(len(self.requests[0]["candidates"]), 2)
        self.assertEqual(task.params["url"], CAMPUS_URL)
        self.assertEqual(task.depends_on, (obs.task_id,))
        self.assertEqual(self.audit()[-1]["selected"]["read_task_id"], task.task_id)
        self.assertEqual(self.audit()[-1]["model_requests"], 1)
        self.assertEqual(self.read_tasks(search), [])
        result = self.read(task)
        (doc,) = result.documents
        self.assertEqual(doc.identifiers[KIND]["candidate_id"], task.params[KIND]["candidate_id"])
        self.assertEqual(doc.identifiers["candidate_scope"], "institution_lead")
        used = self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id)
        self.assertEqual(used["model_calls"], 1)
        self.assertEqual(used["requests"], 2)
        self.assertEqual(self.calls, [BOCHA_ENDPOINT, CAMPUS_URL])
        self.assertEqual(self.ledger.list_claims(self.opp.opportunity_id, self.run.run_id), [])

    def test_regular_hit_keeps_full_slot(self) -> None:
        self.pages.append(page(STRONG_URL, f"{PERSON}实验室立项", f"{UNIT}材料检测设备改造"))
        search = self.search()
        self.assertEqual(len(search.observation.items), 1)
        self.assertEqual(len(search.observation.actual_params[POOL]), 1)
        (task,) = self.read_tasks(search, limit=1)
        self.assertEqual(task.params["url"], STRONG_URL)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.audit(), [])

    def test_disclosed_company_site_is_available_on_q08_and_q27(self) -> None:
        self.bind_issuer()
        self.pages = [page(ISSUER_URL, "业务动态", "样品检测和复测投入使用", site=ISSUER)]
        for card in ("Q08", "Q27"):
            with self.subTest(card=card):
                search = self.search(card)
                (candidate,) = search.observation.actual_params[POOL]
                self.assertEqual(candidate["publisher"], "issuer_website")
                self.assertEqual(search.observation.items, ())
        (task,) = self.read_tasks(search)
        self.assertEqual(task.params["url"], ISSUER_URL)
        (original,) = self.read(task).documents
        self.assertEqual(original.identifiers[KIND]["search_task_id"], search.observation.task_id)

    def test_conflicting_publishers_scopes_and_access_never_enter_pool(self) -> None:
        self.pages = [
            page(CAMPUS_URL, "业务动态", "星尘大学样品检测改造"),
            page(CAMPUS_URL, "业务动态", "异地校区样品检测改造"),
            page(CAMPUS_URL, "业务动态", "样品检测改造，禁止联系"),
            page(CAMPUS_URL, "业务动态", "样品检测改造，登录后查看"),
            page(CAMPUS_URL, "业务动态", "标包二样品检测改造"),
            page(CAMPUS_URL, "业务动态", "样品检测改造", site="星尘大学"),
            page(CAMPUS_URL + "?token=local-fixture", "业务动态", "样品检测改造"),
            page("https://unknown.invalid/item.html", "业务动态", "样品检测改造"),
        ]
        search = self.search()
        self.assertNotIn(POOL, search.observation.actual_params)
        self.assertEqual(self.read_tasks(search), [])

    def test_abstention_and_no_model_have_identical_original_reads(self) -> None:
        search = self.search()
        self.reply = {"selected": None}
        self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.calls, [BOCHA_ENDPOINT])
        self.assertEqual(self.audit()[-1]["outcome"], "abstained")
        self.assertEqual(self.audit()[-1]["model_requests"], 1)

        self.entity, self.opp = self.add_entity(name=PERSON, unit=UNIT)
        search = self.search()
        with patch.object(self.planner, "_model_call_hook", None):
            self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.calls, [BOCHA_ENDPOINT, BOCHA_ENDPOINT])
        self.assertEqual(self.audit()[-1]["outcome"], "fallback_no_budgeted_model")
        self.assertEqual(self.audit()[-1]["model_requests"], 0)

    def test_frozen_candidates_use_same_caps_with_and_without_review(self) -> None:
        control = self.search()
        with patch.object(self.planner, "_model_call_hook", None):
            self.assertEqual(self.read_tasks(control), [])
        control_used = self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id)

        self.entity, self.opp = self.add_entity(name=PERSON, unit=UNIT)
        self.runner._install_model_budget_hook(self.run.run_id, self.opp.opportunity_id)
        trial = self.search()
        self.assertEqual(
            trial.observation.actual_params[POOL],
            control.observation.actual_params[POOL],
        )
        self.assertEqual(trial.observation.items, control.observation.items)
        (task,) = self.read_tasks(trial)
        self.assertEqual(len(self.read(task).documents), 1)
        trial_used = self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id)
        self.assertEqual(trial_used["requests"] - control_used["requests"], 1)
        self.assertEqual(trial_used["model_calls"] - control_used.get("model_calls", 0), 1)

    def test_first_request_and_model_reserves_are_preserved(self) -> None:
        search = self.search()
        with patch.object(self.runner, "_q_spare_requests", return_value=0):
            self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.audit(), [])
        limit = self.runner.enforcer.model_calls_per_opportunity
        self.ledger.add_budget(self.run.run_id, self.opp.opportunity_id, "model_calls", limit - 2)
        self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.audit()[-1]["outcome"], "fallback_model_reserve")
        self.assertEqual(self.requests, [])

    def test_transport_error_spends_one_model_request_and_falls_back(self) -> None:
        self.failure = True
        search = self.search()
        self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.audit()[-1]["outcome"], "fallback_model_error")
        self.assertEqual(self.audit()[-1]["model_requests"], 1)
        self.assertEqual(self.calls, [BOCHA_ENDPOINT])

    def test_scope_is_rechecked_and_redirects_cannot_change_candidate(self) -> None:
        search = self.search()
        (task,) = self.read_tasks(search)
        forged = replace(task, params={**task.params, "url": STRONG_URL})
        result = self.registry.execute(forged, self.opp, self.entity, now=NOW)
        self.assertEqual(result.observation.stop_reason, domain.RC.P_DEPENDENCY_UNMET)
        self.assertEqual(self.calls, [BOCHA_ENDPOINT])

        self.redirect = STRONG_URL
        result = self.read(task)
        self.assertFalse(result.documents)
        self.assertEqual(self.calls, [BOCHA_ENDPOINT, CAMPUS_URL])

    def test_invalid_model_output_cannot_name_a_url(self) -> None:
        for result in (
            {"selected": True},
            {"selected": 2},
            [1],
            {"selected": 1, "url": CAMPUS_URL},
            {"selected": CAMPUS_URL},
        ):
            with self.subTest(result=result):
                self.assertEqual(selected_index(result, 1), (None, "invalid_output"))

    def test_prior_source_refusal_and_site_scope_disable_review(self) -> None:
        search = self.search()
        with patch.object(
            self.ledger, "external_request_activity", return_value=({}, frozenset({"bocha"}))
        ):
            self.assertEqual(self.read_tasks(search), [])
        scoped = replace(self.opp, site="另一地点")
        self.assertEqual(
            self.runner._auto_read_tasks(
                [search],
                self.run,
                scoped,
                self.entity,
                now=NOW,
                max_reads=1,
            ),
            [],
        )
        prior = domain.QueryTask(
            "T-refused",
            self.run.run_id,
            self.opp.opportunity_id,
            "READ",
            "",
            "read_document",
            (SOURCE,),
            idempotency_key="refused-read",
            created_at=NOW,
            updated_at=NOW,
        )
        self.ledger.add_task(prior)
        self.ledger.record_observation(
            domain.ToolObservation(
                "O-refused",
                self.run.run_id,
                self.opp.opportunity_id,
                prior.task_id,
                prior.tool,
                status=domain.ObsStatus.BLOCKED,
                actual_params={"url": STRONG_URL},
                stop_reason="ACCESS_DENIED",
                request_count=1,
                created_at=NOW,
            )
        )
        self.assertEqual(self.read_tasks(search), [])
        self.assertEqual(self.requests, [])
