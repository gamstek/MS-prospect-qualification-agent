from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from mca_harness.domain import (
    AccessLevel,
    DocType,
    DocumentVersion,
    Entity,
    ObsStatus,
    QueryTask,
    ToolObservation,
    Track,
)
from mca_harness.runtime.author_retry import choose_author_retry, choose_institution_retry
from mca_harness.tools.academic_institution import (
    indexed_paper_author_matches, indexed_team_affiliations, verified_institution_domains,
)
from mca_harness.tools.base import HttpRequest, HttpResponse, SearchRequest
from mca_harness.tools.connectors.openalex import OpenAlexConnector
from tests.test_tools import FakeTransport, ToolLayerTestCase, json_http


RUN = "R-PROOF"
OPPORTUNITY = "O-ACA-PROOF-1"
UNIT = "东川材料研究所"
AUTHOR = "Ming Li"
HOST = "mri.btbu.edu.cn"
DOCUMENT = "D-PROOF"
MATCHED = {"id": "https://openalex.org/I91", "display_name": "Institute of Materials",
           "homepage_url": f"https://www.{HOST}/", "ror": "https://ror.org/012342367"}
OTHER = {"id": "https://openalex.org/I92", "display_name": "Institute of Materials Science",
         "homepage_url": "https://metal.example.edu/"}


def _author(identifier: int, name: str, unit: dict) -> dict:
    return {"author": {"id": f"https://openalex.org/A{identifier}", "display_name": name},
            "institutions": [unit]}


class OpenAlexInstitutionRecoveryTest(ToolLayerTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ctx = self.ctx()
        self.ctx.run_id = RUN
        self.ctx.reserve_request = Mock(return_value=True)
        self.document = DocumentVersion(
            DOCUMENT, RUN, "S29", f"http://{HOST}/faculty/li.html",
            title=f"李明 -- {UNIT}", doc_type=DocType.NEWS, access_level=AccessLevel.ARTICLE_TEXT,
        )
        self.read = ToolObservation("OB-READ", RUN, OPPORTUNITY, "QT-READ", "read_document",
                                    document_ids=(DOCUMENT,))
        self.ctx.store = SimpleNamespace(
            get_run=lambda _run_id: SimpleNamespace(cutoff_date="2026-12-07"),
            list_observations=lambda run_id, opp_id: (
                [self.read] if self.read and (run_id, opp_id) == (RUN, OPPORTUNITY) else []),
            find_document=lambda doc_id: self.document if doc_id == DOCUMENT else None,
            get_document_text=lambda _doc_id: f"{UNIT}\n李明\n教授\n材料性能研究",
        )
        self.request = SearchRequest(
            query=AUTHOR, sources=("S03",), track="academic", card_id="Q02",
            filters={"author_name": AUTHOR, "institution": UNIT},
            entity={"canonical_name": "李明", "primary_unit": UNIT},
            opportunity={"opportunity_id": OPPORTUNITY},
        )

    def test_paper_team_discovery_uses_the_actual_author_row(self) -> None:
        department = "School of Ceramic Engineering, Institute of Materials"
        entity = Entity("E-PROOF", RUN, Track.ACADEMIC, AUTHOR, primary_unit=UNIT)
        work = {
            "id": "https://openalex.org/W111111", "title": "Characterization of ceramics",
            "doi": "https://doi.org/10.1021/example",
            "authorships": [
                {**_author(5, AUTHOR, MATCHED), "raw_author_name": "Meng Li",
                 "raw_affiliation_strings": [department]},
            ],
        }
        connector = OpenAlexConnector()
        inconsistent, _ = connector._parse_work(work, "S03", 1)
        inconsistent.identifiers.update({
            "author_affiliation_status": "matched", "matched_author_name": AUTHOR,
            "matched_institution": UNIT, "matched_institution_names": ["Institute of Materials"],
        })
        obs = ToolObservation("OBS-MATCH", RUN, OPPORTUNITY, "QT-MATCH", "search_papers",
                              items=(inconsistent,))
        self.assertFalse(connector._matched_authorship(work, AUTHOR, "I91"))
        self.assertFalse(indexed_paper_author_matches(inconsistent, entity))
        self.assertFalse(indexed_team_affiliations([obs], entity))
        work["authorships"][0]["raw_author_name"] = AUTHOR
        correct, _ = connector._parse_work(work, "S03", 1)
        correct.identifiers.update(inconsistent.identifiers)
        obs.items = (correct,)
        self.assertTrue(connector._matched_authorship(work, AUTHOR, "I91"))
        self.assertTrue(indexed_paper_author_matches(correct, entity))
        self.assertEqual(indexed_team_affiliations([obs], entity), (department,))

    def _transport(self, institutions: list[dict]) -> FakeTransport:
        profiles = [
            {"id": "https://openalex.org/A4", "display_name": "Li Ming",
             "last_known_institutions": [OTHER]},
            {"id": "https://openalex.org/A7", "display_name": "Li Ming",
             "last_known_institutions": [], "affiliations": [{"institution": MATCHED}]},
            {"id": "https://openalex.org/A5", "display_name": "Li Ming",
             "display_name_alternatives": [AUTHOR],
             "last_known_institutions": [], "affiliations": [{"institution": MATCHED}]},
            {"id": "https://openalex.org/A6", "display_name": "Nan Zhang",
             "last_known_institutions": [MATCHED]},
        ]
        works = [
            {"id": "https://openalex.org/W111111", "title": "Same author and original institution",
             "authorships": [_author(5, AUTHOR, MATCHED)]},
            {"id": "https://openalex.org/W222222", "title": "Institution belongs to coauthor",
             "authorships": [_author(5, AUTHOR, OTHER), _author(6, "Nan Zhang", MATCHED)]},
            {"id": "https://openalex.org/W333333", "title": "Wrong author identifier",
             "authorships": [_author(4, AUTHOR, MATCHED)]},
            {"id": "https://openalex.org/W444444", "title": "Lower-ranked author profile",
             "authorships": [_author(7, AUTHOR, MATCHED)]},
        ]

        def institution_response(req: HttpRequest) -> HttpResponse:
            query = parse_qs(urlsplit(req.url).query)
            if "search" in query:
                return json_http({"results": [OTHER]})
            self.assertEqual(query["filter"], ["openalex:I92|I91"])
            return json_http({"results": institutions})

        return FakeTransport([("/institutions?", institution_response),
                              ("/authors?", json_http({"results": profiles})),
                              ("/works?", json_http({"results": works}))])

    def test_rebinds_verified_homepage_and_keeps_same_author_row(self) -> None:
        transport = self._transport([OTHER, MATCHED])
        result = OpenAlexConnector(transport=transport).search(self.request, self.ctx)
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 4)
        self.assertEqual(self.ctx.reserve_request.call_count, 3)
        self.assertEqual([item.title for item in result.items],
                         ["Same author and original institution"])
        self.assertEqual(result.items[0].identifiers["matched_institution"], UNIT)
        self.assertEqual(result.items[0].identifiers["matched_institution_names"],
                         [UNIT, MATCHED["display_name"]])
        route = result.request["discovery_routes"]["S03"]["institution_resolution"]
        self.assertEqual(route["document_id"], DOCUMENT)
        self.assertEqual(route["openalex_id"], "I91")
        works_filter = parse_qs(urlsplit(transport.calls[-1].url).query)["filter"][0]
        self.assertIn("author.id:A5", works_filter)
        self.assertIn("institutions.id:I91", works_filter)
        self.assertIn("to_publication_date:2026-12-07", works_filter)

    def test_rejects_near_name_at_another_official_domain_and_caches_miss(self) -> None:
        wrong_domain = {**MATCHED, "homepage_url": "https://mri.invalid.edu/"}
        transport = self._transport([OTHER, wrong_domain])
        connector = OpenAlexConnector(transport=transport)
        first = connector.search(self.request, self.ctx)
        second = connector.search(self.request, self.ctx)
        self.assertEqual(first.request_count, 3)
        self.assertEqual(second.request_count, 0)
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(first.items, [])
        self.assertEqual(first.stop_reason, "OPENALEX_INSTITUTION_UNRESOLVED")

    def test_ambiguous_shared_domain_does_not_choose_a_provider_identifier(self) -> None:
        wrong_unit = {**OTHER, "homepage_url": MATCHED["homepage_url"]}
        transport = self._transport([MATCHED, wrong_unit])
        result = OpenAlexConnector(transport=transport).search(self.request, self.ctx)
        self.assertEqual(result.items, [])
        self.assertEqual(result.request_count, 3)
        route = result.request["discovery_routes"]["S03"]["institution_resolution"]
        self.assertEqual(route["reason"], "ambiguous_official_domain")

    def test_retry_can_use_archive_proof_after_initial_name_miss(self) -> None:
        transport = self._transport([OTHER, MATCHED])
        connector = OpenAlexConnector(transport=transport)
        read, self.read = self.read, None
        first = connector.search(self.request, self.ctx)
        self.assertEqual(first.request_count, 1)
        self.read = read
        second = connector.search(self.request, self.ctx)
        self.assertEqual(second.request_count, 3)
        self.assertEqual(len(second.items), 1)

    def test_hard_budget_does_not_charge_or_follow_next_institution_call(self) -> None:
        transport = self._transport([OTHER, MATCHED])
        self.ctx.reserve_request = Mock(side_effect=[True, False])
        result = OpenAlexConnector(transport=transport).search(self.request, self.ctx)
        self.assertEqual(result.stop_reason, "P_BUDGET_EXHAUSTED")
        self.assertEqual(result.request_count, 2)
        self.assertEqual(len(transport.calls), 2)

    def test_source_record_has_to_belong_to_this_opportunity_and_publisher(self) -> None:
        records = ((self.document, "O-ACA-OTHER"),
                   (replace(self.document, run_id="R-OTHER"), OPPORTUNITY),
                   (replace(self.document, publish_date="2027-01-01"), OPPORTUNITY),
                   (replace(self.document, identifiers={"candidate_scope": "affiliation_diagnosis"}),
                    OPPORTUNITY),
                   (replace(self.document, url="https://generic.example.com/a"), OPPORTUNITY))
        for document, opportunity in records:
            with self.subTest(document=document, opportunity=opportunity):
                self.document = document
                domains = verified_institution_domains(
                    self.ctx.store, RUN, opportunity, UNIT, self.ctx.policy, cutoff="2026-12-07",
                )
                self.assertEqual(domains, {})

    def test_recovery_is_once_and_does_not_spend_spelling_retry_on_institution_error(self) -> None:
        entity = Entity("E-1", RUN, Track.ACADEMIC, "李明", primary_unit=UNIT)
        original = QueryTask("QT-1", RUN, OPPORTUNITY, "Q02", "研究方向", "search_papers",
                             sources=("S03", "S04"),
                             params={"query": AUTHOR, "filters": {"author_name": AUTHOR}})
        past = replace(original, task_id="QT-2", params={
            "query": "李明", "author_retry": "input_name", "filters": {"author_name": "李明"},
        })
        observation = ToolObservation("O-1", RUN, OPPORTUNITY, "QT-1", "search_papers",
            status=ObsStatus.UNKNOWN_EMPTY, stop_reason="OPENALEX_INSTITUTION_UNRESOLVED")
        second = replace(observation, observation_id="O-2", task_id="QT-2")
        self.assertIsNone(choose_author_retry(entity, [original], [observation]))
        self.assertIsNone(choose_institution_retry(entity, [original], [observation], {}))
        retry = choose_institution_retry(entity, [original, past], [observation, second],
                                         {HOST: DOCUMENT})
        self.assertEqual((retry.author_name, retry.method, retry.origin_document_id),
                         (AUTHOR, "verified_institution", DOCUMENT))
        pending = replace(past, task_id="QT-3", params={"author_retry": retry.method})
        self.assertIsNone(choose_institution_retry(
            entity, [original, past, pending], [observation, second], {HOST: DOCUMENT}))
