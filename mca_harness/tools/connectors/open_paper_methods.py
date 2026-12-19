"""Read public paper originals for a known DOI or PMCID."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import date
from typing import Any, Mapping
from urllib.parse import urlencode, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, ReadRequest, SearchRequest,
    ToolDocument, ToolResult, TransportError, build_document, build_item,
    classify_http_status, html_headers, single_source_result, source_family_for,
    source_status, urllib_transport,
)
from .paper_supplements import FIGSHARE_ARTICLES, read_supplement, search_supplement, supplement_record_url
from .publisher_papers import arxiv_id_for_doi, publisher_route, read_publisher_paper


BASE_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest"
_XML_PATH = re.compile(r"/europepmc/webservices/rest/(PMC[1-9]\d*)/fullTextXML")
_DOI = re.compile(r"10\.\d{4,9}/[^\s<>\"\\]+")
_PMCID = re.compile(r"PMC[1-9]\d*")
_METHOD_NAMES = re.compile(
    r"\b(methods?|methodology|experimental(?: section| procedures?| details?| setup)?|"
    r"computational details|simulation setup)\b|材料与方法|研究方法|实验方法|实验部分", re.I)
_RESULT_NAMES = re.compile(r"\bresults?\b|实验结果|结果与讨论", re.I)
_CONTRIBUTION_NAMES = re.compile(
    r"^(?:authors?['’]?\s+)?contributions?$|^CRediT(?: authorship)? contribution statement$|作者(?:贡献|分工)", re.I,
)
_BODY_LIMIT = 8_000_000


def normal_doi(value: Any) -> str:
    doi = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "",
                 str(value or "").strip().lower())
    return doi if len(doi) <= 300 and _DOI.fullmatch(doi) else ""


def scholarly_title_key(value: str) -> str:
    text = re.sub(r"<[^>]+>", " ", str(value or ""))
    return "".join(char for char in util.nfkc(text).casefold() if char.isalnum())


def normal_pmcid(value: Any) -> str:
    pmcid = str(value or "").strip().upper()
    return pmcid if len(pmcid) <= 20 and _PMCID.fullmatch(pmcid) else ""


def _xml_pmcid(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    match = _XML_PATH.fullmatch(parts.path)
    return (match.group(1) if match and not parts.query and not parts.fragment
            and parts.scheme == "https" and parts.netloc == "www.ebi.ac.uk" else "")


def _visible(element: ET.Element | None) -> str:
    return util.redact_pii(util.norm_text("".join(element.itertext()))) if element is not None else ""


def _section_blocks(section: ET.Element):
    for node in section:
        if node.tag in {"p", "list", "disp-quote"}:
            yield _visible(node)
        elif node.tag in {"fig", "fig-group", "table-wrap", "supplementary-material"}:
            captions = [node] if node.tag != "fig-group" else [node, *node.findall("fig")]
            for figure in captions:
                caption = _visible(figure.find("caption"))
                if caption:
                    yield " ".join(filter(None, (_visible(figure.find("label")), caption)))
            for row in node.findall(".//tr"):
                yield " | ".join(filter(None, (_visible(cell) for cell in row)))


def _publishing_date(metadata: ET.Element) -> str | None:
    typed_dates: set[date] = set()
    untyped_dates: set[date] = set()
    for element in metadata.findall("pub-date"):
        date_type = element.get("pub-type") or element.get("date-type") or ""
        if date_type not in {"", "ppub", "epub", "pub", "publication"}:
            continue
        iso_date = element.get("iso-8601-date", "")
        try:
            parsed = date.fromisoformat(iso_date) if iso_date else date(
                int(element.findtext("year", "")), int(element.findtext("month", "")),
                int(element.findtext("day", "")))
        except ValueError:
            continue
        (typed_dates if date_type else untyped_dates).add(parsed)
    if typed_dates:
        return min(typed_dates).isoformat()
    return next(iter(untyped_dates)).isoformat() if len(untyped_dates) == 1 else None


def _sections(section: ET.Element, path: tuple[str, ...] = (), role: str = "body"):
    label = _visible(section.find("title"))
    here = (*path, label) if label else path
    kind = (section.get("sec-type") or "").lower()
    if kind in {"methods", "materials", "materials-methods"} or _METHOD_NAMES.search(label):
        role = "methods"
    elif kind == "results" or _RESULT_NAMES.search(label):
        role = "results"

    if paragraphs := list(filter(None, _section_blocks(section))):
        yield role, " / ".join(here) or "正文", paragraphs
    for child in section.findall("sec"):
        yield from _sections(child, here, role)


def parse_jats_article(content: bytes) -> tuple[ET.Element, ET.Element]:
    if len(content) > _BODY_LIMIT or b"<!ENTITY" in content:
        raise ValueError("unsupported XML size or entities")
    root = ET.fromstring(content)
    if root.tag.startswith("{"):
        for node in root.iter():
            node.tag = node.tag.rsplit("}", 1)[-1]
    metadata = root.find("front/article-meta")
    if root.tag != "article" or metadata is None:
        raise ValueError("invalid JATS article")
    return root, metadata


def _funding_sections(root: ET.Element, metadata: ET.Element):
    acknowledgments = [_visible(paragraph) for paragraph in root.findall("back//ack//p")]
    if any(acknowledgments):
        yield "Acknowledgments", acknowledgments
    awards = [text for node in metadata.findall(".//funding-group/funding-statement") if (text := _visible(node))]
    for group in metadata.findall(".//funding-group/award-group"):
        funders = [name for source in group.findall("funding-source") if (name := _visible(source))]
        for award in group.findall("award-id"):
            if identifier := _visible(award):
                awards.append(" ".join([*funders, f"Grant number: {identifier}"]))
    if awards:
        yield "Funding", list(dict.fromkeys(awards))


def _contribution_sections(root: ET.Element, metadata: ET.Element, roles: list[str]):
    notes = []
    for section in root.findall("back//sec"):
        title = _visible(section.find("title"))
        if _CONTRIBUTION_NAMES.search(title) or section.get("sec-type", "").lower() in {"author-contributions", "contributions"}:
            notes.extend(_section_blocks(section))
    for note in metadata.findall("author-notes/fn"):
        if note.get("fn-type", "").lower() in {"con", "author-contributions"}:
            notes.extend(_section_blocks(note))
    if statements := list(dict.fromkeys(filter(None, [*notes, *roles]))):
        yield "Author contributions", statements


def retain_jats_article(root: ET.Element, metadata: ET.Element, *, doi: str,
                        pmcid: str = "", limit: int = 20_000) -> dict:
    title = _visible(metadata.find("title-group/article-title")) or pmcid or doi
    affiliations = metadata.findall(".//aff")
    affiliations_by_id = {node.get("id"): _visible(node) for node in affiliations if node.get("id")}
    authors, roles = [], []
    for node in metadata.findall("contrib-group/contrib"):
        if node.get("contrib-type", "author") != "author":
            continue
        name = " ".join(filter(None, (_visible(node.find("name/given-names")),
                                     _visible(node.find("name/surname")))))
        if not name:
            continue
        refs = [ref for xref in node.findall("xref[@ref-type='aff']") for ref in (xref.get("rid") or "").split()]
        linked = util.distinct_ordered(affiliations_by_id[ref] for ref in refs if affiliations_by_id.get(ref))
        authors.append({"name": name, "institutions": linked})
        if explicit_roles := list(filter(None, map(_visible, node.findall("role")))):
            roles.append(f"{name}: {'; '.join(explicit_roles)}")

    header = [f"题名：{title}"]
    if pmcid:
        header.append(f"PMCID：{pmcid}")
    if doi:
        header.append(f"DOI：{doi}")
    if authors:
        header.append("作者：" + "、".join(row["name"] for row in authors))
    if any(row["institutions"] for row in authors):
        header.extend(f"署名机构：{row['name']} | {'；'.join(row['institutions'])}" for row in authors
                      if row["institutions"])
    else:
        institution_texts = util.distinct_ordered(filter(None, map(_visible, affiliations)))
        if institution_texts:
            header.append("机构列表：" + "；".join(institution_texts))

    body = root.find("body")
    ranked = sorted(_sections(body), key=lambda section: {"methods": 0, "results": 1, "body": 2}[section[0]]) if body is not None else []
    text = "\n".join(header)
    visible_sections = []
    # Keep short funding fields independently of the method/results character limit.
    funding_limit = min(3200, max(0, limit - len(text)) // 3)
    for heading, paragraphs in _funding_sections(root, metadata):
        block = "\n\n" + heading + "\n" + "\n".join(paragraphs)
        if len(block) > funding_limit:
            block = block[:funding_limit].rsplit("\n", 1)[0]
        if block.count("\n") > 2:
            text += block
            funding_limit -= len(block)
    # Roles in the JATS back matter would otherwise disappear behind a long methods/results section.
    for heading, paragraphs in _contribution_sections(root, metadata, roles):
        budget = min(2400, max(0, limit - len(text)) // 4)
        prefix = f"\n\n【正文节：{heading}】\n"
        room = budget - len(prefix)
        for paragraph in paragraphs:
            if len(paragraph) <= room:
                text += prefix + paragraph
                prefix = "\n"
                room -= len(paragraph) + len(prefix)
        if prefix == "\n":
            visible_sections.append({"role": "attribution", "heading": heading})
    for role, heading, paragraphs in ranked:
        prefix = f"\n\n【正文节：{heading}】\n"
        if (remaining := limit - len(text) - len(prefix)) <= 0:
            break
        text += prefix + "\n".join(paragraphs)[:remaining]
        visible_sections.append({"role": role, "heading": heading})
    return {"title": title, "text": text, "authors": authors, "sections": visible_sections,
            "published": _publishing_date(metadata),
            "publisher": _visible(root.find("front/journal-meta/publisher/publisher-name")),
            "language": root.get("{http://www.w3.org/XML/1998/namespace}lang") or "en"}


class OpenPaperMethodsConnector(BaseConnector):
    """Resolve exact identifiers to a public JATS archive and preserve body sections."""

    name = "search_papers"
    connector_type = "open_paper_methods"

    def __init__(self, source_ids: tuple[str, ...] = ("S39",), *, transport=None,
                 timeout: float = 25.0) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.timeout = timeout

    def capability(self) -> dict[str, Any]:
        return {
            "tool": self.name, "connector": self.connector_type,
            "source_ids": list(self.source_ids), "automated": True,
            "access_level": AccessLevel.ARTICLE_TEXT.value,
            "supports": {"entities": ["work"], "filters": ["doi", "pmcid"],
                         "fields": ["doi", "pmcid", "methods_sections"], "per_source_limit": 1},
            "note": "按 DOI 和 PMCID 回读开放原件，正文缺失时查有明确论文 DOI 的公开补充材料。",
        }

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = (request.sources or self.source_ids)[0]
        payload = request.to_dict()
        doi = normal_doi(request.filters.get("doi"))
        pmcid = normal_pmcid(request.filters.get("pmcid"))
        oa_locs = request.filters.get("oa_locations") or ()
        if not pmcid and oa_locs:
            for loc in oa_locs:
                if not isinstance(loc, Mapping):
                    continue
                for cand_url in (loc.get("landing_page_url"), loc.get("pdf_url")):
                    hit = re.search(r"/(PMC[1-9]\d*)(?:/|$)", str(cand_url or ""), re.I)
                    if hit:
                        pmcid = normal_pmcid(hit.group(1))
                        if pmcid:
                            break
                if pmcid:
                    break
        alternative_doi = normal_doi(request.filters.get("alternative_doi")) if doi and not pmcid else ""
        paper_title = util.norm_text(str(request.filters.get("paper_title") or ""))
        if not doi and not pmcid and not (24 <= len(paper_title) <= 240):
            return self._failure(self.name, source_id, payload, ObsStatus.BLOCKED,
                                 "PAPER_IDENTIFIER_REQUIRED", "以 DOI 或 PMCID 精确定位全文", count=0)
        if not pmcid and doi and oa_locs:
            direct_oa = [
                (r, u)
                for r, u in resolve_oa_candidates(doi=doi, openalex_locations=oa_locs)
                if r in {"openalex_oa_pdf", "openalex_oa_page"}
                and urlsplit(u).hostname not in {"doi.org", "dx.doi.org", "www.doi.org"}
                and (ctx.policy is None or ctx.policy.domain_allowed(u))
            ]
            # Prefer real open-archive PDFs/pages ahead of slow/gated publisher APIs.
            direct_oa.sort(key=lambda pair: (
                0 if any(h in pair[1] for h in ("pmc.ncbi.nlm.nih.gov", "europepmc.org",
                                                 "hal.science", "mdpi.com", "arxiv.org")) else 1,
                0 if pair[0] == "openalex_oa_pdf" else 1,
            ))
            if direct_oa:
                best_route, best_url = direct_oa[0]
                payload["discovery_routes"] = {
                    source_id: {"provider": best_route, "domain": urlsplit(best_url).hostname,
                                "query": doi},
                }
                return self.ok(
                    items=[build_item(
                        title=paper_title or doi, url=best_url, source_id=source_id,
                        source_family=source_family_for(doi=doi, url=best_url),
                        doc_type=DocType.PAPER, access_level=AccessLevel.METADATA, rank=1,
                        identifiers={"doi": doi, "discovery_route": best_route,
                                     "oa_candidates": [u for _, u in direct_oa[:4]]},
                    )],
                    request=payload, request_count=0,
                    per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
                )
        route = publisher_route(doi) if not pmcid else ""
        if route and (not ctx.policy or ctx.policy.domain_allowed(route)):
            arxiv_id = arxiv_id_for_doi(doi)
            provider = "arxiv_doi" if arxiv_id else "publisher_doi"
            identifiers = {"doi": doi, "discovery_route": provider}
            if arxiv_id:
                identifiers["arxiv_id"] = arxiv_id
            payload["discovery_routes"] = {source_id: {"provider": provider, "domain": urlsplit(route).hostname,
                                                       "query": doi}}
            return self.ok(items=[build_item(
                title=doi, url=route, source_id=source_id, doc_type=DocType.PAPER,
                access_level=AccessLevel.METADATA, identifiers=identifiers,
            )], request=payload, request_count=0,
                           per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)})
        title_phrase = paper_title.replace('"', '')
        query = f'DOI:"{doi}"' if doi else f"PMCID:{pmcid}" if pmcid else f'TITLE:"{title_phrase}"' 
        if alternative_doi and alternative_doi != doi:
            query = f'({query} OR DOI:"{alternative_doi}")'
        url = f"{BASE_URL}/search?{urlencode({'query': query, 'format': 'json', 'resultType': 'core', 'pageSize': 10})}"
        payload["discovery_routes"] = {source_id: {"provider": self.connector_type,
                                                     "domain": "www.ebi.ac.uk", "query": query}}
        try:
            response = self._get(url, "application/json", ctx)
            if response is None:
                return self._failure(self.name, source_id, payload, ObsStatus.BLOCKED,
                                     "P_POLICY_DENIED", "域白名单不允许 Europe PMC", count=0)
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._failure(self.name, source_id, payload, status,
                                     "PAPER_ARCHIVE_HTTP_ERROR", f"Europe PMC HTTP {response.status}")
            data = response.json()
            rows = data.get("resultList", {}).get("result") if isinstance(data, Mapping) else None
            if not isinstance(rows, list):
                raise ValueError("invalid results")
        except (OSError, TransportError, ValueError, AttributeError) as exc:
            return self._failure(self.name, source_id, payload, ObsStatus.DEGRADED,
                                 "PAPER_ARCHIVE_UNAVAILABLE", f"Europe PMC 检索失败 ({type(exc).__name__})")

        candidates = {}
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            record_doi = normal_doi(row.get("doi"))
            record_pmcid = normal_pmcid(row.get("pmcid"))
            if ((doi and record_doi not in {doi, alternative_doi or doi}) or (pmcid and pmcid != record_pmcid)
                    or (not doi and not pmcid and scholarly_title_key(row.get("title", ""))
                        != scholarly_title_key(paper_title))
                    or not record_pmcid or row.get("isOpenAccess") != "Y" or row.get("inPMC") != "Y"):
                continue
            candidates.setdefault((record_pmcid, record_doi), row)
        if alternative_doi:
            matches = {key: value for key, value in candidates.items() if key[1] == doi}
            if matches:
                candidates = matches
        if len(candidates) != 1:
            oa_locs = request.filters.get("oa_locations") or ()
            if not candidates and doi and oa_locs:
                oa_cands = [
                    (route, cand_url)
                    for route, cand_url in resolve_oa_candidates(
                        doi=doi, pmcid=pmcid, openalex_locations=oa_locs,
                    )
                    if route in {"openalex_oa_pdf", "openalex_oa_page"}
                    and (ctx.policy is None or ctx.policy.domain_allowed(cand_url))
                ]
                if oa_cands:
                    best_route, best_url = oa_cands[0]
                    payload["discovery_routes"][source_id]["fallback"] = best_route
                    oa_item = build_item(
                        title=paper_title or doi,
                        url=best_url,
                        source_id=source_id,
                        source_family=source_family_for(doi=doi, url=best_url),
                        doc_type=DocType.PAPER,
                        access_level=AccessLevel.METADATA,
                        rank=1,
                        identifiers={
                            "doi": doi,
                            "discovery_route": best_route,
                            "oa_candidates": [u for _, u in oa_cands[:4]],
                        },
                    )
                    return self.ok(
                        items=[oa_item],
                        request=payload,
                        request_count=1,
                        per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)},
                    )
            if (not candidates and doi and not pmcid and ctx.policy is not None
                    and ctx.policy.domain_allowed(FIGSHARE_ARTICLES)
                    and (ctx.reserve_request is None or ctx.reserve_request())):
                payload["discovery_routes"][source_id]["fallback"] = "figshare_resource_doi"
                status, item = search_supplement(doi, source_id, self.transport, self.timeout)
                if item is not None:
                    return self.ok(items=[item], request=payload, request_count=2,
                                   per_source={source_id: source_status(source_id, status, count=1)})
                return self._failure(self.name, source_id, payload, status,
                                     "OPEN_PAPER_NOT_FOUND" if status is ObsStatus.EMPTY
                                     else "PAPER_SUPPLEMENT_UNCONFIRMED",
                                     "未取得可唯一对应原论文的开放全文或公开补充材料", count=2)
            reason = "PAPER_ARCHIVE_AMBIGUOUS" if candidates else "OPEN_PAPER_NOT_FOUND"
            status = ObsStatus.UNKNOWN_EMPTY if candidates else ObsStatus.EMPTY
            return self._failure(self.name, source_id, payload, status, reason,
                                 "无可唯一核对的开放全文记录")

        (matched_pmcid, matched_doi), record = next(iter(candidates.items()))
        text_url = f"{BASE_URL}/{matched_pmcid}/fullTextXML"
        title = util.norm_text(str(record.get("title") or "")) or matched_pmcid
        item = build_item(title=title, url=text_url, publisher="Europe PMC", source_id=source_id,
                          source_family=source_family_for(doi=matched_doi, url=text_url,
                                                         event_id=matched_pmcid),
                          publish_date=record.get("firstPublicationDate"), doc_type=DocType.PAPER,
                          access_level=AccessLevel.METADATA, rank=1,
                          identifiers={"pmcid": matched_pmcid, "doi": matched_doi})
        return self.ok(items=[item], request=payload, request_count=1,
                       per_source={source_id: source_status(source_id, ObsStatus.OK, count=1)})

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        tool = "read_document"
        source_id = request.source_id or self.source_ids[0]
        payload = request.to_dict()
        expected_pmcid = _xml_pmcid(request.url)
        expected_doi = normal_doi(request.document_ref)
        if not ctx.offline_only and expected_doi and supplement_record_url(request.url):
            status, error, count, document = read_supplement(
                request, ctx, doi=expected_doi, transport=self.transport, timeout=self.timeout)
            if document is None:
                return self._failure(tool, source_id, payload, status, "PAPER_SUPPLEMENT_UNAVAILABLE",
                                     error, count=count)
            return self.ok(documents=[document], request=payload, request_count=count,
                           per_source={source_id: source_status(source_id, status, count=1)})
        if not ctx.offline_only and expected_doi and request.url == publisher_route(expected_doi):
            status, error, count, document = read_publisher_paper(
                request, ctx, transport=self.transport, timeout=self.timeout, doi=expected_doi)
            if document is None:
                return self._failure(tool, source_id, payload, status,
                                     "PUBLISHER_PAPER_UNAVAILABLE", error, count=count)
            stop_reason = "OPEN_PAPER_BODY_MISSING" if status is ObsStatus.PARTIAL else None
            return single_source_result(
                tool, source_id, status, documents=[document], request=payload,
                request_count=count, error=error or None, stop_reason=stop_reason,
            )
        if (not ctx.offline_only and expected_doi and not _xml_pmcid(request.url)
                and urlsplit(request.url).hostname != "www.ebi.ac.uk"
                and ctx.policy is not None and ctx.policy.domain_allowed(request.url)):
            return self._read_oa_fallback(request, ctx, source_id, payload, expected_doi)
        if ctx.offline_only or not expected_pmcid or (request.document_ref and not expected_doi):
            return self._failure(tool, source_id, payload, ObsStatus.BLOCKED,
                                 "PAPER_ARCHIVE_TARGET_INVALID", "须提供获准的精确开放全文路径", count=0)

        try:
            response = self._get(request.url, "application/xml", ctx)
            if response is None:
                return self._failure(tool, source_id, payload, ObsStatus.BLOCKED,
                                     "P_POLICY_DENIED", "域白名单不允许 Europe PMC", count=0)
            if response.status in (404, 410):
                return self._failure(tool, source_id, payload, ObsStatus.EMPTY,
                                     "OPEN_PAPER_NOT_FOUND", "归档端点没有开放全文原件")
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._failure(tool, source_id, payload, status,
                                     "PAPER_ARCHIVE_HTTP_ERROR", f"Europe PMC HTTP {response.status}")
            root, metadata = parse_jats_article(response.body)
        except (OSError, TransportError, ValueError, ET.ParseError) as exc:
            return self._failure(tool, source_id, payload, ObsStatus.DEGRADED,
                                 "PAPER_ARCHIVE_UNAVAILABLE", f"Europe PMC 全文读取失败 ({type(exc).__name__})")

        ids = {node.get("pub-id-type"): "".join(node.itertext()).strip()
               for node in metadata.findall("article-id")}
        pmc_id = ids.get("pmcid") or ids.get("pmc") or ""
        pmcid = normal_pmcid(f"PMC{pmc_id}" if pmc_id.isdigit() else pmc_id)
        doi = normal_doi(ids.get("doi"))
        if not pmcid or pmcid != expected_pmcid or (expected_doi and expected_doi != doi):
            return self._failure(tool, source_id, payload, ObsStatus.BLOCKED,
                                 "PAPER_ARCHIVE_IDENTIFIER_MISMATCH", "全文 PMCID 或 DOI 与目标不符")
        article = retain_jats_article(root, metadata, doi=doi, pmcid=pmcid, limit=request.max_chars or 20_000)
        visible_sections = article["sections"]
        if not visible_sections:
            return self._failure(tool, source_id, payload, ObsStatus.EMPTY,
                                 "OPEN_PAPER_BODY_MISSING", "读取额度内无正文，保留原摘要")
        publication_date = article["published"]
        found_methods = any(section["role"] == "methods" for section in visible_sections)
        text = article["text"]
        document = build_document(
            run_id=ctx.run_id, source_id=source_id, url=request.url, text=text, title=article["title"],
            publisher=article["publisher"] or "Europe PMC", doc_type=DocType.PAPER,
            source_family=source_family_for(doi=doi, url=request.url, event_id=pmcid),
            publish_date=publication_date, event_date=publication_date, fetched_at=ctx.now,
            access_level=AccessLevel.ARTICLE_TEXT, locator_kind="section",
            language=article["language"],
            identifiers={"doi": doi, "pmcid": pmcid, "paper_sections": visible_sections,
                         "paper_authorships": article["authors"],
                         "methods_available": found_methods},
            notes=("Europe PMC 正文节选；优先串接 Methods 与 Results" if found_methods
                   else "Europe PMC 正文节选；未找到列明的方法节"),
        )
        return single_source_result(
            tool, source_id, ObsStatus.OK, documents=[ToolDocument(document, text)],
            request=payload, request_count=1,
        )

    def _read_oa_fallback(
        self, request: ReadRequest, ctx: ConnectorContext, source_id: str,
        payload: dict[str, Any], expected_doi: str,
    ) -> ToolResult:
        """Read an allowlisted OpenAlex OA PDF/HTML page bound to ``expected_doi``."""
        from ..reader import extract_pdf_text, html_to_text

        tool = "read_document"
        try:
            response = self._get(
                request.url, "application/pdf,text/html;q=0.9,*/*;q=0.5", ctx,
            )
            if response is None:
                return self._failure(
                    tool, source_id, payload, ObsStatus.BLOCKED,
                    "P_POLICY_DENIED", "域白名单不允许该开放获取地址", count=0,
                )
            status = classify_http_status(response.status)
            if status is not ObsStatus.OK:
                return self._failure(
                    tool, source_id, payload, status,
                    "OA_FALLBACK_HTTP_ERROR", f"OA 原件 HTTP {response.status}",
                )
            body = response.body or b""
            if len(body) > _BODY_LIMIT:
                body = body[:_BODY_LIMIT]
            ctype = ""
            for k, v in (response.headers or {}).items():
                if k.lower() == "content-type":
                    ctype = str(v).lower()
                    break
            title = expected_doi
            if "pdf" in ctype or body[:5] == b"%PDF-":
                extracted = extract_pdf_text(body) or ""
                text = util.norm_text(extracted)
            else:
                decoded = body.decode("utf-8", errors="replace")
                parsed_title, parsed_text = html_to_text(decoded)
                title = parsed_title or expected_doi
                text = util.norm_text(parsed_text)
        except (OSError, TransportError, ValueError) as exc:
            return self._failure(
                tool, source_id, payload, ObsStatus.DEGRADED,
                "OA_FALLBACK_UNAVAILABLE", f"OA 原件读取失败 ({type(exc).__name__})",
            )
        if len(text) < 400:
            return self._failure(
                tool, source_id, payload, ObsStatus.EMPTY,
                "OPEN_PAPER_BODY_MISSING", "OA 地址未返回可用正文",
            )
        if expected_doi not in text.lower() and expected_doi.split("/", 1)[-1] not in text.lower():
            return self._failure(
                tool, source_id, payload, ObsStatus.BLOCKED,
                "PAPER_ARCHIVE_IDENTIFIER_MISMATCH", "OA 原件正文未能核对目标 DOI",
            )
        limit = request.max_chars or 20_000
        clipped = util.redact_pii(text[:limit])
        document = build_document(
            run_id=ctx.run_id, source_id=source_id, url=request.url, text=clipped,
            title=title, publisher=urlsplit(request.url).hostname or "OpenAlex OA",
            doc_type=DocType.PAPER,
            source_family=source_family_for(doi=expected_doi, url=request.url),
            publish_date=None, event_date=None, fetched_at=ctx.now,
            access_level=AccessLevel.ARTICLE_TEXT, locator_kind="section",
            identifiers={
                "doi": expected_doi,
                "discovery_route": "openalex_oa_fallback",
                "methods_available": bool(_METHOD_NAMES.search(clipped)),
            },
            notes="OpenAlex OA 瀑布回退获取的公开论文正文（已核对 DOI）",
        )
        return single_source_result(
            tool, source_id, ObsStatus.OK, documents=[ToolDocument(document, clipped)],
            request=payload, request_count=1,
        )

    def _get(self, url: str, accept: str, ctx: ConnectorContext):
        if ctx.policy is not None and not ctx.policy.domain_allowed(url):
            return None
        return self.transport(HttpRequest(url=url, headers={**html_headers(), "Accept": accept},
                                          timeout=self.timeout, redirect_allowed=lambda _: False))

    @staticmethod
    def _failure(tool: str, source_id: str, payload: dict[str, Any], status: ObsStatus,
                 reason: str, message: str, *, count: int = 1) -> ToolResult:
        return single_source_result(
            tool, source_id, status, request=payload, error=message,
            stop_reason=reason, request_count=count,
        )


def resolve_oa_candidates(
    *,
    doi: str = "",
    pmcid: str = "",
    arxiv_id: str = "",
    openalex_locations: tuple[Mapping[str, Any], ...] | list[Mapping[str, Any]] = (),
) -> list[tuple[str, str]]:
    """Return deduplicated ``(route, url)`` OA candidates ordered by full-text yield."""
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(route: str, url: object) -> None:
        text = str(url or "").strip()
        if not text.startswith(("https://", "http://")):
            return
        key = util.url_key(text)
        if key not in seen:
            seen.add(key)
            candidates.append((route, text))

    clean_pmc = normal_pmcid(pmcid)
    if clean_pmc:
        _add("europe_pmc_xml", f"{BASE_URL}/{clean_pmc}/fullTextXML")
    clean_doi = normal_doi(doi)
    resolved_arxiv = (arxiv_id or "").strip() or (
        arxiv_id_for_doi(clean_doi) if clean_doi else ""
    )
    if resolved_arxiv:
        _add("arxiv_abs", f"https://arxiv.org/abs/{resolved_arxiv}")
    oa_pdfs: list[str] = []
    oa_pages: list[str] = []
    for loc in openalex_locations or ():
        if not isinstance(loc, Mapping):
            continue
        if loc.get("is_oa") is False:
            continue
        if loc.get("pdf_url"):
            oa_pdfs.append(str(loc["pdf_url"]))
        if loc.get("landing_page_url"):
            oa_pages.append(str(loc["landing_page_url"]))
    for url in oa_pdfs:
        _add("openalex_oa_pdf", url)
    for url in oa_pages:
        _add("openalex_oa_page", url)
    if clean_doi and (pub := publisher_route(clean_doi)):
        _add("publisher_route", pub)
    return candidates
