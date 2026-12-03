import unittest
from unittest.mock import patch

from mca_harness.domain import AccessLevel, ObsStatus
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.open_paper_methods import OpenPaperMethodsConnector
from mca_harness.tools.connectors.publisher_papers import publisher_route
from mca_harness.tools.reader import extract_document_text


ARXIV_ID = "2611.32325"
DOI = f"10.48550/arxiv.{ARXIV_ID}"
URL = f"https://arxiv.org/abs/{ARXIV_ID}"
TITLE = "Sample characterization and preparation"
PDF_URL = f"https://arxiv.org/pdf/{ARXIV_ID}"
HTML_URL = f"https://arxiv.org/html/{ARXIV_ID}"
FIRST_PAGE = f"{TITLE}\narXiv:{ARXIV_ID}v1\nFirst Author\nExample Institute\n"
METHOD = "We used diffraction to measure the prepared samples. "


def landing(arxiv_id=ARXIV_ID, *, pdf_url=PDF_URL, html_url=""):
    return f"""<html><head>
    <meta name="citation_title" content="{TITLE}">
    <meta name="citation_arxiv_id" content="{arxiv_id}">
    <meta name="citation_date" content="2026/11/24">
    <meta name="citation_author" content="First Author">
    <meta name="citation_author_institution" content="Example Institute">
    <meta name="citation_pdf_url" content="{pdf_url}">
    </head><body><blockquote class="abstract mathjax">
    <span class="descriptor">Abstract:</span> A record of a characterization study.
    </blockquote><a href="{html_url}">Article view</a></body></html>""".encode()


class ArxivDirectTests(unittest.TestCase):
    def read(self, responses, *, reserve_request=None, doi=DOI, max_chars=20_000):
        calls = []

        def transport(request):
            calls.append(request.url)
            return responses[request.url]

        connector = OpenPaperMethodsConnector(transport=transport)
        ctx = ConnectorContext(run_id="R-test", now="2026-11-30T15:30:00Z",
                               reserve_request=reserve_request)
        result = connector.read(ReadRequest(url=publisher_route(doi), source_id="S39",
                                            document_ref=doi, max_chars=max_chars), ctx)
        return calls, result

    def test_exact_doi_is_located_without_a_search_request(self):
        def unexpected_request(_):
            self.fail("arXiv DOI lookup should require no request")

        connector = OpenPaperMethodsConnector(transport=unexpected_request)
        ctx = ConnectorContext(run_id="R-test", now="2026-11-30T15:30:00Z")
        result = connector.search(SearchRequest(query=DOI, sources=["S39"], filters={"doi": DOI.upper()}), ctx)

        self.assertEqual(result.request_count, 0)
        self.assertEqual(result.items[0].url, URL)
        self.assertEqual(result.items[0].identifiers["arxiv_id"], ARXIV_ID)
        self.assertEqual(publisher_route("10.48550/arxiv.hep-th/9901001v2"),
                         "https://arxiv.org/abs/hep-th/9901001v2")
        self.assertFalse(publisher_route(f"{DOI}/../other"))
        self.assertFalse(publisher_route("10.48550/arxiv.2613.32325"))

    def test_pdf_preserves_methods_and_original_page_locator(self):
        second_page = "2. Measurement methods\n" + METHOD * 12
        original = FIRST_PAGE + "\n" + second_page
        pages = [[0, len(FIRST_PAGE)], [len(FIRST_PAGE) + 1, len(original)]]
        with patch("mca_harness.tools.connectors.publisher_papers.extract_document_text", return_value={
            "text": original, "pdf_page_ranges": pages,
            "pdf_extraction": {"status": "parsed", "parser": "pymupdf"},
        }):
            calls, result = self.read({URL: HttpResponse(200, landing()), PDF_URL: HttpResponse(200, b"%PDF-1.5")})

        self.assertEqual(calls, [URL, PDF_URL])
        self.assertEqual(result.request_count, 2)
        self.assertIs(result.status, ObsStatus.OK)
        document, = result.documents
        self.assertIs(document.document.access_level, AccessLevel.FULL_TEXT)
        self.assertEqual(document.document.source_family, f"doi:{DOI}")
        self.assertEqual(document.document.url, PDF_URL)
        self.assertEqual(document.document.publish_date, "2026-11-24")
        self.assertEqual(document.document.identifiers["pdf_extraction"]["parser"], "pymupdf")
        self.assertEqual(document.document.identifiers["paper_authorships"],
                         [{"name": "First Author", "institutions": ["Example Institute"]}])
        left, right = document.document.identifiers["pdf_page_ranges"][1]
        self.assertIn(METHOD.strip(), document.text[left:right])

    def test_same_id_advertised_html_can_supply_original_sections(self):
        source = f"""<html><head><title>{TITLE}</title></head><body>
          <article class="ltx_document"><h1>{TITLE}</h1><section class="ltx_section">
          <h2>Methods</h2><p>{METHOD * 12}</p></section></article></body></html>""".encode()
        calls, result = self.read({URL: HttpResponse(200, landing(html_url=HTML_URL)),
                                   HTML_URL: HttpResponse(200, source)})

        self.assertEqual(calls, [URL, HTML_URL])
        document, = result.documents
        self.assertEqual(document.document.url, HTML_URL)
        self.assertIs(document.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertIn(METHOD.strip(), document.text)

    def test_larger_arxiv_read_preserves_later_original_page_without_extra_requests(self):
        first_page = FIRST_PAGE + "Background description. " * 1000
        roles = "Author contributions\nFirst Author provided scientific guidance."
        methods_page = "Methods\n" + METHOD + "\n" + roles
        original = first_page + "\n" + methods_page
        pages = [[0, len(first_page)], [len(first_page) + 1, len(original)]]
        with patch("mca_harness.tools.connectors.publisher_papers.extract_document_text", return_value={
            "text": original, "pdf_page_ranges": pages,
        }):
            calls, result = self.read({URL: HttpResponse(200, landing()), PDF_URL: HttpResponse(200, b"%PDF-1.5")},
                                      max_chars=80_000)

        self.assertEqual(calls, [URL, PDF_URL])
        document, = result.documents
        self.assertEqual(document.text, original)
        left, right = document.document.identifiers["pdf_page_ranges"][1]
        self.assertEqual(document.text[left:right], methods_page)

    def test_landing_id_must_match_and_no_other_url_is_read(self):
        calls, result = self.read({URL: HttpResponse(200, landing(arxiv_id="2611.12345"))})

        self.assertEqual(calls, [URL])
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertFalse(result.documents)

    def test_errant_html_and_mislabelled_pdf_leave_only_abstract(self):
        external = f"https://mirror.invalid/pdf/{ARXIV_ID}"
        pdf_text = FIRST_PAGE.replace(ARXIV_ID, "2611.12345") + METHOD * 12
        responses = {URL: HttpResponse(200, landing(pdf_url=external, html_url=HTML_URL)),
                     HTML_URL: HttpResponse(200, b"<title>Incorrect paper</title>"),
                     PDF_URL: HttpResponse(200, b"%PDF-1.5")}
        def parse(body, content_type, kind):
            if kind == "pdf":
                return {"text": pdf_text}
            return extract_document_text(body, content_type, kind)

        with patch("mca_harness.tools.connectors.publisher_papers.extract_document_text", side_effect=parse):
            calls, result = self.read(responses)

        self.assertEqual(calls, [URL, HTML_URL, PDF_URL])
        self.assertIs(result.status, ObsStatus.PARTIAL)
        self.assertEqual(result.stop_reason, "OPEN_PAPER_BODY_MISSING")
        document, = result.documents
        self.assertIs(document.document.access_level, AccessLevel.ABSTRACT)
        self.assertFalse(document.document.identifiers["methods_available"])
        self.assertNotIn(METHOD, document.text)

    def test_budget_denial_leaves_abstract_and_spends_only_landing(self):
        calls, result = self.read({URL: HttpResponse(200, landing())}, reserve_request=lambda: False)

        self.assertEqual(calls, [URL])
        self.assertEqual(result.request_count, 1)
        self.assertIs(result.status, ObsStatus.PARTIAL)
        self.assertIn("A record of a characterization study", result.documents[0].text)


if __name__ == "__main__":
    unittest.main()
