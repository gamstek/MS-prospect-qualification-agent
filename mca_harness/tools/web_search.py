"""Controlled web-search adapters for Chinese official/announcement discovery.

Search results are *discovery candidates only*: they never become evidence
until the original page/attachment is fetched by ``read_document`` and verified.
This module deliberately does not know about the 26-card schema; it provides a
small provider-neutral API that the registry/CLI can call.

Bocha provides the application's public web discovery. The probe can also
test Zhipu with an explicitly configured search credential.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from ..runtime.scheduling import request_scope
from .connectors.base import HttpRequest, HttpResponse, TransportError, urllib_transport

BOCHA_ENDPOINT = "https://api.bocha.cn/v1/web-search"
ZHIPU_API_BASE = "https://open.bigmodel.cn/api/paas/v4"
SEARCH_ACCESS_STOPS = frozenset({
    "SEARCH_ADMISSION_DENIED", "SEARCH_AUTH_REQUIRED", "SEARCH_QUOTA_EXHAUSTED",
})


class SearchError(RuntimeError):
    """Base typed search failure; never silently converted to an empty result."""

    def __init__(self, message: str, *, status: int | None = None,
                 provider: str = "", body: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.provider = provider
        self.body = body


class SearchAuthError(SearchError):
    pass


class SearchQuotaExhaustedError(SearchError):
    pass


class SearchRateLimitError(SearchError):
    pass


class SearchUnavailableError(SearchError):
    pass


def search_access_reason(error: SearchAuthError | SearchQuotaExhaustedError) -> str:
    """Keep a provider response distinct from a caller-side admission limit."""
    if isinstance(error, SearchQuotaExhaustedError):
        return "SEARCH_QUOTA_EXHAUSTED" if error.status is not None else "SEARCH_ADMISSION_DENIED"
    return "SEARCH_AUTH_REQUIRED"


@dataclass
class SearchHit:
    title: str
    url: str
    snippet: str = ""
    published_at: str = ""
    site: str = ""
    provider: str = ""
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "published_at": self.published_at,
            "site": self.site,
            "provider": self.provider,
        }


class WebSearchProvider:
    name = "base"
    endpoint = ""
    api_key_env = ""

    def __init__(self, *, api_key: str | None = None, timeout: float = 20.0,
                 transport: Callable[[HttpRequest], HttpResponse] | None = None,
                 endpoint: str | None = None) -> None:
        self.api_key = (api_key if api_key is not None
                        else os.environ.get(self.api_key_env, "")).strip()
        self.timeout = float(timeout)
        self.transport = transport or urllib_transport
        self.endpoint = (endpoint or self.endpoint).rstrip("?")

    def _require_key(self) -> str:
        if not self.api_key:
            raise SearchAuthError(
                f"{self.name} API key is not configured ({self.api_key_env})",
                provider=self.name)
        return self.api_key

    def _access_error(self, response: HttpResponse) -> SearchError:
        return SearchAuthError(
            f"{self.name} HTTP {response.status}: check API key/permission",
            status=response.status, provider=self.name)

    def _post_json(self, payload: Mapping[str, Any]) -> HttpResponse:
        if scope := request_scope.get():
            _, refused = scope.store.external_request_activity(scope.run_id, scope.opportunity_id)
            if self.name in refused:
                raise SearchAuthError("本机会已收到该搜索服务的 HTTP 401 或 403 响应",
                                      provider=self.name)
        headers = {
            "Authorization": f"Bearer {self._require_key()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "mca-harness/1.0",
        }
        body = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8")
        try:
            response = self.transport(HttpRequest(
                url=self.endpoint, method="POST", headers=headers,
                body=body, timeout=self.timeout, redirect_allowed=lambda _url: False,
                search_provider=self.name))
        except Exception as exc:
            raise SearchUnavailableError(f"{self.name} request failed: {exc}",
                                         provider=self.name) from exc
        if response.status in (401, 403):
            raise self._access_error(response)
        if response.status == 429:
            raise SearchRateLimitError(f"{self.name} rate limit (HTTP 429)",
                                       status=429, provider=self.name)
        if response.status < 200 or response.status >= 300:
            raise SearchUnavailableError(
                f"{self.name} HTTP {response.status}", status=response.status,
                provider=self.name)
        return response

    def search(self, query: str, *, count: int = 10,
               freshness: str = "noLimit", domain: str = "") -> list[SearchHit]:
        raise NotImplementedError


class BochaSearchProvider(WebSearchProvider):
    name = "bocha"
    endpoint = BOCHA_ENDPOINT
    api_key_env = "BOCHA_API_KEY"

    def _access_error(self, response: HttpResponse) -> SearchError:
        if response.status == 403 and len(response.body) <= 4096:
            try:
                data = response.json()
            except TransportError:
                data = None
            if (isinstance(data, Mapping) and
                    str(data.get("message", "")).strip().rstrip(".").casefold()
                    == "you do not have enough money or package quota"):
                return SearchQuotaExhaustedError(
                    "bocha HTTP 403: 账户余额或套餐额度不足",
                    status=response.status, provider=self.name)
        return super()._access_error(response)

    def search(self, query: str, *, count: int = 10,
               freshness: str = "noLimit", domain: str = "") -> list[SearchHit]:
        count = max(1, min(int(count), 50))
        if domain:
            query = f"{query} site:{domain}"
        payload = {"query": str(query), "summary": True,
                   "freshness": freshness or "noLimit", "count": count}
        response = self._post_json(payload)
        try:
            data = response.json()
        except Exception as exc:
            raise SearchUnavailableError(f"{self.name} response is not JSON",
                                         provider=self.name) from exc
        pages = (((data or {}).get("data") or {}).get("webPages") or {}).get("value") \
            if isinstance(data, Mapping) else None
        if not isinstance(pages, list):
            raise SearchUnavailableError(
                f"{self.name} response missing data.webPages.value",
                provider=self.name)
        hits: list[SearchHit] = []
        for item in pages:
            if not isinstance(item, Mapping):
                continue
            url = str(item.get("url") or "")
            if not url:
                continue
            hits.append(SearchHit(
                title=str(item.get("name") or ""),
                url=url,
                snippet=str(item.get("summary") or item.get("snippet") or ""),
                published_at=str(item.get("datePublished") or ""),
                site=str(item.get("siteName") or ""),
                provider=self.name,
                raw=dict(item),
            ))
        return hits

class ZhipuSearchProvider(WebSearchProvider):
    name = "zhipu"
    endpoint = f"{ZHIPU_API_BASE}/web_search"
    api_key_env = "MCA_GLM_WEB_API_KEY"

    def __init__(self, *, api_key: str | None = None, **kwargs: Any) -> None:
        super().__init__(api_key=api_key, **kwargs)
        if self.endpoint != type(self).endpoint:
            raise ValueError("智谱搜索凭据仅用于官方网页搜索端点")

    def search(self, query: str, *, count: int = 10,
               freshness: str = "noLimit", domain: str = "") -> list[SearchHit]:
        payload = {
            "search_query": " ".join(str(query).split())[:70],
            "search_engine": "search_std",
            "search_intent": False,
            "count": max(1, min(int(count), 50)),
        }
        if domain:
            payload["search_domain_filter"] = domain
        if freshness in {"oneDay", "oneWeek", "oneMonth", "oneYear"}:
            payload["search_recency_filter"] = freshness
        response = self._post_json(payload)
        try:
            data = response.json()
        except (ValueError, TransportError) as exc:
            raise SearchUnavailableError(f"{self.name} response is not JSON",
                                         provider=self.name) from exc
        pages = data.get("search_result") if isinstance(data, Mapping) else None
        if not isinstance(pages, list):
            raise SearchUnavailableError(
                f"{self.name} response missing search_result", provider=self.name)
        hits = []
        for item in pages:
            if not isinstance(item, Mapping) or not item.get("link"):
                continue
            hits.append(SearchHit(
                title=str(item.get("title") or ""), url=str(item["link"]),
                snippet=str(item.get("content") or ""),
                published_at=str(item.get("publish_date") or ""),
                site=str(item.get("media") or ""), provider=self.name,
            ))
        return hits


def is_public_result(url: str, domain: str = "") -> bool:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    if parts.scheme not in {"https", "http"} or not host or parts.username is not None:
        return False
    return not domain or host == domain or host.endswith(f".{domain}")


def provider_names() -> tuple[str, ...]:
    return ("auto", "bocha", "zhipu")


def make_provider(name: str, **kwargs: Any) -> WebSearchProvider:
    normalized = str(name or "").strip().lower()
    if normalized in {"auto", "bocha"}:
        return BochaSearchProvider(**kwargs)
    if normalized == "zhipu":
        return ZhipuSearchProvider(**kwargs)
    raise ValueError(f"未知搜索服务: {name!r}（支持 {', '.join(provider_names())}）")


__all__ = [
    "BOCHA_ENDPOINT", "BochaSearchProvider", "SearchAuthError",
    "SearchError", "SearchHit", "SearchQuotaExhaustedError", "SearchRateLimitError",
    "SearchUnavailableError",
    "WebSearchProvider", "ZhipuSearchProvider", "make_provider", "provider_names",
]
