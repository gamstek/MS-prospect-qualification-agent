"""Discover official campus pages and follow their public, same-campus links."""

from __future__ import annotations

import re
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.error import URLError
from urllib.parse import urldefrag, urljoin, urlsplit

from ... import util
from ...config import Policy
from ...domain import ObsStatus
from ..reader import decode_body, extract_document_text, looks_like_challenge
from ..web_search import (
    SearchAuthError, SearchError, SearchQuotaExhaustedError, is_public_result, search_access_reason,
)
from .base import (
    HttpRequest, HttpResponse, TransportError, classify_http_status, html_headers, make_result,
    source_status,
)


_ACADEMIC_SUFFIXES = (".edu.cn", ".ac.cn", ".cas.cn", ".ac.uk", ".edu.hk", ".edu.tw", ".edu.au", ".edu")
_CAMPUS_LABEL = re.compile(r"^([^，、。；：:]{2,40}?(?:大学|科学院|研究院|研究所))(?:[\s·-]*.+)$")
_SITE_SUFFIX = re.compile(r".{0,30}(?:网站|官网|新闻网|新闻中心|主页|学院|系|科研处|科技处|科研院|中心|实验室|"
                          r"共享(?:服务|管理)?平台|管理平台|设备平台|管理系统|师资队伍)$")
_COPYRIGHT = re.compile(r"^\s*(?:版权所有|主办单位|网站名称)\s*[:：]?\s*")
_ICP_SUFFIX = re.compile(r"\s+(?:[\u3400-\u9fff]{1,3}\s*)?ICP\s*(?:备|证)\s*\d[\d-]*号.*$", re.I)
TLS_CERTIFICATE_UNVERIFIED = "TLS_CERTIFICATE_UNVERIFIED"


def campus_root(url: str, policy=None) -> str:
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (parts.scheme != "https" or parts.port not in (None, 443) or parts.username or parts.password
                or not is_public_result(url) or (policy is not None and not policy.domain_allowed(url))):
            return ""
    except ValueError:
        return ""
    for suffix in _ACADEMIC_SUFFIXES:
        if host.endswith(suffix):
            return host[:-len(suffix)].rsplit(".", 1)[-1] + suffix
    return ""


def certificate_verification_failed(error: BaseException) -> bool:
    """Recognize a certificate error wrapped by the configured HTTP transport."""
    current: BaseException | None = error
    while current is not None:
        reason = current.reason if isinstance(current, URLError) else current
        if isinstance(reason, ssl.SSLCertVerificationError):
            return True
        current = current.__cause__
    return False


def campus_https_alias(url: str, policy: Policy | None) -> str:
    """Return a conventional HTTPS host alias at the same campus, if allowed."""
    try:
        parts = urlsplit(url)
        if parts.scheme == "http":
            if (parts.port not in (None, 80) or parts.username or parts.password
                    or (policy is not None and not policy.domain_allowed(url))):
                return ""
            parts = parts._replace(scheme="https", netloc=parts.hostname or "")
        root = campus_root(parts.geturl(), policy)
    except ValueError:
        return ""
    if not root:
        return ""
    host = parts.hostname or ""
    if host.startswith("www."):
        alias = host.removeprefix("www.")
    elif host == root:
        alias = f"www.{host}"
    else:
        return ""
    candidate = parts._replace(netloc=alias).geturl()
    return candidate if campus_root(candidate, policy) == root else ""


def institution_labels(unit: str) -> tuple[str, ...]:
    unit = util.norm_text(unit)
    parent = _CAMPUS_LABEL.match(unit)
    return tuple(util.distinct_ordered((unit, parent[1] if parent else "")))


def institution_mentioned(unit: str, text: str) -> bool:
    normalized = util.norm_for_match(text).casefold()
    return any(util.norm_for_match(name).casefold() in normalized for name in institution_labels(unit))


def publisher_matches(unit: str, title: str, original: str = "", publisher: str = "") -> bool:
    """Use website labels and retained heading/footer text to identify the publisher."""
    lines = original.splitlines()
    labels = [publisher, *re.split(r"[-—–_|｜·]", title), *lines[:18], *lines[-15:]]
    names = tuple(util.norm_for_match(name).casefold() for name in institution_labels(unit))
    for value in labels:
        value, footer = _COPYRIGHT.subn("", util.nfkc(value), count=1)
        if footer:
            value = _ICP_SUFFIX.sub("", value)
        label = util.norm_for_match(value).casefold()
        if any(label == name or (label.startswith(name) and _SITE_SUFFIX.fullmatch(label[len(name):])) for name in names):
            return True
    return False


def faculty_candidate_campus(unit: str, url: str, title: str, publisher: str, policy,
                             *, directory_verified: bool = False) -> str:
    """Identify the publisher's campus independently of the scholar mentioned in the result."""
    root = campus_root(url, policy)
    return root if root and unit and (directory_verified or publisher_matches(unit, title, publisher=publisher)) else ""


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.href = ""
        self.fallback_label = ""
        self.label: list[str] = []
        self.links: list[tuple[str, str]] = []
        self.site_labels: list[str] = []
        self.form_action: str | None = None
        self.search_fields: list[tuple[str, str, str]] = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "a":
            self.href = values.get("href") or ""
            self.fallback_label = values.get("aria-label") or values.get("title") or ""
            self.label = []
        elif tag == "img" and self.href:
            self.label.append(values.get("alt") or "")
        elif tag == "meta" and (values.get("name") or values.get("property") or "").casefold() in {
            "sitename", "og:site_name", "publisher",
        }:
            self.site_labels.append(values.get("content") or "")
        elif tag == "form":
            self.form_action = (values.get("action") or "") if (values.get("method") or "get").casefold() == "get" else None
        elif tag == "input" and self.form_action is not None and (values.get("type") or "text").casefold() in {"text", "search"}:
            if values.get("name"):
                self.search_fields.append((self.form_action, values["name"],
                                           values.get("placeholder") or values.get("aria-label") or ""))

    def handle_data(self, value):
        if self.href:
            self.label.append(value)

    def handle_endtag(self, tag):
        if tag == "a" and self.href:
            label = util.norm_text("".join(self.label)) or self.fallback_label
            self.links.append((self.href, label))
            self.href, self.fallback_label, self.label = "", "", []
        elif tag == "form":
            self.form_action = None


@dataclass(frozen=True)
class PortalPage:
    url: str
    title: str
    text: str
    html: str
    links: tuple[tuple[str, str], ...]
    site_labels: tuple[str, ...]
    project_rows: tuple[dict, ...]
    search_fields: tuple[tuple[str, str, str], ...]

    def names_publisher(self, unit: str) -> bool:
        homepage_labels = (label for url, label in self.links if urlsplit(url).path in {"", "/", "/index.htm", "/index.html"})
        header = "\n".join((*self.site_labels, *homepage_labels))
        return publisher_matches(unit, self.title, self.text + "\n" + header)


class PortalLookup:
    """One search and a bounded number of GETs, all charged to the current task."""

    def __init__(self, connector, request, ctx, source_id: str):
        self.connector, self.ctx, self.source_id = connector, ctx, source_id
        self.payload = request.to_dict()
        self.attempts: list[dict] = []
        self.payload["discovery_routes"] = {source_id: {"provider": "official_campus_discovery", "steps": self.attempts}}
        self.requests = 0
        self.reservations = 0
        self.issue = (ObsStatus.EMPTY, "", "")
        self.campus_checks: dict[str, bool] = {}

    def _reserve(self, step: dict) -> bool:
        self.attempts.append(step)
        reserve = self.ctx.reserve_request
        if self.reservations and reserve is not None and not reserve():
            self._problem(step, ObsStatus.BLOCKED, "请求预算已用尽", "P_BUDGET_EXHAUSTED")
            return False
        self.reservations += 1
        return True

    def _problem(self, step, status, error, reason):
        step.update(status=status.value, reason=reason)
        if self.issue[0] != ObsStatus.BLOCKED:
            self.issue = (status, error, reason)

    def search(self, query: str, *, domain: str = "") -> list:
        provider = self.connector.provider
        step = {"action": "search", "provider": getattr(provider, "name", ""), "query": query, "domain": domain}
        if provider is None:
            self.attempts.append(step)
            self._problem(step, ObsStatus.BLOCKED, "高校官网发现所用的公开搜索未配置", "SEARCH_AUTH_REQUIRED")
            return []
        if not self._reserve(step):
            return []
        try:
            hits = provider.search(query, count=12, domain=domain)
        except (SearchAuthError, SearchQuotaExhaustedError) as exc:
            if exc.status is not None:
                self.requests += 1
                step["http_status"] = exc.status
            self._problem(step, ObsStatus.BLOCKED, str(exc), search_access_reason(exc))
            return []
        except SearchError as exc:
            self.requests += 1
            self._problem(step, ObsStatus.DEGRADED, str(exc), "SEARCH_UNAVAILABLE")
            return []
        self.requests += 1
        step.update(status=ObsStatus.OK.value if hits else ObsStatus.EMPTY.value, count=len(hits))
        return [hit for hit in hits if campus_root(hit.url, self.ctx.policy)]

    def fetch(self, url: str, *, method="GET", body=b"", headers=None, link_base="") -> PortalPage | None:
        root = campus_root(url, self.ctx.policy)
        step = {"action": "read", "url": url}
        if not root or not self._reserve(step):
            return None
        allowed = lambda target: campus_root(target, self.ctx.policy) == root
        try:
            result = self._fetch_response(url, method, body, headers, allowed)
        except (OSError, TransportError) as exc:
            if not certificate_verification_failed(exc):
                self._problem(step, ObsStatus.DEGRADED, "高校公开页面请求失败", "DIRECTORY_UNAVAILABLE")
                return None
            self._problem(step, ObsStatus.DEGRADED, "高校公开页面 HTTPS 证书校验失败",
                          TLS_CERTIFICATE_UNVERIFIED)
            alternate = (campus_https_alias(url, self.ctx.policy)
                         if method == "GET" and not body else "")
            if not alternate:
                return None
            step = {"action": "read", "url": alternate, "alternate_for": url}
            if not self._reserve(step):
                return None
            url = alternate
            try:
                result = self._fetch_response(url, method, body, headers, allowed)
            except (OSError, TransportError):
                self._problem(step, ObsStatus.DEGRADED, "同校 HTTPS 备用入口不可用",
                              TLS_CERTIFICATE_UNVERIFIED)
                return None
        status = classify_http_status(result.status)
        if status != ObsStatus.OK or not allowed(result.url or url):
            self._problem(step, status if status != ObsStatus.OK else ObsStatus.BLOCKED,
                          f"高校公开页面 HTTP {result.status} 或跳转至其他机构", "DIRECTORY_UNAVAILABLE")
            return None
        html = decode_body(result.body, result.content_type)
        page = extract_document_text(result.body, result.content_type, "html")
        text = str(page.get("text") or "")
        if looks_like_challenge(html[:1600]) or looks_like_challenge(text[:500]):
            self._problem(step, ObsStatus.BLOCKED, "高校公开页面要求访问验证", "CAPTCHA_CHALLENGE")
            return None
        parser = _Links()
        parser.feed(html)
        parser.close()
        final_url = result.url or url
        links = []
        for href, label in parser.links:
            try:
                target = urldefrag(urljoin(link_base or final_url, href.removeprefix("gini-ajax:"))).url
            except ValueError:
                continue
            if target != final_url and allowed(target):
                links.append((target, label))
        step.update(status=ObsStatus.OK.value, links=len(links))
        fields = []
        for action, parameter, label in parser.search_fields:
            try:
                target = urldefrag(urljoin(final_url, action)).url
            except ValueError:
                continue
            if allowed(target):
                fields.append((target, parameter, label))
        return PortalPage(final_url, str(page.get("title") or ""), text, html, tuple(links),
                          tuple(parser.site_labels), tuple(page.get("project_rows") or ()), tuple(fields))

    def _fetch_response(self, url: str, method: str, body: bytes,
                        headers: Mapping[str, str] | None,
                        allowed: Callable[[str], bool]) -> HttpResponse:
        self.requests += 1
        return self.connector.transport(HttpRequest(
            url, method=method, body=body, headers={**html_headers(), **(headers or {})},
            redirect_allowed=allowed, timeout=self.connector.timeout, max_body_bytes=1024 * 1024,
        ))

    def confirms_campus(self, page: PortalPage, unit: str, *, check_home: bool = False) -> bool:
        root = campus_root(page.url, self.ctx.policy)
        if not root:
            return False
        if page.names_publisher(unit):
            self.campus_checks[root] = True
        elif check_home and root not in self.campus_checks:
            homepage = f"https://www.{root}/"
            original = self.fetch(homepage) if homepage != page.url else None
            self.campus_checks[root] = bool(original and original.names_publisher(unit))
        return self.campus_checks.get(root, False)

    def result(self, items=()):
        status, error, reason = (ObsStatus.OK, "", "") if items else self.issue
        certificate_failed = any(step.get("reason") == TLS_CERTIFICATE_UNVERIFIED
                                 for step in self.attempts)
        if certificate_failed and status is ObsStatus.DEGRADED:
            reason = TLS_CERTIFICATE_UNVERIFIED
        result = make_result(self.connector.name, status, items=items, request=self.payload,
                             request_count=self.requests, error=error or None, stop_reason=reason or None,
                             per_source={self.source_id: source_status(self.source_id, status, count=len(items),
                                 error=error or None, limited=status == ObsStatus.BLOCKED)})
        result.retry_allowed = not certificate_failed
        return result
