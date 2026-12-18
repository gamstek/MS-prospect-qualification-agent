"""Q02 publisher and open-archive reads through the real ledger and an in-memory HTTP stub."""

import json
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mca_harness import domain
from mca_harness.evidence.gap import G_MISSING_DIMENSION
from mca_harness.runtime.original_followup import archive_followups
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.open_paper_methods import BASE_URL, OpenPaperMethodsConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase

DOI = "10.1007/s11771-synthetic"
TITLE = "X-ray diffraction characterization of porous ceramic samples"
DATE = "2025-05-12"
XML_URL = f"{BASE_URL}/PMC100001/fullTextXML"


class OriginalFollowupTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opp = self.add_entity()
        self.calls: list[str] = []
        self.publisher_status = 200
        self.abstract = ""
        self.record = {
            "title": TITLE,
            "doi": DOI,
            "pmcid": "PMC100001",
            "firstPublicationDate": DATE,
            "isOpenAccess": "Y",
            "inPMC": "Y",
        }
        self.xml_doi = DOI
        transport = scheduled_transport(self.respond)
        registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "methods": OpenPaperMethodsConnector(transport=transport),
                "reader": DocumentReaderConnector(transport=transport),
            },
            transport_accounting=True,
            sleep=lambda _: None,
        )
        self.runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=registry,
            clock=lambda: NOW,
            max_workers=1,
        )
        self.ledger.save_gaps(
            [
                domain.Gap(
                    "gap-test",
                    self.run.run_id,
                    self.opp.opportunity_id,
                    G_MISSING_DIMENSION,
                    "核对样品表征方法",
                    dimension=domain.Dimension.DIRECTION,
                    suggested_cards=("Q02",),
                )
            ]
        )
        self.item = domain.ObservationItem(
            "I-index",
            TITLE,
            source_id="S03",
            doc_type=domain.DocType.PAPER,
            publish_date=DATE,
            snippet="Samples were prepared and characterized by XRD.",
            identifiers={"doi": DOI, "author_affiliation_status": "matched"},
        )

    def respond(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        if request.url == publisher_route(DOI):
            html = f"""<html><head>
                <meta name="citation_title" content="{TITLE}">
                <meta name="citation_doi" content="{DOI}">
                <meta name="citation_publication_date" content="{DATE}">
                <meta name="citation_abstract" content="{self.abstract}">
                </head></html>"""
            return HttpResponse(self.publisher_status, html.encode())
        if request.url.startswith(f"{BASE_URL}/search?"):
            query = parse_qs(urlsplit(request.url).query)
            self.assertEqual(query["query"], [f'TITLE:"{TITLE}"'])
            data = {"resultList": {"result": [self.record]}}
            return HttpResponse(200, json.dumps(data).encode())
        self.assertEqual(request.url, XML_URL)
        xml = f"""<article><front><article-meta>
            <article-id pub-id-type="doi">{self.xml_doi}</article-id>
            <article-id pub-id-type="pmcid">PMC100001</article-id>
            <title-group><article-title>{TITLE}</article-title></title-group>
            <pub-date pub-type="epub" iso-8601-date="{DATE}"/>
            </article-meta></front><body><sec sec-type="methods"><title>Methods</title>
            <p>Samples were prepared and measured by X-ray diffraction.</p>
            </sec></body></article>"""
        return HttpResponse(200, xml.encode())

    def follow(self, index: int) -> bool:
        errors: list[str] = []
        attempted = self.runner._run_evidence_followups(
            self.run,
            self.opp,
            self.entity,
            index,
            now=NOW,
            errors=errors,
        )
        self.assertEqual(errors, [])
        return attempted

    def read_publisher(self, *alternatives: domain.ObservationItem) -> None:
        task = domain.QueryTask(
            "QT-index",
            self.run.run_id,
            self.opp.opportunity_id,
            "Q02",
            "核对论文",
            "search_papers",
            sources=("S03",),
            status=domain.TaskStatus.DONE,
            idempotency_key="index",
        )
        self.ledger.add_task(task)
        self.ledger.record_observation(
            domain.ToolObservation(
                "OBS-index",
                task.run_id,
                task.opportunity_id,
                task.task_id,
                task.tool,
                items=(self.item, *alternatives),
                created_at=NOW,
            )
        )
        self.assertTrue(self.follow(1))
        self.assertEqual(self.calls, [publisher_route(DOI)])

    def archive_actions(self) -> list[domain.QueryTask]:
        return [
            task
            for task in self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
            if task.tool == "search_papers" and task.sources == ("S39",)
        ]

    def planned_read_reason(self) -> str:
        proposal = domain.ActionProposal(domain.ActionName.READ, params={"url": XML_URL})
        task, reason = self.runner._schedule_planned_read(
            proposal,
            self.run,
            self.opp,
            self.runner._documents(self.run.run_id),
            self.ledger.list_observations(self.run.run_id),
            now=NOW,
        )
        self.assertIsNone(task)
        return reason

    def test_archive_after_missing_publisher_body(self) -> None:
        self.read_publisher()
        # Replay the same state without the new option before admitting it.
        with patch("mca_harness.runtime.runner.archive_followups", return_value=()):
            self.assertFalse(self.follow(2))
        self.assertEqual(self.calls, [publisher_route(DOI)])
        self.assertFalse(self.runner._documents(self.run.run_id))
        self.assertIsNone(self.runner._queue_open_paper_methods(self.run, self.opp, now=NOW))
        self.assertTrue(self.follow(2))
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[-1], XML_URL)
        (search,) = self.archive_actions()
        self.assertEqual(search.card_id, "Q02")
        self.assertEqual(search.params["evidence_decision"]["method"], "rule")
        self.assertEqual(search.params["retrieval_depth"]["estimated_requests"], 2)
        self.assertEqual(search.params["evidence_followup"]["identifier"], DOI)
        (doc,) = self.runner._documents(self.run.run_id).values()
        self.assertEqual(doc.access_level, domain.AccessLevel.ARTICLE_TEXT)
        self.assertTrue(doc.identifiers["methods_available"])
        self.assertEqual(doc.identifiers["doi"], DOI)
        self.assertIn("measured by", self.ledger.get_verified_document_text(doc.document_id))
        started = self.ledger.list_events(self.run.run_id, event_type="upstream_request_started")
        reserved = self.ledger.list_events(self.run.run_id, event_type="tool_request_reserved")
        self.assertEqual(len(started), 3)
        self.assertEqual(len(reserved), 3)
        self.assertEqual(
            {e["payload"]["reservation_id"] for e in started},
            {e["payload"]["reservation_id"] for e in reserved},
        )
        used = self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id)
        self.assertEqual(used["requests"], 3)
        self.assertFalse(self.follow(2))
        self.assertEqual(len(self.calls), 3)

    def test_abstract_can_be_upgraded(self) -> None:
        self.abstract = "A summary of ceramic measurements and sample preparation."
        self.read_publisher()
        (original,) = self.runner._documents(self.run.run_id).values()
        self.assertEqual(original.access_level, domain.AccessLevel.ABSTRACT)
        self.assertTrue(self.follow(2))
        (search,) = self.archive_actions()
        self.assertEqual(
            search.params["evidence_followup"]["origin_document_id"],
            original.document_id,
        )
        self.assertEqual(len(self.runner._documents(self.run.run_id)), 2)

    def test_simulated_planner_selects_the_offered_option(self) -> None:
        alternate = replace(
            self.item,
            item_id="I-alternative",
            title="Measurements on a different sample",
            identifiers={**self.item.identifiers, "doi": DOI + "-other"},
        )
        self.read_publisher(alternate)
        self.record["isOpenAccess"] = "N"

        def choose(_system: str, payload: str) -> dict:
            options = json.loads(payload)["options"]
            self.assertEqual(len(options), 2)
            option = next(row for row in options if row["detail"] == TITLE)
            self.assertEqual(option["card_id"], "Q02")
            self.assertEqual(option["detail"], TITLE)
            return {
                "option_ids": [option["option_id"]],
                "evidence_ids": option["evidence_ids"],
                "reason": "同一篇论文的出版方入口没有返回可核方法。",
                "expected_change": "若开放档案披露表征步骤，可核实样品的测试方法。",
                "stop_if": "标识不符或正文缺失时保留待核。",
            }

        with patch.object(self.runner.planner, "_chat_claims", choose, create=True):
            self.assertTrue(self.follow(2))
        (search,) = self.archive_actions()
        self.assertEqual(search.params["evidence_decision"]["method"], "model")
        self.assertEqual(len(self.calls), 2)

    def test_different_doi_never_becomes_a_read(self) -> None:
        self.record["doi"] = DOI + "-other"
        self.read_publisher()
        self.assertTrue(self.follow(2))
        self.assertEqual(self.planned_read_reason(), domain.RC.P_DEPENDENCY_UNMET)
        self.assertFalse(self.follow(3))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.runner._documents(self.run.run_id))

    def test_same_doi_different_publication_year(self) -> None:
        self.record["firstPublicationDate"] = "2024-01-01"
        self.read_publisher()
        self.assertTrue(self.follow(2))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.planned_read_reason(), domain.RC.P_DEPENDENCY_UNMET)

    def test_mismatched_xml_does_not_trigger_another_read(self) -> None:
        self.xml_doi += "-other"
        self.read_publisher()
        self.assertTrue(self.follow(2))
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.runner._documents(self.run.run_id))
        self.assertEqual(self.planned_read_reason(), domain.RC.P_DUPLICATE_TASK)
        self.assertFalse(self.follow(3))

    def test_only_open_access(self) -> None:
        self.record["isOpenAccess"] = "N"
        self.read_publisher()
        self.assertTrue(self.follow(2))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.follow(3))

    def test_no_followup_on_access_denial(self) -> None:
        self.publisher_status = 403
        self.read_publisher()
        self.assertFalse(self.follow(2))
        self.assertIsNone(self.runner._queue_open_paper_methods(self.run, self.opp, now=NOW))
        self.assertEqual(len(self.calls), 1)

    def test_first_probe_reserve_is_not_spent(self) -> None:
        self.read_publisher()
        spare = self.runner._q_spare_requests(self.run, self.opp, self.entity, ())
        self.ledger.add_budget(self.run.run_id, self.opp.opportunity_id, "requests", spare - 1)
        budget = self.runner.enforcer.budget(self.run.run_id, self.opp.opportunity_id)
        self.assertGreater(budget.requests_remaining, 1)
        self.assertFalse(self.follow(2))
        self.assertEqual(len(self.calls), 1)

    def test_conflicting_affiliation_is_not_a_seed(self) -> None:
        self.item = replace(
            self.item,
            raw={
                "authorships": [
                    {"author": {"display_name": "另一作者"}, "institutions": []},
                ]
            },
        )
        self.read_publisher()
        self.assertFalse(self.follow(2))

    def test_card_attempt_cap(self) -> None:
        self.read_publisher()
        self.ledger.add_task(
            domain.QueryTask(
                "QT-other",
                self.run.run_id,
                self.opp.opportunity_id,
                "Q02",
                "补查署名",
                "search_papers",
                sources=("S04",),
                status=domain.TaskStatus.DONE,
                idempotency_key="other",
            )
        )
        self.assertFalse(self.follow(2))

    def test_circuit_breaker(self) -> None:
        self.read_publisher()
        self.runner._circuit_sources.add((self.run.run_id, "S39"))
        self.assertFalse(self.follow(2))

    def test_disabled_route_or_unrelated_scope(self) -> None:
        self.read_publisher()
        tasks = self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
        history = self.ledger.list_observations(self.run.run_id)
        cards = dict(self.config.cards)
        cards["Q02"] = replace(cards["Q02"], source_ids=("S03",))
        policy = self.config.policy
        for opportunity, config in (
            (replace(self.opp, opportunity_id="O-other"), self.config),
            (replace(self.opp, project_ref="synthetic-project"), self.config),
            (replace(self.opp, lot_ref="lot-1"), self.config),
            (self.opp, replace(self.config, cards=cards)),
            (
                self.opp,
                replace(
                    self.config,
                    policy=replace(
                        policy,
                        raw={**policy.raw, "denied_domains": ["ebi.ac.uk"]},
                    ),
                ),
            ),
            (
                self.opp,
                replace(
                    self.config,
                    policy=replace(
                        policy,
                        raw={**policy.raw, "tool_allowlist": ["search_papers"]},
                    ),
                ),
            ),
        ):
            self.assertFalse(
                list(
                    archive_followups(
                        self.run,
                        opportunity,
                        self.entity,
                        config,
                        tasks,
                        history,
                        {},
                    )
                )
            )

    def test_existing_original_and_pending_title_are_not_repeated(self) -> None:
        self.read_publisher()
        tasks = self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id)
        history = self.ledger.list_observations(self.run.run_id)
        pending = domain.QueryTask(
            "QT-title",
            self.run.run_id,
            self.opp.opportunity_id,
            "Q02",
            "按题名查",
            "search_papers",
            sources=("S39",),
            params={"filters": {"paper_title": TITLE}},
        )
        self.assertFalse(
            list(
                archive_followups(
                    self.run,
                    self.opp,
                    self.entity,
                    self.config,
                    [*tasks, pending],
                    history,
                    {},
                )
            )
        )
        original = self.add_document(text="An original", url=f"https://doi.org/{DOI}")
        self.ledger.record_observation(
            domain.ToolObservation(
                "OBS-text",
                self.run.run_id,
                self.opp.opportunity_id,
                "QT-full",
                "read_document",
                document_ids=(original.document_id,),
                created_at=NOW,
            )
        )
        self.assertFalse(self.follow(2))
        self.assertFalse(self.follow(3))
