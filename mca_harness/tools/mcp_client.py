"""MCP stdio JSON-RPC 客户端。

契约见 ``docs/CONTRACTS.md`` §4.4 与架构评审 §6.2。实现要点：

* 以命令数组启动子进程，逐行 JSON-RPC 交换；``initialize``
  （``protocolVersion=2025-11-25``，``clientInfo.name=mca-harness``）→
  ``notifications/initialized`` → ``tools/list`` / ``tools/call``。
* 忽略通知、未知 id 与非法 JSON 行；对服务端反向请求回 -32601（避免服务端挂起）。
* 三层错误分层：JSON-RPC ``error``（``jsonrpc``）、``result.isError``（``tool``）、
  业务对象内 ``errors``（``business``），外加 ``transport``。
* 超时用 reader 线程 + ``queue`` 实现，必须能终止/杀死子进程（Windows 无 select）。
* ``call_tool`` 永不抛未处理异常；``initialize`` / ``list_tools`` 失败抛 ``ToolError``。
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..errors import ToolError

PROTOCOL_VERSION = "2025-11-25"
CLIENT_NAME = "mca-harness"
CLIENT_VERSION = "1.0.0"

_ERROR_LAYERS = frozenset({"jsonrpc", "tool", "business", "transport", "timeout", ""})


# --------------------------------------------------------------------------- #
# public records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class McpToolInfo:
    name: str
    description: str = ""
    input_schema: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": dict(self.input_schema or {}),
        }


@dataclass
class McpCallResult:
    ok: bool
    payload: dict | None = None
    error: str | None = None
    #: "jsonrpc" | "tool" | "business" | "transport" | "timeout" | ""
    error_layer: str = ""

    def __post_init__(self) -> None:
        if self.error_layer not in _ERROR_LAYERS:
            self.error_layer = str(self.error_layer)

    def to_dict(self) -> dict:
        return {
            "ok": bool(self.ok),
            "payload": self.payload,
            "error": self.error,
            "error_layer": self.error_layer,
        }


# --------------------------------------------------------------------------- #
# transport error helpers
# --------------------------------------------------------------------------- #
class McpTransportError(ToolError):
    """MCP 传输/进程层失败（进程退出、超时、管道破裂）。"""

    code = "E_MCP_TRANSPORT"


class McpRequestTimeout(ToolError):
    """A single tool request reached its deadline; the session stays open."""


_EOF = object()


def _as_mapping(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


# --------------------------------------------------------------------------- #
# client
# --------------------------------------------------------------------------- #
class McpStdioClient:
    """最小可用的 MCP stdio 客户端（同步、单请求串行）。"""

    def __init__(self, command: list[str], *, env: dict | None = None,
                 cwd: str | None = None, timeout: float = 30.0) -> None:
        if not command or not all(isinstance(part, str) for part in command):
            raise ToolError("MCP command must be a non-empty list of strings")
        self.command: list[str] = list(command)
        self.env = dict(env or {})
        self.cwd = cwd
        self.timeout = float(timeout)

        self._proc: subprocess.Popen | None = None
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._stderr_lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._stdout_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._stderr_lines: list[str] = []
        self._next_id = 1
        self._started = False
        self._closed = False
        self._broken = False
        self._broken_reason = ""
        self._initialized = False
        self._initialize_result: dict = {}
        self._server_info: dict = {}
        self._protocol_version = ""
        self._tool_cache: list[McpToolInfo] | None = None
        self._notifications: list[dict] = []

    # -- lifecycle -------------------------------------------------------- #
    def __enter__(self) -> "McpStdioClient":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def start(self) -> None:
        with self._lock:
            if self._closed:
                raise ToolError("MCP client is closed")
            if self._started:
                return
            env = dict(os.environ)
            for key, value in self.env.items():
                if value is None:
                    env.pop(str(key), None)
                else:
                    env[str(key)] = str(value)
            try:
                self._proc = subprocess.Popen(  # noqa: S603 - explicit command list
                    self.command,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    cwd=self.cwd,
                    env=env,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                )
            except (OSError, ValueError) as exc:
                self._broken = True
                self._broken_reason = f"cannot start MCP server {self.command[0]!r}: {exc}"
                raise McpTransportError(self._broken_reason) from exc
            self._stdout_thread = threading.Thread(
                target=self._read_stdout, name="mcp-stdout", daemon=True
            )
            self._stderr_thread = threading.Thread(
                target=self._read_stderr, name="mcp-stderr", daemon=True
            )
            self._stdout_thread.start()
            self._stderr_thread.start()
            self._started = True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._kill_process()
            self._started = False

    @property
    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def stderr_tail(self, limit: int = 8) -> str:
        with self._stderr_lock:
            return "\n".join(self._stderr_lines[-max(1, int(limit)):])

    # -- public API ------------------------------------------------------- #
    def initialize(self, protocol_version: str = PROTOCOL_VERSION) -> dict:
        """握手：initialize + notifications/initialized。返回 initialize 的 result。"""
        with self._lock:
            if self._initialized:
                return dict(self._initialize_result)
            self._ensure_started()
            params = {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": CLIENT_NAME, "version": CLIENT_VERSION},
            }
            response = self._request("initialize", params)
            result = self._result_of(response, "initialize")
            if not isinstance(result, Mapping):
                self._transport_fail("initialize returned a non-object result")
                raise McpTransportError("initialize returned a non-object result")
            self._initialize_result = dict(result)
            self._server_info = _as_mapping(self._initialize_result.get("serverInfo"))
            self._protocol_version = str(
                self._initialize_result.get("protocolVersion") or protocol_version
            )
            self._send_notification("notifications/initialized")
            self._initialized = True
            return dict(self._initialize_result)

    def list_tools(self) -> list[McpToolInfo]:
        """读取 ``tools/list``（跟随 ``nextCursor`` 分页）。"""
        with self._lock:
            self._ensure_ready()
            tools: list[McpToolInfo] = []
            cursor = ""
            seen_cursors: set[str] = set()
            for _page in range(50):
                params = {"cursor": cursor} if cursor else {}
                response = self._request("tools/list", params)
                result = self._result_of(response, "tools/list")
                if not isinstance(result, Mapping):
                    raise McpTransportError("tools/list returned a non-object result")
                for entry in result.get("tools", []) or []:
                    if not isinstance(entry, Mapping) or not entry.get("name"):
                        continue
                    tools.append(McpToolInfo(
                        name=str(entry.get("name")),
                        description=str(entry.get("description") or ""),
                        input_schema=_as_mapping(entry.get("inputSchema")),
                    ))
                next_cursor = result.get("nextCursor")
                if not next_cursor or not isinstance(next_cursor, str):
                    break
                if next_cursor in seen_cursors:
                    break
                seen_cursors.add(next_cursor)
                cursor = next_cursor
            self._tool_cache = list(tools)
            return list(tools)

    def call_tool(self, name: str, arguments: dict, *, timeout: float | None = None) -> McpCallResult:
        """调用 ``tools/call``；三层错误都体现在返回值里，不抛未处理异常。"""
        if not isinstance(arguments, dict):
            return McpCallResult(ok=False, error="arguments must be an object",
                                 error_layer="tool")
        if not name:
            return McpCallResult(ok=False, error="tool name required", error_layer="tool")
        try:
            with self._lock:
                self._ensure_ready()
                response = self._request("tools/call", {"name": name, "arguments": arguments},
                                         timeout=timeout, cancel_on_timeout=timeout is not None)
        except McpRequestTimeout as exc:
            return McpCallResult(ok=False, error=str(exc), error_layer="timeout")
        except ToolError as exc:
            return McpCallResult(ok=False, error=str(exc), error_layer="transport")
        except Exception as exc:  # pragma: no cover - defensive: never leak
            return McpCallResult(ok=False, error=f"unexpected MCP failure: {exc}",
                                 error_layer="transport")
        return self._parse_call_response(response)

    # -- introspection ---------------------------------------------------- #
    @property
    def protocol_version(self) -> str:
        return self._protocol_version

    @property
    def server_info(self) -> dict:
        return dict(self._server_info)

    @property
    def last_error(self) -> str:
        return self._broken_reason

    def notifications(self) -> list[dict]:
        with self._lock:
            return list(self._notifications)

    def tools_cached(self) -> list[McpToolInfo]:
        with self._lock:
            return list(self._tool_cache or [])

    # -- internal: readiness --------------------------------------------- #
    def _ensure_started(self) -> None:
        if self._closed:
            raise McpTransportError("MCP client is closed")
        if self._proc is not None and self._proc.poll() is not None:
            self._broken = True
            self._broken_reason = (
                "MCP server exited with code "
                f"{self._proc.returncode}: {self.stderr_tail()}"
            )
            raise McpTransportError(self._broken_reason)
        if not self._started:
            self.start()

    def _ensure_ready(self) -> None:
        if self._broken:
            raise McpTransportError(self._broken_reason or "MCP transport is broken")
        self._ensure_started()
        if not self._initialized:
            self.initialize()

    # -- internal: IO ----------------------------------------------------- #
    def _read_stdout(self) -> None:
        proc = self._proc
        if proc is None or proc.stdout is None:  # pragma: no cover - defensive
            self._queue.put(_EOF)
            return
        try:
            for line in proc.stdout:
                text = line.strip()
                if not text:
                    continue
                try:
                    message = json.loads(text)
                except ValueError:
                    # 非 JSON 噪声（服务端日志）不终止会话，忽略即可
                    with self._stderr_lock:
                        self._stderr_lines.append(f"[stdout-noise] {text[:200]}")
                    continue
                self._queue.put(message)
        except (OSError, ValueError):
            pass
        finally:
            self._queue.put(_EOF)

    def _read_stderr(self) -> None:
        proc = self._proc
        if proc is None or proc.stderr is None:  # pragma: no cover - defensive
            return
        try:
            for line in proc.stderr:
                text = line.rstrip("\n")
                if not text:
                    continue
                with self._stderr_lock:
                    self._stderr_lines.append(text)
                    if len(self._stderr_lines) > 200:
                        del self._stderr_lines[:-200]
        except (OSError, ValueError):
            pass

    def _write(self, message: Mapping[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            self._transport_fail("MCP server process is not running")
            raise McpTransportError(self._broken_reason)
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":"))
        try:
            with self._write_lock:
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
        except (OSError, ValueError) as exc:
            self._transport_fail(f"cannot write to MCP server: {exc}")
            raise McpTransportError(self._broken_reason) from exc

    def _send_notification(self, method: str, params: Mapping[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        self._write(message)

    def _respond(self, request_id: Any, result: Any = None, *,
                 error: Mapping[str, Any] | None = None) -> None:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
        if error is not None:
            message["error"] = dict(error)
        else:
            message["result"] = result if result is not None else {}
        try:
            self._write(message)
        except ToolError:  # pragma: no cover - response of last resort
            pass

    def _request(self, method: str, params: Mapping[str, Any] | None = None,
                 *, timeout: float | None = None, cancel_on_timeout: bool = False) -> dict:
        """发送带 id 的请求并等待对应响应。传输失败时杀进程并抛 McpTransportError。"""
        if self._broken:
            raise McpTransportError(self._broken_reason or "MCP transport is broken")
        self._ensure_started()
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        payload["params"] = dict(params or {})
        self._write(payload)
        effective_timeout = self.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + effective_timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reason = f"MCP timeout after {effective_timeout:g}s waiting for {method!r}"
                if cancel_on_timeout:
                    self._send_notification("notifications/cancelled", {
                        "requestId": request_id, "reason": reason,
                    })
                    raise McpRequestTimeout(reason)
                self._transport_fail(reason)
                raise McpTransportError(self._broken_reason)
            try:
                message = self._queue.get(timeout=min(max(remaining, 0.01), 0.25))
            except queue.Empty:
                if self._proc is not None and self._proc.poll() is not None:
                    self._transport_fail(
                        "MCP server exited with code "
                        f"{self._proc.returncode}: {self.stderr_tail()}")
                    raise McpTransportError(self._broken_reason)
                continue
            if message is _EOF:
                self._transport_fail(
                    "MCP server closed stdout unexpectedly: " + self.stderr_tail())
                raise McpTransportError(self._broken_reason)
            if not isinstance(message, Mapping):
                continue
            if "method" in message and "id" in message:
                # 服务端反向请求：本客户端不实现，返回 -32601
                self._respond(message.get("id"), error={
                    "code": -32601, "message": f"Method not found: {message.get('method')}"})
                continue
            if message.get("id") != request_id:
                # 通知（无 id/未知方法）或未知 id 的迟到响应：忽略
                if "method" in message and message.get("id") is None:
                    with self._lock:
                        self._notifications.append(dict(message))
                continue
            return dict(message)

    def _result_of(self, response: Mapping[str, Any], method: str) -> Any:
        error = response.get("error")
        if error:
            detail = error if isinstance(error, Mapping) else {"message": str(error)}
            raise ToolError(
                f"{method} failed (JSON-RPC): {self._format_error(detail)}",
                detail={"layer": "jsonrpc", "method": method},
            )
        return response.get("result")

    def _transport_fail(self, reason: str) -> None:
        with self._lock:
            self._broken = True
            self._broken_reason = str(reason)
        self._kill_process()

    def _kill_process(self) -> None:
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except Exception:  # pragma: no cover - defensive
                    pass
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:  # pragma: no cover
                        pass
        except (OSError, ValueError):  # pragma: no cover - defensive
            pass
        # 关闭管道，避免 Windows 上残留句柄（临时目录删除/文件锁）。
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:  # pragma: no cover - defensive
                pass

    # -- internal: response parsing --------------------------------------- #
    def _parse_call_response(self, response: Mapping[str, Any]) -> McpCallResult:
        error = response.get("error")
        if error:
            detail = error if isinstance(error, Mapping) else {"message": str(error)}
            return McpCallResult(
                ok=False,
                error=f"JSON-RPC error: {self._format_error(detail)}",
                error_layer="jsonrpc",
            )
        result = response.get("result")
        if not isinstance(result, Mapping):
            return McpCallResult(
                ok=False,
                error="tools/call result is not an object",
                error_layer="jsonrpc",
            )
        if result.get("isError") is True:
            return McpCallResult(
                ok=False,
                payload={"result": dict(result)},
                error=self._tool_error_text(result),
                error_layer="tool",
            )
        payload = self._extract_payload(result)
        business_error = self._business_errors(payload)
        if business_error:
            return McpCallResult(ok=True, payload=payload, error=business_error,
                                 error_layer="business")
        return McpCallResult(ok=True, payload=payload, error=None, error_layer="")

    @staticmethod
    def _extract_payload(result: Mapping[str, Any]) -> dict:
        structured = result.get("structuredContent")
        payload: Any = None
        if isinstance(structured, Mapping):
            payload = structured.get("result", structured)
        elif structured is not None:
            payload = structured
        if payload is None:
            content = result.get("content")
            if isinstance(content, Sequence) and content and isinstance(content[0], Mapping):
                text = content[0].get("text")
                if isinstance(text, str) and text.strip():
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, Mapping):
                        payload = dict(parsed)
                    elif isinstance(parsed, list):
                        payload = {"items": parsed}
                    elif parsed is not None:
                        payload = {"value": parsed}
                    else:
                        payload = {"text": text}
        if isinstance(payload, Mapping):
            return dict(payload)
        if isinstance(payload, list):
            return {"items": payload}
        if payload is None:
            return {"raw": dict(result)}
        return {"value": payload}

    @staticmethod
    def _business_errors(payload: Any) -> str:
        if not isinstance(payload, Mapping):
            return ""
        errors = payload.get("errors")
        if not errors:
            return ""
        if isinstance(errors, Mapping):
            parts = [f"{key}: {value}" for key, value in errors.items()]
        elif isinstance(errors, Sequence) and not isinstance(errors, (str, bytes)):
            parts = [str(value) for value in errors]
        else:
            parts = [str(errors)]
        return "; ".join(part for part in parts if part)

    @staticmethod
    def _tool_error_text(result: Mapping[str, Any]) -> str:
        content = result.get("content")
        if isinstance(content, Sequence):
            for entry in content:
                if isinstance(entry, Mapping) and entry.get("text"):
                    return str(entry.get("text"))
        structured = result.get("structuredContent")
        if structured is not None:
            try:
                return json.dumps(structured, ensure_ascii=False)[:1000]
            except (TypeError, ValueError):  # pragma: no cover - defensive
                pass
        return "MCP tool reported isError=true"

    @staticmethod
    def _format_error(error: Mapping[str, Any]) -> str:
        code = error.get("code", "")
        message = error.get("message", "")
        data = error.get("data")
        text = f"code={code} message={message}"
        if data not in (None, "", {}, []):
            try:
                text += f" data={json.dumps(data, ensure_ascii=False)[:500]}"
            except (TypeError, ValueError):  # pragma: no cover - defensive
                text += f" data={data}"
        return text


__all__ = [
    "CLIENT_NAME",
    "CLIENT_VERSION",
    "McpCallResult",
    "McpStdioClient",
    "McpToolInfo",
    "McpTransportError",
    "PROTOCOL_VERSION",
]
