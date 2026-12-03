"""离线 MCP stdio 服务器桩（纯标准库），供 ``tests/test_mcp_client.py`` 使用。

用法::

    python fixtures/mcp/mock_server.py --scenario ok

支持场景（通过命令行参数选择，绝不访问网络）：

* ``ok``：完整 initialize / tools/list / tools/call 正常路径；``tools/call`` 支持
  工具名 ``search_papers``（结构化业务对象）、``explode``（``result.isError=true``）、
  ``jsonrpc_error``（JSON-RPC error）、``business_error``（业务对象内分源 errors）、
  ``empty``（明确零命中）。
* ``paginated``：``tools/list`` 分两页（``nextCursor``）。
* ``noise``：在响应前混入通知、非 JSON 日志与未知 id 的迟到响应。
* ``hang``：``tools/call`` 永不返回（客户端必须超时并杀死进程）。
* ``request_timeout``：只在指定调用超时，并在取消后送出过期响应。
* ``crash``：收到 ``tools/list`` 后直接退出，制造 transport 失败。

服务器只从 stdin 逐行读 JSON-RPC，向 stdout 写响应；诊断信息写 stderr。
"""

from __future__ import annotations

import argparse
import json
import sys
import time

PROTOCOL_VERSION = "2025-11-25"
SERVER_NAME = "mock-paper-server"
SERVER_VERSION = "0.0.1-test"

TOOLS = [
    {
        "name": "search_papers",
        "description": "Aggregate paper search across sources",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "max_results_per_source": {"type": "integer", "default": 5},
                "sources": {"type": "string", "default": "all"},
                "year": {"type": "string", "default": ""},
            },
            "required": ["query"],
        },
    },
    {
        "name": "search_arxiv",
        "description": "arXiv search",
        "inputSchema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    },
]

PAPERS = [
    {
        "title": "Autonomous mobile robots for exploratory synthetic chemistry",
        "doi": "10.1038/s41586-024-08173-7",
        "url": "https://www.nature.com/articles/s41586-024-08173-7",
        "publisher": "Nature",
        "published_date": "2024-11-06",
        "source": "openalex",
        "abstract": "Modular robotic workflow coupling synthesis, mass spectrometry and NMR.",
        "authors": ["A. Researcher", "B. Collaborator"],
    },
    {
        "title": "High-throughput screening of solid electrolytes",
        "doi": "10.1016/j.example.2025.01.001",
        "publisher": "Journal of Example Materials",
        "published_date": "2025-01-15",
        "source": "crossref",
        "abstract": "A 96-well platform screens ionic conductivity.",
    },
    {
        "title": "Materials acceleration platform",
        "doi": "",
        "publisher": "arXiv",
        "year": 2024,
        "source": "arxiv",
        "abstract": "Self-driving lab architecture.",
    },
]


def _write(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _result(message_id, result) -> None:
    _write({"jsonrpc": "2.0", "id": message_id, "result": result})


def _error(message_id, code: int, text: str, data=None) -> None:
    payload = {"code": code, "message": text}
    if data is not None:
        payload["data"] = data
    _write({"jsonrpc": "2.0", "id": message_id, "error": payload})


def _payload_for(tool: str, arguments: dict, scenario: str) -> dict:
    if tool == "search_papers":
        query = arguments.get("query", "")
        papers = [] if not query else list(PAPERS)
        return {
            "query": query,
            "sources": arguments.get("sources", "all"),
            "max_results_per_source": arguments.get("max_results_per_source", 5),
            "sources_used": ["openalex", "crossref", "arxiv"] if papers else [],
            "source_results": {"openalex": 1, "crossref": 1, "arxiv": 1} if papers else {},
            "raw_total": len(papers),
            "total": len(papers),
            "errors": {},
            "papers": papers,
        }
    if tool == "search_arxiv":
        return {"papers": [PAPERS[2]], "source_results": {"arxiv": 1}, "errors": {}}
    if tool == "business_error":
        return {
            "papers": [],
            "source_results": {"openalex": 0, "crossref": 0},
            "errors": {
                "openalex": "source timeout after 45s",
                "crossref": "unexpected HTTP 503",
                "sources": "No valid sources returned results.",
            },
        }
    if tool == "empty":
        return {"papers": [], "source_results": {}, "errors": {}, "total": 0}
    return {"papers": [], "errors": {}}


def _call_tool(message_id, params: dict, scenario: str) -> None:
    name = str(params.get("name") or "")
    arguments = params.get("arguments") or {}
    if name == "jsonrpc_error":
        _error(message_id, -32602, "Invalid params", {"reason": "bad tool implementation"})
        return
    if name == "explode":
        _result(message_id, {
            "content": [{"type": "text", "text": "tool exploded: missing required query"}],
            "isError": True,
        })
        return
    if name not in {"search_papers", "search_arxiv", "business_error", "empty"}:
        _result(message_id, {
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
            "isError": True,
        })
        return
    if name == "search_papers" and not arguments.get("query"):
        _result(message_id, {
            "content": [{"type": "text", "text": "Missing required argument: query"}],
            "isError": True,
        })
        return
    payload = _payload_for(name, arguments, scenario)
    text = json.dumps(payload, ensure_ascii=False)
    if scenario == "content_only":
        # 只有 content[0].text，没有 structuredContent：客户端必须回退解析文本
        _result(message_id, {"content": [{"type": "text", "text": text}]})
        return
    _result(message_id, {
        "content": [{"type": "text", "text": text}],
        "structuredContent": {"result": payload},
        "isError": False,
    })


def _tools_page(message_id, params: dict, scenario: str) -> None:
    if scenario == "paginated":
        cursor = str(params.get("cursor") or "")
        if not cursor:
            _result(message_id, {"tools": TOOLS[:2], "nextCursor": "page2"})
        else:
            _result(message_id, {"tools": [
                {
                    "name": "download_with_fallback",
                    "description": "Download a paper PDF",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            ]})
        return
    _result(message_id, {"tools": TOOLS})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", default="ok")
    args = parser.parse_args(argv)
    scenario = args.scenario
    pending_id = None
    sys.stderr.write(f"mock-server scenario={scenario}\n")
    sys.stderr.flush()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            sys.stderr.write(f"ignored non-json line: {line[:80]}\n")
            sys.stderr.flush()
            continue
        if "method" not in message:
            # 客户端对服务端反向请求的响应：本桩忽略
            continue
        method = message.get("method")
        message_id = message.get("id")
        if method == "notifications/initialized":
            continue
        if method == "notifications/cancelled" and scenario == "request_timeout":
            if pending_id is not None and message.get("params", {}).get("requestId") == pending_id:
                _result(pending_id, {"structuredContent": {"query": "late-response"}})
                pending_id = None
            continue
        if method == "initialize":
            params = message.get("params") or {}
            if not params.get("protocolVersion"):
                _error(message_id, -32602, "Missing protocolVersion")
                continue
            _result(message_id, {
                "protocolVersion": PROTOCOL_VERSION,
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "capabilities": {"tools": {"listChanged": False}},
            })
            continue
        if method == "tools/list":
            if scenario == "noise":
                # 通知 + 非 JSON 日志 + 未知 id 的迟到响应，客户端必须忽略
                _write({"jsonrpc": "2.0",
                        "method": "notifications/message",
                        "params": {"level": "info", "data": "loading tools"}})
                sys.stdout.write("server: warming up\n")
                sys.stdout.flush()
                _result(9999, {"tools": [{"name": "should_be_ignored"}]})
            if scenario == "crash":
                sys.stderr.write("mock-server crashing on tools/list\n")
                sys.stderr.flush()
                return 1
            _tools_page(message_id, message.get("params") or {}, scenario)
            continue
        if method == "tools/call":
            params = message.get("params") or {}
            if scenario == "noise":
                _write({"jsonrpc": "2.0",
                        "method": "notifications/message",
                        "params": {"level": "info", "data": "calling tool"}})
            if scenario == "hang":
                time.sleep(120)
                return 0
            if scenario == "request_timeout" and params.get("arguments", {}).get("query") == "slow":
                pending_id = message_id
                continue
            if pending_id is not None:
                _error(message_id, -32602, "Expected cancellation of the pending request")
                continue
            _call_tool(message_id, params, scenario)
            continue
        # 未知方法：JSON-RPC 方法不存在
        _error(message_id, -32601, f"Method not found: {method}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
