"""MCP stdio 客户端测试（全离线）。

覆盖：initialize/protocolVersion、tools/list（含分页）、tools/call 的三层错误
（JSON-RPC error / result.isError / 业务对象 errors）、structuredContent 与
content[0].text 两种返回形态、通知与未知 id 忽略、超时杀进程、进程崩溃的
transport 失败，以及项目内置服务的离线握手和分层错误返回。
"""

from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from mca_harness import app  # noqa: E402
from mca_harness.errors import ToolError  # noqa: E402
from mca_harness.tools.connectors.paper_mcp import BUNDLED_PAPER_MCP_ARGS, bundled_mcp_cwd  # noqa: E402
from mca_harness.tools.mcp_client import (  # noqa: E402
    PROTOCOL_VERSION,
    McpStdioClient,
)

MOCK_SERVER = REPO_ROOT / "fixtures" / "mcp" / "mock_server.py"
PYTHON = sys.executable

class McpStdioClientTest(unittest.TestCase):
    """mock_server.py 驱动的协议级测试。"""

    def make_client(self, scenario: str = "ok", *, timeout: float = 10.0) -> McpStdioClient:
        client = McpStdioClient(
            [PYTHON, str(MOCK_SERVER), "--scenario", scenario],
            cwd=str(REPO_ROOT / "fixtures" / "mcp"),
            timeout=timeout,
        )
        self.addCleanup(client.close)
        return client

    # -- 正常握手 --------------------------------------------------------- #
    def test_initialize_handshake_and_protocol_version(self):
        client = self.make_client()
        result = client.initialize()
        self.assertEqual(result.get("protocolVersion"), PROTOCOL_VERSION)
        self.assertEqual(result.get("serverInfo", {}).get("name"), "mock-paper-server")
        self.assertEqual(client.protocol_version, PROTOCOL_VERSION)
        self.assertTrue(client.is_running)
        # 重复 initialize 是幂等的
        self.assertEqual(client.initialize(), result)

    def test_notifications_initialized_does_not_block_protocol(self):
        # 若 notifications/initialized 处理错误，tools/list 会拿不到响应而超时。
        client = self.make_client()
        client.initialize()
        tools = client.list_tools()
        self.assertEqual([tool.name for tool in tools], ["search_papers", "search_arxiv"])
        self.assertEqual(tools[0].input_schema.get("type"), "object")
        client.close()
        self.assertFalse(client.is_running)

    def test_tools_list_follows_pagination_cursor(self):
        client = self.make_client("paginated")
        client.initialize()
        names = [tool.name for tool in client.list_tools()]
        self.assertEqual(names, ["search_papers", "search_arxiv", "download_with_fallback"])

    # -- tools/call 返回解析 ---------------------------------------------- #
    def test_call_tool_parses_structured_content(self):
        client = self.make_client()
        result = client.call_tool("search_papers", {"query": "autonomous laboratory"})
        self.assertTrue(result.ok)
        self.assertEqual(result.error_layer, "")
        self.assertIsInstance(result.payload, dict)
        self.assertEqual(result.payload["query"], "autonomous laboratory")
        self.assertEqual(len(result.payload["papers"]), 3)
        self.assertEqual(result.payload["source_results"]["openalex"], 1)

    def test_call_tool_falls_back_to_content_text(self):
        client = self.make_client("content_only")
        result = client.call_tool("search_papers", {"query": "solid electrolyte"})
        self.assertTrue(result.ok)
        self.assertEqual(len(result.payload["papers"]), 3)

    def test_call_tool_jsonrpc_error_layer(self):
        client = self.make_client()
        result = client.call_tool("jsonrpc_error", {})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "jsonrpc")
        self.assertIn("Invalid params", result.error or "")

    def test_call_tool_tool_iserror_layer(self):
        client = self.make_client()
        result = client.call_tool("explode", {})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "tool")
        self.assertIn("tool exploded", result.error or "")

    def test_call_tool_missing_argument_is_tool_error(self):
        client = self.make_client()
        result = client.call_tool("search_papers", {})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "tool")

    def test_call_tool_business_error_layer_keeps_payload(self):
        client = self.make_client()
        result = client.call_tool("business_error", {})
        self.assertTrue(result.ok)  # 调用成功；分源失败在业务层
        self.assertEqual(result.error_layer, "business")
        self.assertIn("openalex", result.error or "")
        self.assertEqual(result.payload.get("papers"), [])

    def test_call_tool_unknown_tool_is_tool_layer(self):
        client = self.make_client()
        result = client.call_tool("no_such_tool", {})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "tool")

    # -- 噪声、通知、未知 id ---------------------------------------------- #
    def test_ignores_notifications_and_unknown_response_ids(self):
        client = self.make_client("noise")
        client.initialize()
        names = [tool.name for tool in client.list_tools()]
        self.assertEqual(names, ["search_papers", "search_arxiv"])
        result = client.call_tool("search_papers", {"query": "robots"})
        self.assertTrue(result.ok)
        self.assertEqual(len(result.payload["papers"]), 3)
        self.assertTrue(any(str(n.get("method")) == "notifications/message"
                            for n in client.notifications()))

    # -- 失败路径 --------------------------------------------------------- #
    def test_timeout_kills_server_process(self):
        client = self.make_client("hang", timeout=1.0)
        client.initialize()
        started = time.monotonic()
        result = client.call_tool("search_papers", {"query": "hang"})
        elapsed = time.monotonic() - started
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "transport")
        self.assertIn("timeout", (result.error or "").lower())
        self.assertLess(elapsed, 30.0)
        self.assertFalse(client.is_running)

    def test_explicit_call_timeout_cancels_only_one_request(self):
        client = self.make_client("request_timeout")
        client.initialize()
        timed_out = client.call_tool("search_papers", {"query": "slow"}, timeout=0.2)

        self.assertFalse(timed_out.ok)
        self.assertEqual(timed_out.error_layer, "timeout")
        self.assertTrue(client.is_running)

        following = client.call_tool("search_papers", {"query": "arxiv still succeeds"})
        self.assertTrue(following.ok)
        self.assertEqual(following.payload["query"], "arxiv still succeeds")

    def test_crashed_server_is_transport_error(self):
        client = self.make_client("crash")
        client.initialize()
        with self.assertRaises(ToolError):
            client.list_tools()
        result = client.call_tool("search_papers", {"query": "x"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "transport")
        self.assertFalse(client.is_running)

    def test_unspawnable_command_is_transport_error(self):
        client = McpStdioClient(["mca-no-such-command-xyz"], timeout=2.0)
        self.addCleanup(client.close)
        with self.assertRaises(ToolError):
            client.start()
        result = client.call_tool("search_papers", {"query": "x"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error_layer, "transport")

    def test_close_is_idempotent(self):
        client = self.make_client()
        client.initialize()
        client.close()
        client.close()
        self.assertFalse(client.is_running)


class BundledPaperSearchMcpTest(unittest.TestCase):
    def test_project_default_exposes_stdio_tools_without_external_installation(self):
        with patch.dict(os.environ, {"MCA_PAPER_MCP_COMMAND": "", "MCA_SKIP_DOTENV": "1", "PYTHONPATH": ""}):
            probe = app.mcp_probe(timeout=10)
            self.assertEqual(probe["command"], [PYTHON, *BUNDLED_PAPER_MCP_ARGS])
            self.assertEqual(probe["backend"], "bundled")
            self.assertEqual(probe["server"]["name"], "mca-paper-search")
            self.assertEqual(probe["protocol_version"], PROTOCOL_VERSION)
            self.assertCountEqual(probe["tools"], ["search_papers", "search_openalex", "search_crossref",
                                                   "search_google_scholar", "search_arxiv"])
            cmd = probe["command"]
            with McpStdioClient(cmd, cwd=bundled_mcp_cwd(cmd), timeout=10) as client:
                unknown = client.call_tool("search_papers", {"query": "材料", "sources": "unknown"})
                self.assertTrue(unknown.ok)
                self.assertEqual(unknown.error_layer, "business")
                self.assertEqual(unknown.payload["total"], 0)
                self.assertIn("unknown", unknown.payload["errors"])
                invalid = client.call_tool("search_arxiv", {"max_results": 1})
                self.assertFalse(invalid.ok)
                self.assertEqual(invalid.error_layer, "tool")

    def test_explicit_external_command_remains_an_override(self):
        with patch.dict(os.environ, {"MCA_PAPER_MCP_COMMAND": '["custom-python", "-m", "custom.mcp"]'}):
            command = app.default_paper_mcp_command()
        self.assertEqual(command, ["custom-python", "-m", "custom.mcp"])
        self.assertIsNone(bundled_mcp_cwd(command))


if __name__ == "__main__":
    unittest.main(verbosity=2)
