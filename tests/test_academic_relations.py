"""Offline discovery through real sources, audit, and the existing Q02 archive route."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from mca_harness import domain
from mca_harness.config import load_config
from mca_harness.evidence.gap import G_MISSING_DIMENSION
from mca_harness.runtime.academic_relations import (
    RELATION_CANDIDATES,
    academic_relation_routes,
)
from mca_harness.runtime.original_followup import (
    archive_followups,
    archive_read_rejection,
)
from mca_harness.store import open_store
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.crossref import CrossrefConnector
from mca_harness.tools.connectors.open_paper_methods import (
    BASE_URL,
    OpenPaperMethodsConnector,
)
from mca_harness.tools.connectors.openalex import OpenAlexConnector
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry

AUTHOR = "Rui-Lan Stone"
UNIT = "Example Ceramic Institute"
OTHER_UNIT = "Example External Laboratory"
ORCID = "https://orcid.org/0000-0000-0000-000X"
OTHER_ORCID = "https://orcid.org/0000-0000-0000-0018"
ANCHOR = "10.5555/example-anchor"
DOI = "10.5555/example-collaboration"
TITLE = "Raman spectroscopy of porous ceramic samples"
DATE = "2026-03-15"
NOW = "2026-10-01T00:00:00Z"
XML = f"{BASE_URL}/PMC123456/fullTextXML"


def crossref_author(
    given: str,
    family: str,
    unit: str,
    *,
    orcid: str = "",
    sequence: str = "additional",
) -> dict:
    row = {
        "given": given,
        "family": family,
        "sequence": sequence,
        "affiliation": [{"name": unit}] if unit else [],
    }
    if orcid:
        row["ORCID"] = orcid
    return row


def crossref_work(doi: str, title: str, *authors: dict) -> dict:
    return {
        "DOI": doi,
        "title": [title],
        "type": "journal-article",
        "issued": {"date-parts": [[2026, 3, 15]]},
        "author": list(authors),
    }


class AcademicRelationsTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = load_config(Path(__file__).resolve().parents[1] / "config")
        self.store = open_store(Path(temp.name) / "ledger.sqlite")
        self.addCleanup(self.store.close)
        self.run_record = domain.Run("R-rel", cutoff_date="2026-10-01", created_at=NOW)
        self.entity = domain.Entity(
            "E-rel",
            "R-rel",
            domain.Track.ACADEMIC,
            AUTHOR,
            primary_unit=UNIT,
        )
        self.opportunity = domain.Opportunity(
            "O-rel",
            "R-rel",
            "E-rel",
            domain.Track.ACADEMIC,
            UNIT,
            "materials",
        )
        self.store.create_run(self.run_record)
        self.store.add_entity(self.entity)
        self.store.add_opportunity(self.opportunity)
        self.calls: list[str] = []
        self.crossref_rows: list[dict] = []
        self.openalex_rows: list[dict] = []
        self.archive_doi = DOI
        self.archive_status = 200
        self.home = {
            "id": "https://openalex.org/I56",
            "display_name": UNIT,
            "display_name_alternatives": ["Example Ceramics Center"],
        }
        self.other = {"id": "https://openalex.org/I89", "display_name": OTHER_UNIT}
        transport = scheduled_transport(self.respond)
        self.registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.store,
            {
                "crossref": CrossrefConnector(transport=transport),
                "openalex": OpenAlexConnector(transport=transport),
                "methods": OpenPaperMethodsConnector(transport=transport),
                "reader": DocumentReaderConnector(transport=transport),
            },
            transport_accounting=True,
            sleep=lambda _: None,
        )

    def respond(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        if "api.crossref.org/works?" in request.url:
            payload = {"message": {"items": self.crossref_rows}}
        elif "api.openalex.org/institutions?" in request.url:
            payload = {"results": [self.home]}
        elif "api.openalex.org/works?" in request.url:
            payload = {"results": self.openalex_rows}
        elif request.url.startswith(f"{BASE_URL}/search?"):
            payload = {
                "resultList": {
                    "result": [
                        {
                            "title": TITLE,
                            "doi": self.archive_doi,
                            "firstPublicationDate": DATE,
                            "isOpenAccess": "Y",
                            "inPMC": "Y",
                            "pmcid": "PMC123456",
                        }
                    ]
                }
            }
            return HttpResponse(self.archive_status, json.dumps(payload).encode())
        elif request.url == XML:
            xml = f"""<article><front><article-meta><article-id pub-id-type="doi">{DOI}
            </article-id><article-id pub-id-type="pmcid">PMC123456</article-id>
            <title-group><article-title>{TITLE}</article-title></title-group>
            <pub-date><year>2026</year><month>03</month><day>15</day></pub-date>
            </article-meta></front><body><sec sec-type="methods"><title>Methods</title>
            <p>Raman spectra were collected for synthetic porous ceramics.</p></sec>
            </body></article>"""
            return HttpResponse(200, xml.encode())
        else:
            raise AssertionError(f"Unexpected request {request.url}")
        return HttpResponse(200, json.dumps(payload).encode())

    def index(self, *sources: str) -> domain.ToolObservation:
        task = domain.QueryTask(
            "QT-index",
            "R-rel",
            "O-rel",
            "Q02",
            "discover authors",
            "search_papers",
            sources,
            params={"query": AUTHOR, "filters": {"author_name": AUTHOR, "institution": UNIT}},
            idempotency_key="index",
        )
        return self.execute(task)

    def execute(self, task: domain.QueryTask) -> domain.ToolObservation:
        self.store.add_task(task)
        execution = self.registry.execute(task, self.opportunity, self.entity, now=NOW)
        self.store.record_observation(execution.observation)
        return execution.observation

    def history(self) -> tuple[list[domain.QueryTask], list[domain.ToolObservation]]:
        return (self.store.list_tasks("O-rel", "R-rel"), self.store.list_observations("R-rel"))

    def routes(self) -> tuple:
        return academic_relation_routes(
            self.run_record,
            self.opportunity,
            self.entity,
            self.config,
            *self.history(),
        )

    def offers(self) -> list:
        return list(
            archive_followups(
                self.run_record,
                self.opportunity,
                self.entity,
                self.config,
                *self.history(),
                {},
            )
        )

    def crossref_input(self, *, candidate_orcid: str = ORCID, coauthor: bool = False) -> None:
        partner = crossref_author("Arden", "Cove", OTHER_UNIT, orcid=OTHER_ORCID)
        partners = (partner,) if coauthor else ()
        self.crossref_rows = [
            crossref_work(
                ANCHOR,
                "A taxonomy of ceramic nomenclature",
                crossref_author("Rui-Lan", "Stone", UNIT, orcid=ORCID),
                *partners,
            ),
            crossref_work(
                DOI,
                TITLE,
                *partners,
                crossref_author("Ruilan", "Stone", OTHER_UNIT, orcid=candidate_orcid),
            ),
        ]

    def archive(self, proof: dict, filters: dict) -> domain.ToolObservation:
        task = domain.QueryTask(
            "QT-archive",
            "R-rel",
            "O-rel",
            "Q02",
            "find same DOI",
            "search_papers",
            ("S39",),
            params={"query": TITLE, "filters": filters["filters"], "evidence_followup": proof},
            idempotency_key="archive",
        )
        return self.execute(task)

    def test_persistent_author_route_compared_with_same_input_and_budget(self) -> None:
        self.crossref_input()
        index = self.index("S04")
        (matched,) = index.items
        self.assertEqual(matched.identifiers["author_affiliation_status"], "matched")
        pool = index.actual_params["discovery_routes"]["S04"][RELATION_CANDIDATES]
        self.assertEqual(pool[0]["identifiers"]["author_affiliation_status"], "unverified")
        self.assertEqual(pool[0]["raw"]["authorships"][0]["byline_position"], 1)
        before = self.store.budget_used("R-rel", "O-rel")["requests"]
        with patch(
            "mca_harness.runtime.original_followup.academic_relation_routes", return_value=()
        ):
            self.assertEqual(self.offers(), [])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(before, 1)
        (offer,) = self.offers()
        self.assertEqual(self.store.budget_used("R-rel", "O-rel")["requests"], before)
        self.assertEqual(offer[:2], ("Q02", "S39"))
        proof, filters = offer[4:]
        self.assertEqual(proof["relationship_basis"], "persistent_author_id")
        self.assertEqual(proof["relationship_anchor_doi"], ANCHOR)
        self.assertEqual(proof["relationship_anchor_item_id"], matched.item_id)
        self.assertEqual(proof["origin_observation_id"], index.observation_id)
        self.assertEqual(filters, {"filters": {"paper_title": TITLE}})
        archived = self.archive(proof, filters)
        (item,) = archived.items
        tasks, _ = self.history()
        self.assertEqual(archive_read_rejection(item, archived, tasks, "2026-10-01"), "")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.store.budget_used("R-rel", "O-rel")["requests"], before + 1)
        self.assertEqual(self.offers(), [])
        wrong = replace(item, identifiers={**item.identifiers, "doi": ANCHOR})
        self.assertTrue(
            archive_read_rejection(
                wrong,
                replace(archived, items=(wrong,)),
                tasks,
                "2026-10-01",
            )
        )

        read = domain.QueryTask(
            "QT-read",
            "R-rel",
            "O-rel",
            "Q02",
            "inspect same DOI",
            "read_document",
            ("S39",),
            params={
                "url": item.url,
                "source_id": "S39",
                "document_ref": DOI,
                "expected_type": "paper",
            },
            idempotency_key="read",
        )
        self.store.add_task(read)
        execution = self.registry.execute(read, self.opportunity, self.entity, now=NOW)
        self.assertEqual(execution.observation.status, domain.ObsStatus.OK, execution.observation)
        (document,) = execution.documents
        self.assertEqual(document.identifiers["doi"], DOI)
        self.assertEqual(document.access_level, domain.AccessLevel.ARTICLE_TEXT)
        self.assertNotIn("author_affiliation_status", document.identifiers)
        self.assertIn("Raman spectra were collected", execution.texts[document.document_id])
        self.assertEqual(self.calls[-1], XML)
        self.assertEqual(self.store.budget_used("R-rel", "O-rel")["requests"], before + 2)

    def test_repeated_coauthor_across_distinct_papers(self) -> None:
        self.crossref_input(candidate_orcid="", coauthor=True)
        self.index("S04")
        (route,) = self.routes()
        self.assertEqual(route.relationship.state, "collaboration_lead")
        self.assertEqual(route.relationship.basis, "repeated_coauthor_id")
        self.assertEqual(route.relationship.target_byline_position, 2)

    def test_weak_homonyms_and_conflicting_author_ids(self) -> None:
        self.crossref_input(candidate_orcid="")
        self.crossref_rows.extend(
            [
                crossref_work(
                    "10.5555/example-conflict",
                    TITLE,
                    crossref_author("Ruilan", "Stone", OTHER_UNIT, orcid=OTHER_ORCID),
                ),
                crossref_work(
                    "10.5555/example-duplicate-author",
                    TITLE,
                    crossref_author("Ruilan", "Stone", UNIT, orcid=ORCID),
                    crossref_author("Rui-Lan", "Stone", OTHER_UNIT),
                ),
                crossref_work(
                    "10.5555/example-similar-unit",
                    TITLE,
                    crossref_author("Ruilan", "Stone", UNIT + " Extension"),
                ),
            ]
        )
        observation = self.index("S04")
        self.assertEqual([item.identifiers["doi"] for item in observation.items], [ANCHOR])
        self.assertEqual(self.routes(), ())
        self.assertEqual(self.offers(), [])

    def test_conflicting_identifier_overrides_repeated_coauthor(self) -> None:
        self.crossref_input(candidate_orcid="https://orcid.org/0000-0000-0000-0026", coauthor=True)
        self.index("S04")
        self.assertEqual(self.routes(), ())

    def test_openalex_retains_rows_and_does_not_change_matched_hit_list(self) -> None:
        def author(identifier: str, name: str, unit: dict) -> dict:
            return {
                "author": {"id": f"https://openalex.org/{identifier}", "display_name": name},
                "institutions": [unit],
                "author_position": "middle",
                "is_corresponding": True,
            }

        def paper(doi: str, title: str, *rows: dict) -> dict:
            return {
                "id": "https://openalex.org/W12",
                "doi": doi,
                "title": title,
                "publication_date": DATE,
                "type": "article",
                "authorships": list(rows),
            }

        self.openalex_rows = [
            paper(ANCHOR, "A taxonomy of ceramic nomenclature", author("A10", AUTHOR, self.home)),
            paper(
                DOI,
                TITLE,
                author("A81", "Arden Cove", self.home),
                author("A10", "Stone, Ruilan", self.other),
            ),
        ]
        observation = self.index("S03")
        self.assertEqual(len(self.calls), 2)
        (matched,) = observation.items
        self.assertIn("Example Ceramics Center", matched.identifiers["matched_institution_names"])
        (route,) = self.routes()
        self.assertEqual(route.relationship.shared_ids, ("openalex_author_id:A10",))
        self.assertEqual(route.relationship.target_byline_position, 2)
        self.assertEqual(route.item.raw["authorships"][1]["author_position"], "middle")
        self.assertEqual(route.item.identifiers["author_affiliation_status"], "unverified")

    def test_reject_scope_failure_cutoff_and_fixture_receipts(self) -> None:
        self.crossref_input()
        self.index("S04")
        tasks, (obs,) = self.history()
        for opportunity, observation, cutoff in (
            (replace(self.opportunity, opportunity_id="O-other"), obs, "2026-10-01"),
            (replace(self.opportunity, execution_unit=OTHER_UNIT), obs, "2026-10-01"),
            (replace(self.opportunity, project_ref="P-other"), obs, "2026-10-01"),
            (replace(self.opportunity, lot_ref="L-other"), obs, "2026-10-01"),
            (self.opportunity, replace(obs, status=domain.ObsStatus.BLOCKED), "2026-10-01"),
            (
                self.opportunity,
                replace(obs, per_source={"S04": {"status": "degraded"}}),
                "2026-10-01",
            ),
            (self.opportunity, replace(obs, request_count=0), "2026-10-01"),
            (
                self.opportunity,
                replace(obs, actual_params={**obs.actual_params, "fixture_requests": 1}),
                "2026-10-01",
            ),
            (self.opportunity, obs, "2026-03-14"),
        ):
            with self.subTest(opportunity=opportunity, status=observation.status, cutoff=cutoff):
                self.assertFalse(
                    academic_relation_routes(
                        replace(self.run_record, cutoff_date=cutoff),
                        opportunity,
                        self.entity,
                        self.config,
                        tasks,
                        (observation,),
                    )
                )

    def test_ordinary_strong_match_precedes_relationship_route(self) -> None:
        self.crossref_input()
        self.crossref_rows[0]["title"] = ["X-ray diffraction of ceramic samples and thin films"]
        self.index("S04")
        self.assertEqual(self.routes(), ())

    def test_archive_denial_does_not_spend_a_second_request(self) -> None:
        self.crossref_input()
        self.index("S04")
        (offer,) = self.offers()
        self.archive_status = 403
        observation = self.archive(*offer[4:])
        self.assertEqual(observation.status, domain.ObsStatus.BLOCKED)
        self.assertEqual(observation.items, ())
        self.assertEqual(self.offers(), [])
        self.assertEqual(len(self.calls), 2)

    def test_runner_selects_relationship_route_with_identical_input_and_budget(self) -> None:
        from mca_harness.runtime.runner import ResearchRunner

        self.crossref_input()
        self.index("S04")
        self.store.save_gaps(
            [
                domain.Gap(
                    "G-rel",
                    "R-rel",
                    "O-rel",
                    G_MISSING_DIMENSION,
                    "Find materials methods",
                    dimension=domain.Dimension.DIRECTION,
                    suggested_cards=("Q02",),
                )
            ]
        )
        runner = ResearchRunner(
            config=self.config,
            store=self.store,
            registry=self.registry,
            clock=lambda: NOW,
            max_workers=1,
        )
        errors: list[str] = []

        def follow() -> bool:
            return runner._run_evidence_followups(
                self.run_record,
                self.opportunity,
                self.entity,
                1,
                now=NOW,
                errors=errors,
            )

        with patch(
            "mca_harness.runtime.original_followup.academic_relation_routes", return_value=()
        ):
            self.assertFalse(follow())
        self.assertEqual(self.store.budget_used("R-rel", "O-rel")["requests"], 1)
        with patch.object(runner.planner, "_chat_claims", return_value={}, create=True) as model:
            self.assertTrue(follow())
        model.assert_not_called()
        self.assertEqual(errors, [])
        self.assertEqual(self.store.budget_used("R-rel", "O-rel")["requests"], 3)
        tasks, _ = self.history()
        (search,) = [
            task for task in tasks if task.tool == "search_papers" and task.sources == ("S39",)
        ]
        self.assertEqual(search.params["evidence_decision"]["method"], "rule")
        self.assertEqual(search.params["evidence_followup"]["byline_basis"], "collaboration_lead")
        (document,) = runner._documents("R-rel").values()
        self.assertEqual(document.identifiers["doi"], DOI)
        self.assertNotIn("author_affiliation_status", document.identifiers)
