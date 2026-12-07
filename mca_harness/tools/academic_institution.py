"""Institution lookup clues anchored to originals read for the active opportunity."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from .. import util
from ..domain import AccessLevel, DocType
from .connectors.academic_portal import campus_root, publisher_matches

if TYPE_CHECKING:
    from ..config import Policy
    from ..store import Store


def verified_institution_domains(
    store: Store | None,
    run_id: str,
    opportunity_id: str,
    institution: str | None,
    policy: Policy | None,
    *,
    cutoff: str | date | None = None,
) -> dict[str, str]:
    """Find exact official publisher labels with a domain and retained document ID.

    A legacy HTTP original can corroborate the *lookup domain*. This does not
    substitute for collecting the original over HTTPS before scoring the page.
    """
    if not store or not run_id or not opportunity_id or not institution or policy is None:
        return {}
    last_day = util.parse_date(cutoff)
    matches: dict[str, str] = {}
    observations = store.list_observations(run_id, opportunity_id)
    documents = dict.fromkeys(doc_id for obs in observations if obs.tool == "read_document"
                              for doc_id in obs.document_ids)
    for doc_id in documents:
        doc = store.find_document(doc_id)
        if (doc is None or doc.run_id != run_id or doc.source_id not in {"S29", "S33"}
                or doc.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
                or doc.doc_type not in {DocType.NEWS, DocType.OTHER, DocType.PROJECT_RECORD}
                or (doc.identifiers or {}).get("candidate_scope") == "affiliation_diagnosis"):
            continue
        published = util.parse_date(doc.publish_date)
        if published and last_day and published > last_day:
            continue
        try:
            parts = urlsplit(doc.url)
            if (parts.scheme not in {"http", "https"} or not parts.hostname
                    or parts.port not in (None, 80 if parts.scheme == "http" else 443)
                    or parts.username or parts.password or not policy.domain_allowed(doc.url)):
                continue
        except ValueError:
            continue
        host = parts.hostname.removeprefix("www.")
        https = parts._replace(scheme="https", netloc=parts.hostname).geturl()
        if (host not in matches and campus_root(https, policy)
                and (original := store.get_document_text(doc.document_id))
                and publisher_matches(institution, doc.title, original, doc.publisher)):
            matches[host] = doc.document_id
    return matches
