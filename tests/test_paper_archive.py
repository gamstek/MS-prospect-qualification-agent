import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from mca_harness import util
from mca_harness.config import load_config
from mca_harness.domain import (
    AccessLevel, DocType, Entity, ObservationItem, Opportunity, QueryTask, Run, RunStatus, ToolObservation, Track,
)
from mca_harness.store import Store
from mca_harness.tools import build_registry
from mca_harness.tools.base import build_document
from mca_harness.tools.paper_archive import HistoricalPaperArchive


CFG = load_config(Path(__file__).resolve().parent.parent / "config")
DOI = "10.1234/archive-paper"
BODY = "Materials and Methods. Twenty powder samples were measured with X-ray diffraction."
URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC1234/fullTextXML"


class HistoricalPaperTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.batch = self.root / "archive" / "batch"
        marker = self.batch / "config_snapshot" / "manifest.json"
        marker.parent.mkdir(parents=True)
        marker.write_text("{}", encoding="utf-8")
        self.history = HistoricalPaperArchive([self.root])
        self.current_run = Run("R-NEW", "2026-11-25", created_at="2026-11-25T08:00:00Z")
        self.entity = Entity("E-NEW", "R-NEW", Track.ACADEMIC, "First Author", primary_unit="Example University")
        self.opportunity = Opportunity("O-NEW", "R-NEW", "E-NEW", Track.ACADEMIC, "Example University", "待核",
                                       created_at=self.current_run.created_at)
        item = ObservationItem("I-NEW", "Materials characterization", source_id="S03", url=f"https://doi.org/{DOI}",
                               doc_type="paper", publish_date="2025-05-01", identifiers={
                                   "doi": DOI, "author_affiliation_status": "matched",
                                   "matched_author_name": "First Author", "matched_institution": "Example University"})
        self.lead = ToolObservation("O-LEAD", "R-NEW", "O-NEW", "T-DISCOVER", "search_papers", items=(item,))
        self.old_run = Run("R-OLD", "2026-10-04", status=RunStatus.REPORTED, created_at="2026-10-04T09:00:00Z")
        self.old_doc = build_document(run_id="R-OLD", source_id="S39", url=URL, text=BODY,
                                      doc_type=DocType.PAPER, access_level=AccessLevel.ARTICLE_TEXT,
                                      publish_date="2025-05-01", fetched_at=self.old_run.created_at,
                                      identifiers={"doi": DOI, "methods_available": True,
                                                   "origin_document_id": "OLD-WORKFLOW"})
        self.save_archive(self.old_doc)

    def save_archive(self, doc, *, offline=False, unit="Example University"):
        run = replace(self.old_run, tool_capability_snapshot={"runtime": {"offline_only": offline}})
        with Store(self.batch / "ledger.sqlite") as store:
            if not store.list_runs():
                store.create_run(run)
                store.add_entity(replace(self.entity, run_id="R-OLD", entity_id="E-OLD", primary_unit=unit))
                store.add_opportunity(replace(self.opportunity, run_id="R-OLD", opportunity_id="O-OLD",
                                              entity_id="E-OLD", execution_unit=unit))
            else:
                store.update_run(run)
            store.record_observation(ToolObservation("O-ACQUIRED", "R-OLD", "O-OLD", "T-READ", "read_document",
                document_ids=(doc.document_id,), created_at=doc.fetched_at), documents=(doc,), texts={doc.document_id: BODY})

    def find(self, lead=None, opportunity=None, entity=None):
        return self.history.find(opportunity or self.opportunity, entity or self.entity, (lead or self.lead,),
                                 config=CFG, cutoff=self.current_run.cutoff_date)

    def test_exact_doi_original_provenance_survives_a_zero_request_read(self):
        (paper,) = self.find()
        self.assertEqual(paper.text, BODY)
        self.assertEqual(paper.scope["text_sha256"], util.sha256_text(BODY))
        self.assertEqual(paper.scope["acquisition_observation_id"], "O-ACQUIRED")
        self.assertEqual(paper.scope["matched_observation_id"], self.lead.observation_id)

        def network_never_allowed(_request):
            self.fail("the historical read tried to access the network")

        with Store(self.root / "current" / "ledger.sqlite") as store:
            store.create_run(self.current_run)
            store.add_entity(self.entity)
            store.add_opportunity(self.opportunity)
            store.record_observation(self.lead)
            used = CFG.thresholds.budgets["requests_per_opportunity"]
            store.add_budget(self.current_run.run_id, self.opportunity.opportunity_id, "requests", used)
            with build_registry(CFG, CFG.policy, store, transport=network_never_allowed,
                                paper_archive=self.history) as registry:
                task = QueryTask("T-NEW", "R-NEW", "O-NEW", "Q02", "表征执行方", "read_document", sources=("S39",),
                                 params={"url": URL, "document_ref": DOI, "source_id": "S39", "historical_paper": True},
                                 idempotency_key="archive-1")
                result = registry.execute(task, self.opportunity, self.entity)
                document, = result.documents
                self.assertEqual(result.observation.request_count, 0)
                self.assertEqual(result.observation.actual_params["historical_original"], paper.scope)
                self.assertEqual(document.run_id, self.current_run.run_id)
                self.assertNotEqual(document.document_id, paper.document.document_id)
                self.assertNotIn("origin_document_id", document.identifiers)
                self.assertEqual(result.texts[document.document_id], BODY)
                self.assertEqual(store.budget_used("R-NEW", "O-NEW")["requests"], used)
                missing = registry.execute(replace(task, task_id="T-DIFFERENT", idempotency_key="archive-2",
                    params={**task.params, "document_ref": "10.1234/another"}), self.opportunity, self.entity)
                self.assertEqual(missing.observation.request_count, 0)
                self.assertEqual(missing.documents, ())

    def test_requires_reconfirmed_author_unit_and_historical_acquisition(self):
        item = self.lead.items[0]
        for attr, value in (("matched_author_name", "Different Author"), ("matched_institution", "Other University"),
                            ("author_affiliation_status", "unverified")):
            different = replace(item, identifiers={**item.identifiers, attr: value})
            self.assertEqual(self.find(lead=replace(self.lead, items=(different,))), ())
        self.assertEqual(self.find(lead=replace(self.lead, opportunity_id="O-DIFFERENT")), ())
        self.assertEqual(self.find(opportunity=replace(self.opportunity, created_at="2026-09-01T09:00:00Z")), ())
        self.save_archive(self.old_doc, offline=True)
        self.assertEqual(self.find(), ())

    def test_rejects_corrupted_body(self):
        (self.batch / "documents" / f"{self.old_doc.document_id}.txt").write_text(BODY + "?", encoding="utf-8")
        self.assertEqual(self.find(), ())


if __name__ == "__main__":
    unittest.main()
