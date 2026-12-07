import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from mca_harness.domain import AccessLevel, Dimension, DocType, ObsStatus
from mca_harness.evidence import verifier
from mca_harness.tools.base import ConnectorContext, HttpResponse, ReadRequest, SearchRequest
from mca_harness.tools.connectors.open_paper_methods import BASE_URL, OpenPaperMethodsConnector, parse_jats_article, retain_jats_article
from mca_harness.tools.connectors.publisher_papers import publisher_route
from tests.test_verifier import NOW, make_ctx, make_proposal


DOI = "10.1234/paper.alpha"
PMCID = "PMC1234"
URL = f"{BASE_URL}/{PMCID}/fullTextXML"


def _archive_row(**changes):
    return {"title": "Sample characterization", "doi": DOI, "pmcid": PMCID,
            "isOpenAccess": "Y", "inPMC": "Y", "firstPublicationDate": "2025-03-16",
            **changes}


def _xml(doi=DOI, pmcid=PMCID):
    intro = "Context paragraph. " * 200
    return f"""<article xml:lang="en"><front><article-meta>
    <article-id pub-id-type="doi">{doi}</article-id>
    <article-id pub-id-type="pmcid">{pmcid}</article-id>
    <pub-date pub-type="epub"><day>16</day><month>3</month><year>2025</year></pub-date>
    <title-group><article-title>Sample characterization</article-title></title-group>
    <contrib-group><contrib contrib-type="author"><name>
    <given-names>First</given-names><surname>Author</surname></name><xref ref-type="aff" rid="aff1"/>
    </contrib></contrib-group>
    <aff id="aff1">Example Institute</aff><aff id="aff2">Other Institute</aff>
    <abstract><p>Abstract-only content.</p></abstract>
    </article-meta></front><body>
    <sec sec-type="intro"><title>Introduction</title><p>{intro}</p></sec>
    <sec><title>2. Materials and Methods</title><sec><title>Sample characterization</title>
    <p>Measured the diffraction of twenty independently prepared specimens.</p></sec>
    <sec><title>Simulation</title><p>Modeled the stress with a finite-element solver.</p></sec></sec>
    <sec sec-type="results"><title>Results</title><p>The raw traces were archived by batch.</p>
    <fig><label>Figure 1.</label><caption><p>Independently prepared specimens and observed traces.</p>
    </caption><graphic href="image.jpg" /></fig>
    <table-wrap><label>Table 1.</label><caption><p>Sample count.</p></caption><table>
    <tr><td>Prepared</td><td>20</td></tr></table></table-wrap></sec>
    </body></article>""".encode()


class OpenPaperMethodsTests(unittest.TestCase):
    def setUp(self):
        self.ctx = ConnectorContext(run_id="R-test", now="2026-11-29T06:00:00Z")

    def test_archive_miss_recovers_doi_bound_public_supplement_pdf(self):
        from mca_harness.tools.connectors.paper_supplements import FIGSHARE_ARTICLES

        record_url = f"{FIGSHARE_ARTICLES}/1011"
        file_url = "https://ndownloader.figshare.com/files/3402"
        pdf = b"%PDF-1.7 test body"
        text = "Supporting Information\nExperimental Section\n" + "Physical measurements were recorded. " * 20
        calls = []
        ctx = ConnectorContext(policy=make_ctx().config.policy, run_id="R-test", now=NOW,
                               reserve_request=lambda: True)

        def transport(request):
            calls.append(request)
            if request.url.startswith(BASE_URL):
                return HttpResponse(200, b'{"resultList":{"result":[]}}')
            if request.url.endswith("/search"):
                self.assertEqual(json.loads(request.body)["resource_doi"], DOI)
                return HttpResponse(200, json.dumps([
                    {"id": 1011, "resource_doi": DOI, "title": "Sample characterization"},
                    {"id": 1012, "resource_doi": DOI + ".else"},
                ]).encode())
            if request.url == record_url:
                return HttpResponse(200, json.dumps({"id": 1011, "resource_doi": DOI, "is_public": True,
                    "published_date": "2025-03-16", "title": "Sample characterization", "doi": DOI + ".s001",
                    "files": [{"id": 3402, "download_url": file_url, "name": "paper_si_1.pdf", "size": len(pdf)}],
                }).encode())
            if request.url == file_url:
                return HttpResponse(302, headers={"Location":
                    "https://s3-eu-west-1.amazonaws.com/pstorage-publisher/3402/paper_si_1.pdf?signature=value"})
            return HttpResponse(200, pdf, headers={"Content-Type": "application/pdf"})

        connector = OpenPaperMethodsConnector(transport=transport)
        search = connector.search(SearchRequest(query=DOI, sources=("S39",), filters={"doi": DOI}), ctx)
        self.assertEqual(search.items[0].url, record_url)
        self.assertEqual(search.request_count, 2)
        request = ReadRequest(url=record_url, source_id="S39", document_ref=DOI)
        with patch("mca_harness.tools.connectors.paper_supplements.extract_document_text",
                   return_value={"text": text, "pdf_page_ranges": [[0, len(text)]]}):
            result = connector.read(request, ctx)
        self.assertEqual(result.request_count, 3)
        archived, = result.documents
        self.assertEqual(archived.document.url, file_url)
        self.assertEqual(archived.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertEqual(archived.document.identifiers["doi"], DOI)
        self.assertTrue(archived.document.identifiers["methods_available"])
        self.assertEqual(archived.text, text)
        different = connector.read(ReadRequest(url=record_url, source_id="S39", document_ref=DOI + ".else"), ctx)
        self.assertEqual(different.request_count, 1)
        self.assertIs(different.status, ObsStatus.BLOCKED)

    def test_open_archive_miss_does_not_start_repository_search_without_budget(self):
        calls = []
        ctx = ConnectorContext(policy=make_ctx().config.policy, reserve_request=lambda: False)

        def transport(request):
            calls.append(request.url)
            return HttpResponse(200, b'{"resultList":{"result":[]}}')

        result = OpenPaperMethodsConnector(transport=transport).search(
            SearchRequest(query=DOI, sources=("S39",), filters={"doi": DOI}), ctx)
        self.assertEqual(len(calls), 1)
        self.assertEqual(result.request_count, 1)

    def test_jats_retains_named_contribution_from_back_before_long_results(self):
        text = _xml().replace(b'<contrib contrib-type="author">', b'<contrib>')
        text = text.replace(b"</body></article>", b"</body><back><sec><title>Author Contributions</title>"
                            b"<p>First Author measured specimen diffraction at the local platform.</p>"
                            b"</sec></back></article>")
        root, metadata = parse_jats_article(text)
        retained = retain_jats_article(root, metadata, doi=DOI, pmcid=PMCID, limit=850)
        self.assertIn("First Author measured specimen diffraction at the local platform.", retained["text"])
        self.assertIn("署名机构：First Author | Example Institute", retained["text"])
        self.assertTrue(any(section["role"] == "methods" for section in retained["sections"]))
        self.assertLessEqual(len(retained["text"]), 850)

    def test_publisher_pdf_resolves_article_number_in_crossref_page_field(self):
        doi = "10.3390/app16040024"
        calls = []
        original = (f"Original paper. DOI {doi}\n" + "Experimental section. " * 36)

        def transport(request):
            calls.append(request)
            if "api.crossref.org" in request.url:
                return HttpResponse(200, json.dumps({"message": {
                    "DOI": doi, "volume": "16", "issue": "4", "page": "24",
                    "title": ["Original paper"], "published-online": {"date-parts": [[2026, 4, 4]]},
                }}).encode())
            if request.url.endswith(".xml"):
                return HttpResponse(404, b"")
            return HttpResponse(200, b"%PDF-1.7", headers={"Content-Type": "application/pdf"})

        request = ReadRequest(url=publisher_route(doi), document_ref=doi, source_id="S39")
        with patch("mca_harness.tools.connectors.publisher_papers.extract_document_text", return_value={
            "text": original, "pdf_page_ranges": [[0, len(original)]],
        }):
            result = OpenPaperMethodsConnector(transport=transport).read(request, self.ctx)
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 3)
        self.assertTrue(calls[-1].url.endswith("/applsci-16-00024.pdf"))
        self.assertEqual(calls[0].max_body_bytes, 16 * 1024 * 1024)
        self.assertEqual(calls[-1].max_body_bytes, 64 * 1024 * 1024)
        document, = result.documents
        self.assertEqual(document.document.publish_date, "2026-04-04")
        self.assertEqual(document.document.access_level, AccessLevel.FULL_TEXT)

    def test_mdpi_prefers_small_xml_with_exact_doi_and_linked_affiliation(self):
        doi = "10.3390/app16104749"
        calls = []

        def transport(request):
            calls.append(request.url)
            if "api.crossref.org" in request.url:
                return HttpResponse(200, json.dumps({"message": {
                    "DOI": doi, "volume": "16", "issue": "10", "article-number": "4749",
                }}).encode())
            return HttpResponse(200, _xml(doi=doi).replace(b'<article-id pub-id-type="pmcid">PMC1234</article-id>', b""))

        result = OpenPaperMethodsConnector(transport=transport).read(
            ReadRequest(url=publisher_route(doi), document_ref=doi, source_id="S39", max_chars=700), self.ctx)
        self.assertIs(result.status, ObsStatus.OK)
        self.assertEqual(result.request_count, 2)
        self.assertTrue(calls[-1].endswith("/applsci-16-04749.xml"))
        document, = result.documents
        self.assertEqual(document.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertIn("署名机构：First Author | Example Institute", document.text)
        self.assertIn("Measured the diffraction", document.text)
        self.assertIn("The raw traces were archived", document.text)

    def test_publisher_lookup_requires_metadata_doi_to_match_before_requesting_file(self):
        doi = "10.3390/app16040024"
        connector = OpenPaperMethodsConnector(transport=lambda _request: HttpResponse(
            200, json.dumps({"message": {"DOI": "10.3390/app16040025"}}).encode()))
        result = connector.read(ReadRequest(url=publisher_route(doi), document_ref=doi, source_id="S39"), self.ctx)
        self.assertIs(result.status, ObsStatus.BLOCKED)
        self.assertEqual(result.request_count, 1)
        self.assertEqual(result.documents, [])

    def test_search_binds_doi_and_pmcid_with_one_request(self):
        for filters, expected_query in (({"doi": f"https://doi.org/{DOI}"}, f'DOI:"{DOI}"'),
                                        ({"pmcid": PMCID}, f"PMCID:{PMCID}")):
            with self.subTest(filters=filters):
                calls = []

                def transport(request):
                    calls.append(request)
                    closed = _archive_row(pmcid="PMC4321", isOpenAccess="N")
                    records = [_archive_row(doi="10.1234/different", pmcid="PMC2222"), closed, _archive_row()]
                    return HttpResponse(200, json.dumps({"resultList": {"result": records}}).encode())

                result = OpenPaperMethodsConnector(transport=transport).search(
                    SearchRequest(query=DOI, sources=("S39",), filters=filters), self.ctx)
                self.assertEqual(result.status, ObsStatus.OK)
                self.assertEqual(result.request_count, 1)
                self.assertEqual(parse_qs(urlsplit(calls[0].url).query)["query"], [expected_query])
                self.assertEqual(len(result.items), 1)
                self.assertEqual(result.items[0].url, URL)
                self.assertEqual(result.items[0].identifiers, {"pmcid": PMCID, "doi": DOI})
                self.assertEqual(result.items[0].access_level, "metadata")

    def test_citation_title_lookup_requires_the_exact_open_title(self):
        title = "A controlled method for testing materials"
        rows = [_archive_row(title=f"{title} with supplementary notes", pmcid="PMC9999"),
                _archive_row(title=title)]
        calls = []

        def transport(request):
            calls.append(request.url)
            return HttpResponse(200, json.dumps({"resultList": {"result": rows}}).encode(),
                                {"Content-Type": "application/json"}, request.url)

        registry = OpenPaperMethodsConnector(transport=transport)
        result = registry.search(SearchRequest(query=title, track="academic", sources=("S39",),
                                               filters={"paper_title": title}), self.ctx)
        self.assertEqual([item.url for item in result.items], [URL])
        self.assertEqual(parse_qs(urlsplit(calls[0]).query)["query"], [f'TITLE:"{title}"'])

    def test_ranked_alternative_doi_shares_one_archive_lookup(self):
        alternate = "10.1234/paper.beta"
        for primary_open in (False, True):
            with self.subTest(primary_open=primary_open):
                calls = []

                def transport(request):
                    calls.append(request)
                    rows = [_archive_row(doi=alternate, pmcid="PMC5555"),
                            _archive_row(isOpenAccess="Y" if primary_open else "N"),
                            _archive_row(doi="10.1234/unrequested", pmcid="PMC9999")]
                    return HttpResponse(200, json.dumps({"resultList": {"result": rows}}).encode())

                result = OpenPaperMethodsConnector(transport=transport).search(
                    SearchRequest(query=DOI, filters={"doi": DOI, "alternative_doi": alternate}), self.ctx)
                self.assertEqual(result.status, ObsStatus.OK)
                self.assertEqual(result.request_count, 1)
                self.assertEqual(len(calls), 1)
                self.assertEqual(result.items[0].identifiers["doi"], DOI if primary_open else alternate)

    def test_read_prioritizes_locatable_methods_without_counting_abstract(self):
        calls = []

        def transport(request):
            calls.append(request)
            return HttpResponse(200, _xml())

        result = OpenPaperMethodsConnector(transport=transport).read(
            ReadRequest(url=URL, document_ref=DOI, source_id="S39", max_chars=700), self.ctx)
        self.assertEqual(len(calls), 1)
        document, = result.documents
        self.assertEqual(document.document.publish_date, "2025-03-16")
        self.assertEqual(document.document.doc_type, DocType.PAPER)
        self.assertEqual(document.document.access_level, AccessLevel.ARTICLE_TEXT)
        self.assertEqual(document.document.source_family, f"doi:{DOI}")
        self.assertEqual(document.document.locator_kind, "section")
        self.assertEqual(document.document.identifiers["paper_sections"][0], {
            "role": "methods", "heading": "2. Materials and Methods / Sample characterization"})
        self.assertIn("independently prepared specimens", document.text)
        self.assertIn("署名机构：First Author | Example Institute", document.text)
        self.assertNotIn("Other Institute", document.text)
        self.assertIn("finite-element solver", document.text)
        self.assertIn("archived by batch", document.text)
        self.assertIn("Figure 1. Independently prepared specimens and observed traces.", document.text)
        self.assertIn("Prepared | 20", document.text)
        self.assertNotIn("Abstract-only content", document.text)
        self.assertLessEqual(len(document.text), 700)

    def test_readable_simulation_cannot_support_the_physical_experiment_anchor(self):
        conn = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(200, _xml()))
        result = conn.read(ReadRequest(url=URL, document_ref=DOI), self.ctx)
        archived, = result.documents
        doc_id = archived.document.document_id
        ctx = make_ctx(documents={doc_id: archived.document}, texts={doc_id: archived.text})
        for quote, expected in (
            ("Measured the diffraction of twenty independently prepared specimens.", True),
            ("Modeled the stress with a finite-element solver.", False),
        ):
            proposal = make_proposal(judgment_key="DIR-MATERIAL-TASK", dimension=Dimension.DIRECTION,
                                     fact_class="direction.material_method_task", proposed_anchor=3,
                                     document_id=doc_id, source_id="S39", quote=quote)
            decision = verifier.verify_claim(proposal, ctx, now=NOW)
            self.assertEqual(decision.accepted, expected)
            if not expected:
                self.assertEqual(decision.reason_code, "R_ANCHOR_UNSUPPORTED")

        proposal = make_proposal(judgment_key="DIR-MENTION", dimension=Dimension.DIRECTION,
                                 fact_class="direction.mention", proposed_anchor=1, document_id=doc_id,
                                 source_id="S39", quote="Modeled the stress with a finite-element solver.",
                                 fact="属于材料力学方向的实验/设计工作。")
        decision = verifier.verify_claim(proposal, ctx, now=NOW)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason_code, "R_ANCHOR_UNSUPPORTED")

    def test_no_open_original_keeps_the_indexed_candidate_unenriched(self):
        rows = [_archive_row(isOpenAccess="N")]
        conn = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(
            200, json.dumps({"resultList": {"result": rows}}).encode()))
        result = conn.search(SearchRequest(query=DOI, filters={"doi": DOI}), self.ctx)
        self.assertEqual(result.status, ObsStatus.EMPTY)
        self.assertEqual(result.stop_reason, "OPEN_PAPER_NOT_FOUND")
        self.assertEqual(len(result.documents), 0)

    def test_wrong_identifier_and_non_archive_paths_are_blocked(self):
        wrong_doi = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(
            200, _xml(doi="10.1234/different")))
        result = wrong_doi.read(ReadRequest(url=URL, document_ref=DOI), self.ctx)
        self.assertEqual(result.stop_reason, "PAPER_ARCHIVE_IDENTIFIER_MISMATCH")
        self.assertFalse(result.documents)
        wrong_pmc = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(200, _xml(pmcid="PMC2222")))
        result = wrong_pmc.read(ReadRequest(url=URL), self.ctx)
        self.assertEqual(result.stop_reason, "PAPER_ARCHIVE_IDENTIFIER_MISMATCH")
        for unsafe in (URL + "?other=1", URL.replace("www.ebi.ac.uk", "other.example")):
            result = wrong_pmc.read(ReadRequest(url=unsafe), self.ctx)
            self.assertEqual(result.status, ObsStatus.BLOCKED)
            self.assertEqual(result.request_count, 0)

    def test_marked_open_without_body_does_not_reuse_abstract_as_body(self):
        raw = _xml().split(b"<body>")[0] + b"</article>"
        conn = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(200, raw))
        result = conn.read(ReadRequest(url=URL, document_ref=DOI), self.ctx)
        self.assertEqual(result.status, ObsStatus.EMPTY)
        self.assertEqual(result.stop_reason, "OPEN_PAPER_BODY_MISSING")
        self.assertFalse(result.documents)

    def test_untyped_publisher_date_must_be_unique_and_does_not_use_archive_release(self):
        typed = b'<pub-date pub-type="epub"><day>16</day><month>3</month><year>2025</year></pub-date>'
        ordinary = b'<pub-date><day>6</day><month>11</month><year>2024</year></pub-date>'
        conflict = b'<pub-date><day>7</day><month>11</month><year>2024</year></pub-date>'
        archive_release = (b'<pub-history><event event-type="pmc-release"><date><day>29</day>'
                           b'<month>11</month><year>2024</year></date></event></pub-history>')
        for dates, expected in ((ordinary + archive_release, "2024-11-06"),
                                (ordinary + conflict + archive_release, None),
                                (archive_release, None)):
            with self.subTest(expected=expected, dates=dates):
                raw = _xml().replace(typed, dates)
                conn = OpenPaperMethodsConnector(transport=lambda _: HttpResponse(200, raw))
                result = conn.read(ReadRequest(url=URL, document_ref=DOI), self.ctx)
                self.assertEqual(result.documents[0].document.publish_date, expected)
