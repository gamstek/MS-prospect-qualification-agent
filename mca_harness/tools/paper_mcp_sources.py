"""Public scholarly search backends for the project's own MCP server."""

from __future__ import annotations

import re
import threading
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit

from .. import util
from ..domain import DocType, ObsStatus
from .base import ConnectorContext, HttpRequest, SearchRequest, TransportError, html_headers, urllib_transport
from .connectors.crossref import CrossrefConnector
from .connectors.open_paper_methods import normal_doi
from .connectors.openalex import OpenAlexConnector
from .html_body import VOID_TAGS
from .reader import looks_like_challenge, strip_markup


_ARXIV_API = 'https://export.arxiv.org/api/query'
_SCHOLAR_URL = 'https://scholar.google.com/scholar'
_ATOM = '{http://www.w3.org/2005/Atom}'
_ARXIV = '{http://arxiv.org/schemas/atom}'
_SEARCH_TOTAL = '{http://a9.com/-/spec/opensearch/1.1/}totalResults'
_ARXIV_ID = r'(?:[0-9]{4}\.[0-9]{4,5}|[a-z][a-z0-9.-]+/[0-9]{7})(?:v[0-9]+)?'
_ARXIV_FIELD = re.compile(r'\b(?:ti|au|abs|co|jr|cat|rn|id|all|submittedDate|lastUpdatedDate):', re.I)
_ARXIV_BOOLEAN = re.compile(r'\b(?:AND|OR|ANDNOT)\b')
_SCHOLAR_FIELDS = {'gs_rt': 'title', 'gs_a': 'byline', 'gs_rs': 'abstract'}
_MAX_BODY_BYTES = 4 * 1024 * 1024


class PaperSourceError(Exception):
    """An upstream search could not be completed or interpreted."""


class PaperIndexes:
    """Search the four sources already used by the harness."""

    def __init__(self, transport=urllib_transport) -> None:
        self._transport = transport
        self._native = {'openalex': OpenAlexConnector(transport=transport),
                        'crossref': CrossrefConnector(transport=transport)}
        self._arxiv_lock = threading.Lock()
        self._arxiv_next_request = 0.0

    def search(self, source: str, query: str, limit: int, year: str = '') -> list[dict]:
        if source == 'arxiv':
            return self._arxiv_search(query, limit)
        if source == 'google_scholar':
            return self._scholar_search(query, limit)
        connector = self._native[source]
        result = connector.search(SearchRequest(query=query, max_results=limit, year=year), ConnectorContext())
        if result.status not in (ObsStatus.OK, ObsStatus.EMPTY):
            raise PaperSourceError(result.error or str(result.status.value))
        return [{
            'source': source,
            'paper_id': item.identifiers.get('openalex_id') or item.identifiers.get('doi') or item.url,
            'doi': item.identifiers.get('doi', ''),
            'title': item.title,
            'url': item.url,
            'publisher': item.publisher,
            'published_date': item.publish_date,
            'authors': item.raw.get('authors', []),
            'abstract': item.identifiers.get('abstract_text') or item.snippet,
        } for item in result.items if item.doc_type == DocType.PAPER]

    def _arxiv_search(self, query: str, limit: int) -> list[dict]:
        query = ' '.join(query.split())
        identifier = re.fullmatch(rf'(?:(?:arxiv|id):\s*)?({_ARXIV_ID})', query, re.I)
        params: dict[str, int | str] = {'start': 0, 'max_results': limit}
        if identifier:
            params['id_list'] = identifier[1]
        elif '"' in query or _ARXIV_FIELD.search(query) or _ARXIV_BOOLEAN.search(query):
            params['search_query'] = query
        else:
            params['search_query'] = f'all:"{query}"' if ' ' in query else f'all:{query}'
        request = HttpRequest(
            f'{_ARXIV_API}?{urlencode(params)}', timeout=18,
            headers={**html_headers(), 'Accept': 'application/atom+xml, application/xml, */*;q=0.5'},
            redirect_allowed=lambda url: _same_endpoint(url, _ARXIV_API), max_body_bytes=_MAX_BODY_BYTES)
        with self._arxiv_lock:
            delay = self._arxiv_next_request - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            try:
                response = self._fetch(request, 'arXiv')
            finally:
                self._arxiv_next_request = time.monotonic() + 3.0
        _require_ok(response.status, 'arXiv')
        return _arxiv_records(response.body)[:limit]

    def _scholar_search(self, query: str, limit: int) -> list[dict]:
        query_string = urlencode({'q': query, 'hl': 'en', 'num': min(limit, 20)})
        response = self._fetch(HttpRequest(
            f'{_SCHOLAR_URL}?{query_string}', timeout=18, headers=html_headers(),
            redirect_allowed=lambda url: _same_endpoint(url, _SCHOLAR_URL), max_body_bytes=_MAX_BODY_BYTES),
            'Google Scholar')
        if 300 <= response.status < 400:
            location = urljoin(_SCHOLAR_URL, response.headers.get('location', ''))
            destination = urlsplit(location)
            if destination.hostname == 'consent.google.com' or destination.path.startswith('/sorry'):
                raise PaperSourceError('Google Scholar consent or CAPTCHA redirect')
            raise PaperSourceError('SCHOLAR_SESSION_REDIRECT: Google Scholar redirected the search')
        _require_ok(response.status, 'Google Scholar')
        return _scholar_records(response.text)[:limit]

    def _fetch(self, request: HttpRequest, source: str):
        try:
            response = self._transport(request)
        except TransportError as exc:
            # Report the exception's network reason without archiving the query URL.
            message = str(exc).removeprefix(f'request failed: {request.url}: ')
            raise PaperSourceError(f'{source} network error: {message}') from exc
        if len(response.body) > _MAX_BODY_BYTES:
            raise PaperSourceError(f'{source} response exceeded the size limit')
        return response


def _same_endpoint(url: str, endpoint: str) -> bool:
    target, base = urlsplit(url), urlsplit(endpoint)
    return (target.scheme, target.netloc, target.path) == (base.scheme, base.netloc, base.path)


def _require_ok(status: int, source: str) -> None:
    if not 200 <= status < 300:
        raise PaperSourceError(f'{source} HTTP {status}')


def _arxiv_records(body: bytes) -> list[dict]:
    try:
        feed = ET.fromstring(body)
    except ET.ParseError as exc:
        raise PaperSourceError('arXiv response was not an Atom feed') from exc
    if feed.tag != _ATOM + 'feed':
        raise PaperSourceError('arXiv response was not an Atom feed')
    papers = []
    entries = feed.findall(_ATOM + 'entry')
    for entry in entries:
        reference = urlsplit(entry.findtext(_ATOM + 'id', ''))
        title = util.norm_text(entry.findtext(_ATOM + 'title', ''))
        if reference.path.startswith('/api/errors'):
            raise PaperSourceError('arXiv rejected the search query')
        paper_id = reference.path.removeprefix('/abs/')
        if (not title or reference.hostname not in {'arxiv.org', 'www.arxiv.org'}
                or not reference.path.startswith('/abs/') or not re.fullmatch(_ARXIV_ID, paper_id, re.I)):
            continue
        papers.append({
            'source': 'arxiv', 'paper_id': paper_id, 'arxiv_id': paper_id, 'title': title,
            'url': f'https://arxiv.org/abs/{paper_id}', 'doi': normal_doi(entry.findtext(_ARXIV + 'doi', '')),
            'published_date': entry.findtext(_ATOM + 'published', ''),
            'authors': [util.norm_text(author.findtext(_ATOM + 'name', ''))
                        for author in entry.findall(_ATOM + 'author')],
            'abstract': util.norm_text(entry.findtext(_ATOM + 'summary', '')),
        })
    if not papers and (entries or feed.findtext(_SEARCH_TOTAL) != '0'):
        raise PaperSourceError('arXiv response contained no usable paper records')
    return papers


class _ScholarResults(HTMLParser):
    """Extract the title, byline and snippet from each Scholar result card."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, str, bool]] = []
        self.fields: dict[str, list[str]] | None = None
        self.url = ''
        self.records: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag in VOID_TAGS:
            return
        attributes = dict(attrs)
        classes = (attributes.get('class') or '').split()
        new_card = tag == 'div' and 'gs_r' in classes and self.fields is None
        field = self.stack[-1][1] if self.stack else ''
        if new_card:
            self.fields = {'title': [], 'byline': [], 'abstract': []}
            self.url = ''
        if self.fields is not None:
            field = next((_SCHOLAR_FIELDS[name] for name in classes if name in _SCHOLAR_FIELDS), field)
            if 'gs_ct1' in classes or 'gs_ct2' in classes:
                field = ''
            if tag == 'a' and field == 'title':
                href = attributes.get('href') or ''
                if href.startswith(('https://', 'http://')):
                    self.url = href
        self.stack.append((tag, field, new_card))

    def handle_data(self, data):
        if self.fields is not None and self.stack and (field := self.stack[-1][1]):
            self.fields[field].append(data)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] != tag:
                continue
            card_closed = any(node[2] for node in self.stack[index:])
            del self.stack[index:]
            if card_closed:
                self._record()
            return

    def _record(self):
        fields, self.fields = self.fields, None
        if fields is None or not (title := util.norm_text(''.join(fields['title']))):
            return
        byline = util.norm_text(''.join(fields['byline']))
        authors = [part.strip() for part in byline.split(' - ', 1)[0].split(',') if part.strip()]
        year = re.search(r'\b(?:19|20)[0-9]{2}\b', byline)
        self.records.append({
            'source': 'google_scholar', 'title': title, 'url': self.url,
            'doi': normal_doi(self.url), 'authors': authors, 'year': year[0] if year else '',
            'abstract': util.norm_text(''.join(fields['abstract'])),
        })


def _scholar_records(html: str) -> list[dict]:
    parser = _ScholarResults()
    parser.feed(html)
    parser.close()
    if parser.records:
        return parser.records
    visible = strip_markup(html).casefold()
    if looks_like_challenge(visible) or 'unusual traffic' in visible:
        raise PaperSourceError('Google Scholar CAPTCHA or access challenge')
    if 'before you continue' in visible or 'consent.google.com' in html:
        raise PaperSourceError('Google Scholar consent page')
    if 'did not match any articles' in visible or 'no results found' in visible:
        return []
    raise PaperSourceError('Google Scholar returned a page without recognizable search results')
