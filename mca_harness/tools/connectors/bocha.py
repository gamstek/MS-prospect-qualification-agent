"""Web-search connector for public records and news discovery.

This is a *discovery* connector: it returns candidate URLs/snippets.  Evidence is
only created later by ``read_document`` + the verifier.  The model never receives
the API key; it only sees source status and normalized hits.

Rules:
* no key / 401 / 403 / exhausted package -> blocked, never empty;
* 429 / timeout / malformed response -> degraded;
* official government/education/academic domains are ranked first;
* duplicate URLs are removed.
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from ... import util
from ...domain import RC, AccessLevel, DocType, ObsStatus, WindowStatus
from ...errors import StoreError
from ...runtime.candidate_review import (
    CARDS,
    HARD_STOP,
    MAX_CANDIDATES,
    POOL,
    REASONS,
    SOURCE,
    TECHNICAL,
    campus_life_title,
    candidate_in_period,
    instruction_in_candidate,
    public_candidate_url,
    technical_paraphrases,
    topic_terms,
)
from ..securities_identity import (
    SecuritiesAlias,
    securities_discovery_candidate,
    verified_securities_alias,
)
from ..web_search import (
    BochaSearchProvider,
    SearchAuthError,
    SearchError,
    SearchHit,
    SearchQuotaExhaustedError,
    SearchRateLimitError,
    SearchUnavailableError,
    WebSearchProvider,
    is_public_result,
    search_access_reason,
)
from .base import (
    BaseConnector,
    ConnectorContext,
    ReadRequest,
    SearchRequest,
    ToolResult,
    blocked_result,
    build_item,
    per_source_statuses,
    source_status,
)
from .cninfo import ANNUAL_REPORT_TITLE
from .procurement import institution_procurement_candidate

#: 这些卡找的是单位级证据（采购/排期/经费/窗口/反证）；页面通常只写单位、不写个人。
UNIT_SCOPE_CARDS = frozenset({"Q03", "Q04", "Q05", "Q14", "Q15", "Q16", "Q24", "Q26", "Q27", "Q28", "Q29", "Q30"})
_UNIT_EVIDENCE_TERMS = {
    "Q24": ("接口", "导出", "本地部署", "联锁"),
    "Q27": ("实验室改造", "技改", "试点", "建设方案"),
    "Q28": ("运行记录", "排队", "积压", "实验周转", "复测", "放行"),
    "Q29": ("仪器使用", "数据导出", "接口", "LIMS", "联锁"),
    "Q30": ("使用部门", "实施单位", "预算归口", "安全评审"),
}
_NSFC_PROGRAM = r"国家自然科学基金|国家(?:杰出|优秀)青年科学基金|NSFC"
_GRANT_PROGRAM = re.compile(rf"国家重点研发|科技重大专项|key research|{_NSFC_PROGRAM}", re.I)
_GRANT_NSFC = re.compile(_NSFC_PROGRAM, re.I)
_GRANT_AWARD = re.compile(r"立项|资助|项目启动|项目负责人|主持|项目名单|批准|获批|牵头|award", re.I)
_GRANT_NOTICE = re.compile(r"立项|资助|项目|基金|课题|award", re.I)
_GRANT_PROFILE = re.compile(
    r"研究团队|课题组|组长介绍|团队简介|个人简介|个人主页|教师主页|师资队伍|research team|faculty profile", re.I)
_GRANT_NUMBER = re.compile(r"(?<![A-Z0-9])(?:\d{8}|\d{4}[A-Z]{2,4}\d{3,6})(?![A-Z0-9])", re.I)
_PROCUREMENT_DISCOVERY_LABEL = re.compile(
    r"采购意向|(?:公开招标|招标|采购需求|采购|询价|询比|竞争性磋商|竞争性谈判|中标|成交|"
    r"更正|澄清|延期|终止|废标|验收)(?:公告|公示|结果)|需求征集|参数征询"
)


def named_grant_review(url: str, config) -> bool:
    source = config.sources.get("S05") if config is not None else None
    if source is None:
        return False
    path = urlsplit(url).path
    host = util.domain_of(url)
    prefixes = source.supports.get("grant_review_paths", {}).get(host, ())
    dois = source.supports.get("grant_review_doi_prefixes", {}).get(host, ())
    return any(path.startswith(prefix) for prefix in prefixes) or any(
        path.startswith(f"/CN/{prefix}") for prefix in dois)


def official_grant_source(url: str, policy, config) -> bool:
    if policy is None or not policy.domain_allowed(url):
        return False
    if named_grant_review(url, config) or util.official_cn_domain_rank(url) < 3:
        return True
    sources = config.sources if config is not None else {}
    return any(source_id in sources and util.domain_of(url) == util.domain_of(sources[source_id].url)
               for source_id in ("S20", "S22"))


def academic_work_source(url: str, scope: Mapping[str, Any], policy, config) -> bool:
    if scope["kind"] in {"project_procurement", "procurement_original", "paper_procurement"}:
        host = util.domain_of(url)
        return bool(host and policy is not None and policy.domain_allowed(url) and (
            host.endswith(".gov.cn") or any(host == root or host.endswith(f".{root}")
                                           for root in scope.get("campus_roots", ()))))
    if official_grant_source(url, policy, config):
        return True
    return (scope["kind"] == "field_trial" and policy is not None and policy.domain_allowed(url)
            and util.domain_of(url) in (policy.get("first_party_publishers", ()) or ()))


def academic_work_matches(text: str, scope: Mapping[str, Any]) -> bool:
    normalized = util.norm_for_match(text).casefold()
    identifier = scope["identifier"]
    if scope["kind"] == "procurement_original":
        return util.norm_for_match(scope["notice_title"]).casefold() in normalized
    if scope["kind"] == "paper_procurement":
        from ...runtime.academic_seeds import instrument_topic_matches

        institution = util.norm_for_match(scope["institution"]).casefold()
        return bool(institution and institution in normalized
                    and re.search(r"采购|招标|询价|中标|成交|验收", text)
                    and instrument_topic_matches(identifier, text))
    if scope["kind"] in {"official_project", "project_procurement"}:
        title_match = util.norm_for_match(identifier).casefold() in normalized
        if scope["kind"] == "official_project":
            return title_match
        procurement = re.search(r"采购|招标|询价|中标|成交|验收|设备费|仪器购置|设备购置", text)
        person = util.norm_for_match(scope.get("person", "")).casefold()
        return bool(procurement and (title_match or scope.get("stage") == "team" and person and person in normalized))
    site = util.norm_for_match(scope["site"]).casefold()
    if not site or site not in normalized:
        return False
    # Keep the full field marker and reject a longer, different code. HTML/PDF
    # can introduce spaces between the code and the technical label.
    parts = re.findall(r"[A-Za-z0-9_/-]+|[\u3400-\u9fff]+|\S", util.nfkc(identifier))
    marker = r"\s*".join(map(re.escape, parts))
    return bool(marker and re.search(rf"(?<![A-Za-z0-9_/-]){marker}(?![A-Za-z0-9_/-])",
                                    util.nfkc(text), re.I))


class BochaSearchConnector(BaseConnector):
    """``search_records`` adapter over a configured web search provider."""

    name = "search_records"
    connector_type = "bocha"
    transport_name = "sync"
    cancellable = False
    supports_stream = False

    def __init__(self, source_ids=("S29",), *, api_key: str | None = None,
                 transport=None, timeout: float = 20.0,
                 provider: WebSearchProvider | None = None,
                 scopes: Mapping[str, str] | None = None,
                 settings: Mapping[str, Mapping[str, Any]] | None = None) -> None:
        super().__init__(source_ids=source_ids)
        self.provider = provider or BochaSearchProvider(api_key=api_key, timeout=timeout,
                                                       transport=transport)
        self.scopes = dict(scopes or {})
        self.settings = {str(sid): dict(value or {})
                         for sid, value in (settings or {}).items()}
        self.connector_type = "web_discovery" if self.scopes else self.provider.name

    def _setting(self, source_id: str, key: str, default: Any = None) -> Any:
        value = (self.settings.get(source_id) or {}).get(key, default)
        return value

    def _search_domain(self, source_id: str) -> str:
        mode = str(self._setting(source_id, "search_mode", "domain") or "domain")
        return "" if mode == "open" else self.scopes.get(source_id, "")

    def _allow_hosts(self, source_id: str) -> tuple[str, ...]:
        hosts = self._setting(source_id, "allow_hosts") or ()
        if hosts:
            return tuple(str(host).lower() for host in hosts if str(host).strip())
        domain = self.scopes.get(source_id, "")
        return (domain,) if domain else ()

    @staticmethod
    def _host_matches(url: str, hosts: tuple[str, ...]) -> bool:
        if not hosts:
            return True
        host = (urlsplit(url).hostname or "").lower()
        return any(host == allowed or host.endswith(f".{allowed}") for allowed in hosts)

    def _apply_hints(self, source_id: str, query: str) -> str:
        hints = self._setting(source_id, "query_hints") or ()
        folded = query.casefold()
        extra = [str(hint) for hint in hints
                 if str(hint).strip() and str(hint).casefold() not in folded]
        return f"{query} {' '.join(extra[:2])}" if extra else query

    def capability(self) -> dict:
        return {
            "tool": self.name,
            "connector": self.connector_type,
            "source_ids": list(self.source_ids),
            "supports": {
                "entities": ["web_page"],
                "filters": ["freshness", "count"],
                "pagination": "none",
                "fields": ["title", "url", "snippet", "published_at", "site"],
                "per_source_limit": 50,
            },
            "access_level": AccessLevel.METADATA.value,
            "automated": True,
            "transport": "sync",
            "cancellable": False,
            "supports_stream": False,
            "provider": self.provider.name,
            "source_domains": self.scopes,
            "source_modes": {sid: str((value or {}).get("search_mode", "domain"))
                             for sid, value in self.settings.items()},
            "note": "公开网页发现；命中后自动读取原件并由阅读角色抽取，摘要只作线索",
        }

    @staticmethod
    def _target_context(request: SearchRequest) -> tuple[str, str]:
        entity = request.entity if isinstance(request.entity, Mapping) else {}
        opportunity = request.opportunity if isinstance(request.opportunity, Mapping) else {}
        name = str(entity.get("canonical_name") or entity.get("name") or "").strip()
        unit = str(entity.get("primary_unit") or entity.get("unit") or
                   opportunity.get("execution_unit") or "").strip()
        return name, unit

    @classmethod
    def _target_names(cls, request: SearchRequest) -> tuple[str, ...]:
        name, _ = cls._target_context(request)
        entity = request.entity or {}
        aliases = entity.get("aliases") or ()
        names = [name, *[str(alias) for alias in aliases if alias]]
        if request.track == "industry":
            short_name = re.sub(r"(?:材料科技|集团)?(?:股份有限公司|有限责任公司|有限公司)$", "", name)
            if len(short_name) >= 4:
                names.append(short_name)
            scope = request.opportunity or {}
            if (scope.get("opportunity_type") in {"site_research", "project_research"}
                    and scope.get("origin_document_id")):
                execution_names = (scope.get("execution_unit"), *(scope.get("unit_aliases") or ()))
                names.extend(str(value) for value in execution_names if value and len(str(value).strip()) >= 4)
        return tuple(value for value in names if value)

    @classmethod
    def _target_name_in(cls, text: str, request: SearchRequest) -> bool:
        names = cls._target_names(request)
        if request.track == "academic":
            # Chinese faculty pages often insert an ideographic space in the name.
            compact = re.sub(r"\s+", "", util.nfkc(text)).casefold()
            if any(util.has_cjk(name) and re.sub(r"\s+", "", util.nfkc(name)).casefold() in compact
                   for name in names):
                return True
        return any(name.casefold() in text.casefold() for name in names)

    @staticmethod
    def _academic_identity_lookup(request: SearchRequest) -> bool:
        return (request.track == "academic" and request.card_id == "Q01"
                and request.sources == ("S29",))

    @staticmethod
    def _institution_scope(request: SearchRequest) -> bool:
        """这些卡找的是单位级证据，页面通常只写单位、不写个人。

        采购公告、共享仪器排期、经费归口、反证检索都以执行单位为落点；要求
        标题/摘要里出现本人姓名会把整类官方原件挡在门外（且这些页面本来也
        不会提到个人）。放行它们的前提是同时命中主题词，且只算机构线索。
        """
        return request.card_id in UNIT_SCOPE_CARDS

    @classmethod
    def _relevance_score(cls, hit: SearchHit, request: SearchRequest,
                         source_id: str = "") -> int | None:
        """Reject official-but-unrelated pages before they consume read budget.

        A discovered page must mention the target person, or the target unit plus
        an explicit project/team marker.  Domain rank alone is not relevance.
        Identity registries (ORCID/ROR) and patent registries are name-first: the
        page itself is the registered record, so a name hit is sufficient.
        """
        name, unit = cls._target_context(request)
        text = f"{hit.title} {hit.snippet}"
        name_hit = cls._target_name_in(text, request)
        unit_hit = bool(unit and unit in text)
        if source_id in {"S01", "S02"}:
            if source_id == "S02":
                if unit_hit:
                    return 6 if name_hit else 5
                return 5 if name_hit else None
            if not name_hit:
                return None
            return 6 if unit_hit else 5
        lot = request.filters.get("verified_lot_scope") or {}
        if request.card_id == "Q15" and (reference := lot.get("project_ref")):
            exact = re.search(rf"(?<![A-Za-z0-9_/-]){re.escape(reference)}(?![A-Za-z0-9_/-])",
                              util.nfkc(text), re.I)
            return 12 if exact else None
        if name and not name_hit:
            if not (cls._institution_scope(request) and unit_hit):
                return None
        if not name and unit and not unit_hit:
            return None
        if not name and not unit:
            return 0
        if cls._academic_identity_lookup(request):
            if not unit_hit or util.official_cn_domain_rank(hit.url) >= 3:
                return None
            title_hit = cls._target_name_in(hit.title, request)
            return 8 if title_hit else 4
        project_terms = ("立项", "项目", "课题", "基金", "公示", "通知", "验收",
                         "批准号", "附件", "采购", "团队", "课题组", "研究生",
                         "博士", "硕士", "研究助理", "学生")
        project_terms += _UNIT_EVIDENCE_TERMS.get(request.card_id, ())
        if request.filters.get("verified_experiment_probe"):
            project_terms += ("上机", "交样", "送样", "返工", "数据回传", "结果回传", "报告交付",
                              "结果签核", "turnaround", "retest")
        if source_id in {"S14", "S15"}:
            project_terms += ("专利", "实施例", "申请", "优先权", "同族", "patent")
        term_hits = sum(1 for term in project_terms if term in text)
        if source_id in {"S14", "S15"}:
            return 6 if name_hit else (3 if term_hits else None)
        if not name_hit and cls._institution_scope(request) and term_hits == 0:
            return None
        if unit and not unit_hit and term_hits == 0 and request.track != "industry":
            return None
        score = 0
        if name_hit:
            score += 4
        if unit_hit:
            score += 3
        if term_hits:
            score += 2
        if util.official_cn_domain_rank(hit.url) < 3:
            score += 1
        return score if score >= 4 else None

    @classmethod
    def _registered_profile_host(cls, request: SearchRequest, ctx: ConnectorContext) -> str:
        if not cls._academic_identity_lookup(request) or ctx.config is None or ctx.policy is None:
            return ""
        from .academic_portal import campus_root
        from .institution_directory import InstitutionDirectoryConnector

        profile = str((request.entity.get("attrs") or {}).get("profile_url") or "")
        if campus_root(profile, ctx.policy):
            return util.domain_of(profile)

        directory = ctx.config.sources.get("S33")
        _, unit = cls._target_context(request)
        endpoint = InstitutionDirectoryConnector.directory_for(directory.supports, "Q01", unit) if directory else ""
        return util.domain_of(endpoint) if endpoint and ctx.policy.domain_allowed(endpoint) else ""

    @classmethod
    def _registered_profile_title(cls, hit: SearchHit, request: SearchRequest, campus_host: str) -> bool:
        if not campus_host or util.domain_of(hit.url) != campus_host:
            return False
        title_parts = re.split(r"[-–—_|｜·:：]", hit.title)
        return any(util.norm_for_match(value) == util.norm_for_match(part)
                   for value in cls._target_names(request) for part in title_parts if part.strip())

    @classmethod
    def _relevance_reason(cls, hit: SearchHit, request: SearchRequest,
                          source_id: str = "") -> str:
        name, unit = cls._target_context(request)
        text = f"{hit.title} {hit.snippet}"
        name_hit = cls._target_name_in(text, request)
        if source_id in {"S01", "S02"}:
            if source_id == "S02" and unit and unit in text:
                return "topic_or_unit_mismatch"
            return "target_name_missing" if not name_hit else "topic_or_unit_mismatch"
        if name and not name_hit:
            if cls._institution_scope(request) and unit and unit in text:
                # 单位级卡片已放行"单位命中"的页面，走到这里只可能是主题词不足。
                return "topic_or_unit_mismatch"
            return "target_name_missing"
        if not name and unit and unit not in text:
            return "target_unit_missing"
        if unit and unit not in text:
            return "target_unit_missing"
        if cls._academic_identity_lookup(request) and util.official_cn_domain_rank(hit.url) >= 3:
            return "non_official_profile"
        return "topic_or_unit_mismatch"

    @classmethod
    def _candidate_scope(cls, hit: SearchHit, request: SearchRequest) -> str:
        """线索的归属层级：指名到本人，还是只到执行单位。"""
        text = f"{hit.title} {hit.snippet}"
        if cls._target_name_in(text, request):
            return "named_group_lead"
        _, unit = cls._target_context(request)
        if unit and unit in text:
            return "institution_lead"
        return ""

    @classmethod
    def _review_candidate(
        cls, hit: SearchHit, request: SearchRequest, ctx: ConnectorContext, *,
        reason: str, mode: str, alias: SecuritiesAlias | None,
    ) -> dict[str, Any]:
        """Retain an in-period result on a same-subject publisher for controlled review."""
        scope = request.opportunity or {}
        filters = request.filters
        date = util.parse_date(hit.published_at)
        if (
            request.sources != (SOURCE,)
            or request.card_id not in CARDS.get(request.track, ())
            or scope.get("opportunity_type") != "research_task"
            or scope.get("window_status") in {
                status.value for status in WindowStatus if status.terminal_for_new_purchase
            }
            or any(scope.get(key) for key in (
                "parent_opportunity_id", "project_ref", "site", "lot_ref",
                "project_id", "project_no", "package_no",
            ))
            or reason not in REASONS
            or ctx.policy is None
            or not public_candidate_url(hit.url, ctx.policy)
            or not date
            or not candidate_in_period(
                date.isoformat(), filters.get("candidate_review_since", ""),
                filters.get("candidate_review_cutoff", ""),
            )
        ):
            return {}
        text = util.nfkc(f"{hit.title} {hit.snippet}")
        if (HARD_STOP.search(text) or instruction_in_candidate(text)
                or campus_life_title(util.nfkc(hit.title))):
            return {}
        if TECHNICAL.search(text):
            basis = "technical_terms"
        elif technical_paraphrases(text):
            basis = "technical_paraphrase"
        else:
            basis = "topic_unconfirmed"
        name, unit = cls._target_context(request)
        if request.track == "industry":
            from ..industry_originals import issuer_candidate_publisher

            if not cls._issuer_scope(request):
                return {}
            route = filters.get("verified_industry_original") or {}
            domain = filters.get("verified_candidate_issuer_host", "")
            if route and route.get("domain") != domain:
                return {}
            publisher = issuer_candidate_publisher(
                hit.url, hit.title, hit.snippet, issuer=name, route=route.get("kind", ""),
                domain=domain, alias=alias,
            )
            subject_anchor = (
                "named_issuer" if util.norm_for_match(name) in util.norm_for_match(text)
                else "verified_issuer_website"
            )
        else:
            from .academic_portal import faculty_candidate_campus, institution_labels

            if mode not in {"open", "domain", "q_coverage_revisit"} or (
                filters.get("verified_evidence_followup")
                and not filters.get("verified_academic_construction")
            ):
                return {}
            institution = util.norm_for_match(unit)
            execution = util.norm_for_match(str(scope.get("execution_unit") or ""))
            campus = faculty_candidate_campus(unit, hit.url, hit.title, hit.site, ctx.policy)
            own_labels = tuple(util.norm_for_match(label) for label in institution_labels(unit))
            remaining = util.norm_for_match(text)
            for label in own_labels:
                remaining = remaining.replace(label, "")
            if (
                not campus or not institution or execution != institution
                or re.search(r"大学|研究所|其他院校|外部单位|university", remaining, re.I)
            ):
                return {}
            publisher = "academic_institution"
            team = util.norm_for_match(str((request.entity or {}).get("group_name") or ""))
            named = cls._target_name_in(text, request) or (
                len(team) >= 6 and team in util.norm_for_match(text)
            )
            subject_anchor = "named_research_subject" if named else "campus_publisher"
        if not publisher or (basis == "topic_unconfirmed" and subject_anchor in {
            "campus_publisher", "verified_issuer_website",
        }):
            return {}
        return {
            "id": util.make_id("CAN", request.card_id, SOURCE, hit.url),
            "url": hit.url, "source": SOURCE, "reason": reason, "publisher": publisher,
            "date": date.isoformat(), "review_basis": basis, "subject_anchor": subject_anchor,
            "title_terms": topic_terms(hit.title), "snippet_terms": topic_terms(hit.snippet),
        }

    @staticmethod
    def _doc_type(hit: SearchHit, source_id: str) -> DocType:
        if ANNUAL_REPORT_TITLE.search(hit.title) and "摘要" not in hit.title:
            return DocType.ANNUAL_REPORT
        if source_id in {"S14", "S15"}:
            return DocType.PATENT
        if source_id == "S16":
            return DocType.JOB_POST
        if source_id in {"S18", "S27", "S28"}:
            return DocType.STANDARD
        if source_id in {"S20", "S22", "S19"}:
            return DocType.PROJECT_RECORD
        if source_id == "S24" and any(term in hit.title for term in ("10-K", "20-F", "annual report")):
            return DocType.ANNUAL_REPORT
        if source_id in {"S09", "S10", "S21"} and any(
                word in hit.title for word in ("公告", "采购意向", "采购结果", "中标")):
            return DocType.PROCUREMENT_NOTICE
        if util.official_cn_domain_rank(hit.url) < 3:
            return DocType.NEWS
        return DocType.OTHER

    @classmethod
    def _rank_hits(cls, hits: list[SearchHit]) -> list[SearchHit]:
        seen: set[str] = set()
        unique: list[SearchHit] = []
        for hit in hits:
            key = util.url_key(hit.url) or hit.url
            if key in seen:
                continue
            seen.add(key)
            unique.append(hit)
        return unique

    def _domain_for(self, request: SearchRequest, source_id: str) -> str:
        return self.scopes.get(source_id, "")

    def _source_query(self, source_id: str, request: SearchRequest) -> str:
        """Build a source-aware query; templates replace the generic card phrasing."""
        name, unit = self._target_context(request)
        template = str(self._setting(source_id, "query_template") or "").strip()
        if template and (name or unit):
            values = {
                "name": name,
                "unit": unit,
                "query": request.query,
                "project_ref": str(request.filters.get("project_ref") or ""),
                "project_title": str(request.filters.get("project_title") or ""),
            }
            try:
                built = " ".join(template.format(**values).split())
            except (KeyError, IndexError, ValueError):
                built = ""
            if built:
                return built
        return self._apply_hints(source_id, request.query)

    @classmethod
    def _academic_procurement_query(cls, request: SearchRequest, source_id: str, buyer: str) -> str:
        _, unit = cls._target_context(request)
        query = util.nfkc(request.query)
        for label in sorted(set((*cls._target_names(request), buyer, unit)) - {""}, key=len, reverse=True):
            query = re.sub(rf'["“”]?{re.escape(label)}["“”]?', " ", query, flags=re.I)
        # The buyer searches are independent: the intent channel must not ask for
        # an award, and the announcement channel must still find open tenders.
        query = _PROCUREMENT_DISCOVERY_LABEL.sub(" ", query)
        terms = [term for term in query.split() if term.strip('“”"/／、＋+') not in {"", "公告", "意向"}]
        instrument = (request.entity.get("attrs") or {}).get("instrument")
        project_ref = request.filters.get("project_ref")
        context = " ".join(terms)
        for value in (instrument, project_ref):
            if isinstance(value, str) and value.strip() and value.strip() not in context:
                terms.append(value.strip())
        stage = "采购意向" if source_id == "S09" else "招标公告"
        return " ".join((f'"{buyer}"', *terms, stage))

    @staticmethod
    def _issuer_scope(request: SearchRequest) -> bool:
        scope = request.opportunity or {}
        entity = request.entity or {}
        legal_name = util.norm_for_match(str(entity.get("canonical_name") or ""))
        buyer = util.norm_for_match(str(scope.get("buyer") or ""))
        return bool(
            legal_name and scope.get("opportunity_type") == "research_task"
            and not any(scope.get(key) for key in (
                "parent_opportunity_id", "project_ref", "site", "lot_ref",
                "project_id", "project_no", "package_no",
            ))
            and buyer in {"", legal_name}
            and util.norm_for_match(str(scope.get("execution_unit") or "")) == legal_name
        )

    @classmethod
    def _securities_alias(
        cls, request: SearchRequest, ctx: ConnectorContext, source_id: str,
    ) -> SecuritiesAlias | None:
        scope = request.opportunity or {}
        entity = request.entity or {}
        route = request.filters.get("verified_industry_original") or {}
        use_alias = (
            route.get("kind") == "investment_archive" and request.card_id == "Q27"
            or route.get("kind") == "official_profile" and request.card_id == "Q08"
            and route.get("domain") != "gov.cn"
        )
        if (source_id != "S29" or request.track != "industry" or request.card_id in {"Q14", "Q15"}
                or not cls._issuer_scope(request)
                or ((route or request.filters.get("verified_evidence_followup")) and not use_alias)
                or not scope.get("opportunity_id") or not ctx.run_id
                or any(request.filters.get(key) for key in (
                    "verified_lot_scope", "verified_institution_procurement_scope",
                    "verified_academic_work",
                    "verified_q_coverage_revisit", "preserve_q30_query"))):
            return None
        finder = getattr(ctx.store, "list_observations", None)
        if not callable(finder):
            return None
        try:
            observations = finder(ctx.run_id, scope["opportunity_id"])
        except (StoreError, sqlite3.Error):
            return None
        return verified_securities_alias(entity, observations)

    def search(self, request: SearchRequest, ctx: ConnectorContext) -> ToolResult:
        guard = self.offline_guard(request, ctx)
        if guard is not None:
            return guard
        annual_queries = request.filters.get("funding_annual_queries") or ()
        if request.card_id == "Q05" and request.filters.get("verified_academic_funding_program") and annual_queries:
            attempts = []
            result = None
            for query in (*annual_queries, request.query):
                if result is not None and (ctx.reserve_request is None or not ctx.reserve_request()):
                    break
                result = self._search_once(dataclasses.replace(request, query=query), ctx,
                                           funding_annual=query != request.query)
                attempts.append({"query": query, "items": len(result.items), "requests": result.request_count,
                                 "status": result.status.value})
                if result.items or result.status == ObsStatus.BLOCKED:
                    break
            result.request_count = sum(attempt["requests"] for attempt in attempts)
            result.request.setdefault("discovery_routes", {}).setdefault("S29", {})["funding_attempts"] = attempts
            return result
        publisher = str(request.filters.get("verified_grant_publisher") or "")
        if (request.card_id != "Q05" or request.sources != ("S29",)
                or not request.filters.get("verified_grant_reference")
                or not official_grant_source(f"https://{publisher}/", ctx.policy, ctx.config)):
            return self._search_once(request, ctx)

        result = self._search_once(request, ctx, grant_publisher=publisher)
        first = {"mode": "official_publisher", "domain": publisher, "status": result.status.value,
                 "items": len(result.items), "requests": result.request_count,
                 "stop_reason": result.stop_reason}
        attempts = [first]
        if result.status is ObsStatus.EMPTY and ctx.reserve_request is not None:
            if ctx.reserve_request():
                fallback = self._search_once(request, ctx)
                attempts.append({"mode": "open_official", "domain": "", "status": fallback.status.value,
                                 "items": len(fallback.items), "requests": fallback.request_count,
                                 "stop_reason": fallback.stop_reason})
                fallback.request_count += result.request_count
                fallback.latency_ms += result.latency_ms
                result = fallback
            else:
                result.stop_reason = RC.P_BUDGET_EXHAUSTED
        result.retry_allowed = False
        result.request["discovery_routes"]["S29"]["grant_attempts"] = attempts
        return result

    def _search_once(self, request: SearchRequest, ctx: ConnectorContext,
                     *, grant_publisher: str = "", funding_annual: bool = False) -> ToolResult:
        sources = tuple(request.sources or self.source_ids)
        source_id = sources[0] if sources else "S29"
        domain = self._domain_for(request, source_id)
        payload = request.to_dict()
        query = request.query
        profile_host = str(request.filters.get("verified_profile_recovery_host") or "")
        industry_route = request.filters.get("verified_industry_original") or {}
        paper_title = str(request.filters.get("academic_reference_title") or "")
        named_grants = bool(request.filters.get("academic_named_grants"))
        grant_campuses: tuple[str, ...] = ()
        academic_program = str(request.filters.get("verified_academic_funding_program") or "")
        academic_construction = bool(request.filters.get("verified_academic_construction"))
        procurement_buyer = ""
        if source_id == "S29" and self._academic_identity_lookup(request) and not profile_host:
            name, unit = self._target_context(request)
            if name and unit:
                profile_term = "教师 研究方向" if util.has_cjk(f"{name}{unit}") else "faculty research profile"
                query = f"{name} {unit} {profile_term}"
        if source_id == "S11":
            names = self._target_names(request)
            if names:
                query = f"{names[-1]} {query}" if names[-1] not in query else query
            if not any(term in query for term in ("报告", "年报", "公告")):
                query += " 年度报告"
        request = dataclasses.replace(request, query=query)
        search_domain = self._search_domain(source_id)
        allow_hosts = self._allow_hosts(source_id)
        mode = str(self._setting(source_id, "search_mode", "domain") or "domain")
        institution_scope = request.filters.get("verified_institution_procurement_scope") or {}
        work_scope = request.filters.get("verified_academic_work") or {}
        grant_reference = ""
        grant_institution_route = False
        grant_institution_host = ""
        if request.card_id == "Q05" and source_id == "S29":
            grant_reference = request.filters.get("verified_grant_reference") or ""
            grant_institution_route = bool(request.filters.get("verified_grant_institution_route"))
            if grant_institution_route:
                grant_institution_host = str(request.filters.get("verified_grant_institution_host") or "")
        if institution_scope:
            domain = institution_scope["publisher_host"]
            search_domain = domain if institution_scope["stage"] == "outcome" else ""
            allow_hosts = tuple(institution_scope["campus_roots"])
            mode = "institution_procurement"
        elif profile_host:
            domain = search_domain = profile_host
            allow_hosts = (profile_host,)
            mode = "academic_profile_recovery"
        elif industry_route:
            if request.track != "industry" or not self._issuer_scope(request):
                return self.blocked(
                    "发行人原件追查仅适用于同一法人主机会",
                    stop_reason=RC.P_DEPENDENCY_UNMET,
                    request=payload,
                )
            mode = f"industry_{industry_route['kind']}"
            domain = search_domain = industry_route["domain"]
            allow_hosts = (domain,) if domain else ()
        elif paper_title:
            mode = "academic_reference"
        elif academic_program:
            mode = "academic_named_funding_program"
        elif named_grants and source_id in {"S29", "S05"}:
            from .academic_portal import campus_root
            from .institution_directory import InstitutionDirectoryConnector

            mode = "academic_named_grants"
            name, unit = self._target_context(request)
            directory = ctx.config.sources.get("S33") if ctx.config else None
            faculty = InstitutionDirectoryConnector.directory_for(directory.supports, "Q01", unit) if directory else ""
            confirmed_hosts = request.filters.get("verified_grant_discovery_hosts") or ()
            grant_campuses = tuple(util.distinct_ordered(filter(None, (
                *(campus_root(f"https://{host}/", ctx.policy) for host in confirmed_hosts),
                campus_root(faculty, ctx.policy),
            ))))
            if source_id == "S29":
                domain = grant_campuses[0] if grant_campuses else ""
                search_domain = domain if len(grant_campuses) == 1 else ""
                allow_hosts = (search_domain,) if search_domain else ()
                query = f"{name} {unit} 国家重点研发计划 项目负责人 立项"
            else:
                query = f"{name} {unit} 国家自然科学基金 项目 资助"
        elif grant_reference:
            mode = "verified_research_grant"
            if scoped_host := (grant_publisher or grant_institution_host):
                domain = search_domain = scoped_host
                allow_hosts = (scoped_host,)
        elif work_scope:
            mode = "verified_academic_work"
        elif request.filters.get("verified_q_coverage_revisit"):
            mode = "q_coverage_revisit"
        elif (request.track == "academic" and request.card_id == "Q14"
              and source_id in {"S09", "S10", "S29"}
              and not request.filters.get("verified_evidence_followup")
              and (procurement_buyer := str(request.opportunity.get("buyer")
                                            or self._target_context(request)[1]).strip())):
            mode = "academic_procurement_discovery"
            query = self._academic_procurement_query(request, source_id, procurement_buyer)
        elif request.filters.get("preserve_q30_query"):
            query = self._apply_hints(source_id, query)
        elif not request.filters.get("verified_evidence_followup"):
            query = self._source_query(source_id, request)
        alias = self._securities_alias(request, ctx, source_id)
        if alias and industry_route:
            # Use the site's own naming style and keep the ticker for exchange filings.
            name = str(request.entity["canonical_name"])
            query = query.replace(f'"{name}"', f'"{alias.short_name}"', 1)
            if industry_route["kind"] == "investment_archive":
                query = f"{alias.stock_code} {query}"
        elif alias:
            name = str(request.entity["canonical_name"])
            alias_query = query.replace(name, alias.short_name, 1)
            if alias.short_name not in alias_query:
                alias_query = f"{alias.short_name} {alias_query}"
            if not re.search(rf"(?<!\d){alias.stock_code}(?!\d)", alias_query):
                alias_query = f"{alias.stock_code} {alias_query}"
            query = alias_query
        payload["discovery_routes"] = {source_id: {
            "provider": self.provider.name, "domain": domain,
            "search_domain": search_domain, "allow_hosts": list(allow_hosts),
            "mode": mode,
            "query": query}}
        if alias:
            payload["discovery_routes"][source_id]["securities_alias"] = {
                "short_name": alias.short_name, "stock_code": alias.stock_code, "proof_url": alias.proof_url,
            }
        try:
            hits = self.provider.search(query, count=max(1, int(request.max_results or 10)),
                                        domain=search_domain)
        except (SearchAuthError, SearchQuotaExhaustedError) as exc:
            reason = search_access_reason(exc)
            result = blocked_result(
                self.name, str(exc), stop_reason=reason,
                per_source=per_source_statuses(sources, ObsStatus.BLOCKED,
                                                error=str(exc), limited=True),
                request=payload)
            result.request_count = int(exc.status is not None)
            result.retry_allowed = False
            return result
        except SearchRateLimitError as exc:
            return self._degraded(payload, sources, str(exc), "SEARCH_RATE_LIMITED")
        except SearchUnavailableError as exc:
            return self._degraded(payload, sources, str(exc), "SEARCH_UNAVAILABLE")
        except SearchError as exc:
            return self._degraded(payload, sources, str(exc), "SEARCH_ERROR")

        scored: list[tuple[int, SearchHit]] = []
        campus_host = self._registered_profile_host(request, ctx)
        identity_campuses = set()
        if self._academic_identity_lookup(request):
            from .academic_portal import campus_root, faculty_candidate_campus

            _, unit = self._target_context(request)
            identity_campuses = {root for hit in hits if (root := faculty_candidate_campus(
                unit, hit.url, hit.title, hit.site, ctx.policy))}
            if campus_host and (root := campus_root(f"https://{campus_host}/", ctx.policy)):
                identity_campuses.add(root)
        profile_fallbacks: set[str] = set()
        grant_profiles: set[str] = set()
        exchange_originals: set[str] = set()
        hint_terms = tuple(str(term).casefold() for term in
                           (self._setting(source_id, "query_hints") or ()) if str(term).strip())
        rejected = 0
        rejected_details: list[dict[str, Any]] = []
        pending_review: dict[str, dict[str, Any]] = {}

        def retain_candidate(hit: SearchHit, reason: str) -> bool:
            key = util.url_key(hit.url)
            if key in pending_review:
                return True
            if len(pending_review) >= max(MAX_CANDIDATES, request.max_results):
                return False
            candidate = self._review_candidate(
                hit, request, ctx, reason=reason, mode=mode, alias=alias,
            )
            if candidate:
                pending_review[key] = candidate
                return True
            return False

        for hit in hits:
            if not is_public_result(hit.url, ""):
                rejected += 1
                continue
            text = f"{hit.title} {hit.snippet}"
            if source_id == SOURCE and request.card_id in CARDS.get(request.track, ()):
                if instruction_in_candidate(text):
                    rejected += 1
                    rejected_details.append({
                        "source_id": source_id, "reason": "metadata_instruction",
                    })
                    continue
                if campus_life_title(util.nfkc(hit.title)):
                    rejected += 1
                    rejected_details.append({
                        "source_id": source_id, "reason": "campus_life_context",
                    })
                    continue
            host_match = bool(domain and self._host_matches(hit.url, (domain,)))
            if institution_scope:
                matched, reason = institution_procurement_candidate(
                    hit.url, hit.title, hit.snippet, institution_scope, ctx.policy)
                score = matched + (2 if host_match else 0) if matched else None
            elif grant_reference:
                has_number = util.citations_match_project_ref((text,), grant_reference)
                name, unit = self._target_context(request)
                compact = util.norm_for_match(text)
                grant_review = (named_grant_review(hit.url, ctx.config) and re.search(r"基金|资助", text)
                                and re.search(r"评审|批准|立项", text))
                institution_record = (grant_institution_route and name and unit
                                      and util.norm_for_match(name) in compact and util.norm_for_match(unit) in compact
                                      and re.search(r"基金|资助|立项|批准号", text))
                if (grant_publisher or grant_institution_host) and not host_match:
                    score, reason = None, "grant_publisher_outside_scoped_search"
                elif not official_grant_source(hit.url, ctx.policy, ctx.config):
                    score, reason = None, "grant_publisher_not_official"
                elif has_number:
                    score, reason = 12, ""
                elif grant_review or institution_record:
                    score, reason = 6, ""
                else:
                    score, reason = None, "grant_reference_unconfirmed"
            elif profile_host:
                label = re.split(r"[-–—_|｜·:：]", hit.title)
                named = any(util.norm_for_match(part) == util.norm_for_match(name)
                            for part in label for name in self._target_names(request))
                path = urlsplit(hit.url).path
                profile_path = re.search(r"/(?:faculty|people|szdw|szll|dsjy|jcrc|jzyg)[\w/-]*", path, re.I)
                faculty_record = re.search(r"课题组|研究组|研究方向|师资|科研队伍|faculty|research group", text, re.I)
                named = named or bool((profile_path or faculty_record) and self._target_name_in(text, request))
                score, reason = (12, "") if host_match and named else (None, "profile_scope_mismatch")
            elif industry_route:
                from ..industry_originals import industry_official_hit

                issuer = util.norm_for_match(self._target_context(request)[0])
                if industry_route["kind"] == "official_profile" and domain != "gov.cn":
                    expected_site = domain.removeprefix("www.")
                    host_match = host_match and util.domain_of(hit.url) == expected_site
                named = (self._target_name_in(text, request)
                         if industry_route["kind"] == "patent_method"
                         else bool(issuer and issuer in util.norm_for_match(text)))
                score = industry_official_hit(
                    industry_route["kind"], hit.url, hit.title, text,
                    named=named, issuer=issuer, alias=alias, policy=ctx.policy,
                ) if not domain or host_match else None
                reason = "" if score is not None else "industry_official_original_unconfirmed"
            elif paper_title:
                from .open_paper_methods import scholarly_title_key

                key = scholarly_title_key(paper_title)
                publisher = util.domain_of(hit.url)
                allowed = (ctx.policy is not None and ctx.policy.domain_allowed(hit.url)
                           and publisher in ctx.policy.get("academic_paper_publishers", ()))
                exact = key and scholarly_title_key(hit.title).startswith(key)
                score, reason = (12, "") if allowed and exact else (None, "paper_reference_mismatch")
            elif academic_program:
                from .academic_portal import faculty_candidate_campus, institution_mentioned

                _, unit = self._target_context(request)
                allowed = ctx.policy.domain_allowed(hit.url) and util.official_cn_domain_rank(hit.url) < 3
                awarded = re.search(r"获批|资助|立项|遴选|主持|年度|进展", text)
                related_unit = (institution_mentioned(unit, text)
                                or faculty_candidate_campus(unit, hit.url, hit.title, hit.site, ctx.policy))
                matched = (allowed and academic_program in text and awarded and related_unit
                           and self._target_name_in(text, request))
                annual_notice = (funding_annual and faculty_candidate_campus(unit, hit.url, hit.title, hit.site, ctx.policy)
                                 and re.search(r"国家自然科学基金(?:委|项目)?", text)
                                 and re.search(r"获得资助|获批(?:项目|名单|立项)|批准(?:立项|直接经费)|项目评审结果", text)
                                 and any(year in text for year in re.findall(r"\b20\d{2}\b", query)))
                score = 16 if matched and annual_notice else 13 if annual_notice else 10 if matched else None
                reason = "" if score else "funding_program_unconfirmed"
            elif academic_construction:
                team = str((request.entity or {}).get("group_name") or "")
                named = self._target_name_in(text, request) or (len(team) >= 6 and team in text)
                allowed = ctx.policy.domain_allowed(hit.url) and util.official_cn_domain_rank(hit.url) < 3
                action = re.search(r"立项|改造|试点|建设|采购|征集", text)
                score, reason = (12, "") if named and allowed and action else (None, "research_team_scope_unconfirmed")
            elif named_grants and source_id in {"S29", "S05"}:
                from .academic_portal import faculty_candidate_campus

                _, unit = self._target_context(request)
                program = (_GRANT_NSFC if source_id == "S05" else _GRANT_PROGRAM).search(text)
                award = _GRANT_AWARD.search(text)
                official = (official_grant_source(hit.url, ctx.policy, ctx.config)
                            and (not search_domain or host_match))
                named = self._target_name_in(text, request)
                profile = not _GRANT_AWARD.search(hit.title) and (
                    _GRANT_PROFILE.search(hit.title) or
                    not _GRANT_NOTICE.search(hit.title) and self._target_name_in(hit.title, request))
                score = None
                if named and official and program and award:
                    if profile:
                        registered = bool(grant_campuses and self._host_matches(hit.url, grant_campuses))
                        if faculty_candidate_campus(unit, hit.url, hit.title, hit.site, ctx.policy,
                                                    directory_verified=registered):
                            grant_profiles.add(hit.url)
                            score = 10 if _GRANT_NUMBER.search(text) else 7
                    elif _GRANT_NOTICE.search(hit.title):
                        score = 14 if host_match else 12
                reason = "" if score is not None else "named_grant_unconfirmed" if named else "target_name_missing"
            elif work_scope:
                if not academic_work_source(hit.url, work_scope, ctx.policy, ctx.config):
                    score, reason = None, "academic_work_publisher_not_official"
                elif not academic_work_matches(text, work_scope):
                    score, reason = None, "academic_work_anchor_unconfirmed"
                else:
                    score, reason = 12, ""
            elif procurement_buyer:
                from .academic_portal import faculty_candidate_campus

                host = util.domain_of(hit.url)
                official = (ctx.policy is not None and ctx.policy.domain_allowed(hit.url)
                            and (host.endswith(".gov.cn") or faculty_candidate_campus(
                                procurement_buyer, hit.url, hit.title, hit.site, ctx.policy)))
                buyer_key = util.norm_for_match(procurement_buyer).casefold()
                if not official:
                    score, reason = None, "procurement_publisher_not_official"
                elif buyer_key not in util.norm_for_match(text).casefold():
                    score, reason = None, "procurement_buyer_unconfirmed"
                elif not _PROCUREMENT_DISCOVERY_LABEL.search(hit.title):
                    score, reason = None, "procurement_notice_unconfirmed"
                else:
                    in_title = buyer_key in util.norm_for_match(hit.title).casefold()
                    score, reason = 8 + 2 * in_title + 2 * host_match, ""
            else:
                reason = ""
                if mode == "open":
                    if ctx.policy is not None and not ctx.policy.domain_allowed(hit.url):
                        rejected += 1
                        continue
                    keyword_match = any(term in text.casefold() for term in hint_terms)
                    if not (host_match or keyword_match):
                        rejected += 1
                        if self._host_matches(hit.url, allow_hosts):
                            retain_candidate(hit, "query_hint_missing")
                        continue
                elif not self._host_matches(hit.url, allow_hosts):
                    rejected += 1
                    continue
                score = self._relevance_score(hit, request, source_id)
                if (identity_campuses and campus_root(hit.url, ctx.policy) in identity_campuses
                        and self._target_name_in(text, request)):
                    if score is not None:
                        score += 3
                    elif re.search(r"/(?:faculty|people|szdw|szll|dsjy|jcrc|jzyg)", urlsplit(hit.url).path, re.I):
                        score = 9 if self._target_name_in(hit.title, request) else 6
                    elif not profile_fallbacks and self._registered_profile_title(
                            hit, request, util.domain_of(hit.url)):
                        score = 9
                        profile_fallbacks.add(hit.url)
                if score is not None and host_match:
                    score += 2
                if score is None and not profile_fallbacks and self._registered_profile_title(hit, request, campus_host):
                    score = 2
                    profile_fallbacks.add(hit.url)
            if score is None:
                reason = reason or self._relevance_reason(hit, request, source_id)
                securities = (securities_discovery_candidate(alias, hit.url, hit.title, hit.snippet)
                              if alias and reason == "target_name_missing" else None)
                if securities and securities.kind == "official_original":
                    exchange_originals.add(hit.url)
                    scored.append((5, hit))
                    continue
                rejected += 1
                if (
                    not securities and (not industry_route or not domain or host_match)
                    and retain_candidate(hit, reason)
                ):
                    continue
                parts = urlsplit(hit.url)
                public_url = parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1],
                                            query="", fragment="").geturl()
                detail = {
                    "source_id": source_id,
                    "title": util.clip(util.redact_pii(hit.title), 160),
                    "url": util.clip(util.redact_pii(public_url), 300),
                    "reason": reason,
                }
                if securities and securities.kind == "navigation_only":
                    detail.update(reason="issuer_alias_navigation_only",
                                  official_query=util.redact_pii(securities.official_query))
                rejected_details.append(detail)
                continue
            scored.append((score, hit))
        scored.sort(key=lambda pair: (-pair[0], util.official_cn_domain_rank(pair[1].url)))
        hits = self._rank_hits([hit for _score, hit in scored])
        payload["relevance_filtered"] = rejected
        if rejected_details:
            payload["relevance_rejected"] = rejected_details[:10]
        if pending_review:
            normal_urls = {util.url_key(hit.url) for hit in hits}
            review = [
                candidate for key, candidate in pending_review.items() if key not in normal_urls
            ]
            review.sort(key=lambda candidate: candidate["review_basis"] == "topic_unconfirmed")
            if review:
                payload[POOL] = review[:MAX_CANDIDATES]
        if not hits:
            return self.empty(
                per_source={sid: source_status(sid, ObsStatus.EMPTY, count=0,
                                               error=f"relevance_filtered={rejected}")
                            for sid in sources},
                request=payload)
        from ...runtime.retrieval_relevance import is_directory_listing_url, is_polluted_web_hit

        person_names = tuple(
            v for v in (
                str(request.entity.get("canonical_name") or "").strip(),
                *(str(a).strip() for a in (request.entity.get("aliases") or ()) if a),
            ) if v
        )
        items = []
        polluted_rejected = 0
        for rank, hit in enumerate(hits, start=1):
            host = urlsplit(hit.url).hostname or ""
            if (not paper_title and not procurement_buyer and not grant_reference
                    and (is_directory_listing_url(hit.url)
                         or is_polluted_web_hit(hit.url, hit.title, hit.snippet, person_names=person_names))):
                polluted_rejected += 1
                continue
            preferred = bool(domain and self._host_matches(hit.url, (domain,)))
            identifiers = {"provider": self.provider.name, "host": host,
                           "discovery_domain": domain, "search_mode": mode,
                           "host_match": preferred}
            if mode == "open" and not preferred:
                identifiers["substitute"] = "open_web"
            if hit.url in profile_fallbacks:
                identifiers["discovery_route"] = "registered_campus_profile"
            if hit.url in grant_profiles:
                identifiers["discovery_route"] = "academic_grant_profile_navigation"
            if hit.url in exchange_originals and alias:
                identifiers.update(discovery_route="verified_securities_alias",
                                   issuer_short_name=alias.short_name, stock_code=alias.stock_code,
                                   identity_proof_url=alias.proof_url)
            if grant_reference:
                identifiers.update(discovery_route="verified_grant_number", grant_reference=grant_reference)
                identifiers["grant_reference_in_snippet"] = util.citations_match_project_ref(
                    (f"{hit.title} {hit.snippet}",), grant_reference)
                if grant_publisher:
                    identifiers["grant_publisher_route"] = grant_publisher
                if grant_institution_host:
                    identifiers["grant_campus_root"] = grant_institution_host
            if academic_program:
                identifiers["funding_program"] = academic_program
            scope = "institution_lead" if procurement_buyer else self._candidate_scope(hit, request)
            if scope:
                identifiers["candidate_scope"] = scope
            if ctx.policy is not None and not ctx.policy.domain_allowed(hit.url):
                identifiers["read_access"] = "domain_restricted"
            items.append(build_item(
                title=hit.title or hit.url,
                url=hit.url,
                publisher=hit.site or host,
                source_id=source_id,
                source_family=f"web:{host}",
                publish_date=hit.published_at,
                event_date=hit.published_at,
                doc_type=(DocType.PAPER if paper_title else DocType.PROCUREMENT_NOTICE
                          if procurement_buyer else self._doc_type(hit, source_id)),
                access_level=AccessLevel.METADATA,
                snippet=util.clip(hit.snippet, 1200),
                rank=rank,
                identifiers=identifiers,
                raw={**dict(hit.raw or {}), "provider": self.provider.name},
            ))
        if polluted_rejected:
            payload["polluted_filtered"] = polluted_rejected
        if not items:
            return self.empty(
                per_source={sid: source_status(sid, ObsStatus.EMPTY, count=0,
                                               error=f"polluted_filtered={polluted_rejected}")
                            for sid in sources},
                request=payload)
        if len(items) > 1 and all(
            item.doc_type not in {DocType.PROCUREMENT_NOTICE.value, DocType.PAPER.value}
            for item in items
        ):
            from ...runtime.retrieval_relevance import cluster_near_duplicates

            kept = cluster_near_duplicates([item.title for item in items], threshold=0.90)
            if len(kept) < len(items):
                payload["near_duplicate_filtered"] = len(items) - len(kept)
                items = [items[idx] for idx in kept]
        per_source = {
            sid: source_status(sid, ObsStatus.OK, count=len(items), latency_ms=0)
            for sid in sources
        }
        return self.ok(items=items, per_source=per_source, request=payload)

    def _degraded(self, request: Mapping[str, Any], sources: tuple[str, ...],
                  error: str, stop_reason: str) -> ToolResult:
        return self.degraded(
            error,
            per_source=per_source_statuses(sources, ObsStatus.DEGRADED,
                                            error=error, limited=False),
            request=request,
            stop_reason=stop_reason)

    def read(self, request: ReadRequest, ctx: ConnectorContext) -> ToolResult:
        return self.blocked(
            "公开网页检索返回的 URL 由 read_document 读取原件",
            stop_reason="READ_NOT_SUPPORTED",
            per_source=per_source_statuses(self.source_ids, ObsStatus.BLOCKED,
                                            limited=True))


__all__ = ["BochaSearchConnector", "UNIT_SCOPE_CARDS"]
