"""Project-owned MCP stdio entry point for public paper discovery."""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor

from .. import __version__, util
from ..env import load_dotenv
from .connectors.open_paper_methods import normal_doi
from .connectors.paper_mcp import MCP_SEARCH_TOOL, PAPER_MCP_SOURCE_MAP
from .mcp_client import PROTOCOL_VERSION
from .paper_mcp_sources import PaperIndexes, PaperSourceError


SERVER_NAME = 'mca-paper-search'
_PROTOCOL_VERSIONS = {PROTOCOL_VERSION, '2025-06-18'}
_SINGLE_SOURCES = {f'search_{source}': source for source in PAPER_MCP_SOURCE_MAP}
_LIMIT = {'type': 'integer', 'minimum': 1, 'maximum': 50}


def _tool(name: str, description: str, properties: dict) -> dict:
    return {
        'name': name, 'description': description,
        'annotations': {'readOnlyHint': True, 'openWorldHint': True},
        'inputSchema': {'type': 'object', 'required': ['query'], 'additionalProperties': False,
                        'properties': {'query': {'type': 'string', 'minLength': 1}, **properties}},
    }


_TOOLS = {
    MCP_SEARCH_TOOL: _tool(MCP_SEARCH_TOOL, 'Search public scholarly indexes and report results and errors per source.', {
        'max_results_per_source': {**_LIMIT, 'default': 5},
        'sources': {'type': 'string', 'default': 'all',
                    'description': 'Comma-separated openalex,crossref,google_scholar,arxiv or all.'},
        'year': {'type': 'string', 'default': '',
                 'description': 'Optional starting year for OpenAlex and Crossref.'},
    }),
    **{name: _tool(name, f'Search the {source} scholarly index.', {'max_results': {**_LIMIT, 'default': 10}})
       for name, source in _SINGLE_SOURCES.items()},
}


def _result(request_id, payload) -> dict:
    return {'jsonrpc': '2.0', 'id': request_id, 'result': payload}


def _error(request_id, code: int, message: str) -> dict:
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def _tool_result(payload, *, error: bool = False) -> dict:
    text = str(payload) if error else json.dumps(payload, ensure_ascii=False)
    result = {'content': [{'type': 'text', 'text': text}], 'isError': error}
    if not error:
        result['structuredContent'] = {'result': payload}
    return result


class PaperMcpServer:
    def __init__(self, indexes: PaperIndexes | None = None) -> None:
        self.indexes = indexes if indexes is not None else PaperIndexes()
        self._initialized = False
        self._ready = False

    def handle(self, message) -> dict | None:
        if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
                or not isinstance(message.get('method'), str)):
            return _error(None, -32600, 'Invalid Request')
        method = message['method']
        if 'id' not in message:
            if method == 'notifications/initialized' and self._initialized:
                self._ready = True
            return None
        request_id = message['id']
        if type(request_id) not in (int, str):
            return _error(None, -32600, 'Invalid request ID')
        params = message.get('params', {})
        if not isinstance(params, dict):
            return _error(request_id, -32602, 'Expected an object for params')
        if method == 'initialize':
            version = params.get('protocolVersion')
            if not isinstance(version, str):
                return _error(request_id, -32602, 'Missing protocolVersion')
            if self._initialized:
                return _error(request_id, -32600, 'Session already initialized')
            self._initialized = True
            return _result(request_id, {
                'protocolVersion': version if version in _PROTOCOL_VERSIONS else PROTOCOL_VERSION,
                'capabilities': {'tools': {}}, 'serverInfo': {'name': SERVER_NAME, 'version': __version__},
            })
        if method == 'ping':
            return _result(request_id, {})
        if not self._ready:
            return _error(request_id, -32002, 'MCP session is not initialized')
        if method == 'tools/list':
            return _result(request_id, {'tools': list(_TOOLS.values())})
        if method != 'tools/call':
            return _error(request_id, -32601, 'Method not found')
        name = params.get('name')
        if not isinstance(name, str) or name not in _TOOLS:
            return _error(request_id, -32602, 'Unknown tool name')
        try:
            output = self._call(name, params.get('arguments', {}))
        except (ValueError, PaperSourceError) as exc:
            return _result(request_id, _tool_result(util.public_event_text(str(exc)), error=True))
        except Exception:
            return _error(request_id, -32603, 'Internal paper search error')
        return _result(request_id, _tool_result(output))

    def _call(self, name: str, arguments: dict):
        fields = _TOOLS[name]['inputSchema']['properties']
        if not isinstance(arguments, dict) or arguments.keys() - fields.keys():
            raise ValueError('Arguments do not match the tool schema')
        query = arguments.get('query')
        if not isinstance(query, str) or not query.strip():
            raise ValueError('A non-empty query is required')
        query = query.strip()
        limit_field = 'max_results_per_source' if name == MCP_SEARCH_TOOL else 'max_results'
        limit = arguments.get(limit_field, fields[limit_field]['default'])
        if type(limit) is not int or not 1 <= limit <= _LIMIT['maximum']:
            raise ValueError(f'{limit_field} must be an integer from 1 to {_LIMIT["maximum"]}')
        if name != MCP_SEARCH_TOOL:
            return self.indexes.search(_SINGLE_SOURCES[name], query, limit)
        sources, year = arguments.get('sources', 'all'), arguments.get('year', '')
        if not isinstance(sources, str) or not isinstance(year, str):
            raise ValueError('sources and year must be strings')
        return self._aggregate(query, limit, sources, year)

    def _aggregate(self, query: str, limit: int, sources: str, year: str) -> dict:
        names = sources.strip().lower()
        requested = list(PAPER_MCP_SOURCE_MAP) if names == 'all' else list(dict.fromkeys(
            name.strip() for name in names.split(',') if name.strip()))
        selected = [source for source in requested if source in PAPER_MCP_SOURCE_MAP]
        errors = {source: 'Unknown or unavailable source' for source in requested if source not in selected}
        result = {'query': query, 'sources_requested': sources, 'sources_used': selected,
                  'source_results': {}, 'errors': errors, 'papers': [], 'total': 0, 'raw_total': 0}
        if not selected:
            errors['sources'] = 'No valid sources selected'
            return result

        unique = {}
        with ThreadPoolExecutor(max_workers=len(selected)) as pool:
            pending = {source: pool.submit(self.indexes.search, source, query, limit, year) for source in selected}
            for source, future in pending.items():
                try:
                    papers = future.result()
                except PaperSourceError as exc:
                    errors[source] = util.public_event_text(str(exc))
                    papers = []
                except Exception:
                    errors[source] = 'Could not interpret the source response'
                    papers = []
                result['source_results'][source] = len(papers)
                for paper in papers:
                    doi = normal_doi(paper.get('doi'))
                    key = doi or util.norm_for_match(paper['title']).casefold()
                    unique.setdefault(key, paper)
        result.update(papers=list(unique.values()), total=len(unique), raw_total=sum(result['source_results'].values()))
        return result


def main() -> None:
    load_dotenv()
    server = PaperMcpServer()
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError):
            response = _error(None, -32700, 'Parse error')
        else:
            response = server.handle(message)
        if response is not None:
            sys.stdout.buffer.write(json.dumps(response, ensure_ascii=False).encode('utf-8') + b'\n')
            sys.stdout.buffer.flush()


if __name__ == '__main__':
    main()
