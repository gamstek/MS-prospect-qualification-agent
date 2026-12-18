"""Find named faculty and project records on public university pages."""

from __future__ import annotations

import json
import re
from html import unescape
from html.parser import HTMLParser
from typing import Mapping
from urllib.parse import parse_qsl, urlencode, urldefrag, urljoin, urlsplit

from ... import util
from ...domain import AccessLevel, DocType, ObsStatus
from ..reader import decode_body, extract_document_text, looks_like_challenge
from ..web_search import is_public_result
from .academic_portal import PortalLookup, campus_root, institution_mentioned
from .base import (
    BaseConnector, ConnectorContext, HttpRequest, SearchRequest, ToolResult,
    TransportError, build_item, classify_http_status, html_headers, make_result,
    source_status, urllib_transport,
)
from .lab_operations import _ACADEMIC_TOPICS, _INSTRUMENT


_CARDS = {"Q01": "教师主页 师资队伍", "Q04": "共享仪器 实验室 设备费 采购", "Q05": "科研项目 项目负责人 立项"}
_FACULTY_MENU = re.compile(r"师资|教师名录|教职工|教授名录|按拼音|faculty|academic staff", re.I)
_PROFILE_TITLE = re.compile(r"个人主页|个人简介|教师主页|faculty profile|personal homepage", re.I)
_TEAM_TITLE = re.compile(r"课题组|团队|实验室成员|research (?:group|team)|lab members", re.I)
_CAMPUS_NAVIGATION = re.compile(
    r"院系设置|院系一览|院系单位|教学科研单位|机构设置|院系|学院|师资|教师|教职工|人才队伍|"
    r"课题组|科研团队|实验室|faculty|(?:academic )?staff|departments?|schools?|research groups?",
    re.I,
)
_SITE_SEARCH_FIELD = re.compile(r"搜索|检索|关键[词字]|查询|keywords?|search|^q$|wd|showkeycode", re.I)
_PROJECT_MENU = re.compile(r"科研项目|项目公示|科研成果|立项|project|research", re.I)
_GRANT_LINK = re.compile(r"项目|课题|基金|获批|资助|立项|科研|grant|funding|research project", re.I)
_GRANT_LIST = re.compile(r"获批|获资助|批准|立项|公示|项目.*(?:清单|目录|名单)|科研项目|grant|funding", re.I)
_NEXT_PAGE = re.compile(r"^(?:下一页|下页|next|2)$", re.I)


class _FacultyLinks(HTMLParser):
    def __init__(self, names: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.names = names
        self.matches: list[tuple[str, str]] = []
        self.href = ""
        self.label: list[str] = []
        self.cards: list[tuple[set[str], set[str]]] = []
        self.heading: list[str] | None = None

    def handle_starttag(self, tag, attrs):
        if tag == "li":
            self.cards.append((set(), set()))
        elif tag == "a":
            self.href = str(dict(attrs).get("href") or "").strip()
            self.label = []
            if self.cards and self.href and not self.href.startswith(("#", "javascript:")):
                self.cards[-1][0].add(self.href)
        elif self.cards and tag in {"h2", "h3", "h4"}:
            self.heading = []

    def handle_endtag(self, tag):
        if tag == "a":
            label = util.norm_text("".join(self.label))
            if self.href and util.norm_for_match(label) in self.names:
                self.matches.append((self.href, label))
            self.href = ""
            self.label = []
        elif tag in {"h2", "h3", "h4"} and self.cards and self.heading is not None:
            label = util.norm_text("".join(self.heading))
            if util.norm_for_match(label) in self.names:
                self.cards[-1][1].add(label)
            self.heading = None
        elif tag == "li" and self.cards:
            links, labels = self.cards.pop()
            if len(links) == len(labels) == 1:
                self.matches.append((next(iter(links)), next(iter(labels))))

    def handle_data(self, data):
        if self.href:
            self.label.append(data)
        if self.heading is not None:
            self.heading.append(data)


class InstitutionDirectoryConnector(BaseConnector):
    """Discover official faculty and project leads without assigning publication dates."""

    connector_type = "institution_directory"

    def __init__(self, *, source_ids=("S33",), transport=None, provider=None, timeout: float = 10) -> None:
        super().__init__(source_ids=source_ids)
        self.transport = transport or urllib_transport
        self.provider = provider
        self.timeout = timeout

    @classmethod
    def applicable(cls, supports: Mapping, card_id: str, unit: str) -> bool:
        if supports.get("discover_official"):
            return bool(unit and card_id in _CARDS)
        return bool(cls.directory_for(supports, card_id, unit))

    @staticmethod
    def _directory_settings(supports: Mapping, unit: str) -> Mapping:
        target = util.norm_for_match(unit)
        if not target:
            return {}
        for directory in supports.get("directories", ()):
            if target in {util.norm_for_match(alias) for alias in directory.get("units", ())}:
                return directory
        return {}

    @classmethod
    def directory_for(cls, supports: Mapping, card_id: str, unit: str, name: str = "") -> str:
        field = {"Q01": "faculty", "Q04": "projects", "Q05": "projects"}.get(card_id)
        settings = cls._directory_settings(supports, unit)
        if not field or (card_id == "Q04" and not settings.get("project_index")):
            return ""
        if card_id == "Q01" and (pattern := settings.get("faculty_by_initial")) and name:
            from ..academic_identity import discovery_pinyin_name

            spelling = discovery_pinyin_name(name) or name
            initial = spelling.split()[-1][:1].upper()
            if re.fullmatch(r"[A-Z]", initial):
                return pattern.replace("{initial}", initial)
        return str(settings.get(field) or "")

    def capability(self) -> dict:
        return {**super().capability(), "automated": True, "provider": self.connector_type,
                "supports": {"entities": ["author"], "filters": ["institution"],
                             "fields": ["title", "url", "snippet"], "per_source_limit": 8},
                "note": "按姓名和机构发现公开官网，再沿原页可见链接追查师资、项目或实验室。"}

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        source_id = self._sources_of(request)[0]
        payload = request.to_dict()
        unit = str(request.entity.get("primary_unit") or request.opportunity.get("execution_unit") or "")
        name = str(request.entity.get("canonical_name") or "")
        aliases = request.entity.get("aliases") or ()
        names = {util.norm_for_match(str(value)) for value in (name, *aliases) if value}
        names.discard("")
        campus_grant = request.filters.get("verified_grant_campus") or {}
        if request.card_id == "Q05" and request.track == "academic" and campus_grant:
            if not isinstance(campus_grant, Mapping) or not {"entry", "reference", "root"} <= set(campus_grant):
                return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0, reason="P_DEPENDENCY_UNMET")
            result = self._search_campus_grant(request, ctx, source_id, unit, name, campus_grant)
            # The runner can move to the other lookup after an unavailable campus.
            # Retrying the whole crawl here would repeat the same budgeted navigation.
            result.retry_allowed = False
            return result
        campus_team = request.filters.get("verified_campus_team")
        if request.card_id == "Q01" and request.track == "academic" and campus_team:
            return self._search_campus_team(request, ctx, source_id, unit, name, names, campus_team)
        source = ctx.config.sources.get(source_id) if ctx.config is not None else None
        if (source and source.supports.get("discover_official")
                and request.track == "academic" and names and unit):
            return self._discover(request, ctx, source_id, unit, name, names)
        directory = self._directory_settings(source.supports, unit) if source else {}
        endpoint = self.directory_for(source.supports, request.card_id, unit, name) if source else ""
        if request.track != "academic" or not names or not endpoint:
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0,
                                error="该机构或任务暂无已登记的官方目录", reason="DIRECTORY_NOT_CONFIGURED")

        if not is_public_result(endpoint) or urlsplit(endpoint).scheme != "https":
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0,
                                error="官方目录须为公开 HTTPS URL", reason="P_POLICY_DENIED")
        host = urlsplit(endpoint).hostname

        def allowed(url):
            return (is_public_result(url) and urlsplit(url).scheme == "https"
                    and urlsplit(url).hostname == host
                    and not urlsplit(url).username
                    and (ctx.policy is None or ctx.policy.domain_allowed(url)))

        route = "official_faculty_directory" if request.card_id == "Q01" else "official_project_directory"
        payload["discovery_routes"] = {source_id: {
            "provider": route, "domain": host, "url": endpoint, "query": name}}
        if not allowed(endpoint):
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0,
                                error="目录域不在本批白名单", reason="P_POLICY_DENIED")
        project_index = directory.get("project_index")
        if request.card_id in {"Q04", "Q05"} and project_index:
            return self._search_projects(request, payload, source_id, endpoint, name, unit, names,
                                         project_index, allowed)
        try:
            response = self.transport(HttpRequest(endpoint, headers=html_headers(), timeout=self.timeout,
                                                  redirect_allowed=allowed))
        except (OSError, TransportError):
            return self._result(source_id, ObsStatus.DEGRADED, payload,
                                error="官方目录网络请求失败", reason="DIRECTORY_UNAVAILABLE")
        status = classify_http_status(response.status)
        final_url = response.url or endpoint
        if status is not ObsStatus.OK:
            return self._result(source_id, status, payload, error=f"官方目录 HTTP {response.status}")
        if not allowed(final_url):
            return self._result(source_id, ObsStatus.BLOCKED, payload,
                                error="官方目录重定向越界", reason="P_POLICY_DENIED")
        html = decode_body(response.body, response.content_type)
        page = extract_document_text(response.body, response.content_type, "html")
        if not page.get("text") or looks_like_challenge(str(page.get("text") or "")[:500]):
            return self._result(source_id, ObsStatus.UNKNOWN_EMPTY, payload,
                                error="官方目录未返回可辨识正文", reason="DIRECTORY_CONTENT_UNAVAILABLE")
        if request.card_id == "Q01":
            parser = _FacultyLinks(names)
            parser.feed(html)
            parser.close()
            leads = [(urldefrag(urljoin(final_url, href)).url, f"{label} · {unit}", "教师目录中的同名主页链接")
                     for href, label in parser.matches]
        else:
            matches = [row.get("title", "") for row in page.get("project_rows", ())
                       if any(util.norm_for_match(leader) in names
                              for leader in re.split(r"[、，,；;/&]+", row.get("leader", "")))]
            leads = [(final_url, str(page.get("title") or "官方项目目录"),
                      f"{name} · {'；'.join(match for match in matches if match)}")] if matches else []

        items = self._leads_to_items(request, leads, source_id, final_url, unit, route, allowed)
        return self._result(source_id, ObsStatus.OK if items else ObsStatus.EMPTY, payload, items=items)

    def _search_campus_grant(self, request, ctx, source_id, unit, name, scope):
        """Follow the verified profile's real links to a same-number public record."""
        lookup = PortalLookup(self, request, ctx, source_id)
        entry, reference = scope["entry"], scope["reference"]
        root = campus_root(entry, ctx.policy)
        route = lookup.payload["discovery_routes"][source_id]
        route.update(provider="verified_campus_grant_links", campus=root, reference=reference)
        if not root or root != scope["root"] or not reference or not unit:
            return lookup.result()

        def matches(text):
            return util.citations_match_project_ref((text,), reference)

        def candidate(url, title, page, quote):
            item = build_item(title=title, url=url, publisher=unit, source_id=source_id,
                              source_family=f"web:{root}", doc_type=DocType.NEWS,
                              access_level=AccessLevel.METADATA, snippet=util.public_event_text(quote, 260),
                              identifiers={"discovery_domain": root, "directory_url": page.url,
                                           "discovery_route": "official_project_directory",
                                           "grant_reference": reference, "grant_campus_root": root}, rank=1)
            return lookup.result([item])

        pending = [(entry, "")]
        visited = set()
        while pending and len(visited) < 3:
            url, title = pending.pop(0)
            key = util.url_key(url)
            if key in visited:
                continue
            visited.add(key)
            page = lookup.fetch(url)
            if page is None:
                continue
            # A directory or profile mention alone can point at an award, but
            # only a separately reread record and its matching row can prove it.
            matching_row = next((str(row.get("quote") or "") for row in page.project_rows
                                 if matches(str(row.get("number") or ""))), "")
            matching_line = next((line for line in page.text.splitlines() if matches(line)
                                  and _GRANT_LIST.search(line)), "")
            if url != entry and matching_row:
                return candidate(page.url, page.title or title or "高校项目公示", page, matching_row)
            next_links = [(target, label) for target, label in page.links if util.url_key(target) not in visited
                          and (_GRANT_LINK.search(label) or matches(label))]
            next_links.sort(key=lambda pair: (
                not matches(pair[1]), not bool(_GRANT_LIST.search(pair[1])), not (name and name in pair[1])))
            for target, label in next_links:
                if matches(label):
                    return candidate(target, label, page, label)
            if url != entry and _GRANT_LIST.search(page.title or title) and matching_line:
                return candidate(page.url, page.title or title or "高校项目公示", page, matching_line)
            pending = list(dict.fromkeys([*next_links, *pending]))[:6]
        return lookup.result()

    def _search_campus_team(
        self, request: SearchRequest, ctx: ConnectorContext, source_id: str, unit: str,
        name: str, names: set[str], scope: Mapping,
    ) -> ToolResult:
        """Use real search forms and navigation links on the independently resolved campus."""
        lookup = PortalLookup(self, request, ctx, source_id)
        root = str(scope.get("root") or "")
        route = lookup.payload["discovery_routes"][source_id]
        route.update(provider="official_campus_team", campus=root)
        home = f"https://www.{root}/"
        if not root or campus_root(home, ctx.policy) != root:
            return lookup.result()
        terms = " ".join(filter(None, (
            str(request.entity.get("material_direction") or ""), *scope.get("affiliations", ()),
        )))
        chinese = re.findall(r"[\u3400-\u9fff]+", terms)
        tokens = {word.casefold() for word in re.findall(r"[A-Za-z]{4,}", terms)}
        tokens.update(left + right for word in chinese for left, right in zip(word, word[1:]))
        normalized_names = {candidate.casefold() for candidate in names}
        named_leader = re.compile(
            rf"(?:课题组负责人|团队负责人|负责人|PI|principal investigator)\s*[:：为]?\s*"
            rf"{re.escape(name)}(?![A-Za-z\u3400-\u9fff])", re.I,
        )

        def named(label: str) -> bool:
            for part in re.split(r"[-—–_|｜·]", label):
                cleaned = re.sub(
                    r"\s*(?:课题组|研究团队|团队|副教授|教授|副研究员|研究员|教师)$", "", part.strip(),
                )
                if util.norm_for_match(cleaned).casefold() in normalized_names:
                    return True
            return False

        def candidate(page, url: str, title: str, via: str) -> ToolResult:
            route["match_route"] = via
            item = build_item(
                title=title, url=url, publisher=unit, source_id=source_id,
                source_family=f"web:{root}", doc_type=DocType.NEWS,
                access_level=AccessLevel.METADATA, rank=1,
                identifiers={"directory_url": page.url, "discovery_domain": root,
                             "discovery_route": "official_faculty_directory",
                             "candidate_scope": "named_group_lead", "campus_team_route": via},
            )
            return lookup.result([item])

        source = ctx.config.sources.get(source_id) if ctx.config else None
        directory = self.directory_for(source.supports, "Q01", unit, name) if source else ""
        pending = [(directory, "directory")] if campus_root(directory, ctx.policy) == root else []
        pending.extend((url, "campus_home") for url in (home, f"https://{root}/"))
        visited, submitted = set(), set()
        while pending and len(visited) < 7:
            url, via = pending.pop(0)
            key = util.url_key(url)
            if key in visited:
                continue
            visited.add(key)
            page = lookup.fetch(url)
            if page is None or not lookup.confirms_campus(page, unit):
                continue
            visited.add(util.url_key(page.url))
            if (named(page.title) or (_TEAM_TITLE.search(page.title)
                    and any(named_leader.search(line) for line in page.text.splitlines()[:45]))):
                return candidate(page, page.url, page.title or name, via)
            exact_link = next(((target, label) for target, label in page.links
                               if campus_root(target, ctx.policy) == root and named(label)), None)
            if exact_link:
                return candidate(page, exact_link[0], exact_link[1], via)
            parser = _FacultyLinks(names)
            parser.feed(page.html)
            parser.close()
            for href, label in parser.matches:
                try:
                    target = urldefrag(urljoin(page.url, href)).url
                except ValueError:
                    continue
                if campus_root(target, ctx.policy) == root:
                    return candidate(page, target, label, via)
            links = [(target, label) for target, label in page.links
                     if util.url_key(target) not in visited and _CAMPUS_NAVIGATION.search(label)]
            links.sort(key=lambda pair: -sum(
                token in pair[1].casefold() for token in tokens
            ))
            pending[:0] = [(target, "department_directory") for target, _ in links[:2]]
            for action, parameter, label in page.search_fields:
                if (campus_root(action, ctx.policy) != root or action in submitted
                        or not _SITE_SEARCH_FIELD.search(f"{label} {parameter}")):
                    continue
                parts = urlsplit(action)
                params = dict(parse_qsl(parts.query, keep_blank_values=True))
                params[parameter] = name
                submitted.add(action)
                pending.insert(0, (parts._replace(query=urlencode(params)).geturl(), "site_search"))
                break
            if via == "campus_home":
                pending = [(target, step) for target, step in pending if step != "campus_home"]
        result = lookup.result()
        result.retry_allowed = False
        return result

    def _discover(self, request, ctx, source_id, unit, name, names):
        lookup = PortalLookup(self, request, ctx, source_id)
        card = request.card_id
        if card not in _CARDS:
            return lookup.result()
        hint = str((request.entity.get("attrs") or {}).get("profile_url") or "") if card == "Q01" else ""
        team_recovery = card == "Q01" and request.filters.get("academic_team_recovery") is True
        verified_root = request.filters.get("verified_profile_recovery_host") if card == "Q01" else ""
        entries = [url for url in request.filters.get("verified_profile_campus_entries", ())
                   if verified_root and campus_root(url, ctx.policy) == verified_root]
        pending = list(entries) or ([hint] if campus_root(hint, ctx.policy) else [])
        if entries:
            lookup.campus_checks[verified_root] = True
        likely_campus, visited, items = set(pending), set(), []
        normalized_names = {value.casefold() for value in names}
        aliases = "|".join(re.escape(str(alias)) for alias in (name, *(request.entity.get("aliases") or ())) if alias)
        named_role = re.compile(rf"(?:{aliases})(?:教授|副教授|研究员|院士|老师)?\s*(?:主持|牵头|负责|承担|获批)"
                                rf"|(?:负责人|主持人)\s*[:：为]\s*(?:{aliases})(?![a-z\u3400-\u9fff])", re.I)

        def exact_name(label):
            for part in re.split(r"[-—–_|｜·]", label):
                cleaned = part.strip()
                if team_recovery:
                    cleaned = re.sub(r"\s*(?:课题组|研究团队|团队)$", "", cleaned)
                cleaned = re.sub(r"\s*(?:副教授|教授|副研究员|研究员|教师)$", "", cleaned)
                if util.norm_for_match(cleaned).casefold() in normalized_names:
                    return True
            return False

        def add(url, title, page, route, topic="", named=True):
            if any(item.url == url for item in items):
                return
            identifiers = {"discovery_domain": util.domain_of(page.url), "directory_url": page.url,
                           "discovery_route": route, "candidate_scope": "named_group_lead" if named else "institution_lead"}
            if topic:
                identifiers["evidence_topic"] = topic
            items.append(build_item(title=title, url=url, publisher=unit, source_id=source_id,
                                    source_family=f"web:{campus_root(page.url)}", access_level=AccessLevel.METADATA,
                                    doc_type=DocType.FACILITY_NOTICE if topic else DocType.NEWS,
                                    identifiers=identifiers, rank=len(items) + 1))

        queries = [] if entries else [(f'"{name}" "{unit}" {_CARDS[card]}', 2 if card == "Q01" else 3)]
        if team_recovery:
            queries = [(request.query, 2)]
        elif card == "Q01" and not entries:
            queries.append((f'"{unit}" 师资队伍 教师名录', 2))
        faculty_origins = []
        visit_limit = 7 if card == "Q01" and not team_recovery else 3
        while len(visited) < visit_limit and len(items) < min(8, request.max_results):
            if not pending:
                if not queries or items:
                    break
                query, limit = queries.pop(0)
                domain = (verified_root or "") if team_recovery else ""
                hits = lookup.search(query, domain=domain)
                if team_recovery:
                    hits = [hit for hit in hits if (
                        campus_root(hit.url, ctx.policy) == verified_root if verified_root
                        else institution_mentioned(unit, f"{hit.title} {hit.site} {hit.snippet}")
                        and (exact_name(hit.title) or name in hit.title or name in hit.snippet)
                    )]
                for hit in hits:
                    if institution_mentioned(unit, f"{hit.title} {hit.site} {hit.snippet}"):
                        likely_campus.add(hit.url)
                    if card == "Q01" and institution_mentioned(unit, f"{hit.title} {hit.site}"):
                        origin = f"https://{urlsplit(hit.url).hostname}/"
                        faculty_origins.append(origin)
                        likely_campus.add(origin)
                if team_recovery:
                    hits.sort(
                        key=lambda hit: (not exact_name(hit.title), hit.url not in likely_campus),
                    )
                else:
                    hits.sort(key=lambda hit: (
                        hit.url not in likely_campus,
                        not (card == "Q01" and (
                            exact_name(hit.title)
                            or (not queries and _FACULTY_MENU.search(hit.title))
                        )),
                    ))
                candidates = [hit.url for hit in hits if hit.url not in visited][:limit]
                if card == "Q01" and not queries and not team_recovery:
                    origins = [f"https://{urlsplit(url).hostname}/" for url in candidates if url in likely_campus]
                    fallback = util.distinct_ordered(url for url in (*origins, *faculty_origins)
                                                     if url not in visited and url not in candidates)[:1]
                    candidates[1:1] = fallback
                    likely_campus.update(fallback)
                pending.extend(candidates)
                continue
            url = pending.pop(0)
            if url in visited:
                continue
            visited.add(url)
            page = lookup.fetch(url)
            if page is None:
                continue
            root = campus_root(page.url, ctx.policy)
            check_home = url in likely_campus or (team_recovery and root == verified_root)
            if not lookup.confirms_campus(page, unit, check_home=check_home):
                continue
            if card == "Q01":
                title_lines = page.text.splitlines()[:45]
                has_profile = _PROFILE_TITLE.search(page.title) and any(
                    exact_name(line) for line in title_lines[:18]
                )
                has_team_leader = team_recovery and _TEAM_TITLE.search(page.title) and any(
                    named_role.search(line) for line in title_lines
                )
                if exact_name(page.title) or has_profile or has_team_leader:
                    add(page.url, page.title or name, page, "official_faculty_directory")
                for target, label in page.links:
                    named_card = (entries and re.match(rf"^{re.escape(name)}\s+(?:现任|院士|教授|研究员)", label)
                                  and re.search(r"/(?:szdw|faculty|people|jcrc|staff)/", urlsplit(target).path, re.I))
                    if exact_name(label) or named_card:
                        add(target, f"{name} · {unit}", page, "official_faculty_directory")
                parser = _FacultyLinks(names)
                parser.feed(page.html)
                parser.close()
                for href, label in parser.matches:
                    try:
                        target = urldefrag(urljoin(page.url, href)).url
                    except ValueError:
                        continue
                    if campus_root(target, ctx.policy) == root:
                        add(target, f"{label} · {unit}", page, "official_faculty_directory")
                if not items:
                    from ..academic_identity import discovery_pinyin_name

                    spelling = discovery_pinyin_name(name) or name
                    letter = spelling.split()[-1][:1].casefold() if spelling else ""
                    alphabet_index = len({label.casefold() for _, label in page.links
                                          if re.fullmatch(r"[A-Za-z]", label)}) >= 3
                    initial_page = alphabet_index and page.title.split("-", 1)[0].strip().casefold() == letter
                    staff_category = re.compile(r"大师风采|院士|杰出人才|国家级人才|faculty directory", re.I)
                    menu = [(target, label) for target, label in page.links if target not in visited and (
                        (entries and staff_category.search(label)) or _FACULTY_MENU.search(label)
                        or (alphabet_index and label.casefold() == letter)
                        or (initial_page and _NEXT_PAGE.fullmatch(label)))]
                    menu.sort(key=lambda pair: (bool(entries and not staff_category.search(pair[1])),
                                                pair[1].casefold() != letter,
                                                not (initial_page and _NEXT_PAGE.fullmatch(pair[1])), "按拼音" not in pair[1]))
                    pending[:0] = util.distinct_ordered(target for target, _ in menu)[:2]
                else:
                    break
            elif card == "Q05":
                rows = any(any(exact_name(value) for value in re.split(r"[、，,；;/&]+", row.get("leader", "")))
                           for row in page.project_rows)
                named_work = any(named_role.search(line) and re.search(r"项目|课题|基金|资助|立项", line)
                                 for line in page.text.splitlines())
                if rows or named_work:
                    add(page.url, page.title or "官方项目原件", page, "official_project_directory")
                else:
                    pending[:0] = [target for target, label in page.links if target not in visited
                                   and _PROJECT_MENU.search(label)][:2]
            else:
                for topic, (pattern, _) in _ACADEMIC_TOPICS.items():
                    if pattern.search(page.title) and (topic != "equipment_procurement" or _INSTRUMENT.search(page.title)):
                        add(page.url, page.title, page, "official_equipment_directory", topic,
                            bool(named_role.search(page.title) or exact_name(page.title)))
                        break
        return lookup.result(items[:min(8, request.max_results)])

    def _search_projects(self, request, payload, source_id, endpoint, name, unit, names,
                         project_index, allowed):
        """Use the university's own public site-search endpoint as a candidate index."""
        if not isinstance(project_index, Mapping) or project_index.get("provider") != "webber":
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0,
                                error="站内索引配置无效", reason="DIRECTORY_NOT_CONFIGURED")
        owner = str(project_index.get("owner") or "")
        if not re.fullmatch(r"\d+", owner) or not name:
            return self._result(source_id, ObsStatus.BLOCKED, payload, requests=0,
                                error="缺少站内索引标识或目标姓名", reason="DIRECTORY_NOT_CONFIGURED")
        site = urlsplit(endpoint)
        origin = f"{site.scheme}://{site.netloc}"
        headers = dict(html_headers(), Accept="application/json", Authorization="tourist",
                       owner=owner, appId="app-search", resolutionRatio="1280*800",
                       Referer=f"{origin}/aop_views/search/modules/resultpc/soso.html", Origin=origin)
        headers["Content-Type"] = "application/json;charset=utf-8"
        body = {
            "aliasName": "article_data,open_data", "keyWord": name, "lastkeyWord": name,
            "searchKeyWord": False, "orderType": "score", "searchType": "text",
            "searchScope": "3", "searchOperator": 1, "searchDateType": "", "language": "chinese",
            "auditing": ["1", "5"], "owner": owner, "token": "tourist", "urlPrefix": "/aop_component/",
            "lang": "i18n_zh_CN", "filterTerm": {"wbsourceid": ["0", "6"]},
            "showId": "", "advance": False, "page": {"current": 0, "size": 20, "total": 0},
        }
        try:
            response = self.transport(HttpRequest(endpoint, method="POST", headers=headers,
                                                  body=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                                  timeout=self.timeout, redirect_allowed=allowed,
                                                  max_body_bytes=512 * 1024))
        except (OSError, TransportError):
            return self._result(source_id, ObsStatus.DEGRADED, payload,
                                error="官方站内索引网络请求失败", reason="DIRECTORY_UNAVAILABLE")
        status = classify_http_status(response.status)
        if status is not ObsStatus.OK:
            return self._result(source_id, status, payload, error=f"官方站内索引 HTTP {response.status}")
        if not allowed(response.url or endpoint):
            return self._result(source_id, ObsStatus.BLOCKED, payload,
                                error="站内索引重定向越界", reason="P_POLICY_DENIED")
        try:
            envelope = response.json()
            data = envelope.get("data") if isinstance(envelope, dict) else None
            page = data.get("page") if isinstance(data, dict) else None
            records = page.get("records") if isinstance(page, dict) else None
        except (ValueError, TypeError):
            envelope, records = {}, None
        if (not isinstance(envelope, dict) or str(envelope.get("code")) != "0000"
                or not isinstance(records, list)):
            return self._result(source_id, ObsStatus.UNKNOWN_EMPTY, payload,
                                error="官方站内索引未返回可核对的结果列表", reason="DIRECTORY_CONTENT_UNAVAILABLE")

        leads = []
        lab_topics = {}
        lab_lookup = request.card_id == "Q04"
        topic_pattern = r"立项|项目|课题|基金|经费|验收|科研成果|技术进步奖|技术发明奖"
        research_story = r"破解.{0,18}难题|攻克.{0,18}难题|科研攻关|关键技术"
        for record in records:
            if not isinstance(record, dict):
                continue
            title = util.norm_text(unescape(re.sub(r"<[^>]+>", "", str(record.get("title") or ""))))
            snippets = f"{record.get('intro') or ''} {record.get('content') or ''}"[:12000]
            excerpt = util.norm_text(unescape(re.sub(r"<[^>]+>", "", snippets)))
            try:
                url = urldefrag(urljoin(origin, str(record.get("url") or ""))).url
                article_path = urlsplit(url).path
            except ValueError:
                continue
            keywords = title + " " + excerpt
            exact_title = any(candidate in util.norm_for_match(title) for candidate in names)
            topical_title = bool(re.search(topic_pattern, title))
            if (not title or not allowed(url) or not re.fullmatch(r"/info/\d+/\d+\.htm", article_path)
                    or not any(candidate in util.norm_for_match(keywords) for candidate in names)):
                continue
            if lab_lookup:
                matches = [(bool(pattern.search(title)), topic) for topic, (pattern, _) in _ACADEMIC_TOPICS.items()
                           if pattern.search(keywords)
                           and (topic != "equipment_procurement" or _INSTRUMENT.search(keywords))]
                if not matches:
                    continue
                topical_title, lab_topics[url] = max(matches, key=lambda match: match[0])
            elif not (re.search(topic_pattern, keywords) or (exact_title and re.search(research_story, title))):
                continue
            # Index dates only order candidates. The original's date must be read independently.
            indexed_on = util.parse_date(str(record.get("createDate") or "")[:10])
            leads.append(((exact_title, topical_title, indexed_on.toordinal() if indexed_on else 0),
                          (url, title, "官网站内索引命中姓名及设备线索，需回读原件" if lab_lookup else
                           "官网站内索引命中姓名及项目内容，需回读原件")))
        route = "official_equipment_directory" if lab_lookup else "official_project_directory"
        items = self._leads_to_items(request, (lead for _, lead in sorted(leads, key=lambda x: x[0], reverse=True)),
                                         source_id, endpoint, unit, route, allowed)
        if lab_lookup:
            for item in items:
                item.doc_type = DocType.FACILITY_NOTICE
                item.identifiers.update(evidence_topic=lab_topics[item.url], candidate_scope="named_group_lead")
        payload["discovery_routes"][source_id]["index_provider"] = "university_webber_index"
        payload["discovery_routes"][source_id]["provider"] = route
        return self._result(source_id, ObsStatus.OK if items else ObsStatus.EMPTY, payload, items=items)

    @staticmethod
    def _leads_to_items(request, leads, source_id, final_url, unit, route, allowed):
        items = []
        seen: set[str] = set()
        host = urlsplit(final_url).hostname
        for url, title, snippet in leads:
            key = util.url_key(url)
            if not allowed(url) or key in seen or (request.card_id == "Q01" and url == final_url):
                continue
            seen.add(key)
            items.append(build_item(
                title=title, url=url, publisher=unit, source_id=source_id,
                source_family=f"web:{host}", doc_type=DocType.NEWS,
                access_level=AccessLevel.METADATA, snippet=util.clip(snippet, 500), rank=len(items) + 1,
                identifiers={"discovery_domain": host, "directory_url": final_url, "discovery_route": route},
            ))
            if len(items) >= max(1, min(request.max_results, 8)):
                break
        return items

    def _result(self, source_id, status, payload, *, items=(), requests=1, error=None, reason=None):
        return make_result(self.name, status, items=items, request=payload, request_count=requests,
                           per_source={source_id: source_status(source_id, status, count=len(items),
                                                                error=error, limited=status is ObsStatus.BLOCKED)},
                           error=error, stop_reason=reason)
