"""Independent, synthetic holdouts for the retrieval DAG and its fixed-input control."""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mca_harness import domain, util
from mca_harness.app import _frozen_publication_views, _open_run
from mca_harness.config import load_config
from mca_harness.evidence.gap import G_MISSING_DIMENSION
from mca_harness.runtime.context import PlanningContext
from mca_harness.runtime.planner import LlmConfig, LlmPlanner
from mca_harness.runtime.read_ranking import ReadCandidate, reorder_read_candidates
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.runtime.scheduling import dispatch_request
from mca_harness.store import open_store
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.bocha import BochaSearchConnector
from mca_harness.tools.connectors.crossref import CrossrefConnector
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from mca_harness.tools.web_search import BOCHA_ENDPOINT

NOW = "2026-07-09T09:00:00Z"
DATE = "2026-06-11"
PERSON = "宛澄"
BYLINE = "Avelo Doran"
UNIT = "虚构衡浪学院"
OTHER_UNIT = "虚构潮信学院"
ROOT = "https://holdout-wave.edu.cn/notices/"
NOISE = ROOT + "cafeteria-delivery.html"
CONTROL = ROOT + "heated-stage-interlock.html"
WEAK = ROOT + "planning-summary.html"
TOPIC = ROOT + "specimen-queue.html"
DOI = "10.5555/holdout-wave-correct"
HOMONYM = "10.5555/holdout-wave-homonym"
CONFUSER = "10.5555/holdout-wave-coauthor"
GAP = "样品接收单与实验室运行"

CAMPUS = {
    NOISE: ("食堂配送采购招标公告", "餐饮经营配送合同。"),
    CONTROL: ("低温实验室门禁和联锁验收", "项目验收记录。"),
    WEAK: ("业务建设项目周报", "通用数字化计划与例会时间。"),
    TOPIC: ("中心试点项目简讯", "Specimen receipt and turnaround time pilot."),
}


def campus_row(url: str) -> dict[str, str]:
    title, summary = CAMPUS[url]
    return {
        "url": url,
        "name": f"{UNIT}{title}",
        "summary": summary,
        "siteName": UNIT,
        "datePublished": DATE,
    }


def work(doi: str, *, unit: str, author: str = PERSON, coauthor: bool = False) -> dict:
    authors = [{"family": author, "affiliation": [{"name": unit}]}]
    if coauthor:
        authors.append({"family": "邬沅", "affiliation": [{"name": UNIT}]})
    return {
        "DOI": doi,
        "title": ["Low-temperature impedance of layered oxide coupons"],
        "issued": {"date-parts": [[2026, 6, 11]]},
        "type": "journal-article",
        "author": authors,
        "abstract": "<p>Impedance spectra were compared for coupons.</p>",
    }


def trial(
    scenario: str,
    *,
    limit: int = 2,
    model: str = "none",
    baseline: bool = False,
    attempt_limit: int = 3,
    config_dir: Path = Path("config"),
) -> dict[str, Any]:
    """Run actual round collection with a prequeued search and only local transport."""
    calls: list[str] = []
    model_calls: list[dict] = []
    pages = {
        "campus": (NOISE, CONTROL),
        "semantic": (WEAK, TOPIC),
    }.get(scenario, ())
    paper_author = BYLINE if scenario == "route" else PERSON
    papers = {
        HOMONYM: work(HOMONYM, unit=OTHER_UNIT, author=paper_author),
        CONFUSER: work(CONFUSER, unit=OTHER_UNIT, author=paper_author, coauthor=True),
        DOI: work(DOI, unit=UNIT, author=paper_author),
    }

    def respond(request: HttpRequest) -> HttpResponse:
        calls.append(request.url)
        if request.url == BOCHA_ENDPOINT:
            payload = {"data": {"webPages": {"value": [campus_row(url) for url in pages]}}}
        elif request.url.startswith("https://api.crossref.org/works?"):
            author = parse_qs(urlsplit(request.url).query).get("query.author", [""])[0]
            payload = {
                "message": {
                    "items": list(papers.values())
                    if scenario != "route" or author == BYLINE
                    else [],
                },
            }
        elif request.url.startswith("https://api.crossref.org/works/"):
            payload = {"message": papers[request.url.split("/works/", 1)[1]]}
        elif request.url in pages:
            title, summary = CAMPUS[request.url]
            html = (
                f"<html><title>{UNIT}{title}</title><body><article><h1>{title}</h1>"
                f"<p>发布日期：{DATE}</p><p>{UNIT}公开动态。</p>"
                f"<p>{summary} 本页仅说明安排和适用范围，正文未列人员署名。</p>"
                * 7
                + "</article></body></html>"
            )
            return HttpResponse(
                200,
                html.encode(),
                {"Content-Type": "text/html"},
                request.url,
            )
        else:
            raise AssertionError(f"unexpected simulated endpoint {request.url}")
        return HttpResponse(200, json.dumps(payload, ensure_ascii=False).encode())

    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        snapshot_dir = directory / "config_snapshot"
        shutil.copytree(config_dir, snapshot_dir)
        thresholds_file = snapshot_dir / "thresholds.v1.json"
        thresholds = json.loads(thresholds_file.read_text(encoding="utf-8"))
        thresholds["budgets"].update(
            complete_q_coverage=False,
            requests_per_opportunity=limit,
            requests_per_run=limit,
            read_tasks_per_round=1,
            read_tasks_per_observation=1,
            card_attempts_max=attempt_limit,
        )
        thresholds_file.write_text(json.dumps(thresholds), encoding="utf-8")
        config = load_config(snapshot_dir, device_table_path=None)
        store = open_store(directory / "ledger.sqlite")
        transport = scheduled_transport(respond)
        registry = ToolRegistry(
            config,
            config.policy,
            store,
            {
                "search": BochaSearchConnector(api_key="offline", transport=transport),
                "crossref": CrossrefConnector(transport=transport),
                "reader": DocumentReaderConnector(policy=config.policy, transport=transport),
            },
            transport_accounting=True,
            sleep=lambda _: None,
        )
        planner = (
            None
            if model == "none"
            else LlmPlanner(
                config,
                LlmConfig("https://model.invalid/v1", "", "local"),
            )
        )
        try:
            run = domain.Run("R-holdout", NOW[:10], config_digest=config.digest, created_at=NOW)
            entity = domain.Entity(
                "E-holdout",
                run.run_id,
                domain.Track.ACADEMIC,
                PERSON,
                primary_unit=UNIT,
            )
            opp = domain.Opportunity(
                "O-holdout",
                run.run_id,
                entity.entity_id,
                entity.track,
                UNIT,
                "层状氧化物",
            )
            store.create_run(run)
            store.add_entity(entity)
            store.add_opportunity(opp)
            is_paper = scenario in {"paper", "route"}
            task = domain.QueryTask(
                "QT-holdout",
                run.run_id,
                opp.opportunity_id,
                "Q02" if is_paper else "Q28",
                GAP,
                "search_papers" if is_paper else "search_records",
                ("S04",) if is_paper else ("S29",),
                idempotency_key="fixed",
                params={"query": PERSON, "filters": {"author_name": PERSON, "institution": UNIT}}
                if is_paper
                else {"query": GAP, "max_results": 8},
                created_at=NOW,
                updated_at=NOW,
            )
            store.add_task(task)
            if scenario == "route":
                profile = f"{UNIT}师资队伍\n{PERSON}\n{PERSON} ({BYLINE})\n现任{UNIT}研究员。"
                profile_task = domain.QueryTask(
                    "QT-profile",
                    run.run_id,
                    opp.opportunity_id,
                    "READ",
                    "official byline",
                    "read_document",
                    ("S29",),
                    idempotency_key="profile",
                    status=domain.TaskStatus.DONE,
                )
                doc = domain.DocumentVersion(
                    "D-profile",
                    run.run_id,
                    "S29",
                    "https://holdout-wave.edu.cn/faculty/doran.html",
                    publisher=UNIT,
                    title=f"{PERSON} - {UNIT}教师主页",
                    publish_date=DATE,
                    access_level=domain.AccessLevel.ARTICLE_TEXT,
                    content_fingerprint=util.sha256_text(profile),
                )
                store.add_task(profile_task)
                store.record_observation(
                    domain.ToolObservation(
                        "OB-profile",
                        run.run_id,
                        opp.opportunity_id,
                        profile_task.task_id,
                        "read_document",
                        document_ids=(doc.document_id,),
                        read_at=NOW,
                        request_count=0,
                    ),
                    (doc,),
                    {doc.document_id: profile},
                )
                store.save_gaps(
                    [
                        domain.Gap(
                            "G-direction",
                            run.run_id,
                            opp.opportunity_id,
                            G_MISSING_DIMENSION,
                            "Verify the physical methods",
                            dimension=domain.Dimension.DIRECTION,
                            suggested_cards=("Q02",),
                        )
                    ]
                )
                store.add_task(replace(task, task_id="QT-second", idempotency_key="second"))
            runner = ResearchRunner(
                config=config,
                store=store,
                registry=registry,
                planner=planner,
                clock=lambda: NOW,
                max_workers=1,
                **({"read_ranking": "baseline"} if baseline else {}),
            )
            if scenario == "route" and hasattr(runner, "low_yield_routing"):
                runner.low_yield_routing = True
            runner._install_model_budget_hook(run.run_id, opp.opportunity_id)

            def chat(_system: str, payload: str, **_kwargs: Any) -> dict:
                request = json.loads(payload)
                candidate_review = "candidates" in request

                def fake_send(_timeout: float | None) -> dict:
                    if candidate_review:
                        if model == "error":
                            raise ConnectionError("offline model failure")
                        return {"selected": 2}
                    document = request["documents"][0]
                    return {
                        "claims": [
                            domain.ClaimProposal(
                                "PAIN-BASELINE",
                                domain.Dimension.PAIN,
                                "虚构的已核积压",
                                "宛澄实验组连续八周积压三百批，超出承诺时限。",
                                "paragraph 1",
                                document["document_id"],
                                source_id="S29",
                                applicable_unit=UNIT,
                                proposed_anchor=5,
                            ).to_dict()
                        ]
                    }

                if candidate_review:
                    model_calls.append(request)
                return dispatch_request(
                    planner._request_scope,
                    "model.invalid",
                    fake_send,
                    resource="model",
                    before_send=planner._model_call_hook,
                )

            errors: list[str] = []
            with patch.object(planner, "_chat", side_effect=chat) if planner else nullcontext():
                runner._collect_round(run, opp, entity, 1, now=NOW, errors=errors)
            if scenario == "route":
                runner._run_evidence_followups(
                    run,
                    opp,
                    entity,
                    2,
                    now=NOW,
                    errors=errors,
                    open_gaps_only=True,
                )
            result = runner._freeze(
                run,
                opp,
                entity,
                stop_reason=domain.RC.S_REVIEWABLE,
                rounds=1,
                errors=errors,
            )
            snapshot = runner._freeze_snapshot(run.run_id, now=NOW)
            observations = store.list_observations(run.run_id, opp.opportunity_id)
            tasks = store.list_tasks(opp.opportunity_id, run.run_id)
            claims = store.list_claims(opp.opportunity_id, run.run_id)
            events = store.list_events(run.run_id, opportunity_id=opp.opportunity_id)
            search_items = [
                item for obs in observations if obs.tool == task.tool for item in obs.items
            ]
            accepted = [claim for claim in claims if claim.status == domain.ClaimStatus.ACCEPTED]
            documents = runner._documents(run.run_id)
            bodies = [
                doc.url
                for doc in documents.values()
                if doc.access_level == domain.AccessLevel.ARTICLE_TEXT
                and bool(store.get_verified_document_text(doc.document_id))
            ]
            budget = store.budget_used(run.run_id, opp.opportunity_id)
            starts = [
                event["payload"]["resource"]
                for event in events
                if event["event_type"] == "upstream_request_started"
            ]
        finally:
            registry.close()
            store.close()
        recovered_config, recovered_store, recovered_run = _open_run(directory)
        try:
            recovered, _ = _frozen_publication_views(
                recovered_config,
                recovered_store,
                recovered_run,
            )
            assert recovered.snapshot_id == snapshot.snapshot_id
            assert recovered.payload["scores"] == snapshot.payload["scores"]
        finally:
            recovered_store.close()
        return {
            "candidates": [item.identifiers.get("doi") or item.url for item in search_items],
            "affiliations": {
                item.identifiers["doi"]: item.identifiers.get("author_affiliation_status")
                for item in search_items
                if item.identifiers.get("doi")
            },
            "reads": [
                row.params["url"]
                for row in tasks
                if row.tool == "read_document" and "url" in row.params
            ],
            "bodies": bodies,
            "documents": len(documents),
            "document_access": [doc.access_level.value for doc in documents.values()],
            "accepted": len(accepted),
            "accepted_keys": [claim.judgment_key for claim in accepted],
            "coverage": result.score.coverage,
            "formal_score": result.score.s,
            "calls": calls,
            "model_payloads": model_calls,
            "request_starts": starts,
            "external": budget["requests"],
            "model": budget.get("model_calls", 0),
            "errors": errors,
            "not_accepted": [claim.reason_code for claim in claims if claim not in accepted],
            "route_outcomes": {
                obs.task_id: obs.actual_params["retrieval_route_outcomes"]
                for obs in observations
                if "retrieval_route_outcomes" in obs.actual_params
            },
            "relevance": [
                event["payload"]["outcome"]
                for event in events
                if event["payload"].get("kind") == "retrieval_relevance"
                and "outcome" in event["payload"]
            ],
        }


class RetrievalDAGAcceptance(unittest.TestCase):
    def test_scheduled_campus_read_budget_and_snapshot(self) -> None:
        outcome = trial("campus")
        self.assertEqual(outcome["candidates"], [NOISE, CONTROL], outcome)
        self.assertEqual(outcome["reads"], [CONTROL], outcome)
        self.assertEqual(outcome["bodies"], [CONTROL], outcome)
        self.assertEqual(outcome["calls"], [BOCHA_ENDPOINT, CONTROL], outcome)
        self.assertEqual(outcome["request_starts"], ["external", "external"], outcome)
        self.assertEqual(outcome["external"], 2, outcome)
        self.assertEqual(outcome["accepted"], 0, outcome)
        self.assertEqual(outcome["coverage"], 0, outcome)
        self.assertIsNone(outcome["formal_score"], outcome)
        self.assertIn("excluded_campus_context", outcome["relevance"], outcome)

    def test_scheduled_topic_review_reaches_body_and_failure_preserves_fallback(self) -> None:
        # The fixed reply selects slot two in the original search order.
        selected = trial("semantic", model="select", baseline=True)
        failed = trial("semantic", model="error", baseline=True)
        self.assertEqual(selected["candidates"], [WEAK, TOPIC], selected)
        self.assertEqual(selected["bodies"], [TOPIC], selected)
        self.assertEqual(failed["bodies"], [WEAK], failed)
        self.assertIn("fallback_model_error", failed["relevance"], failed)
        for outcome in (selected, failed):
            self.assertEqual((outcome["external"], outcome["model"]), (2, 2), outcome)
            self.assertCountEqual(
                outcome["request_starts"],
                ["external", "model", "external", "model"],
            )
            self.assertEqual(outcome["not_accepted"], ["R_QUOTE_NOT_FOUND"], outcome)
            self.assertEqual((outcome["accepted"], outcome["coverage"]), (0, 0), outcome)
            self.assertIsNone(outcome["formal_score"], outcome)
            self.assertNotIn(UNIT, repr(outcome["model_payloads"]))
            self.assertNotIn(ROOT, repr(outcome["model_payloads"]))

    def test_scheduled_request_exhaustion_does_not_read_or_score(self) -> None:
        outcome = trial("campus", limit=1)
        self.assertEqual(outcome["calls"], [BOCHA_ENDPOINT], outcome)
        self.assertEqual(outcome["request_starts"], ["external"], outcome)
        self.assertEqual(outcome["external"], 1, outcome)
        self.assertEqual(outcome["bodies"], [], outcome)
        self.assertEqual(outcome["accepted"], 0, outcome)

    def test_crossref_same_name_and_separate_coauthor_do_not_qualify(self) -> None:
        outcome = trial("paper")
        self.assertEqual(outcome["affiliations"].get(DOI), "matched", outcome)
        for extension in (HOMONYM, CONFUSER):
            self.assertNotEqual(outcome["affiliations"].get(extension), "matched", outcome)
            self.assertFalse(any(extension in url for url in outcome["reads"]), outcome)
        self.assertEqual(len(outcome["reads"]), 1, outcome)
        self.assertIn(DOI, outcome["reads"][0], outcome)
        self.assertEqual(outcome["external"], 2, outcome)

    def test_low_yield_route_uses_current_same_opportunity_byline(self) -> None:
        outcome = trial("route", limit=4)
        searches = [
            parse_qs(urlsplit(url).query)["query.author"][0]
            for url in outcome["calls"]
            if url.startswith("https://api.crossref.org/works?")
        ]
        self.assertEqual(searches, [PERSON, PERSON, BYLINE], outcome)
        self.assertEqual(outcome["external"], 4, outcome)
        self.assertIn(DOI, outcome["reads"][-1], outcome)
        self.assertNotIn(HOMONYM, outcome["reads"][-1], outcome)
        self.assertNotIn(CONFUSER, outcome["reads"][-1], outcome)

    def test_low_yield_route_respects_request_and_card_attempt_reserves(self) -> None:
        for request_cap, card_cap in ((3, 3), (4, 2)):
            with self.subTest(request_cap=request_cap, card_cap=card_cap):
                outcome = trial("route", limit=request_cap, attempt_limit=card_cap)
                self.assertEqual(outcome["external"], 2, outcome)
                self.assertEqual(outcome["candidates"], [], outcome)
                self.assertEqual(outcome["reads"], [], outcome)

    def test_gap_search_protects_first_author_and_lot_component(self) -> None:
        from mca_harness.runtime.gap_search import build_gap_search

        run = domain.Run("RG", NOW[:10])
        entity = domain.Entity("EG", "RG", domain.Track.ACADEMIC, PERSON, primary_unit=UNIT)
        opp = domain.Opportunity("OG", "RG", "EG", entity.track, UNIT, "层状氧化物")
        config = load_config(Path("config"))
        gap = domain.Gap(
            "GG",
            "RG",
            "OG",
            G_MISSING_DIMENSION,
            "Physical workflow",
            dimension=domain.Dimension.DIRECTION,
        )
        context = PlanningContext(
            run,
            opp,
            entity,
            "planning",
            0,
            gaps=(gap,),
            available_cards=(config.cards["Q02"], config.cards["Q03"]),
        )
        first = {
            route[0] for target in build_gap_search(context, config) for route in target.routes
        }
        self.assertEqual(first, {"Q03"})
        lot_bound = replace(context, opportunity=replace(opp, project_ref="CZ-71", lot_ref="17"))
        self.assertEqual(build_gap_search(lot_bound, config), ())
        cross_opportunity = replace(context, gaps=(replace(gap, opportunity_id="OG-neighbor"),))
        self.assertEqual(build_gap_search(cross_opportunity, config), ())

    def test_industry_bilingual_candidate_ranking_component(self) -> None:
        outcome = industry_ranking()
        self.assertEqual(outcome["read_slot"], "semantic", outcome)
        self.assertEqual(outcome["foreign_skip"], "other_unit", outcome)
        self.assertEqual(outcome["foreign_boost"], 0, outcome)


def industry_ranking() -> dict:
    entity = domain.Entity(
        "EI",
        "RI",
        domain.Track.INDUSTRY,
        "虚构弦波仪器有限公司",
        primary_unit="北滩验证站",
    )
    opp = domain.Opportunity("OI", "RI", "EI", entity.track, "北滩验证站", "粉末冶金")
    task = domain.QueryTask("TI", "RI", "OI", "Q28", "收样登记 处理周期", "search_records")
    candidates: list[ReadCandidate] = []
    for key, title, unit in (
        ("calendar", "Calibration calendar", "北滩验证站"),
        ("semantic", "Specimen receipt and release wait", "北滩验证站"),
        ("foreign", "收样登记 处理周期 Specimen receipt", "南滩验证站"),
    ):
        item = domain.ObservationItem(
            key,
            title,
            source_id="S29",
            url=f"https://industry.invalid/{key}",
            publish_date=DATE,
            identifiers={"execution_unit": unit},
        )
        candidates.append((0.0, False, 0, item, "other"))
    ordered, preferences = reorder_read_candidates(
        candidates,
        {0: task},
        entity=entity,
        opportunity=opp,
        cutoff=NOW[:10],
    )
    foreign = preferences[0, "S29", candidates[-1][3].url]
    return {
        "read_slot": ordered[0][3].item_id,
        "foreign_skip": getattr(foreign, "hybrid_skip_reason", None),
        "foreign_boost": getattr(foreign, "hybrid_boost", None),
    }


if __name__ == "__main__":
    if sys.argv[1:] == ["--measure"]:
        rows = {
            name: trial(scenario, limit=limit, model=model)
            for name, scenario, limit, model in (
                ("campus", "campus", 2, "none"),
                ("budget", "campus", 1, "none"),
                ("semantic", "semantic", 2, "select"),
                ("failure", "semantic", 2, "error"),
                ("paper", "paper", 2, "none"),
                ("route", "route", 4, "none"),
            )
        }
        rows["industry_component"] = industry_ranking()
        print(json.dumps(rows, ensure_ascii=True))
    else:
        unittest.main()
