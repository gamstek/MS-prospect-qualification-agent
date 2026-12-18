"""Compare runner decisions with fixed inputs and a scheduled simulated transport."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mca_harness import domain, util
from mca_harness.config import load_config
from mca_harness.evidence.gap import G_MISSING_DIMENSION
from mca_harness.runtime.retrieval_routes import ALIAS_ROUTE, OUTCOMES, RouteHistory
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.store import open_store
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.crossref import CrossrefConnector
from mca_harness.tools.connectors.open_paper_methods import BASE_URL, OpenPaperMethodsConnector
from mca_harness.tools.connectors.openalex import OpenAlexConnector
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry

NOW = "2026-06-01T00:00:00Z"
CUTOFF = "2026-06-01"
AUTHOR = "石兰"
UNIT = "示例陶瓷大学"
ALIAS = "Lanora Stone"
TARGET = "10.5555/synthetic-ceramics"
HOMONYM = "10.5555/synthetic-homonym"
PAPER_TITLE = "X-ray diffraction and Raman spectroscopy of porous ceramic libraries"
XML = f"{BASE_URL}/PMC123456/fullTextXML"
PROFILE = f"{AUTHOR}\n{AUTHOR} ({ALIAS})\n现任{UNIT}材料实验室教授。"


def paper(doi: str, *, unit: str = UNIT) -> dict:
    return {
        "DOI": doi,
        "title": [PAPER_TITLE],
        "abstract": "<p>Methods. We measured 48 physical samples using X-ray diffraction.</p>",
        "type": "journal-article",
        "issued": {"date-parts": [[2026, 3, 15]]},
        "author": [{"given": "Lanora", "family": "Stone", "affiliation": [{"name": unit}]}],
    }


class RetrievalRoutesTest(unittest.TestCase):
    def trial(
        self,
        *,
        enabled: bool,
        profile: str = PROFILE,
        foreign_origin: bool = False,
        initial_strong: bool = False,
        hard_limit: int = 2,
        request_limit: int = 12,
        check_stop: bool = False,
    ) -> dict:
        config = load_config(Path(__file__).resolve().parents[1] / "config")
        config.thresholds.raw["budgets"].update(
            complete_q_coverage=False,
            requests_per_opportunity=request_limit,
            requests_per_run=request_limit,
            card_attempts_max=hard_limit,
        )
        calls: list[tuple[str, str]] = []

        def respond(request: HttpRequest) -> HttpResponse:
            url = urlsplit(request.url)
            args = parse_qs(url.query)
            if url.hostname == "api.crossref.org" and url.path == "/works":
                author = args["query.author"][0]
                calls.append(("S04", author))
                if author == ALIAS:
                    rows = [paper(HOMONYM, unit="外部示例大学"), paper(TARGET)]
                elif initial_strong:
                    row = paper(TARGET)
                    row["author"] = [{"family": AUTHOR, "affiliation": [{"name": UNIT}]}]
                    rows = [row]
                else:
                    rows = []
                payload = {"message": {"items": rows}}
            elif url.hostname == "api.crossref.org" and url.path.startswith("/works/"):
                doi = url.path.removeprefix("/works/")
                calls.append(("S04-read", doi))
                payload = {"message": paper(doi)}
            elif url.hostname == "api.openalex.org":
                calls.append(("S03", url.path))
                institution = {"id": "https://openalex.org/I560", "display_name": UNIT}
                payload = {"results": [institution] if url.path == "/institutions" else []}
            elif request.url.startswith(f"{BASE_URL}/search?"):
                calls.append(("S39", args["query"][0]))
                payload = {
                    "resultList": {
                        "result": [
                            {
                                "title": PAPER_TITLE,
                                "doi": TARGET,
                                "firstPublicationDate": "2026-03-15",
                                "isOpenAccess": "Y",
                                "inPMC": "Y",
                                "pmcid": "PMC123456",
                            }
                        ]
                    }
                }
            elif request.url == XML:
                calls.append(("S39-read", TARGET))
                body = f"""<article><front><article-meta>
                    <article-id pub-id-type="doi">{TARGET}</article-id>
                    <article-id pub-id-type="pmcid">PMC123456</article-id>
                    <title-group><article-title>{PAPER_TITLE}</article-title></title-group>
                    <pub-date><year>2026</year><month>03</month><day>15</day></pub-date>
                    </article-meta></front><body><sec sec-type="methods"><title>Methods</title>
                    <p>We measured 48 synthetic ceramic samples with X-ray diffraction.</p>
                    </sec></body></article>"""
                return HttpResponse(200, body.encode())
            else:
                raise AssertionError(f"Unexpected simulated request {request.url}")
            return HttpResponse(200, json.dumps(payload, ensure_ascii=False).encode())

        with tempfile.TemporaryDirectory() as tmp:
            store = open_store(Path(tmp) / "ledger.sqlite")
            try:
                run = domain.Run("R-routes", cutoff_date=CUTOFF, created_at=NOW)
                entity = domain.Entity(
                    "E-routes", run.run_id, domain.Track.ACADEMIC, AUTHOR, primary_unit=UNIT
                )
                opp = domain.Opportunity(
                    "O-routes", run.run_id, entity.entity_id, entity.track, UNIT, "ceramics"
                )
                store.create_run(run)
                store.add_entity(entity)
                store.add_opportunity(opp)
                store.save_gaps(
                    [
                        domain.Gap(
                            "G-routes",
                            run.run_id,
                            opp.opportunity_id,
                            G_MISSING_DIMENSION,
                            "paper methods",
                            dimension=domain.Dimension.DIRECTION,
                            suggested_cards=("Q02",),
                        )
                    ]
                )
                if profile:
                    owner = replace(opp, opportunity_id="O-neighbor") if foreign_origin else opp
                    if foreign_origin:
                        store.add_opportunity(owner)
                    profile_task = domain.QueryTask(
                        "QT-profile",
                        run.run_id,
                        owner.opportunity_id,
                        "READ",
                        "profile",
                        "read_document",
                        ("S29",),
                        idempotency_key="profile",
                    )
                    doc = domain.DocumentVersion(
                        "D-profile",
                        run.run_id,
                        "S29",
                        "https://example.edu.cn/faculty/shi-lan",
                        publisher=UNIT,
                        title=f"{AUTHOR} - 教师主页",
                        publish_date="2026-04-01",
                        access_level=domain.AccessLevel.ARTICLE_TEXT,
                        content_fingerprint=util.sha256_text(profile),
                    )
                    store.add_task(profile_task)
                    store.record_observation(
                        domain.ToolObservation(
                            "OB-profile",
                            run.run_id,
                            owner.opportunity_id,
                            profile_task.task_id,
                            "read_document",
                            document_ids=(doc.document_id,),
                            read_at=NOW,
                            request_count=0,
                        ),
                        (doc,),
                        {doc.document_id: profile},
                    )
                transport = scheduled_transport(respond)
                registry = ToolRegistry(
                    config,
                    config.policy,
                    store,
                    {
                        "crossref": CrossrefConnector(transport=transport),
                        "openalex": OpenAlexConnector(transport=transport),
                        "paper_methods": OpenPaperMethodsConnector(transport=transport),
                        "reader": DocumentReaderConnector(transport=transport),
                    },
                    transport_accounting=True,
                    sleep=lambda _: None,
                )
                runner = ResearchRunner(
                    config=config,
                    store=store,
                    registry=registry,
                    clock=lambda: NOW,
                    max_workers=1,
                    low_yield_routing=enabled,
                )
                initial = domain.QueryTask(
                    "QT-initial",
                    run.run_id,
                    opp.opportunity_id,
                    "Q02",
                    "initial author index",
                    "search_papers",
                    ("S03", "S04"),
                    idempotency_key="initial",
                    params={
                        "query": AUTHOR,
                        "filters": {"author_name": AUTHOR, "institution": UNIT},
                    },
                )
                store.add_tasks([initial], count_first_cards=True)
                errors: list[str] = []
                model_options = []

                def choose(_system: str, payload: str, **_kwargs) -> dict:
                    options = json.loads(payload)["options"]
                    model_options.extend(options)
                    chosen = next(option for option in options if option["kind"] == ALIAS_ROUTE)
                    return {
                        "option_ids": [chosen["option_id"]],
                        "reason": "按官方双语署名追查新索引记录。",
                    }

                results = runner._execute_tasks(
                    [initial], run, opp, entity, 0, now=NOW, errors=errors
                )
                runner._settle_executions(run, opp, entity, results, 0, now=NOW)
                initial_items = [
                    item.identifiers.get("doi") for item in results[0].observation.items
                ]
                first_calls = list(calls)
                with patch.object(runner.planner, "_chat_claims", side_effect=choose, create=True):
                    _, options, _ = runner._compile_evidence_followups(
                        run,
                        opp,
                        entity,
                        0,
                        store.list_observations(run.run_id, opp.opportunity_id),
                        store.list_tasks(opp.opportunity_id, run.run_id),
                        open_gaps_only=True,
                    )
                    if len(options) == 1 and options[0].kind == ALIAS_ROUTE:
                        option = options[0]
                        # Exercise model presentation with a second bounded option. The
                        # measured wave below recompiles its real eligible candidates.
                        peer = replace(
                            option,
                            option_id="cited-peer",
                            kind="paper_methods",
                            detail="已有原件的作者贡献段",
                        )
                        chosen, _ = runner._select_evidence_step(
                            run,
                            opp,
                            0,
                            [option, peer],
                            (),
                            store.list_gaps(opp.opportunity_id, run.run_id, status="open"),
                            phase="test_bounded_choice",
                            max_choices=1,
                            now=NOW,
                        )
                        self.assertEqual(chosen, (option.option_id,))
                    followed = runner._run_evidence_followups(
                        run,
                        opp,
                        entity,
                        0,
                        now=NOW,
                        errors=errors,
                        open_gaps_only=True,
                    )
                # Normal runner schedules a legacy author recovery at the end of the wave.
                queued = runner._followup_search_tasks(results, run, opp, entity, now=NOW)
                for task in queued:
                    runner._execute_gap_search(run, opp, entity, task, 1, now=NOW, errors=errors)
                continued = runner._run_evidence_followups(
                    run,
                    opp,
                    entity,
                    1,
                    now=NOW,
                    errors=errors,
                    open_gaps_only=True,
                )
                stop = None
                if check_stop:
                    _, stop = runner._continue_gap_routes(
                        run,
                        opp,
                        entity,
                        2,
                        domain.RC.S_NO_NEW_FACT,
                        errors,
                    )
                return {
                    "calls": calls,
                    "first_calls": first_calls,
                    "initial_items": initial_items,
                    "followed": followed,
                    "continued": continued,
                    "errors": errors,
                    "claims": store.list_claims(opp.opportunity_id, run.run_id),
                    "tasks": store.list_tasks(opp.opportunity_id, run.run_id),
                    "observations": store.list_observations(run.run_id, opp.opportunity_id),
                    "events": store.list_events(run.run_id, opportunity_id=opp.opportunity_id),
                    "charged": store.budget_used(run.run_id, opp.opportunity_id)["requests"],
                    "model_options": model_options,
                    "stop": stop,
                }
            finally:
                store.close()

    def test_same_budget_switch_recalls_new_doi_and_skips_homonym(self) -> None:
        legacy = self.trial(enabled=False)
        routed = self.trial(enabled=True)
        self.assertEqual(legacy["first_calls"], routed["first_calls"])
        self.assertEqual(routed["initial_items"], [])
        self.assertNotIn(("S04", ALIAS), legacy["calls"])
        self.assertEqual(routed["calls"].count(("S04", ALIAS)), 1)
        (search,) = [
            task
            for task in routed["tasks"]
            if (task.params.get("evidence_followup") or {}).get("kind") == ALIAS_ROUTE
        ]
        self.assertEqual(search.params["filters"]["institution"], UNIT)
        self.assertEqual(search.params["evidence_followup"]["origin_document_id"], "D-profile")
        self.assertTrue(
            any("直接双语署名" in option["detail"] for option in routed["model_options"])
        )
        (observation,) = [obs for obs in routed["observations"] if obs.task_id == search.task_id]
        self.assertEqual([item.identifiers["doi"] for item in observation.items], [TARGET])
        self.assertFalse(routed["continued"])
        self.assertTrue(
            all(
                claim.support is domain.Support.BACKGROUND and claim.validated_anchor is None
                for claim in routed["claims"]
            )
        )
        self.assertEqual(routed["errors"], [])
        low_yield = ("S03", "S04")
        legacy_index = [call for call in legacy["calls"][4:] if call[0] in low_yield]
        routed_index = [call for call in routed["calls"][4:] if call[0] in low_yield]
        self.assertEqual(len(legacy_index), 3)
        self.assertEqual(routed_index, [("S04", ALIAS)])
        self.assertIn(("S39-read", TARGET), routed["calls"])
        self.assertEqual(len(routed["calls"]), routed["charged"])
        self.assertLessEqual(routed["charged"], 12)
        self.assertTrue(
            any(
                event.get("task_id") == search.task_id
                and event["event_type"] == "upstream_request_started"
                and event["payload"]["source_id"] == "S04"
                for event in routed["events"]
            )
        )

    def test_skip_without_trusted_current_basis_or_budget(self) -> None:
        cases = [
            {"profile": "", "check_stop": True},
            {"foreign_origin": True},
            {"hard_limit": 1},
            {"request_limit": 4},
            {"profile": PROFILE.replace("现任", "曾任")},
        ]
        for kwargs in cases:
            with self.subTest(**kwargs):
                routed = self.trial(enabled=True, **kwargs)
                self.assertNotIn(("S04", ALIAS), routed["calls"])
                self.assertFalse(routed["followed"])
                self.assertFalse(routed["continued"])
                if kwargs.get("check_stop"):
                    self.assertEqual(routed["stop"], domain.RC.S_NO_VIABLE_EVIDENCE_ROUTE)
                    self.assertEqual(routed["calls"], routed["first_calls"])

    def test_current_matched_result_prevents_byline_change(self) -> None:
        result = self.trial(enabled=True, initial_strong=True)
        self.assertIn(TARGET, result["initial_items"])
        self.assertNotIn(("S04", ALIAS), result["calls"])
        self.assertIn(("S39", f'DOI:"{TARGET}"'), result["calls"])
        self.assertIn(("S39-read", TARGET), result["calls"])
        initial = next(obs for obs in result["observations"] if obs.task_id == "QT-initial")
        self.assertTrue(any(row["state"] == "candidate" for row in initial.actual_params[OUTCOMES]))
        self.assertTrue(
            any(
                row["state"] == "valid_original" and row["original_ids"]
                for obs in result["observations"]
                for row in obs.actual_params.get(OUTCOMES, ())
            )
        )

    def test_unsent_and_other_opportunity_do_not_extend_low_yield_streak(self) -> None:
        opp = domain.Opportunity("O", "R", "E", domain.Track.ACADEMIC, UNIT, "ceramics")
        task = domain.QueryTask(
            "QT-a",
            "R",
            "O",
            "Q02",
            "paper",
            "search_papers",
            ("S04",),
            params={"query": AUTHOR},
            idempotency_key="a",
        )
        row = {
            "source": "S04",
            "sent": 1,
            "state": "empty",
            "query_sha256": util.digest_obj(AUTHOR),
        }
        obs = domain.ToolObservation(
            "OB-a",
            "R",
            "O",
            task.task_id,
            task.tool,
            actual_params={OUTCOMES: [row]},
            read_at=NOW,
        )
        unsent = replace(task, task_id="QT-b")
        foreign = replace(task, task_id="QT-c", opportunity_id="neighbor")
        history = RouteHistory(
            opp,
            [task, unsent, foreign],
            [
                obs,
                replace(
                    obs,
                    task_id=unsent.task_id,
                    actual_params={
                        OUTCOMES: [{**row, "sent": 0, "state": "not_sent"}],
                    },
                ),
                replace(obs, opportunity_id="neighbor", task_id=foreign.task_id),
            ],
        )
        self.assertEqual(history.low_counts("Q02", "search_papers"), {"S04": 1})
        self.assertFalse(history.index_miss())
