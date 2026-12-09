"""Public publisher originals resolved from a discovered DOI."""

from datetime import date
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit
from xml.etree.ElementTree import ParseError

from ... import util
from ...academic_papers import without_reference_tooltips
from ...domain import AccessLevel, DocType, ObsStatus
from ..base import HttpRequest, TransportError, build_document, classify_http_status, html_headers
from ..reader import decode_body, extract_document_text, html_to_text, looks_like_challenge


_LANDINGS = {
    "10.1002/advs.": "https://advanced.onlinelibrary.wiley.com/doi/",
    "10.1002/adma.": "https://advanced.onlinelibrary.wiley.com/doi/",
    "10.1002/adfm.": "https://advanced.onlinelibrary.wiley.com/doi/",
    "10.1002/aenm.": "https://advanced.onlinelibrary.wiley.com/doi/",
    "10.1007/s11771-": "https://journal.hep.com.cn/jocsu/EN/",
    "10.12438/cst.": "https://www.mtkxjs.com.cn/cn/article/doi/",
    "10.13225/j.cnki.jccs.": "https://www.mtxb.com.cn/cn/article/doi/",
}
_MDPI = {"w": "water", "app": "applsci", "en": "energies", "ma": "materials", "fractalfract": "fractalfract"}
_CROSSREF = "https://api.crossref.org/works/"
_SPRINGER_ARTICLES = "https://link.springer.com/article/"
_ELSEVIER_DOI = "10.1016/"
_SCIENCEDIRECT_ARTICLES = "https://www.sciencedirect.com/science/article/pii/"
_PUBLIC_ARTICLE_READER = "https://r.jina.ai/"
_BODY_LIMIT = 16 * 1024 * 1024
_MDPI_PDF_LIMIT = 64 * 1024 * 1024
_ARXIV_ORIGIN = "https://arxiv.org"
_ARXIV_ID = (r"(?:[0-9]{2}(?:0[1-9]|1[0-2])\.[0-9]{4,5}"
             r"|[a-z][a-z-]*(?:\.[a-z]{2})?/[0-9]{2}(?:0[1-9]|1[0-2])[0-9]{3})(?:v[1-9][0-9]*)?")


def arxiv_id_for_doi(doi: str) -> str:
    match = re.fullmatch(rf"10\.48550/arxiv\.({_ARXIV_ID})", doi or "", re.I)
    return match[1].lower() if match else ""


def publisher_route(doi: str) -> str:
    if arxiv_id := arxiv_id_for_doi(doi):
        return f"{_ARXIV_ORIGIN}/abs/{arxiv_id}"
    if not re.fullmatch(r"10\.[0-9]{4,9}/[a-z0-9.-]+", doi or ""):
        return ""
    for prefix, base in _LANDINGS.items():
        if doi.startswith(prefix):
            return base + doi
    if doi.startswith("10.1007/"):
        return _SPRINGER_ARTICLES + doi
    if doi.startswith(_ELSEVIER_DOI):
        return _CROSSREF + doi
    if re.fullmatch(r"10\.3390/([a-z]+)[0-9]+", doi) and re.match(r"10\.3390/([a-z]+)", doi)[1] in _MDPI:
        return _CROSSREF + doi
    return ""


class _Citations(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = {}
        self.authors = []

    def handle_starttag(self, tag, attrs):
        if tag != "meta":
            return
        fields = dict(attrs)
        name = (fields.get("name") or "").lower()
        value = util.norm_text(fields.get("content") or "")
        if not name.startswith("citation_") or not value:
            return
        self.meta.setdefault(name, []).append(value)
        if name == "citation_author":
            self.authors.append({"name": value, "institutions": []})
        elif name == "citation_author_institution" and self.authors:
            self.authors[-1]["institutions"].append(value)

    def first(self, name):
        return next(iter(self.meta.get("citation_" + name, ())), "")


class _ArxivPage(_Citations):
    def __init__(self):
        super().__init__()
        self.article_links = []
        self.abstract = []
        self.in_abstract = False
        self.full_article = False

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        fields = dict(attrs)
        classes = (fields.get("class") or "").split()
        if tag == "a" and fields.get("href"):
            self.article_links.append(fields["href"])
        elif tag == "blockquote" and "abstract" in classes:
            self.in_abstract = True
        elif tag == "section" and "ltx_section" in classes:
            self.full_article = True

    def handle_endtag(self, tag):
        if tag == "blockquote":
            self.in_abstract = False

    def handle_data(self, data):
        if self.in_abstract:
            self.abstract.append(data)


def _same_arxiv_id(candidate, expected):
    candidate = re.sub(r"^arxiv:\s*", "", candidate.strip(), flags=re.I).lower()
    if not re.fullmatch(_ARXIV_ID, candidate):
        return False
    if re.search(r"v[1-9]\d*$", expected):
        return candidate == expected
    return re.sub(r"v[1-9]\d*$", "", candidate) == expected


def _arxiv_body_url(link, expected, kind):
    url = urljoin(_ARXIV_ORIGIN + "/", link)
    parts = urlsplit(url)
    base = f"/{kind}/"
    if (parts.scheme != "https" or parts.netloc != "arxiv.org" or parts.query or parts.fragment
            or not parts.path.startswith(base)):
        return ""
    candidate = parts.path[len(base):]
    if kind == "pdf":
        candidate = candidate.removesuffix(".pdf")
    return url if _same_arxiv_id(candidate, expected) else ""


def _arxiv_title_agrees(title, first_page):
    title_key = util.norm_for_match(title).casefold()
    return len(title_key) >= 12 and title_key in util.norm_for_match(first_page).casefold()


def _read_arxiv(request, ctx, arxiv_id, doi, fetch):
    response = fetch(request.url, "text/html")
    if response is None:
        return ObsStatus.BLOCKED, "arXiv 入口不在本批许可范围", None
    if response.status != 200:
        return classify_http_status(response.status), f"arXiv 入口 HTTP {response.status}", None
    source = decode_body(response.body, response.content_type)
    if ((response.url and not _arxiv_body_url(response.url, arxiv_id, "abs"))
            or looks_like_challenge(source[:1800])):
        return ObsStatus.BLOCKED, "arXiv 入口未返回登记页面", None
    landing = _ArxivPage()
    landing.feed(source)
    ids = landing.meta.get("citation_arxiv_id", ())
    declared_dois = [value.lower() for value in landing.meta.get("citation_doi", ())
                     if value.lower().startswith("10.48550/arxiv.")]
    if (not ids or not all(_same_arxiv_id(value, arxiv_id) for value in ids)
            or any(not _same_arxiv_id(arxiv_id_for_doi(value), arxiv_id) for value in declared_dois)):
        return ObsStatus.BLOCKED, "arXiv 页面标识与请求 DOI 不一致", None
    title = landing.first("title")
    published = next((day for field in ("online_date", "publication_date", "date")
                      if (day := util.iso_date(landing.first(field).replace("/", "-")))), None)
    # An explicitly versioned landing binds reads to the same revision.
    cited_id = re.sub(r"^arxiv:\s*", "", ids[0], flags=re.I).lower()
    html_url = next((url for link in landing.article_links
                     if (url := _arxiv_body_url(link, cited_id, "html"))), "")
    pdf_url = (_arxiv_body_url(landing.first("pdf_url"), cited_id, "pdf")
               or f"{_ARXIV_ORIGIN}/pdf/{cited_id}")
    limit = request.max_chars or 20_000
    metadata = {"arxiv_id": cited_id, "arxiv_original": True}
    for kind, url in (("html", html_url), ("pdf", pdf_url)):
        if not url:
            continue
        try:
            article = fetch(url, "text/html" if kind == "html" else "application/pdf")
            if (article is None or article.status != 200 or len(article.body) > _BODY_LIMIT
                    or (article.url and not _arxiv_body_url(article.url, cited_id, kind))):
                continue
            if kind == "pdf" and not article.body.lstrip().startswith(b"%PDF-"):
                continue
            parsed = extract_document_text(article.body, article.content_type, kind)
            if kind == "pdf" and parsed.get("pdf_extraction"):
                metadata["pdf_extraction"] = parsed["pdf_extraction"]
            original = parsed.get("text") or ""
            if len(original) < 500:
                continue
            if kind == "html":
                page = _ArxivPage()
                page.feed(decode_body(article.body, article.content_type))
                article_ids = page.meta.get("citation_arxiv_id", ())
                if (not page.full_article or not _arxiv_title_agrees(title, original[:4000])
                        or any(not _same_arxiv_id(value, cited_id) for value in article_ids)):
                    continue
                kept, ranges = util.redact_pii(original)[:limit], []
                level = AccessLevel.ARTICLE_TEXT
            else:
                page_ranges = parsed.get("pdf_page_ranges") or ()
                first = next((original[start:end] for start, end in page_ranges if end > start), original[:4000])
                ids_in_body = re.findall(rf"\barxiv\s*:\s*({_ARXIV_ID})(?![a-z0-9])",
                                         util.nfkc(first), re.I)
                if ids_in_body:
                    if not _same_arxiv_id(ids_in_body[0], cited_id):
                        continue
                elif not _arxiv_title_agrees(title, first):
                    continue
                kept, ranges = _retain_pdf(original, page_ranges, limit)
                level = AccessLevel.FULL_TEXT
            return ObsStatus.OK, "", _document(
                request, ctx, article.url or url, kept, title, "arXiv", published, doi,
                level, landing.authors, ranges, extra_identifiers=metadata,
                notes="按 arXiv DOI 标识回读并核对原件")
        except (OSError, TransportError, ValueError):
            continue
    abstract = landing.first("abstract") or util.norm_text(" ".join(landing.abstract))
    if abstract:
        abstract = re.sub(r"^abstract\s*:\s*", "", abstract, flags=re.I)
        return ObsStatus.PARTIAL, "未读到标识相符的 arXiv 正文", _document(
            request, ctx, request.url, f"{title}\n摘要\n{abstract}"[:limit], title, "arXiv",
            published, doi, AccessLevel.ABSTRACT, landing.authors, (),
            extra_identifiers={**metadata, "methods_available": False}, notes="已核对 arXiv 摘要页")
    return ObsStatus.UNKNOWN_EMPTY, "未读到标识相符的 arXiv 正文或摘要", None


def _crossref_publication(work):
    for field in ("published-online", "published-print", "issued"):
        parts = (work.get(field) or {}).get("date-parts") or []
        if parts and len(parts[0]) == 3:
            try:
                return date(*parts[0]).isoformat()
            except (TypeError, ValueError):
                continue
    return None


def _mdpi_pdf(work, doi):
    slug = _MDPI[re.match(r"10\.3390/([a-z]+)", doi)[1]]
    volume = str(work.get("volume") or "")
    issue = str(work.get("issue") or "")
    article = str(work.get("article-number") or work.get("page") or "")
    if not all(re.fullmatch(r"[0-9]{1,7}", value) for value in (volume, issue, article)):
        return ""
    if not doi.endswith(f"{int(volume)}{int(issue):02d}{int(article):04d}"):
        return ""
    stem = f"{slug}-{int(volume):02d}-{int(article):05d}"
    return f"https://mdpi-res.com/d_attachment/{slug}/{stem}/article_deploy/{stem}.pdf"


_EXPERIMENT_SECTION = re.compile(r"^(?:experimental(?: section| methods?)?|materials and methods|methods)$", re.I)
_ARTICLE_SECTIONS = {"abstract": "body", "acknowledgement": "attribution", "acknowledgment": "attribution",
                     "acknowledgements": "attribution", "acknowledgments": "attribution",
                     "funding": "attribution", "contributions": "attribution", "author contributions": "attribution",
                     "credit authorship contribution statement": "attribution", "data availability": "attribution",
                     "results": "results", "results and discussion": "results"}


def _publisher_sections(body):
    role, heading, lines = "", "", []
    for line in body.splitlines():
        if match := re.match(r"^#{1,6}\s+(.+?)\s*$", line):
            if lines:
                yield role, heading, lines
            heading = re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", match[1]).strip()
            key = heading.casefold()
            role = ("methods" if _EXPERIMENT_SECTION.fullmatch(heading) else _ARTICLE_SECTIONS.get(key, "")
                    if line.startswith("## ") or key in _ARTICLE_SECTIONS else role)
            if re.match(r"^(?:similar content|author information|ethics|rights and permissions|references|"
                        r"declaration of competing interest|competing interests|appendix)", key):
                role = ""
            lines = []
        elif role and not line.lstrip().startswith(("![", "[![")) and (text := util.norm_text(line)):
            lines.append(re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", text))
    if lines:
        yield role, heading, lines


def _rendered_article(rendered, url, title):
    header, marker, body = rendered.partition("Markdown Content:")
    identity = re.search(r"^URL Source:\s*(\S+)\s*$", header, flags=re.M)
    if not marker or not identity or identity[1] != url:
        return ""
    rendered_title = re.search(r"^Title:\s*(.+)$", header, flags=re.M)
    canonical_title = util.norm_for_match(title).casefold()
    if not rendered_title or len(canonical_title) < 16 or canonical_title not in util.norm_for_match(rendered_title[1]).casefold():
        return ""
    return body


def _registered_article_document(request, ctx, doi, url, body, work, *, backend):
    title = next(iter(work.get("title") or ()), "")
    if not body or not title:
        return None
    authors = [{"name": " ".join(filter(None, (row.get("given"), row.get("family")))),
                "institutions": [aff["name"] for aff in row.get("affiliation", ()) if aff.get("name")]}
               for row in work.get("author", ()) if row.get("family")]
    text = f"题名：{title}\nDOI：{doi}\n作者：" + "、".join(row["name"] for row in authors)
    ranked = sorted(_publisher_sections(without_reference_tooltips(body)), key=lambda section:
                    {"attribution": 0, "methods": 1, "results": 2, "body": 3}[section[0]])
    visible = []
    for role, heading, lines in ranked:
        prefix = f"\n\n【正文节：{heading}】\n"
        remaining = (request.max_chars or 20_000) - len(text) - len(prefix)
        if remaining <= 0:
            break
        text += prefix + "\n".join(lines)[:remaining]
        visible.append({"role": role, "heading": heading})
    if not any(section["role"] == "methods" for section in visible):
        return None
    journal = next(iter(work.get("container-title") or ()), "")
    return _document(request, ctx, url, text, title, journal, _crossref_publication(work), doi,
                     AccessLevel.ARTICLE_TEXT, authors, (), sections=visible,
                     extra_identifiers={"public_render_backend": backend,
                                        **({"registered_license": "Creative Commons"} if backend == "jina_reader" else {})},
                     notes="已核对出版方入口与登记 DOI，留存方法、作者贡献及致谢等可见原文")


def _open_license(work):
    return any(urlsplit(row.get("URL", "")).hostname == "creativecommons.org"
               and urlsplit(row.get("URL", "")).path.startswith(("/licenses/", "/publicdomain/"))
               for row in work.get("license", ()))


def _sciencedirect_landing(work):
    primary = (work.get("resource") or {}).get("primary") or {}
    url = str(primary.get("URL") or "")
    match = re.fullmatch(r"https?://(?:linkinghub\.elsevier\.com/retrieve/pii/|"
                         r"www\.sciencedirect\.com/science/article/pii/)([A-Z0-9]{17})", url, re.I)
    return _SCIENCEDIRECT_ARTICLES + match[1].upper() if match else ""


def _read_sciencedirect(request, ctx, doi, work, fetch):
    url = _sciencedirect_landing(work)
    if not url:
        return None
    response = fetch(url, "text/html")
    if response is not None and response.status == 200:
        source = decode_body(response.body, response.content_type)
        metadata = _Citations()
        metadata.feed(source)
        if metadata.first("doi").casefold() == doi and not looks_like_challenge(source[:1800]):
            marked = re.sub(r"(?i)<h([1-6])\b[^>]*>", lambda match: match[0] + "#" * int(match[1]) + " ", source)
            text, _ = html_to_text(marked)
            if document := _registered_article_document(request, ctx, doi, url, text, work, backend="publisher_html"):
                return document
    if ctx.policy and ctx.policy.get("academic_open_article_renderer", False) and _open_license(work):
        rendered = fetch(_PUBLIC_ARTICLE_READER + url, "text/plain")
        if rendered is not None and rendered.status == 200:
            title = next(iter(work.get("title") or ()), "")
            body = _rendered_article(decode_body(rendered.body, rendered.content_type), url, title)
            return _registered_article_document(request, ctx, doi, url, body, work, backend="jina_reader")
    return None


def read_publisher_paper(request, ctx, *, transport, timeout, doi):
    """Return a verified document and the actual request count, or a typed failure."""
    if request.url != publisher_route(doi):
        return ObsStatus.BLOCKED, "回读地址与登记 DOI 原件入口不符", 0, None
    count = 0

    def fetch(url, accept, *, limit=_BODY_LIMIT):
        nonlocal count
        parts = urlsplit(url)
        render_target = url.removeprefix(_PUBLIC_ARTICLE_READER) if url.startswith(_PUBLIC_ARTICLE_READER) else ""
        licensed_renderer = (render_target and ctx.policy and ctx.policy.get("academic_open_article_renderer", False)
                             and ctx.policy.domain_allowed(render_target)
                             and ((render_target == request.url and request.url.startswith(_SPRINGER_ARTICLES))
                                  or (doi.startswith(_ELSEVIER_DOI) and render_target.startswith(_SCIENCEDIRECT_ARTICLES))))
        if (parts.scheme != "https" or parts.netloc != parts.hostname or parts.fragment
                or (ctx.policy and not ctx.policy.domain_allowed(url) and not licensed_renderer)):
            return None
        if count and ctx.reserve_request is not None and not ctx.reserve_request():
            return None
        count += 1
        return transport(HttpRequest(url=url, headers={**html_headers(), "Accept": accept},
                                     timeout=timeout, max_body_bytes=limit,
                                     redirect_allowed=lambda _: False))

    try:
        if arxiv_id := arxiv_id_for_doi(doi):
            status, error, document = _read_arxiv(request, ctx, arxiv_id, doi, fetch)
            return status, error, count, document
        if request.url.startswith(_SPRINGER_ARTICLES) and ctx.policy and ctx.policy.get("academic_open_article_renderer", False):
            registration = fetch(_CROSSREF + doi, "application/json")
            if registration is not None and registration.status == 200:
                work = registration.json()["message"]
                if str(work.get("DOI") or "").casefold() == doi and _open_license(work):
                    result = fetch(_PUBLIC_ARTICLE_READER + request.url, "text/plain")
                    if result is not None and result.status == 200:
                        title = next(iter(work.get("title") or ()), "")
                        body = _rendered_article(decode_body(result.body, result.content_type), request.url, title)
                        doc = _registered_article_document(request, ctx, doi, request.url, body, work, backend="jina_reader")
                        if doc:
                            return ObsStatus.OK, "", count, doc
        is_crossref = request.url.startswith(_CROSSREF)
        response = fetch(request.url, "application/json" if is_crossref else "text/html")
        if response is None:
            return ObsStatus.BLOCKED, "期刊入口不在本批许可范围", count, None
        if response.status != 200:
            return classify_http_status(response.status), f"期刊入口 HTTP {response.status}", count, None
        title, abstract, authors, published, journal = "", "", [], None, ""
        if is_crossref:
            work = response.json()["message"]
            if str(work.get("DOI") or "").lower() != doi:
                return ObsStatus.BLOCKED, "注册记录 DOI 与请求不一致", count, None
            if doi.startswith(_ELSEVIER_DOI):
                document = _read_sciencedirect(request, ctx, doi, work, fetch)
                status = ObsStatus.OK if document else ObsStatus.UNKNOWN_EMPTY
                return status, "" if document else "未取得登记 DOI 的公开方法正文", count, document
            pdf_url = _mdpi_pdf(work, doi)
            title = next(iter(work.get("title") or ()), "")
            journal = next(iter(work.get("container-title") or ()), "")
            published = _crossref_publication(work)
        else:
            source = decode_body(response.body, response.content_type)
            if looks_like_challenge(source[:1800]):
                return ObsStatus.BLOCKED, "期刊入口要求交互验证", count, None
            citations = _Citations()
            citations.feed(source)
            if citations.first("doi").lower() != doi:
                return ObsStatus.BLOCKED, "期刊页面 DOI 与请求不一致", count, None
            pdf_url = urljoin(request.url, citations.first("pdf_url")) if citations.first("pdf_url") else ""
            if pdf_url and urlsplit(pdf_url).netloc != urlsplit(request.url).netloc:
                pdf_url = ""
            title, journal = citations.first("title"), citations.first("journal_title")
            abstract = citations.first("abstract")
            if not abstract:
                content = extract_document_text(response.body, response.content_type, "html")
                original = content.get("text") or ""
                abstract = next((s.strip() for s in original.splitlines()
                                 if re.match(r"^(Abstract|摘要)\s*[:：]", s, re.I) and len(s) > 75), "")
            published = next((day for field in ("online_date", "publication_date", "date")
                              if (day := util.iso_date(citations.first(field).replace("/", "-")))), None)
            authors = citations.authors
            if not pdf_url and urlsplit(request.url).hostname == "advanced.onlinelibrary.wiley.com":
                pdf_url = f"https://advanced.onlinelibrary.wiley.com/doi/pdfdirect/{doi}"
        if pdf_url:
            if is_crossref:
                from .open_paper_methods import _BODY_LIMIT as xml_limit, normal_doi, parse_jats_article, retain_jats_article

                xml_url = pdf_url.removesuffix(".pdf") + ".xml"
                try:
                    xml = fetch(xml_url, "application/xml,text/xml;q=0.9", limit=xml_limit)
                    if xml is not None and xml.status == 200:
                        root, metadata = parse_jats_article(xml.body)
                        dois = {normal_doi("".join(node.itertext()))
                                for node in metadata.findall("article-id[@pub-id-type='doi']")}
                        if dois != {doi}:
                            return ObsStatus.BLOCKED, "期刊 XML 中的 DOI 与请求不一致", count, None
                        article = retain_jats_article(root, metadata, doi=doi, limit=request.max_chars or 20_000)
                        if article["sections"]:
                            return ObsStatus.OK, "", count, _document(
                                request, ctx, xml_url, article["text"], article["title"],
                                article["publisher"] or journal, article["published"] or published, doi,
                                AccessLevel.ARTICLE_TEXT, article["authors"], (),
                                sections=article["sections"], language=article["language"])
                except (OSError, TransportError, ParseError, ValueError):
                    # Some articles publish only a PDF in this public directory.
                    pass
            pdf_limit = _MDPI_PDF_LIMIT if is_crossref else _BODY_LIMIT
            response = fetch(pdf_url, "application/pdf", limit=pdf_limit)
            if response is not None and response.status == 200 and response.body.startswith(b"%PDF-"):
                if len(response.body) > pdf_limit:
                    return ObsStatus.DEGRADED, "期刊公开 PDF 超出读取大小限制", count, None
                parsed = extract_document_text(response.body, response.content_type, "pdf")
                original = parsed.get("text") or ""
                ranges = parsed.get("pdf_page_ranges") or ()
                first = original[:ranges[0][1]] if ranges else original[:4000]
                doi_pattern = r"\s*".join(map(re.escape, doi)) + r"(?![a-z0-9._/-])"
                if re.search(doi_pattern, util.nfkc(first), re.I) and len(original) >= 500:
                    text, kept_ranges = _retain_pdf(original, ranges, request.max_chars or 20000)
                    return ObsStatus.OK, "", count, _document(
                        request, ctx, pdf_url, text, title, journal, published, doi,
                        AccessLevel.FULL_TEXT, authors, kept_ranges)
        if abstract and not is_crossref:
            header = [title, *(f"署名机构：{row['name']} | {'；'.join(row['institutions'])}" for row in authors
                              if row["institutions"]), "摘要", abstract]
            return ObsStatus.OK, "", count, _document(
                request, ctx, request.url, "\n".join(header), title, journal, published, doi,
                AccessLevel.ABSTRACT, authors, ())
        return ObsStatus.UNKNOWN_EMPTY, "未读到 DOI 相符的公开 PDF 或原刊摘要", count, None
    except (OSError, TransportError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return ObsStatus.DEGRADED, f"期刊公开原件读取失败（{type(exc).__name__}）", count, None


def _retain_pdf(text, ranges, limit):
    if not ranges:
        return util.redact_pii(text)[:limit], []
    pages = []
    offsets = []
    position = 0
    for start, end in ranges:
        page = util.redact_pii(text[start:end])[:max(0, limit - position)]
        pages.append(page)
        offsets.append([position, position + len(page)])
        position = min(limit, position + len(page) + 1)
    return "\n".join(pages)[:limit], offsets


def _document(request, ctx, url, text, title, journal, published, doi, level, authors, ranges,
              *, sections=(), language="en", extra_identifiers=None,
              notes="期刊 DOI 与开放原件核对后留存正文或摘要"):
    from ..base import ToolDocument

    text = util.redact_pii(text)
    identifiers = {"doi": doi, "publisher_original": True, "paper_authorships": authors,
                   "pdf_page_ranges": ranges, **(extra_identifiers or {})}
    if sections:
        identifiers.update(paper_sections=sections,
                           methods_available=any(section["role"] == "methods" for section in sections))
    doc = build_document(run_id=ctx.run_id, source_id=request.source_id or "S39", url=url, text=text,
                         title=title, publisher=journal, doc_type=DocType.PAPER, source_family=f"doi:{doi}",
                         access_level=level, publish_date=published, fetched_at=ctx.now,
                         locator_kind="section" if sections else "page" if ranges else "paragraph",
                         identifiers=identifiers, language=language,
                         notes=notes)
    return ToolDocument(doc, text)
