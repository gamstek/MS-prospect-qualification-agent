"""Synthetic author searches and original reads with ledger-accounted transports."""

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mca_harness import domain
from mca_harness.academic_papers import paper_experiment_passages, paper_task_priority
from mca_harness.evidence.gap import G_MISSING_DIMENSION
from mca_harness.runtime.runner import ResearchRunner
from mca_harness.tools.base import HttpRequest, HttpResponse, scheduled_transport
from mca_harness.tools.connectors.crossref import CrossrefConnector
from mca_harness.tools.connectors.open_paper_methods import BASE_URL, OpenPaperMethodsConnector
from mca_harness.tools.connectors.openalex import OpenAlexConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route
from mca_harness.tools.reader import DocumentReaderConnector
from mca_harness.tools.registry import ToolRegistry
from tests.test_acceptance import NOW, AcceptanceBase

NAME = "Lina Example"
UNIT = "示例材料大学"
ALIAS = "Example Materials University"
TITLE = "Charge storage in porous ceramic electrodes"
DATE = "2025-06-01"
DOI = "10.1007/s11771-synthetic-roles"
XML = f"{BASE_URL}/PMC100002/fullTextXML"


class PaperAuthorRecoveryTests(AcceptanceBase):
    def setUp(self) -> None:
        super().setUp()
        self.entity, self.opp = self.add_entity(name=NAME, unit=UNIT)
        self.calls: list[str] = []
        self.unit = {"id": "https://openalex.org/I1234", "display_name": ALIAS}
        self.author = {
            "author": {"id": "https://openalex.org/A1234", "display_name": NAME},
            "institutions": [self.unit],
            "author_position": "last",
            "is_corresponding": True,
        }
        self.work = {
            "title": TITLE,
            "doi": DOI,
            "publication_date": DATE,
            "authorships": [self.author],
            "type": "article",
        }
        self.works = [self.work]
        self.crossref = {
            "DOI": DOI,
            "title": [TITLE],
            "issued": {"date-parts": [[2025, 6, 1]]},
            "author": [
                {
                    "given": "Lina",
                    "family": "Example",
                    "affiliation": [{"name": f"Department of Ceramics, {ALIAS}, City"}],
                }
            ],
            "abstract": "Cyclic voltammetry and galvanostatic cycling were performed.",
        }
        self.archive_doi = DOI
        self.xml_status = 200
        transport = scheduled_transport(self.respond)
        self.registry = ToolRegistry(
            self.config,
            self.config.policy,
            self.ledger,
            {
                "openalex": OpenAlexConnector(transport=transport),
                "crossref": CrossrefConnector(transport=transport),
                "methods": OpenPaperMethodsConnector(transport=transport),
                "reader": DocumentReaderConnector(transport=transport),
            },
            transport_accounting=True,
            sleep=lambda _: None,
        )
        self.runner = ResearchRunner(
            config=self.config,
            store=self.ledger,
            registry=self.registry,
            clock=lambda: NOW,
            max_workers=1,
        )
        self.ledger.save_gaps(
            [
                domain.Gap(
                    "G-test",
                    self.run.run_id,
                    self.opp.opportunity_id,
                    G_MISSING_DIMENSION,
                    "核对实验分工",
                    dimension=domain.Dimension.DIRECTION,
                    suggested_cards=("Q02",),
                )
            ]
        )

    def respond(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request.url)
        url = urlsplit(request.url)
        if url.path == "/institutions":
            data = {"results": [{**self.unit, "international": {"display_name": {"zh": UNIT}}}]}
        elif url.hostname == "api.openalex.org" and url.path == "/works":
            data = {"results": self.works}
        elif url.hostname == "api.crossref.org" and url.path == "/works":
            data = {"message": {"items": [self.crossref]}}
        elif request.url == publisher_route(DOI):
            return HttpResponse(
                200,
                f"""<html><head>
                <meta name="citation_title" content="{TITLE}">
                <meta name="citation_doi" content="{DOI}">
                <meta name="citation_publication_date" content="{DATE}">
                <meta name="citation_abstract" content="Porous electrodes.">
                </head></html>""".encode(),
            )
        elif request.url.startswith(f"{BASE_URL}/search?"):
            self.assertEqual(parse_qs(url.query)["query"], [f'TITLE:"{TITLE}"'])
            data = {
                "resultList": {
                    "result": [
                        {
                            "title": TITLE,
                            "pmcid": "PMC100002",
                            "doi": self.archive_doi,
                            "firstPublicationDate": DATE,
                            "isOpenAccess": "Y",
                            "inPMC": "Y",
                        }
                    ]
                }
            }
        else:
            self.assertEqual(request.url, XML)
            if self.xml_status != 200:
                return HttpResponse(self.xml_status, b"unavailable")
            return HttpResponse(
                200,
                f"""<article><front><article-meta>
                <article-id pub-id-type="doi">{DOI}</article-id>
                <article-id pub-id-type="pmcid">PMC100002</article-id>
                <title-group><article-title>{TITLE}</article-title></title-group>
                <pub-date pub-type="epub" iso-8601-date="{DATE}"/>
                <contrib-group><contrib><name><given-names>Lina</given-names>
                <surname>Example</surname></name><xref ref-type="aff" rid="a1"/>
                <role>Supervision</role></contrib><contrib><name><given-names>Rui</given-names>
                <surname>Other</surname></name><role>Investigation</role></contrib></contrib-group>
                <aff id="a1">{UNIT}</aff></article-meta></front><body>
                <sec sec-type="methods"><title>Methods</title>
                <p>Diffraction patterns were measured by XRD at the partner facility.</p>
                </sec></body></article>""".encode(),
            )
        return HttpResponse(200, json.dumps(data).encode())

    def index(self, crossref: bool = False) -> domain.ToolObservation:
        if crossref:
            self.work.update(doi="10.1234/other", title="Unrelated record", type="review")
        task = domain.QueryTask(
            "QT-index",
            self.run.run_id,
            self.opp.opportunity_id,
            "Q02",
            "核对论文",
            "search_papers",
            sources=("S03", "S04") if crossref else ("S03",),
            params={"query": NAME, "filters": {"author_name": NAME, "institution": UNIT}},
            status=domain.TaskStatus.QUEUED,
            idempotency_key="index",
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
        self.assertFalse(errors)
        self.runner._settle_executions(self.run, self.opp, self.entity, [result], 0, now=NOW)
        self.assertTrue(result.observation.status.usable, result.observation)
        return result.observation

    def follow(self, index: int) -> bool:
        errors: list[str] = []
        result = self.runner._run_evidence_followups(
            self.run,
            self.opp,
            self.entity,
            index,
            now=NOW,
            errors=errors,
        )
        self.assertEqual(errors, [])
        return result

    def assert_body(self, count: int) -> None:
        self.assertEqual(len(self.calls), count)
        self.assertEqual(self.calls[-1], XML)
        started = self.ledger.list_events(self.run.run_id, event_type="upstream_request_started")
        reserved = self.ledger.list_events(self.run.run_id, event_type="tool_request_reserved")
        self.assertEqual(len(started), count)
        self.assertEqual(len(reserved), count)
        self.assertEqual(
            {e["payload"]["reservation_id"] for e in started},
            {e["payload"]["reservation_id"] for e in reserved},
        )
        used = self.ledger.budget_used(self.run.run_id, self.opp.opportunity_id)
        self.assertEqual(used["requests"], count)
        (body,) = (
            doc
            for doc in self.runner._documents(self.run.run_id).values()
            if doc.access_level == domain.AccessLevel.ARTICLE_TEXT
        )
        self.assertEqual(body.identifiers["doi"], DOI)
        text = self.ledger.get_verified_document_text(body.document_id)
        self.assertIn(f"署名机构：{NAME} | {UNIT}", text)
        traces = dict(paper_experiment_passages(text))
        self.assertIn("XRD", traces["表征方法"])
        self.assertEqual(traces[f"作者贡献（{NAME}）"], f"{NAME}: Supervision")
        self.assertEqual(traces["作者贡献（Rui Other）"], "Rui Other: Investigation")
        self.assertFalse(self.follow(3))

    def assert_baseline(self, count: int) -> None:
        # Previously only task signals admitted direct reads. Without a publisher
        # receipt there were no title options. Replay on the same settled index.
        self.assertEqual(len(self.ledger.list_observations(self.run.run_id)), 1)
        with (
            patch(
                "mca_harness.runtime.evidence_recovery.paper_recovery_priority", paper_task_priority
            ),
            patch("mca_harness.runtime.runner.archive_followups", return_value=()),
        ):
            self.assertFalse(self.follow(1))
        self.assertEqual(len(self.calls), count)
        self.assertFalse(self.runner._documents(self.run.run_id))
        self.assertFalse(self.ledger.list_claims(self.opp.opportunity_id, self.run.run_id))

    def test_author_position_is_a_read_hint_only(self) -> None:
        (item,) = self.index().items
        self.assertEqual(paper_task_priority(item), 0)
        self.assert_baseline(2)
        self.assertTrue(self.follow(1))
        self.assertEqual(self.calls[-1], publisher_route(DOI))
        self.assertTrue(self.follow(2))
        self.assert_body(5)
        claims = self.ledger.list_claims(self.opp.opportunity_id, self.run.run_id)
        self.assertCountEqual([c.judgment_key for c in claims], ["DIR-MENTION", "DIR-PARTIAL"])
        (method,) = [c for c in claims if c.judgment_key == "DIR-PARTIAL"]
        self.assertEqual(method.status, domain.ClaimStatus.ACCEPTED)
        self.assertEqual(method.validated_anchor, 2)
        self.assertIn("合作研究", method.fact)
        self.assertIn("partner facility", method.quote)

    def test_cross_script_affiliation_remains_unverified(self) -> None:
        obs = self.index(crossref=True)
        (item,) = (row for row in obs.items if row.source_id == "S04")
        self.assertEqual(item.identifiers["author_affiliation_status"], "unverified")
        self.assert_baseline(3)
        self.assertTrue(self.follow(1))
        self.assert_body(5)
        claims = self.ledger.list_claims(self.opp.opportunity_id, self.run.run_id)
        self.assertEqual([(c.judgment_key, c.quote) for c in claims], [("DIR-MENTION", TITLE)])

    def test_other_doi_with_same_title_is_not_read(self) -> None:
        self.archive_doi += "-other"
        self.index(crossref=True)
        self.assertTrue(self.follow(1))
        self.assertFalse(self.follow(2))
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.runner._documents(self.run.run_id))

    def test_denied_archive_does_not_fall_back_to_publisher(self) -> None:
        self.xml_status = 403
        self.index(crossref=True)
        self.assertTrue(self.follow(1))
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.calls[-1], XML)
        self.assertFalse(self.follow(2))
        self.assertFalse(self.runner._documents(self.run.run_id))

    def test_same_name_twice_in_one_byline_is_ambiguous(self) -> None:
        self.crossref["author"].append(
            {
                "given": "Lina",
                "family": "Example",
                "affiliation": [{"name": "Another University"}],
            }
        )
        self.index(crossref=True)
        self.assertFalse(self.follow(1))

    def test_no_method_signal_for_unverified_author(self) -> None:
        self.crossref.pop("abstract")
        self.index(crossref=True)
        self.assertFalse(self.follow(1))

    def test_matched_article_without_a_registered_publisher(self) -> None:
        self.work.update(doi="10.1234/another-journal")
        self.index()
        self.assertTrue(self.follow(1))
        self.assertEqual(len(self.calls), 3)
        self.assertFalse(self.follow(2))
        self.assertFalse(self.runner._documents(self.run.run_id))

    def test_unique_dotted_initials_only(self) -> None:
        original = (
            "作者：Lina Example、Rui Other、Ren Other\n"
            "【正文节：Author contributions】\n"
            "L.E. supervised the study. R.O. performed measurements."
        )
        self.assertEqual(
            dict(paper_experiment_passages(original)),
            {"作者贡献（Lina Example）": "L.E. supervised the study."},
        )

    def test_coauthor_affiliation_and_substring_cannot_bind(self) -> None:
        self.crossref["author"] = [
            {"given": "Lina", "family": "Example", "affiliation": [{"name": f"New {ALIAS}"}]},
            {"given": "Rui", "family": "Other", "affiliation": [{"name": ALIAS}]},
        ]
        self.index(crossref=True)
        self.assertFalse(self.follow(1))
        self.assertEqual(len(self.calls), 3)

    def test_coauthor_position_cannot_bind(self) -> None:
        self.author.update(author_position="middle", is_corresponding=False)
        self.work["authorships"].append(
            {
                **self.author,
                "author": {"display_name": "Rui Other"},
                "is_corresponding": True,
            }
        )
        self.index()
        self.assertFalse(self.follow(1))

    def test_only_one_position_only_publisher_read(self) -> None:
        self.works.append({**self.work, "doi": DOI + "-other", "title": TITLE + " at low pH"})
        self.index()
        self.assertTrue(self.follow(1))
        self.assertEqual(self.calls[-1], publisher_route(DOI))
        pending = self.runner._pending_original_recoveries(
            self.run,
            self.opp,
            self.ledger.list_observations(self.run.run_id),
            self.ledger.list_tasks(self.opp.opportunity_id, self.run.run_id),
        )
        self.assertFalse(pending)

    def test_same_name_in_two_units_cannot_supply_position(self) -> None:
        self.work["authorships"].append(
            {
                **self.author,
                "institutions": [
                    {"id": "https://openalex.org/I8888", "display_name": "East University"},
                ],
            }
        )
        self.index()
        self.assertFalse(self.follow(1))

    def test_crossref_matched_row_needs_no_openalex_fields(self) -> None:
        self.crossref["author"][0]["affiliation"] = [{"name": UNIT}]
        obs = self.index(crossref=True)
        (item,) = (row for row in obs.items if row.source_id == "S04")
        self.assertEqual(item.identifiers["author_affiliation_status"], "matched")
        self.assertNotIn("matched_institution", item.identifiers)
        self.assertTrue(self.follow(1))
        self.assertTrue(self.follow(2))
        self.assert_body(6)

    def test_theory_only_is_not_retrieved_for_position(self) -> None:
        self.work.update(title="First-principles calculations of ceramic electrodes")
        self.index()
        self.assertFalse(self.follow(1))
