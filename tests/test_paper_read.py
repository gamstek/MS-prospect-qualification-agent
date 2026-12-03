import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock

from mca_harness.app import load_rules
from mca_harness.cli import main
from mca_harness.paper_read import read_known_paper
from mca_harness.tools.base import HttpResponse


_ID = "2510.04618v3"
_DOI = "10.48550/arxiv." + _ID
_TITLE = "Agentic Context Engineering: Evolving Contexts for Self-Improving Language Models"
_LANDING = "https://arxiv.org/abs/" + _ID
_HTML = "https://arxiv.org/html/" + _ID


class KnownPaperTests(unittest.TestCase):
    def setUp(self):
        self.config = load_rules()

    def test_cli_offline_preview_resolves_public_arxiv_identifiers(self):
        for value in (_ID, f"arXiv:{_ID}", _DOI, f"https://doi.org/{_DOI}",
                      f"https://arxiv.org/pdf/{_ID}.pdf#page=1", _HTML):
            with self.subTest(value=value), redirect_stdout(StringIO()) as output:
                code = main(["paper-read", f"--paper={value}", "--offline"])
                result = json.loads(output.getvalue())
                self.assertEqual(code, 0)
                self.assertEqual(result, {"status": "preview", "request_count": 0,
                                          "error": None, "url": _LANDING,
                                          "doi": _DOI, "document": None})

    def test_arxiv_uses_existing_original_reader_and_reports_partial_abstract(self):
        title = f'<meta name="citation_title" content="{_TITLE}">'
        identity = f'<meta name="citation_arxiv_id" content="{_ID}">'
        landing = f'<html><head>{title}{identity}</head><body><blockquote class="abstract">' \
                  f'The original publishes a public summary.</blockquote><a href="{_HTML}">Article</a></body></html>'
        methods = "We recorded the effects of the candidate workflows. " * 12
        body = (f'<html><body><article><h1>{_TITLE}</h1><section class="ltx_section">'
                f'<h2>Methods</h2><p>{methods}</p></section></article></body></html>')
        for response, status, level, requests in ((HttpResponse(200, body.encode(), {"content-type": "text/html"}),
                                                    "ok", "article_text", 2),
                                                   (HttpResponse(404), "partial", "abstract", 3)):
            with self.subTest(status=status):
                transport = Mock(side_effect=[HttpResponse(200, landing.encode()), response, HttpResponse(404)])
                result = read_known_paper(f"arxiv:{_ID}", self.config, transport=transport)
                self.assertEqual(result["status"], status)
                self.assertEqual(result["request_count"], requests)
                self.assertEqual(result["document"]["access_level"], level)
                self.assertEqual(result["document"]["doi"], _DOI)
                self.assertEqual(result["document"]["title"], _TITLE)
                self.assertTrue(result["document"]["text"])

    def test_unknown_doi_follows_only_public_allowed_redirect_and_keeps_doi_unverified(self):
        target = "https://www.nature.com/articles/example"
        body = b"<html><head><title>Example</title></head><body><main>This is a public summary of the article.</main></body></html>"
        transport = Mock(side_effect=[HttpResponse(302, headers={"Location": target}),
                                      HttpResponse(200, body, {"content-type": "text/html"}, target)])
        result = read_known_paper("https://doi.org/10.1234/example", self.config, transport=transport)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["request_count"], 2)
        self.assertEqual(result["doi"], "10.1234/example")
        document = result["document"]
        self.assertEqual(document["url"], target)
        self.assertIsNone(document["doi"])
        self.assertEqual(document["access_level"], "article_text")
        self.assertIn("完整论文正文仍待确认", document["note"])

    def test_rejected_targets_do_not_send_requests_or_follow_private_redirect(self):
        transport = Mock()
        for value in ("https://127.0.0.1/", "https://user@arxiv.org/abs/2510.04618",
                      "https://arxiv.org:8443/abs/2510.04618", "https://example.invalid/article",
                      "https://www.nature.com/article?access_token=example",
                      "https://scholar.google.com/scholar?q=example",
                      "https://scholar.google.com.hk/scholar?q=example", "https://api.bocha.cn/v1/web-search"):
            with self.subTest(value=value):
                result = read_known_paper(value, self.config, transport=transport)
                self.assertIn(result["status"], {"invalid_input", "blocked"})
                self.assertEqual(result["request_count"], 0)
        transport.assert_not_called()

        scholar = read_known_paper("https://scholar.google.com/scholar?q=example", self.config, transport=transport)
        self.assertIn("原件链接，或提供 DOI", scholar["error"])

        transport.return_value = HttpResponse(302, headers={"location": "https://127.0.0.1/"})
        result = read_known_paper("10.1234/example", self.config, transport=transport)
        self.assertEqual(result["status"], "blocked")
        self.assertEqual(result["request_count"], 1)
        transport.assert_called_once()

    def test_cli_invalid_input_has_a_json_error_and_a_nonzero_exit(self):
        with redirect_stdout(StringIO()) as output:
            code = main(["paper-read", "--paper=not-an-identifier", "--offline"])
        self.assertNotEqual(code, 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result["status"], "invalid_input")
        self.assertEqual(result["request_count"], 0)
        self.assertIsNotNone(result["error"])
