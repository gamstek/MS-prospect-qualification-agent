"""Small stdlib-only async HTTP/1.1 client for model/HTTP IO.

Why not just ``urllib``?  A synchronous URL call hides cancellation and can hold
the runner thread indefinitely.  This client uses asyncio streams so callers can
enforce a timeout and the host can cancel the underlying task.

Scope is intentionally narrow: HTTPS/HTTP, Content-Length/chunked/EOF bodies,
optional body chunk callback, bounded response size.  Proxy
support, HTTP/2, compression and redirect following are not implemented; callers
must not assume them (the capability snapshot says so).
"""

from __future__ import annotations

import asyncio
import json
import ssl
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from ..runtime.async_runtime import CancellationToken

MAX_HEADER_BYTES = 64 * 1024
MAX_BODY_BYTES = 8 * 1024 * 1024


class AsyncHttpError(RuntimeError):
    def __init__(self, message: str, *, url: str = "", status: int | None = None,
                 body: bytes = b"", headers: Mapping[str, str] | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status = status
        self.body = body
        self.headers = headers or {}


@dataclass
class AsyncHttpResponse:
    status: int
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    url: str = ""

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


class AsyncHttpClient:
    def __init__(self, *, user_agent: str = "mca-harness/1.0",
                 max_body_bytes: int = MAX_BODY_BYTES) -> None:
        self.user_agent = user_agent
        self.max_body_bytes = max(1, int(max_body_bytes))

    async def request(
        self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
        body: bytes | None = None, timeout: float = 30.0,
        token: CancellationToken | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> AsyncHttpResponse:
        if token is not None:
            token.check()
        try:
            return await asyncio.wait_for(
                self._request(method, url, headers=headers, body=body,
                              token=token, on_chunk=on_chunk),
                timeout=max(0.1, float(timeout)),
            )
        except asyncio.TimeoutError as exc:
            raise TimeoutError(f"HTTP 请求超时: {url}") from exc

    async def _request(
        self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
        body: bytes | None = None, token: CancellationToken | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> AsyncHttpResponse:
        parsed = urlsplit(str(url))
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise AsyncHttpError(f"不支持的 URL: {url!r}", url=str(url))
        host = parsed.hostname
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        ssl_context = ssl.create_default_context() if parsed.scheme == "https" else None
        if ssl_context is not None:
            ssl_context.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)
            ssl_context.options |= getattr(ssl, "OP_IGNORE_UNEXPECTED_EOF", 0x80)
        reader, writer = await asyncio.open_connection(
            host, port, ssl=ssl_context, server_hostname=host if ssl_context else None,
            ssl_handshake_timeout=12.0 if ssl_context else None)
        try:
            request_headers: dict[str, str] = {
                "Host": host if port in (80, 443) else f"{host}:{port}",
                "User-Agent": self.user_agent,
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
            if body is not None:
                request_headers["Content-Type"] = "application/json"
                request_headers["Content-Length"] = str(len(body))
            for key, value in (headers or {}).items():
                if key.lower() not in {"host", "content-length", "connection"}:
                    request_headers[str(key)] = str(value)
            request = (
                f"{method.upper()} {path} HTTP/1.1\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in request_headers.items())
                + "\r\n"
            ).encode("latin-1", errors="replace")
            if body is not None:
                request += body
            if token is not None:
                token.check()
            writer.write(request)
            await writer.drain()
            if token is not None:
                token.check()

            status_line = await reader.readline()
            if not status_line:
                raise AsyncHttpError("服务器未返回 HTTP 状态行", url=url)
            try:
                parts = status_line.decode("latin-1").split(" ", 2)
                status = int(parts[1])
            except (IndexError, ValueError) as exc:
                raise AsyncHttpError(f"无法解析 HTTP 状态行: {status_line!r}",
                                     url=url) from exc
            response_headers: dict[str, str] = {}
            header_bytes = 0
            while True:
                line = await reader.readline()
                header_bytes += len(line)
                if header_bytes > MAX_HEADER_BYTES:
                    raise AsyncHttpError("HTTP 响应头过大", url=url, status=status)
                if line in (b"\r\n", b"\n", b""):
                    break
                if b":" not in line:
                    continue
                key, value = line.split(b":", 1)
                response_headers[key.decode("latin-1").strip().lower()] = \
                    value.decode("latin-1").strip()

            chunks: list[bytes] = []
            total = 0

            def _emit(chunk: bytes) -> None:
                nonlocal total
                total += len(chunk)
                if total > self.max_body_bytes:
                    raise AsyncHttpError(
                        f"HTTP 响应超过上限 {self.max_body_bytes} 字节",
                        url=url, status=status)
                chunks.append(chunk)
                if token is not None:
                    token.check()
                if on_chunk is not None and 200 <= status < 300:
                    on_chunk(chunk)

            if method.upper() == "HEAD" or status in (204, 304):
                pass
            elif "chunked" in response_headers.get("transfer-encoding", "").lower():
                while True:
                    size_line = await reader.readline()
                    if not size_line:
                        break
                    try:
                        size = int(size_line.strip().split(b";")[0], 16)
                    except ValueError as exc:
                        raise AsyncHttpError("无法解析 chunk 长度", url=url,
                                             status=status) from exc
                    if size == 0:
                        while True:
                            trailer = await reader.readline()
                            if trailer in (b"\r\n", b"\n", b""):
                                break
                        break
                    if size < 0 or total + size > self.max_body_bytes:
                        raise AsyncHttpError("非法或过大的 HTTP chunk", url=url, status=status)
                    chunk = await reader.readexactly(size)
                    _emit(chunk)
                    await reader.readexactly(2)  # trailing CRLF
            elif response_headers.get("content-length"):
                try:
                    wanted = int(response_headers["content-length"])
                except ValueError as exc:
                    raise AsyncHttpError("非法 Content-Length", url=url,
                                         status=status) from exc
                if wanted < 0 or wanted > self.max_body_bytes:
                    raise AsyncHttpError(
                        f"HTTP 响应长度 {wanted} 超过上限", url=url, status=status)
                remaining = wanted
                while remaining > 0:
                    chunk = await reader.read(min(64 * 1024, remaining))
                    if not chunk:
                        raise AsyncHttpError("HTTP 响应提前结束", url=url, status=status)
                    _emit(chunk)
                    remaining -= len(chunk)
            else:
                while True:
                    chunk = await reader.read(64 * 1024)
                    if not chunk:
                        break
                    _emit(chunk)
            return AsyncHttpResponse(status=status, headers=response_headers,
                                     body=b"".join(chunks), url=url)
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def post_json(
        self, url: str, payload: Mapping[str, Any], *, headers: Mapping[str, str] | None = None,
        timeout: float = 30.0, token: CancellationToken | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> AsyncHttpResponse:
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        response = await self.request("POST", url, headers=headers, body=body,
                                      timeout=timeout, token=token,
                                      on_chunk=on_chunk)
        if response.status < 200 or response.status >= 300:
            raise AsyncHttpError(
                f"HTTP {response.status} from {url}",
                url=url, status=response.status, body=response.body, headers=response.headers)
        return response

    async def get(
        self, url: str, *, headers: Mapping[str, str] | None = None,
        timeout: float = 30.0, token: CancellationToken | None = None,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> AsyncHttpResponse:
        response = await self.request("GET", url, headers=headers, timeout=timeout,
                                      token=token, on_chunk=on_chunk)
        if response.status < 200 or response.status >= 300:
            raise AsyncHttpError(f"HTTP {response.status} from {url}",
                                 url=url, status=response.status, body=response.body)
        return response


__all__ = ["AsyncHttpClient", "AsyncHttpError", "AsyncHttpResponse"]
