"""Exercise the bundled server's source contract using public-response fixtures."""

from __future__ import annotations

import json
import unittest
from urllib.parse import parse_qs, urlsplit

from mca_harness.tools.base import HttpResponse
from mca_harness.tools.mcp_client import PROTOCOL_VERSION
from mca_harness.tools.paper_mcp_server import PaperMcpServer
from mca_harness.tools.paper_mcp_sources import PaperIndexes


ATOM = b'''<feed xmlns="http://www.w3.org/2005/Atom">
  <entry><id>http://arxiv.org/abs/2101.01234v2</id><title>Sample Preprint</title>
  <published>2021-01-04T12:00:00Z</published><author><name>Ada Wu</name></author>
  <summary>Original measurement method.</summary></entry></feed>'''

SCHOLAR = b'''<div class="gs_r gs_or gs_scl"><h3 class="gs_rt">
  <span class="gs_ct2">[PDF]</span><a href="https://doi.org/10.7777/scholar">Materials <b>Research</b></a></h3>
  <div class="gs_a">A Wu, T Zhou - Research Journal, 2021 - example.org</div>
  <div class="gs_rs">Evidence from experiments</div></div>'''


class BundledSourcesTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.scholar = HttpResponse(200, SCHOLAR)
        self.server = PaperMcpServer(PaperIndexes(self.transport))
        self.send('initialize', {'protocolVersion': PROTOCOL_VERSION})
        self.server.handle({'jsonrpc': '2.0', 'method': 'notifications/initialized'})

    def send(self, method, params):
        return self.server.handle({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})

    def call(self, tool, **arguments):
        return self.send('tools/call', {'name': tool, 'arguments': arguments})['result']

    def transport(self, request):
        self.requests.append(request)
        host = urlsplit(request.url).hostname
        if host == 'scholar.google.com':
            return self.scholar
        if host == 'export.arxiv.org':
            return HttpResponse(200, ATOM)
        if host == 'api.crossref.org':
            data = {'message': {'items': [{'DOI': '10.7777/study', 'title': ['Materials Study'],
                                           'issued': {'date-parts': [[2021, 1, 4]]},
                                           'author': [{'given': 'Ada', 'family': 'Wu'}]}]}}
        elif host == 'api.openalex.org':
            data = {'results': [{'doi': 'https://doi.org/10.7777/study', 'id': 'https://openalex.org/W1234567',
                                 'display_name': 'Materials Study', 'publication_date': '2021-01-04'}]}
        else:
            raise AssertionError(f'Unexpected endpoint: {host}')
        return HttpResponse(200, json.dumps(data).encode('utf-8'))

    def test_public_metadata_and_partial_failure_keep_source_attribution(self):
        self.scholar = HttpResponse(429)
        result = self.call('search_papers', query='materials characterization',
                           sources='openalex,crossref,google_scholar,arxiv')
        payload = result['structuredContent']['result']
        self.assertEqual(json.loads(result['content'][0]['text']), payload)
        self.assertEqual(payload['source_results'], {'openalex': 1, 'crossref': 1, 'google_scholar': 0, 'arxiv': 1})
        self.assertEqual(payload['errors'], {'google_scholar': 'Google Scholar HTTP 429'})
        self.assertEqual((payload['raw_total'], payload['total']), (3, 2))
        self.assertEqual([paper['source'] for paper in payload['papers']], ['openalex', 'arxiv'])
        self.assertEqual(payload['papers'][1]['url'], 'https://arxiv.org/abs/2101.01234v2')
        arxiv_request = next(request for request in self.requests if urlsplit(request.url).hostname == 'export.arxiv.org')
        self.assertEqual(parse_qs(urlsplit(arxiv_request.url).query)['search_query'], ['all:"materials characterization"'])

    def test_arxiv_scoped_query_and_scholar_search_result_are_parsed(self):
        query = 'au:"Ada Wu" AND submittedDate:[202001010000 TO 202612032359]'
        arxiv = self.call('search_arxiv', query=query, max_results=1)['structuredContent']['result']
        self.assertEqual(parse_qs(urlsplit(self.requests[0].url).query)['search_query'], [query])
        self.assertEqual(arxiv[0]['authors'], ['Ada Wu'])
        self.assertEqual(arxiv[0]['published_date'], '2021-01-04T12:00:00Z')
        scholar = self.call('search_google_scholar', query='materials')['structuredContent']['result']
        self.assertEqual(scholar[0]['title'], 'Materials Research')
        self.assertEqual(scholar[0]['doi'], '10.7777/scholar')
        self.assertEqual(scholar[0]['authors'], ['A Wu', 'T Zhou'])
        self.assertNotIn('published_date', scholar[0])

    def test_scholar_challenge_is_a_tool_error_and_stops_after_one_request(self):
        self.scholar = HttpResponse(200, b'<html><body>Our systems have detected unusual traffic.</body></html>')
        result = self.call('search_google_scholar', query='materials')
        self.assertTrue(result['isError'])
        self.assertIn('CAPTCHA', result['content'][0]['text'])
        self.assertEqual(len(self.requests), 1)


if __name__ == '__main__':
    unittest.main()
