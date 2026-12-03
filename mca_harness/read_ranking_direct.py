"""Run the unchanged deterministic reading and verification path on frozen originals."""

from __future__ import annotations

from typing import Callable, Mapping, Sequence

from . import util
from .academic_papers import paper_identity
from .config import Config
from .decision.workflow import ORIGINAL_LEVELS
from .domain import ClaimDecision, DocType, DocumentVersion, Entity, Opportunity, QueryTask, Run, ToolObservation
from .errors import StoreError
from .runtime.planner import HeuristicPlanner
from .runtime.runner import ResearchRunner
from .store import Store
from .tools.base import ExecutionResult


def replay_archived_reads(config: Config, store: Store, run: Run, opportunity: Opportunity,
                          entity: Entity, executions: Sequence[ExecutionResult]) -> list[list[ClaimDecision]]:
    """Read parsed, frozen snapshots in a writable sandbox ledger with no tool execution."""
    runner = ResearchRunner(config=config, store=store, registry=None, planner=HeuristicPlanner(config),
                            clock=lambda: run.created_at)
    return runner._claims_for_executions(run, opportunity, entity, executions, now=run.created_at)


def _original_documents(store: Store, run: Run, target: Mapping) -> list[DocumentVersion]:
    document_id = str(target.get("document_id") or "")
    url = util.url_key(str(target.get("original_url") or ""))
    identifier = str(target.get("identifier") or "").strip()
    doi = identifier.casefold().removeprefix("doi:").strip()
    matches = []
    for document in store.list_documents(run.run_id):
        by_doi = doi.startswith("10.") and document.doc_type is DocType.PAPER and paper_identity(document) == doi
        origins = store.document_origins(document.document_id) if url else ()
        by_url = bool(url and (util.url_key(document.url) == url or any(util.url_key(row["url"]) == url for row in origins)))
        if document.document_id == document_id or by_url or by_doi:
            matches.append(document)
    return sorted(matches, key=lambda doc: (doc.access_level not in ORIGINAL_LEVELS,
                                             doc.document_id != document_id, doc.document_id))


def replay_known_original(config: Config, store: Store, run: Run, opportunity: Opportunity,
                          entity: Entity, target: Mapping, *,
                          read_text: Callable[[str], str] | None = None) -> dict:
    """Supply the labeled original from the same frozen corpus to the existing reader."""
    reader = read_text or store.get_verified_document_text
    result = {"target_id": target["id"], "expected_fields": list(target.get("fields") or []),
              "original_url": target.get("original_url") or "", "status": "no_frozen_original",
              "document_id": "", "decisions": []}
    for document in _original_documents(store, run, target):
        if document.access_level not in ORIGINAL_LEVELS:
            if result["status"] == "no_frozen_original":
                result.update(status="partial_access", document_id=document.document_id, access=document.access_level.value)
            continue
        try:
            text = reader(document.document_id)
        except (StoreError, OSError, UnicodeError):
            text = ""
        if not text:
            result.update(status="unavailable_frozen_text", document_id=document.document_id, access=document.access_level.value)
            continue
        task_id = util.make_id("REPLAY-DIRECT", run.run_id, opportunity.opportunity_id, target["id"], document.document_id)
        task = QueryTask(task_id, run.run_id, opportunity.opportunity_id, str(target.get("card_id") or ""),
                         str(target.get("question") or ""), "read_document", sources=(document.source_id,),
                         params={"url": document.url}, created_at=run.created_at)
        store.add_task(task)
        observation = ToolObservation(util.make_id("OBS", task_id), run.run_id, opportunity.opportunity_id, task_id,
                                      "read_document", document_ids=(document.document_id,), request_count=0)
        decisions, = replay_archived_reads(config, store, run, opportunity, entity,
                                          [ExecutionResult(observation, (document,), {document.document_id: text})])
        result.update(status="reader_executed", document_id=document.document_id, access=document.access_level.value,
                      locator_kind=document.locator_kind, text_fingerprint=util.sha256_text(text),
                      decisions=[{"status": decision.status.value, "reason": decision.reason_code,
                                  "fact_class": decision.claim.fact_class, "support": decision.claim.support.value,
                                  "anchor": decision.claim.validated_anchor, "scope": decision.claim.claim_scope,
                                  "unit": decision.claim.applicable_unit, "locator": decision.claim.locator,
                                  "fact": util.public_event_text(decision.claim.fact, 250)}
                                 if decision.claim else {"status": decision.status.value, "reason": decision.reason_code}
                                 for decision in decisions])
        return result
    return result
