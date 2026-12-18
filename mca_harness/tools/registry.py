"""工具注册表：策略校验、幂等、预算、重试、逐源分派与观察落账。

契约见 ``docs/CONTRACTS.md`` §4.3 与 Lead 的运行时接线约定：

* ``execute(task, opportunity, entity, *, now=None) -> ExecutionResult``；
* 动作/工具/域白名单校验失败 → ``blocked`` 观察（``stop_reason`` 用 ``P_*`` 理由码），
  不抛未处理异常；
* ``store.claim_idempotency`` 去重：重复任务返回 ``status=empty``、
  ``stop_reason=RC.P_DUPLICATE_TASK`` 的观察，且不再计预算；
* **每次实际请求（含重试）**调用 ``store.add_budget(run_id, opportunity_id,
  "requests", 1)``，超预算返回 ``P_*_EXHAUSTED`` / ``RC.P_BUDGET_EXHAUSTED``；
* 按来源分派连接器，``degraded`` 有界重试一次并计数；
* ``offline_only=True`` 时所有**检索**来源一律路由到 offline 连接器（fixtures 回放），
  绝不调用 live 连接器/网络；
* ``observation_id = make_id("TO", run_id, task_id, 序号)``。

观察本身不在此处落账：运行时的 ``store.record_observation`` 会把观察、文档正文与
检查点放进同一事务（技术设计 §7.2）。
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from copy import copy
from dataclasses import replace
from typing import Any, Iterable, Mapping, Sequence

from .. import util
from ..domain import (
    AccessLevel,
    ClaimStatus,
    DocType,
    DocumentVersion,
    Entity,
    ObsStatus,
    ObservationItem,
    Opportunity,
    QueryTask,
    RC,
    Support,
    ToolObservation,
    to_jsonable,
)
from ..errors import BlockedSource, ContractError, PolicyDenied, StoreError, ToolError
from ..events import Event, EventType
from ..experiment_review import PROBE_CARD, find_experiment_focus
from ..runtime.async_runtime import RunCancelled
from ..runtime.candidate_review import (
    CARDS, HARD_STOP, KIND, MAX_CANDIDATES, POOL, SOURCE,
    candidate_read_blocked, eligible_candidates,
    public_candidate_url,
)
from ..runtime.policy import full_q_coverage
from ..runtime.q_coverage import coverage_revisit_sources
from ..runtime.scheduling import (
    DispatchDeadlineReached, Scheduling, release_unsent_request, request_scope, request_source,
    reserve_external_request, unsent_request,
)
from .connectors.bocha import academic_work_matches, academic_work_source, official_grant_source
from .connectors.procurement import (
    institution_procurement_anchor, institution_procurement_candidate,
    institution_procurement_read_binding, notice_anchor, procurement_attachment_binding,
)
from .base import (
    ALLOWED_ACTIONS,
    PAPER_CONNECTOR_TYPES,
    TOOL_READ_DOCUMENT,
    TOOL_SEARCH_PAPERS,
    TOOL_SEARCH_RECORDS,
    ConnectorContext,
    ExecutionResult,
    HttpRequest,
    HttpResponse,
    ReadRequest,
    SearchRequest,
    SourceStatus,
    ToolDocument,
    ToolResult,
    aggregate_results,
    blocked_result,
    combine_status,
    dedupe_documents,
    finalize_documents,
    make_result,
    retryable,
    source_status,
    stop_reason_for,
    summarize_errors,
)

#: 幂等去重的 kind 名称（写入 dedup 表）。
IDEMPOTENCY_KIND = "tool_call"

_DEFAULT_REQUESTS_PER_OPPORTUNITY = 12
_DEFAULT_REQUESTS_PER_RUN = 600
_RETRY_DELAY_SECONDS = 1.0
_BOCHA_FAILURES = frozenset({
    "SEARCH_QUOTA_EXHAUSTED", "SEARCH_AUTH_REQUIRED", "SEARCH_ADMISSION_DENIED",
    "SEARCH_RATE_LIMITED", "SEARCH_UNAVAILABLE", "SEARCH_ERROR",
})
_WEB_SEARCH_ALTERNATIVES = {
    ("academic", "Q01"): ("S33",),
    ("academic", "Q05"): ("S33",),
    ("academic", "Q06"): ("S03",),
    ("academic", "Q26"): ("S08",),
    ("industry", "Q08"): ("S36",),
    ("industry", "Q14"): ("S37", "S35", "S34"),
    ("industry", "Q15"): ("S37", "S35", "S34"),
    ("industry", "Q26"): ("S37", "S35", "S34"),
}
_ACADEMIC_WORK_CARDS = {"official_project": "Q05", "field_trial": "Q03", "project_procurement": "Q14",
                        "procurement_original": "Q27", "paper_procurement": "Q14"}
_ACADEMIC_RESOURCE_TOPICS = {"paper_instrument_topic": "shared_instrument",
                             "grant_shared_instrument": "shared_instrument",
                             "grant_equipment_budget": "equipment_budget"}


class ToolRegistry:
    """本批可调用工具集合 + 执行器。"""

    def __init__(self, config, policy, store, connectors: Mapping[str, Any], *,
                 offline_only: bool = False, sleep=time.sleep, paper_archive=None,
                 scheduling: Scheduling | None = None, transport_accounting: bool = False) -> None:
        self.config = config
        self.policy = policy if policy is not None else getattr(config, "policy", None)
        self.store = store
        self.connectors: dict[str, Any] = dict(connectors or {})
        self.offline_only = bool(offline_only)
        self.transport_accounting = transport_accounting and not self.offline_only
        self.paper_archive = paper_archive
        config_get = getattr(getattr(config, "thresholds", None), "get", None)
        self.scheduling = scheduling or Scheduling.load(
            config_get("scheduling") if callable(config_get) else None,
        )
        self._sleep = sleep or (lambda _seconds: None)
        self._seq_fallback: dict[str, int] = {}
        # 来源 → 检索连接器（同名工具可有多个适配器，按注册顺序确定）
        self._by_source: dict[str, Any] = {}
        for key in sorted(self.connectors):
            connector = self.connectors[key]
            for source_id in getattr(connector, "source_ids", ()) or ():
                self._by_source.setdefault(str(source_id), connector)
        self._offline_connectors = [
            connector for key in sorted(self.connectors)
            for connector in [self.connectors[key]]
            if str(getattr(connector, "connector_type", "")) == "offline"
        ]

    # ================================================================== #
    # capability / resolution
    # ================================================================== #
    def capability_snapshot(self) -> dict:
        """本批工具能力快照：工具名、适配器、支持来源、访问条件。"""
        tools: dict[str, dict] = {}
        connectors: dict[str, dict] = {}
        for key in sorted(self.connectors):
            connector = self.connectors[key]
            name = str(getattr(connector, "name", key))
            try:
                capability = dict(connector.capability())
            except Exception as exc:  # pragma: no cover - defensive
                capability = {"tool": name, "error": f"capability() failed: {exc}"}
            # capability flags are part of the transport contract even when a
            # connector overrides capability() for its source-specific fields
            for flag_name, default in (("transport", "sync"), ("cancellable", False),
                                       ("supports_stream", False), ("timeout", None)):
                value = capability.get(flag_name, getattr(connector, flag_name, default))
                capability[flag_name] = default if callable(value) else value
            entry = tools.setdefault(name, {"tool": name, "available": True, "connectors": []})
            entry["connectors"].append({"id": key, **capability})
            connectors[key] = {"tool": name, **capability}
        sources: dict = {}
        snapshot_fn = getattr(self.config, "tool_capability_snapshot", None)
        if callable(snapshot_fn):
            try:
                sources = dict(snapshot_fn())
            except Exception:  # pragma: no cover - defensive
                sources = {}
        for source_id, declaration in sources.items():
            connector = self._offline_connector() if self.offline_only else self._connector_for_source(source_id)
            if connector is None:
                continue
            declaration["declared_connector"] = declaration.get("connector")
            declaration["connector"] = connector.connector_type
            provider = getattr(connector, "provider", None)
            if provider is not None:
                declaration["provider"] = provider.name
                declaration["credential_configured"] = bool(provider.api_key)
                domain = getattr(connector, "scopes", {}).get(source_id)
                if domain:
                    declaration["scope_domain"] = domain
        return {
            "offline_only": self.offline_only,
            "tools": tools,
            "connectors": connectors,
            "sources": sources,
        }

    def tool_names(self) -> list[str]:
        names = {str(getattr(connector, "name", "")) for connector in self.connectors.values()}
        names.discard("")
        allowlist = set(self._tool_allowlist())
        if allowlist:
            names &= allowlist
        return sorted(names)

    def resolve_tool(self, card_id: str, sources: tuple[str, ...]) -> str:
        """学术类来源（openalex/crossref/paper_mcp）→ search_papers，其余 → search_records。"""
        resolved = tuple(sources or ())
        if not resolved and card_id:
            try:
                resolved = tuple(self.config.card(card_id).source_ids)
            except Exception:
                resolved = ()
        for source_id in resolved:
            connector_type = self._source_connector_type(source_id)
            if connector_type in PAPER_CONNECTOR_TYPES:
                return TOOL_SEARCH_PAPERS
        return TOOL_SEARCH_RECORDS

    def historical_papers(self, opportunity, entity, observations, *, doi: str = ""):
        """Return reusable originals for DOI leads that still lack a current body."""
        if self.paper_archive is None or self.store is None or opportunity is None or entity is None:
            return ()
        from .connectors.open_paper_methods import normal_doi

        cutoff = self.store.get_run(opportunity.run_id).cutoff_date
        present = {normal_doi(doc.identifiers.get("doi")) for obs in observations for doc_id in obs.document_ids
                   if (doc := self.store.find_document(doc_id)) is not None and doc.run_id == opportunity.run_id
                   and doc.access_level in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}}
        return tuple(paper for paper in self.paper_archive.find(opportunity, entity, observations,
                     config=self.config, cutoff=cutoff, doi=doi) if paper.doi not in present)

    # ================================================================== #
    # execute
    # ================================================================== #
    def execute(self, task: QueryTask, opportunity, entity, *,
                now: str | None = None) -> ExecutionResult:
        now = now or util.utc_now_iso()
        started = time.perf_counter()
        # 1) 结构 / 动作 / 工具 / 域白名单（失败 → blocked 观察，不抛异常）
        try:
            plan = self._plan(task, opportunity, entity)
        except PolicyDenied as exc:
            return self._early_blocked(task, exc, now=now, started=started)
        except ContractError as exc:
            denied = PolicyDenied(str(exc), detail={"reason_code": RC.P_ACTION_INVALID})
            return self._early_blocked(task, denied, now=now, started=started)

        historical = self._historical_read(task, plan, opportunity, entity, now=now, started=started)
        if historical is not None:
            return historical

        # 2) 预算预检（Lead 集成修 3）：剩余不足以覆盖本任务全部计划请求时，
        #    直接返回 blocked 观察，不占用幂等键、不发出任何请求；
        #    已成功执行的观察不写预算停止原因。
        if self._budget_precheck(plan, task):
            return self._budget_blocked_result(task, plan, now=now, started=started)

        # 3) 幂等去重：重复任务不执行、不计预算（Lead 约定 status=empty）
        deduped = self._dedupe(task, plan, now=now, started=started)
        if deduped is not None:
            return deduped

        # 4) 执行（预算按每次实际请求计数）
        ctx = ConnectorContext(
            config=self.config,
            policy=self.policy,
            store=self.store,
            now=now,
            run_id=str(getattr(task, "run_id", "") or ""),
            offline_only=self.offline_only,
        )
        if plan.action == "read":
            return self._execute_read(task, plan, ctx, now=now, started=started)
        return self._execute_search(task, plan, ctx, now=now, started=started)

    def _historical_read(self, task, plan, opportunity, entity, *, now: str, started: float):
        if plan.action != "read":
            return None
        cache_only = task.params.get("historical_paper") is True
        if self.paper_archive is None and not cache_only:
            return None
        from .connectors.open_paper_methods import normal_doi

        request = plan.request
        doi = normal_doi(request.document_ref)
        paper = None
        if (request.source_id == "S39" and doi and not request.project_scope and self.store is not None
                and not request.fixture_id and opportunity is not None and opportunity.run_id == task.run_id
                and opportunity.opportunity_id == task.opportunity_id):
            observations = self.store.list_observations(task.run_id, task.opportunity_id)
            candidates = self.historical_papers(opportunity, entity, observations, doi=doi)
            paper = next((item for item in candidates if not cache_only
                          or util.url_key(item.document.url) == util.url_key(request.url)), None)
        if paper is None and not cache_only:
            return None
        deduped = self._dedupe(task, plan, now=now, started=started)
        if deduped is not None:
            return deduped
        status = ObsStatus.OK if paper else ObsStatus.EMPTY
        error = "" if paper else "本地历史论文复用未通过 DOI、主体、发布日期或正文指纹校验"
        documents = (paper.for_run(task.run_id),) if paper else ()
        result = make_result(task.tool, status, documents=documents,
                             request={"historical_original": paper.scope} if paper else {}, request_count=0,
                             per_source={request.source_id: source_status(request.source_id, status,
                                         error=error, count=len(documents))}, error=error)
        return self._finalize(task, plan, result, documents=documents, now=now, started=started, retry_count=0)

    # ================================================================== #
    # planning / validation
    # ================================================================== #
    def _plan(self, task: QueryTask, opportunity, entity) -> "_Plan":
        if task is None:
            raise ContractError("task is None")
        allowed_tools = set(self.tool_names())
        if not task.tool:
            raise PolicyDenied("任务缺少工具名", detail={"reason_code": RC.P_TOOL_NOT_ALLOWED})
        if task.tool not in allowed_tools:
            raise PolicyDenied(
                f"工具不在本批白名单: {task.tool}（可用: {sorted(allowed_tools)}）",
                detail={"reason_code": RC.P_TOOL_NOT_ALLOWED},
            )
        action = self._action_of(task)
        if action not in ALLOWED_ACTIONS:
            raise PolicyDenied(
                f"动作不在白名单: {action}", detail={"reason_code": RC.P_ACTION_INVALID})
        if not str(task.idempotency_key or "").strip():
            raise PolicyDenied("任务缺少幂等键", detail={"reason_code": RC.P_ACTION_INVALID})
        if int(task.budget_requests or 0) < 1:
            raise PolicyDenied("budget_requests 必须 >= 1",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        if int(task.query_version or 0) < 1:
            raise PolicyDenied("query_version 必须 >= 1",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        if action == "read":
            return self._plan_read(task, opportunity, entity)
        return self._plan_search(task, opportunity, entity)

    def _plan_search(self, task: QueryTask, opportunity, entity) -> "_Plan":
        card = self._card(task)
        params = dict(task.params or {})
        gap_source_followup = params.get("gap_source_followup")
        q_first_source = params.get("q_first_source")
        if q_first_source and (
            tuple(task.sources) != (q_first_source,) or q_first_source not in card.source_ids
            or opportunity is None or not full_q_coverage(self.config, opportunity)
        ):
            raise PolicyDenied("首查换入口须对应本次全卡核验中该卡的登记来源",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        if gap_source_followup and (
            len(task.sources) != 1 or task.sources[0] not in card.source_ids
            or not self.store or not any(
                gap.gap_id == gap_source_followup and card.card_id in gap.suggested_cards
                for gap in self.store.list_gaps(task.opportunity_id, task.run_id, status="open")
            )
        ):
            raise PolicyDenied("补查来源需对应仍待核的问题和该卡已登记来源",
                               detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        single_revisit = bool(params.get("q_coverage_revisit"))
        if single_revisit and (len(task.sources) != 1
                               or task.sources[0] not in coverage_revisit_sources(self.config, card)):
            raise PolicyDenied("定向补查须指定可按原查询词检索的唯一来源",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        scope = self._opportunity_context(opportunity, params)
        probe_query = ""
        if "experiment_probe" in params:
            probe = params["experiment_probe"]
            origin = (self._linked_original(task, probe.get("document_id"))
                      if isinstance(probe, Mapping) and card.card_id == PROBE_CARD
                      and str(getattr(opportunity, "track", "")) == "academic" else None)
            focus = (find_experiment_focus(
                self.store.list_observations(task.run_id, task.opportunity_id),
                {origin.document_id: origin}, self.store.get_document_text,
                cutoff=self.store.get_run(task.run_id).cutoff_date, document_id=origin.document_id)
                if origin else None)
            if focus and getattr(entity, "primary_unit", ""):
                source, probe_query = focus.route(probe.get("phase", ""), name=entity.canonical_name,
                                                  unit=entity.primary_unit, gap=probe.get("gap", ""),
                                                  batch=probe.get("batch", ""))
            if not probe_query or tuple(task.sources) != (source,) or source not in card.source_ids:
                raise PolicyDenied("实验运行补查须绑定本机会的已回读论文、样品与检索入口",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        procurement = None
        lot_scope = {}
        institution_scope = {}
        followup = params.get("evidence_followup")
        kind = str(followup.get("kind") or "") if isinstance(followup, Mapping) else ""
        funding_profile = kind == "project_number" and followup.get("funding_profile") is True
        work_scope = {}
        paper_need = kind == "paper_gap_lead"
        followup_original = (self._linked_original(
            task, followup.get("origin_document_id"),
            allow_undated=funding_profile or kind == "named_funding_program" or paper_need,
        ) if task.sources and isinstance(followup, Mapping)
            and (paper_need or card.card_id in {"Q03", "Q04", "Q05", "Q14", "Q27"}) else None)
        if paper_need:
            from ..academic_papers import paper_need_quote

            quotes = followup.get("quotes")
            source = tuple(task.sources)
            original_text = (self.store.get_document_text(followup_original.document_id) or ""
                             if followup_original else "")
            if (followup_original is None or str(getattr(opportunity, "track", "")) != "academic"
                    or source not in {("S29",), ("S40",)} or source[0] not in card.source_ids
                    or not isinstance(quotes, (list, tuple))
                    or not any(paper_need_quote(
                        followup_original, original_text, quote, followup.get("identifier"),
                    ) for quote in quotes)):
                raise PolicyDenied("论文需求线索须关联本机会已读原句和该卡已登记来源",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        if kind in _ACADEMIC_WORK_CARDS:
            work_scope = self._verified_academic_work(task, followup, followup_original, opportunity, entity)
            if not work_scope:
                raise PolicyDenied("项目或现场补查须来自本机会已回读的官方原件及明确项目题名或现场标识",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        academic_program = ""
        if kind == "named_funding_program":
            academic_program = self._verified_funding_program(task, followup, followup_original, opportunity, entity)
            if not academic_program or card.card_id != "Q05" or tuple(task.sources) != ("S29",):
                raise PolicyDenied("资助类别追查须绑定本机会的官方原件", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        industry_route = {}
        if kind == "industry_original":
            industry_route = self._verified_industry_route(task, followup, opportunity, entity)
        discovery = params.get("academic_discovery") or {}
        if not isinstance(discovery, Mapping) or str(getattr(opportunity, "track", "")) != "academic":
            discovery = {}
        discovery_kind = discovery.get("kind")
        exact_evidence_followup = bool(paper_need or industry_route or work_scope or (
            followup_original is not None and card.card_id in {"Q04", "Q05"}))
        grant_reference = grant_publisher = ""
        grant_campus = {}
        grant_institution = {}
        if card.card_id == "Q05" and kind == "project_number":
            grant_reference, grant_publisher = self._verified_grant_reference(
                task, followup, followup_original, entity=entity,
                route_publisher=(not self.offline_only and followup.get("stage") != "grant_institution"
                                 and "S29" in (task.sources or ())
                                 and self.config.thresholds.get("qualification.official_grant_routing", False)),
            )
            if not grant_reference:
                raise PolicyDenied("资助编号补查需要本机会已回读原件中的同一项目编号",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            if followup.get("stage") == "grant_campus":
                grant_campus = self._verified_grant_campus(task, followup, grant_reference, opportunity, entity)
                if not grant_campus:
                    raise PolicyDenied("院系资助原件补查须绑定本机会已回读的同校教师主页",
                                       detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            elif followup.get("stage") == "grant_institution" and followup.get("campus_document_id"):
                grant_institution = self._verified_grant_campus(task, followup, grant_reference, opportunity, entity)
                if not grant_institution:
                    raise PolicyDenied("定向依托单位检索须绑定本机会已回读的同校教师主页",
                                       detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        if kind in _ACADEMIC_RESOURCE_TOPICS:
            if not self._academic_resource_scope(task, followup, followup_original, opportunity, entity):
                raise PolicyDenied("仪器补查须沿回读的论文方法、题名或已核的同编号项目查找",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            if kind == "grant_equipment_budget":
                grant_reference = str(followup["identifier"])
        if card.card_id == "Q15":
            if params.get("procurement_scope") == "institution":
                institution_scope = self._institution_procurement_scope(task, opportunity, entity)
                if not institution_scope:
                    raise PolicyDenied("机构采购补查需要本机会回读的官方原件和明确编号",
                                       detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            else:
                procurement = self._procurement_anchor(task, opportunity, entity, params)
            lot_scope = self._verified_lot_scope(task, opportunity)
            if params.get("lot_origin_document_id") and not lot_scope:
                raise PolicyDenied("履约查询必须绑定同标包的原件和已核事件",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            if institution_scope:
                scope.update(buyer=institution_scope["buyer"], project_ref=institution_scope["project_ref"])
            elif procurement is not None:
                scope.update(buyer=procurement.buyer, project_ref=procurement.project_ref)
            else:
                scope.update(buyer=str(getattr(opportunity, "buyer", "") or "").strip(),
                             project_ref=str(getattr(opportunity, "project_ref", "") or "").strip())
            if not scope["buyer"] or not scope["project_ref"]:
                raise PolicyDenied("Q15 需要先核实采购人和项目或包号",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        sources = ("S29",) if institution_scope else tuple(task.sources or card.source_ids or ())
        automatic_source_routing = not (
            self.offline_only or exact_evidence_followup or single_revisit or gap_source_followup
            or q_first_source)
        if (automatic_source_routing and card.card_id == "Q14"
                and str(getattr(opportunity, "track", "")) == "academic" and "S29" in card.source_ids
                and sources and set(sources) <= {"S34", "S35", "S37"}):
            sources = ("S29",)
        regional_project = ""
        named_grants = (automatic_source_routing
                        and str(getattr(opportunity, "track", "")) == "academic" and card.card_id == "Q05"
                        and "S29" in sources and "S05" in card.source_ids
                        and not any((params.get("filters") or {}).get(key)
                                    for key in ("project_title", "project_ref", "origin_document_id"))
                        and not re.search(r"\b(?:\d{8}|\d{4}[A-Z]{2,4}\d{3,6})\b",
                                          str(params.get("query") or ""))
                        and not str(getattr(opportunity, "project_ref", "") or ""))
        if named_grants:
            sources = tuple(dict.fromkeys((*sources, "S05")))
        if automatic_source_routing and card.card_id == "Q05" and "S43" in card.source_ids:
            from .connectors.regional_projects import project_hint

            regional_project = project_hint(self._as_dict(entity).get("material_direction"))
            if regional_project:
                sources = ("S43",)
            elif named_grants or not task.sources or "S38" not in task.sources:
                sources = tuple(dict.fromkeys((*sources, "S43")))
        traced_scope = {}
        if "S41" in sources or ("S42" in sources and not lot_scope):
            traced_scope = self._project_scope_for(task, opportunity, entity)
            if not traced_scope:
                sources = tuple(sid for sid in sources if sid not in ("S41", "S42"))
        if automatic_source_routing and card.card_id == "Q04" and "S40" in card.source_ids:
            sources = tuple(dict.fromkeys((*sources, "S40")))
        historical_search = (sources == ("S37",) and card.card_id == "Q14"
                             and bool((params.get("filters") or {}).get("project_origin_date")))
        exact_publisher_followup = sources == ("S37",) and card.card_id == "Q15" and procurement is not None
        if (not (self.offline_only or single_revisit or historical_search or q_first_source
                 or exact_publisher_followup or lot_scope)
                and card.card_id in {"Q14", "Q15"}
                and str(getattr(opportunity, "track", "")) == "industry"):
            publishers = tuple(sid for sid in ("S37", "S35", "S34") if sid in card.source_ids)
            sources = (*publishers, *(source for source in sources if source not in publishers))
        if not sources:
            raise PolicyDenied(
                f"{task.card_id} 未声明可用来源",
                detail={"reason_code": RC.P_ACTION_INVALID})
        if ("S33" in (card.source_ids or ()) and task.tool == TOOL_SEARCH_RECORDS
                and not (regional_project or exact_evidence_followup or single_revisit
                         or discovery_kind in {"profile", "team_profile", "team_campus"}
                         or gap_source_followup)):
            from .connectors.institution_directory import InstitutionDirectoryConnector

            directory_source = self._source_decl("S33")
            unit = str(getattr(entity, "primary_unit", None) or
                       getattr(opportunity, "execution_unit", None) or "")
            applicable = (not self.offline_only and str(getattr(opportunity, "track", "")) == "academic"
                          and directory_source is not None and InstitutionDirectoryConnector.applicable(
                              directory_source.supports, card.card_id, unit))
            other_sources = tuple(sid for sid in sources if sid != "S33")
            # Named funding already has a campus and an issuer lane; run an independent
            # campus directory here only if it supplies a registered project index.
            if directory_source is not None and (named_grants or (card.card_id == "Q04" and "S08" in sources)):
                applicable = bool(InstitutionDirectoryConnector.directory_for(directory_source.supports, card.card_id, unit))
            sources = (("S33", *other_sources) if applicable else other_sources or
                       tuple(sid for sid in card.source_ids if sid != "S33"))
        if not self.offline_only and "S08" in sources and self._source_connector_type("S08") == "shared_instrument":
            from .connectors.shared_instrument import SharedInstrumentConnector

            unit = str(getattr(entity, "primary_unit", "") or getattr(opportunity, "execution_unit", ""))
            inventory = self.config.source("S08").supports
            # The site's open catalog is a Q04 route. Do not run the same
            # campus portal discovery for general Q03 paper/batch queries.
            if (str(getattr(opportunity, "track", "")) != "academic"
                    or not SharedInstrumentConnector.applicable(inventory, card.card_id, unit)
                    or (card.card_id == "Q03" and inventory.get("discover_official")
                        and not (params.get("filters") or {}).get("instrument_terms")
                        and len(sources) > 1)):
                sources = tuple(sid for sid in sources if sid != "S08")
        if "S38" in sources:
            filters = params.get("filters") or {}
            if not filters.get("project_title") or not filters.get("origin_document_id"):
                sources = tuple(sid for sid in sources if sid != "S38")
        if "S39" in sources and not any((params.get("filters") or {}).get(key) for key in ("doi", "pmcid", "paper_title")):
            sources = tuple(sid for sid in sources if sid != "S39")
        unknown = [sid for sid in sources if not self._source_known(sid)]
        if unknown:
            raise PolicyDenied(
                f"来源不在本批配置: {unknown}", detail={"reason_code": RC.P_POLICY_DENIED})
        query = (probe_query or (industry_route["query"] if industry_route else
                                 self._query_for(task, card, opportunity, entity, params)))
        if kind == "project_procurement":
            from ..runtime.academic_seeds import project_procurement_query

            query = project_procurement_query(work_scope["identifier"], work_scope["person"],
                                              work_scope["institution"], work_scope["stage"])
        elif kind == "procurement_original":
            query = f'"{work_scope["notice_title"]}" 采购公告 合同公告'
        academic_construction = (str(getattr(opportunity, "track", "")) == "academic" and card.card_id == "Q27"
                                 and not work_scope and not single_revisit)
        if academic_construction or academic_program:
            scholar = str(getattr(entity, "canonical_name", "") or "")
            unit = str(getattr(entity, "primary_unit", "") or "")
            if academic_program:
                from ..runtime.academic_seeds import funding_program_lookup_query

                query = funding_program_lookup_query(scholar, unit, academic_program,
                                                     followup.get("award_year", ""))
            elif scholar and scholar not in query:
                query = f'"{scholar}" {query}'
        if named_grants:
            scholar = str(getattr(entity, "canonical_name", "") or "")
            unit = str(getattr(entity, "primary_unit", "") or "")
            query = f'"{scholar}" "{unit}" 国家重点研发计划 项目 负责人'
        preserve_q30_query = card.card_id == "Q30" and bool(self._explicit_query(params))
        grant_institution_route = bool(grant_reference and followup.get("stage") == "grant_institution")
        if grant_campus:
            query = f'"{grant_reference}"'
        elif grant_institution_route:
            unit = entity.primary_unit or opportunity.execution_unit
            query = f'"{grant_reference}" "{entity.canonical_name}" "{unit}" 科研项目 基金 立项 资助'
        elif grant_reference and not util.citations_match_project_ref((query,), grant_reference):
            query = f'"{grant_reference}" {query}'
        if work_scope and not academic_work_matches(query, work_scope):
            terms = [term for term in (work_scope["site"], work_scope["identifier"]) if term]
            query = " ".join([*(f'"{term}"' for term in terms), query]).strip()
        if card.card_id == "Q15":
            identity_terms = (scope["buyer"], scope["project_ref"])
            if institution_scope:
                terms = [institution_scope["project_ref"], institution_scope["buyer"]]
                if institution_scope["lot_ref"]:
                    terms.append(institution_scope["lot_ref"])
                keywords = ("合同 验收 使用单位 计量 运行" if institution_scope["stage"] == "fulfillment"
                            else "成交 中标 更正 重招")
                query = " ".join([*(f'"{term}"' for term in terms), keywords])
            elif lot_scope:
                query = f'"{lot_scope["project_ref"]}" {query}'
            elif procurement is not None:
                query = f'"{identity_terms[1]}" "{identity_terms[0]}" 更正 澄清 成交 中标'
            else:
                missing = [f'"{value}"' for value in identity_terms if value.casefold() not in query.casefold()]
                query = " ".join([*missing, query]).strip()
        if not str(query or "").strip():
            raise PolicyDenied(
                f"检索任务缺少 query（卡 {task.card_id}）",
                detail={"reason_code": RC.P_ACTION_INVALID})
        request = SearchRequest(
            query=str(query),
            track=str(getattr(opportunity, "track", "") or "both") if opportunity else "both",
            sources=sources,
            max_results=self._max_results(task, card, params),
            year=str(params.get("year") or ""),
            filters=dict(params.get("filters") or {}),
            entity=self._entity_context(entity, params),
            opportunity=scope,
            offline_only=self.offline_only,
            card_id=task.card_id,
        )
        if regional_project:
            request.filters["regional_project"] = regional_project
        if card.card_id == "Q09":
            request.filters["annual_report"] = True
        request.filters.pop("verified_project_scope", None)
        request.filters.pop("verified_lot_scope", None)
        request.filters.pop("verified_institution_procurement_scope", None)
        request.filters.pop("verified_evidence_followup", None)
        request.filters.pop("verified_q_coverage_revisit", None)
        request.filters.pop("verified_grant_reference", None)
        request.filters.pop("verified_grant_publisher", None)
        request.filters.pop("verified_grant_institution_route", None)
        request.filters.pop("verified_grant_institution_host", None)
        request.filters.pop("verified_grant_campus", None)
        request.filters.pop("verified_academic_work", None)
        request.filters.pop("preserve_q30_query", None)
        request.filters.pop("verified_industry_original", None)
        request.filters.pop("verified_candidate_issuer_host", None)
        request.filters.pop("candidate_review_since", None)
        request.filters.pop("candidate_review_cutoff", None)
        request.filters.pop("verified_experiment_probe", None)
        if self.store and SOURCE in sources and card.card_id in CARDS.get(request.track, ()):
            cutoff = util.parse_date(self.store.get_run(task.run_id).cutoff_date)
            if cutoff:
                request.filters["candidate_review_cutoff"] = cutoff.isoformat()
                request.filters["candidate_review_since"] = util.window_start(
                    cutoff, self.config.thresholds.default_window_months,
                ).isoformat()
        if probe_query:
            request.filters["verified_experiment_probe"] = True
        if industry_route:
            request.filters["verified_industry_original"] = {"kind": followup["stage"], "domain": industry_route["domain"]}
            if industry_route.get("candidate_review_allowed"):
                request.filters["verified_candidate_issuer_host"] = industry_route["domain"]
            if industry_route["stock_code"]:
                request.entity["attrs"] = {**(request.entity.get("attrs") or {}), "stock_code": industry_route["stock_code"]}
        elif (not self.offline_only and str(getattr(opportunity, "track", "")) == "industry"
              and card.card_id in CARDS["industry"] and SOURCE in sources and not followup):
            if host := self._candidate_issuer_host(task, opportunity, entity):
                request.filters["verified_candidate_issuer_host"] = host
        for key in ("academic_named_grants", "verified_profile_recovery_host", "academic_reference_title",
                    "academic_material_topic", "academic_need_topic", "verified_academic_construction",
                    "verified_academic_funding_program",
                    "verified_profile_campus_entries", "academic_team_recovery",
                    "verified_campus_team", "funding_annual_queries",
                    "academic_regional_grant_discovery", "verified_grant_discovery_hosts"):
            request.filters.pop(key, None)
        if named_grants:
            request.filters["academic_named_grants"] = True
            request.filters["academic_regional_grant_discovery"] = not regional_project
            if self.store:
                from ..runtime.academic_seeds import verified_grant_campuses

                observations = self.store.list_observations(task.run_id, task.opportunity_id)
                documents = {document_id: self.store.find_document(document_id)
                             for observation in observations if observation.tool == TOOL_READ_DOCUMENT
                             for document_id in observation.document_ids}
                roots = verified_grant_campuses(observations, documents, self.store.get_document_text,
                                               entity=entity, config=self.config,
                                               cutoff=self.store.get_run(task.run_id).cutoff_date)
                if roots:
                    request.filters["verified_grant_discovery_hosts"] = tuple(roots)[:2]
        if discovery_kind:
            self._bind_academic_discovery(task, card.card_id, request, discovery, entity=entity)
        if exact_evidence_followup:
            request.filters["verified_evidence_followup"] = True
        if single_revisit:
            request.filters["verified_q_coverage_revisit"] = True
        if academic_construction:
            request.filters["verified_evidence_followup"] = True
            request.filters["verified_academic_construction"] = True
        if academic_program:
            request.filters["verified_academic_funding_program"] = academic_program
            department = self._funding_department_hint(task, request.entity.get("primary_unit", ""))
            if department and followup_original.publish_date and not followup.get("award_year"):
                year = int(followup_original.publish_date[:4])
                request.filters["funding_annual_queries"] = tuple(
                    f'{request.entity["primary_unit"]} {department} 国家自然科学基金 {value} 获批项目'
                    for value in (year - 1, year))
        if kind in _ACADEMIC_RESOURCE_TOPICS:
            request.filters["academic_evidence_topic"] = _ACADEMIC_RESOURCE_TOPICS[kind]
        if grant_reference:
            request.filters["verified_grant_reference"] = grant_reference
        if grant_institution_route:
            request.filters["verified_grant_institution_route"] = True
            if grant_institution:
                request.filters["verified_grant_institution_host"] = grant_institution["root"]
        if grant_publisher:
            request.filters["verified_grant_publisher"] = grant_publisher
        if grant_campus:
            request.filters["verified_grant_campus"] = grant_campus
        if work_scope:
            request.filters["verified_academic_work"] = work_scope
        if preserve_q30_query:
            request.filters["preserve_q30_query"] = True
        if institution_scope:
            request.filters["verified_institution_procurement_scope"] = institution_scope
        if traced_scope:
            request.filters["verified_project_scope"] = traced_scope
        if lot_scope:
            request.filters["verified_lot_scope"] = lot_scope
            request.filters["procurement_notice_title"] = lot_scope["title"]
            request.filters["procurement_notice_date"] = lot_scope["origin_date"]
            if portal := util.guangdong_trade_notice_url(lot_scope["url"]):
                request.filters.update(trade_site_code=portal["siteCode"], trade_classify=portal["classify"])
        if "S40" in sources:
            request.filters.pop("verified_lab_domain", None)
            request.filters.pop("lab_exact_project", None)
            if self.store and opportunity and opportunity.origin_document_id:
                original = self.store.find_document(opportunity.origin_document_id)
                publishers = self.policy.get("first_party_publishers", ()) or ()
                if original and original.run_id == task.run_id and util.domain_of(original.url) in publishers:
                    request.filters["verified_lab_domain"] = util.domain_of(original.url)
        if procurement is not None:
            request.filters["procurement_notice_title"] = procurement.title
            request.filters["procurement_document_id"] = str(params["procurement_document_id"])
            request.filters["procurement_notice_date"] = procurement.publish_date
        if "S37" in sources and self.store is not None:
            request.filters["cutoff_date"] = self.store.get_run(task.run_id).cutoff_date
        if "S36" in (card.source_ids or ()) and not (
            single_revisit or gap_source_followup or q_first_source
        ):
            companies = self._connector_for_source("S36")
            other_sources = tuple(sid for sid in sources if sid != "S36")
            if (not self.offline_only and companies is not None and
                    companies.supports_search(request.for_source("S36"))):
                sources = ("S36", *other_sources)
            else:
                sources = other_sources or tuple(sid for sid in card.source_ids if sid != "S36")
            request.sources = sources
        calls: list[tuple[str, Any]] = []
        blocked: dict[str, SourceStatus] = {}
        for source_id in sources:
            connector = self._offline_connector() if self.offline_only else \
                self._connector_for_source(source_id)
            if connector is None:
                blocked[source_id] = source_status(
                    source_id, ObsStatus.BLOCKED, error="没有可用适配器", limited=True)
                continue
            supports_search = getattr(connector, "supports_search", None)
            if callable(supports_search) and not supports_search(request.for_source(source_id)):
                blocked[source_id] = source_status(
                    source_id, ObsStatus.BLOCKED, error="该对象或任务不适用此来源", limited=True)
                continue
            declaration = self._source_decl(source_id)
            if not self._domain_allowed(str(getattr(declaration, "url", "") or "")):
                blocked[source_id] = source_status(
                    source_id, ObsStatus.BLOCKED, error="来源域不在白名单", limited=True)
                continue
            calls.append((source_id, connector))
        if type(task.params.get("q_coverage_rank")) is int and not self.offline_only:
            # Bound the first probe before expanding one card to every configured source.
            # Special publisher and original follow-ups still use their existing routes.
            preferred = set(card.source_queries)
            if preferred and card.card_id not in {"Q04", "Q05", "Q14", "Q15"}:
                calls.sort(key=lambda call: call[0] not in preferred)
            remaining = self._budget_remaining(task.run_id, task.opportunity_id)
            room = min((limit for limit in remaining.values() if limit is not None), default=2)
            reserve = int(task.params.get("q_coverage_reserve", 0))
            calls = calls[:max(1, min(room - reserve, 2))]
        source_queries = {}
        if not (self.offline_only or historical_search or exact_publisher_followup or lot_scope
                or institution_scope or exact_evidence_followup or preserve_q30_query or academic_construction
                or probe_query or single_revisit):
            for source_id, _ in calls:
                template = getattr(card, "source_queries", {}).get(source_id)
                if template:
                    source_queries[source_id] = self._render_query(template, opportunity, entity, params)
        return _Plan(action="search", request=request, calls=calls,
                     policy_blocked=blocked,
                     source_queries=source_queries,
                     budget_tokens={"run_id": str(task.run_id),
                                    "opportunity_id": str(task.opportunity_id)})

    def _procurement_anchor(self, task: QueryTask, opportunity, entity, params):
        if opportunity is None or entity is None:
            return None
        document = self._linked_original(task, params.get("procurement_document_id"))
        if document is None:
            return None
        return notice_anchor(document, self.store.get_document_text(document.document_id) or "",
                             entity=entity, opportunity=opportunity)

    def _bind_academic_discovery(self, task, card_id, request, discovery, *, entity=None):
        kind = discovery["kind"]
        identifier = str(discovery.get("identifier") or "")
        if kind == "material" and card_id == "Q02":
            request.filters["academic_material_topic"] = identifier
        elif (kind == "paper_need" and card_id == "Q02" and request.track == "academic"
              and request.sources == ("S03",) and identifier and request.query == identifier):
            request.filters.pop("author_name", None)
            request.filters.pop("institution", None)
            request.filters["academic_need_topic"] = identifier
        elif kind == "reference" and card_id == "Q02":
            from ..runtime.academic_seeds import paper_reference_seeds

            original = self._linked_original(task, discovery.get("origin_document_id"))
            seeds = (paper_reference_seeds(original, self.store.get_document_text(original.document_id) or "")
                     if original else ())
            if not any(seed.title == identifier
                       and (not request.filters.get("doi") or seed.doi == request.filters["doi"]) for seed in seeds):
                raise PolicyDenied("题名或 DOI 未绑定到原文参考文献", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            request.filters["academic_reference_title"] = identifier
            if not request.filters.get("doi"):
                request.filters["paper_title"] = identifier
        elif kind == "team_profile" and card_id == "Q01":
            from ..runtime.academic_seeds import academic_team_profile_query
            from .academic_institution import recorded_institution_campus

            unit = str(request.entity.get("primary_unit") or "")
            origin = discovery.get("origin_task_id")
            tasks = self.store.list_tasks(task.opportunity_id, task.run_id) if self.store else ()
            observations = (
                self.store.list_observations(task.run_id, task.opportunity_id) if tasks else ()
            )
            if (request.track != "academic" or not unit or request.sources != ("S33",)
                    or not any(t.task_id == origin and t.card_id == "Q01" for t in tasks)
                    or not any(o.task_id == origin and o.request_count > 0 for o in observations)):
                raise PolicyDenied("团队补查需绑定本机会的身份首查", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            request.query = academic_team_profile_query(
                str(request.entity.get("canonical_name") or ""), unit,
                str(request.entity.get("material_direction") or ""),
            )
            request.filters["academic_team_recovery"] = True
            if root := recorded_institution_campus(observations, unit, self.policy):
                request.filters["verified_profile_recovery_host"] = root
        elif kind == "team_campus" and card_id == "Q01":
            from .academic_institution import campus_team_basis, indexed_team_affiliations

            unit = str(request.entity.get("primary_unit") or "")
            tasks = self.store.list_tasks(task.opportunity_id, task.run_id) if self.store else ()
            observations = (
                self.store.list_observations(task.run_id, task.opportunity_id) if tasks else ()
            )
            basis = campus_team_basis(tasks, observations, unit, self.policy)
            if (request.track != "academic" or request.sources != ("S33",) or not basis
                    or basis != (identifier, discovery.get("origin_task_id"))):
                raise PolicyDenied("校内团队补查需绑定本机会的机构解析和身份首查",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            request.filters["verified_campus_team"] = {
                "root": basis[0],
                "affiliations": indexed_team_affiliations(observations, entity) if entity else (),
            }
        elif kind == "profile" and card_id == "Q01":
            from ..runtime.academic_seeds import grant_campus_entry_url
            from .connectors.academic_portal import faculty_candidate_campus

            unit = str(request.entity.get("primary_unit") or "")
            prior = next((item for item in self.store.list_tasks(task.opportunity_id, task.run_id)
                          if item.task_id == discovery.get("origin_task_id") and item.card_id == "Q01"), None)
            items = [item for obs in self.store.list_observations(task.run_id, task.opportunity_id)
                     if prior and obs.task_id == prior.task_id for item in obs.items
                     if item.source_id in {"S29", "S33"}
                     and faculty_candidate_campus(unit, grant_campus_entry_url(item.url, self.policy),
                                                  item.title, item.publisher, self.policy,
                                                  directory_verified=item.source_id == "S33") == identifier]
            if not items:
                raise PolicyDenied("主页回退需要本机会的院系来源线索", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            request.filters["verified_profile_recovery_host"] = identifier
            items.sort(key=lambda item: (not bool(re.search(r"学院|学部|faculty|department", item.title, re.I)),
                                         item.rank or 999))
            request.filters["verified_profile_campus_entries"] = tuple(dict.fromkeys(
                f"https://{util.domain_of(item.url)}/" for item in items))[:3]

    def _linked_original(self, task: QueryTask, document_id, *, allow_undated: bool = False):
        document_id = str(document_id or "")
        if not document_id or not self.store or not any(
                document_id in observation.document_ids and observation.tool == TOOL_READ_DOCUMENT
                for observation in self.store.list_observations(task.run_id, task.opportunity_id)):
            return None
        document = self.store.find_document(document_id)
        run = self.store.get_run(task.run_id)
        if (document is None or document.run_id != task.run_id
                or (not document.publish_date and not allow_undated)
                or (document.publish_date and document.publish_date > run.cutoff_date)):
            return None
        return document

    def _verified_grant_reference(self, task: QueryTask, followup: Mapping[str, Any], document,
                                  *, route_publisher: bool = False, entity=None) -> tuple[str, str]:
        if document is None:
            return "", ""
        has_original_text = document.access_level in {
            AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT,
        }
        reference = str(followup.get("identifier") or "")
        if not re.fullmatch(r"[A-Za-z0-9][-A-Za-z0-9/_.]{3,39}", reference):
            return "", ""
        quotes = followup.get("quotes")
        if not isinstance(quotes, (list, tuple)):
            return "", ""
        original = self.store.get_document_text(document.document_id) or ""
        if followup.get("funding_profile") is True:
            from ..runtime.academic_seeds import paper_grant_publisher, profile_funding_seeds

            if entity is None or not has_original_text:
                return "", ""
            cutoff = self.store.get_run(task.run_id).cutoff_date
            for seed in profile_funding_seeds(document, original, entity=entity, config=self.config, cutoff=cutoff):
                if seed.identifier == reference and seed.quote in quotes:
                    return reference, paper_grant_publisher(seed, self.config, entity) if route_publisher else ""
            return "", ""
        if document.doc_type != DocType.PAPER:
            return "", ""
        if followup.get("funding_acknowledgment") is True:
            from ..runtime.academic_seeds import paper_funding_seeds, paper_grant_publisher

            for seed in paper_funding_seeds(document, original):
                if seed.identifier == reference and seed.quote in quotes:
                    return reference, paper_grant_publisher(seed, self.config, entity) if route_publisher else ""
            return "", ""
        if not has_original_text or not util.citations_match_project_ref((original,), reference):
            return "", ""
        if any(isinstance(quote, str) and util.find_quote(quote, original).found
               and util.citations_match_project_ref((quote,), reference)
               for quote in quotes):
            return reference, ""
        return "", ""

    def _verified_grant_campus(self, task: QueryTask, followup: Mapping[str, Any], reference: str,
                               opportunity, entity) -> dict:
        from ..runtime.academic_seeds import grant_campus_entry_url, verified_grant_campuses

        source = "S29" if followup.get("stage") == "grant_institution" else "S33"
        if (self.offline_only or not self.store or not reference or not entity or not opportunity
                or task.sources != (source,) or str(getattr(opportunity, "track", "")) != "academic"):
            return {}
        document_id = str(followup.get("campus_document_id") or "")
        profile = self.store.find_document(document_id) if document_id else None
        if not profile or profile.run_id != task.run_id:
            return {}
        campuses = verified_grant_campuses(
            self.store.list_observations(task.run_id, task.opportunity_id), {document_id: profile},
            self.store.get_document_text, entity=entity, config=self.config,
            cutoff=self.store.get_run(task.run_id).cutoff_date)
        root = next((key for key, ref in campuses.items() if ref == document_id), "")
        entry = grant_campus_entry_url(profile.url, self.policy)
        return {"root": root, "entry": entry, "reference": reference, "profile_document_id": document_id} if root and entry else {}

    def _academic_resource_scope(self, task: QueryTask, followup: Mapping[str, Any], document,
                                 opportunity, entity) -> bool:
        from ..runtime.academic_seeds import funded_research_owner, paper_instrument_topic

        if (document is None or entity is None or opportunity is None or task.sources != ("S40",)
                or task.card_id != "Q04" or str(opportunity.track) != "academic"):
            return False
        quotes = followup.get("quotes")
        if not isinstance(quotes, (list, tuple)):
            return False
        original = self.store.get_document_text(document.document_id) or ""
        reference = str(followup.get("identifier") or "")
        if followup.get("kind") == "paper_instrument_topic":
            return any(
                isinstance(quote, str)
                and paper_instrument_topic(document, original, expected_quote=quote) == (reference, quote)
                for quote in quotes
            )
        return bool(official_grant_source(document.url, self.policy, self.config)
                    and (quote := funded_research_owner(document, original, reference, entity)) and quote in quotes)

    def _verified_academic_work(self, task: QueryTask, followup: Mapping[str, Any], document,
                                opportunity, entity) -> dict:
        kind = str(followup.get("kind") or "")
        quotes = followup.get("quotes")
        if (document is None or task.card_id != _ACADEMIC_WORK_CARDS.get(kind)
                or not isinstance(quotes, (list, tuple)) or opportunity is None or entity is None):
            return {}
        from ..runtime.academic_seeds import (
            academic_work_seeds, paper_instrument_topic, procurement_original_leads,
            project_procurement_query, verified_faculty_campuses,
        )
        from .connectors.academic_portal import campus_root

        original = self.store.get_document_text(document.document_id) or ""
        cutoff = self.store.get_run(task.run_id).cutoff_date
        observations = self.store.list_observations(task.run_id, task.opportunity_id)
        documents = {doc_id: self.store.find_document(doc_id) for doc_id in
                     dict.fromkeys(doc_id for obs in observations if obs.tool == TOOL_READ_DOCUMENT
                                   for doc_id in obs.document_ids)}
        campuses = verified_faculty_campuses(observations, documents, self.store.get_document_text,
                                            entity=entity, config=self.config, cutoff=cutoff)
        if kind == "paper_procurement":
            if (task.sources != ("S29",) or str(opportunity.track) != "academic"
                    or not entity.primary_unit or not campuses
                    or not any(claim.document_id == document.document_id
                               and claim.status is ClaimStatus.ACCEPTED
                               and claim.support is Support.SUPPORT
                               and claim.judgment_key in {"DIR-IDENTITY", "DIR-PARTIAL"}
                               for claim in self.store.list_claims(task.opportunity_id, task.run_id))):
                return {}
            for quote in quotes:
                if (not isinstance(quote, str) or quote == document.title
                        or not (focus := paper_instrument_topic(document, original, expected_quote=quote))
                        or focus[0] != followup.get("identifier")):
                    continue
                return {"kind": kind, "identifier": focus[0], "institution": entity.primary_unit,
                        "origin_document_id": document.document_id, "campus_roots": sorted(campuses),
                        "campus_evidence_ids": list(campuses.values())}
            return {}
        seed_kind = "official_project" if kind in {"project_procurement", "procurement_original"} else kind
        for seed in academic_work_seeds(document, original, entity=entity, opportunity=opportunity,
                                        config=self.config, cutoff=cutoff, verified_campuses=campuses):
            if (seed.kind != seed_kind or seed.identifier != followup.get("identifier")
                    or seed.site != (followup.get("site") or "")):
                continue
            scope = {"kind": seed_kind, "identifier": seed.identifier, "site": seed.site,
                     "origin_document_id": document.document_id}
            if not any(isinstance(quote, str) and util.find_quote(quote, original).found
                       and academic_work_matches(quote, scope) for quote in quotes):
                continue
            if kind in {"project_procurement", "procurement_original"}:
                stage = followup.get("stage")
                if tuple(task.sources) != ("S29",):
                    return {}
                if kind == "procurement_original":
                    references = dict(procurement_original_leads(
                        observations, self.store.list_tasks(task.opportunity_id, task.run_id),
                        seed.identifier, seed.institution))
                    title = followup.get("notice_title")
                    if not title or references.get(title) != followup.get("reference_observation_id") or title not in references:
                        return {}
                    scope["notice_title"] = title
                elif not project_procurement_query(seed.identifier, seed.person, seed.institution, stage):
                    return {}
                roots = set(campuses)
                if root := campus_root(document.url, self.policy):
                    roots.add(root)
                scope.update(kind=kind, stage=stage, person=seed.person, institution=seed.institution,
                             campus_roots=sorted(roots), campus_evidence_ids=list(campuses.values()))
            return scope
        return {}

    def _institution_procurement_scope(self, task: QueryTask, opportunity, entity) -> dict:
        params = task.params or {}
        stage = params.get("procurement_stage")
        if (task.card_id != "Q15" or params.get("procurement_scope") != "institution"
                or stage not in ("outcome", "fulfillment")):
            return {}
        original = self._linked_original(task, params.get("procurement_document_id"))
        if original is None:
            return {}
        anchor = institution_procurement_anchor(
            original, self.store.get_document_text(original.document_id) or "",
            entity=entity, opportunity=opportunity, config=self.config,
            verified_campuses=(original.identifiers.get("academic_work_followup") or {}).get("campus_roots", ()))
        if anchor is None:
            return {}
        return {"kind": "institution_procurement", "stage": stage, "buyer": anchor.buyer,
                "project_ref": anchor.project_ref, "lot_ref": anchor.lot_ref,
                "project_title": anchor.project_title,
                "publisher_host": anchor.publisher_host, "origin_document_id": original.document_id,
                "origin_url": original.url, "project_quote": anchor.project_quote,
                "buyer_quote": anchor.buyer_quote, "lot_quote": anchor.lot_quote,
                "campus_roots": anchor.campus_roots}

    def _verified_lot_scope(self, task: QueryTask, opportunity) -> dict:
        if (self.offline_only or not self.store or task.card_id != "Q15"
                or getattr(opportunity, "opportunity_type", "") != "procurement_lot"):
            return {}
        orig_id = str((task.params or {}).get("lot_origin_document_id") or "")
        if not orig_id or orig_id != opportunity.origin_document_id:
            return {}
        document = self.store.find_document(orig_id)
        run = self.store.get_run(task.run_id)
        if (document is None or document.run_id != run.run_id or document.doc_type != DocType.PROCUREMENT_NOTICE
                or document.source_id not in {"S34", "S35", "S37", "S42"}
                or document.access_level not in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                or not document.publish_date or document.publish_date > run.cutoff_date):
            return {}
        claims = self.store.list_claims(task.opportunity_id, task.run_id)
        if not any(cl.document_id == orig_id and str(cl.status) == "accepted"
                   and cl.fact_class == "willingness.procurement_event" for cl in claims):
            return {}
        binding = procurement_attachment_binding(
            document, self.store.get_document_text(orig_id) or "",
            documents=self.store.list_documents(task.run_id), text_for=self.store.get_document_text,
        )
        key = lambda value: util.norm_for_match(str(value or "")).casefold()
        if not binding or tuple(map(key, binding[:2])) != tuple(map(key, (opportunity.buyer, opportunity.project_ref))):
            return {}
        ids = document.identifiers or {}
        dates = [doc.publish_date for cl in claims
                 if cl.judgment_key == "WIL-PROC-AWARDED" and str(cl.status) == "accepted"
                 and (doc := self.store.find_document(cl.document_id)) and doc.publish_date]
        return {"buyer": binding[0], "project_ref": binding[1], "origin_document_id": orig_id,
                "title": document.title, "origin_date": document.publish_date,
                "contract_date": max(dates, default=""), "notice_id": ids.get("notice_id"), "url": document.url,
                "parent_project_ref": ids.get("parent_project_ref"), "source_id": document.source_id}

    def _project_scope_for(self, task: QueryTask, opportunity, entity) -> dict:
        if self.store is None or opportunity is None or entity is None or self.offline_only:
            return {}
        from .connectors.project_trace import PROJECT_EVIDENCE_TOPICS
        from .project_scope import project_scope

        params = task.params or {}
        run = self.store.get_run(task.run_id)
        scope = project_scope(self.store, self.config, run, opportunity, entity,
                              str(params.get("project_seed_document_id") or ""),
                              str(params.get("project_seed_title") or "")) or {}
        if scope and params.get("project_evidence_topic") in PROJECT_EVIDENCE_TOPICS:
            scope["evidence_topic"] = params["project_evidence_topic"]
        return scope

    def _verified_industry_route(
        self,
        task: QueryTask,
        followup: Mapping[str, Any],
        opportunity: Opportunity,
        entity: Entity,
    ) -> dict[str, Any]:
        """Reconstruct the issuer route on both search and read from the linked original."""
        from ..evidence.financial_tables import issuer_annual_cover
        from .industry_originals import environmental_decision_route, issuer_original_routes

        original = self._linked_original(task, followup.get("origin_document_id"))
        route = {}
        if (
            original
            and opportunity
            and entity
            and str(opportunity.track) == "industry"
            and opportunity.run_id == entity.run_id == task.run_id
            and opportunity.opportunity_id == task.opportunity_id
            and opportunity.entity_id == entity.entity_id
            and entity.canonical_name == followup.get("identifier")
        ):
            issuer = entity.canonical_name
            try:
                text = self.store.get_verified_document_text(original.document_id)
            except StoreError:
                text = ""
            routes = issuer_original_routes(original, text, issuer, self.policy) if text else {}
            if routes and followup.get("stage") == "environmental_decision":
                observations = self.store.list_observations(task.run_id, task.opportunity_id)
                cutoff = self.store.get_run(task.run_id).cutoff_date
                route = (
                    environmental_decision_route(observations, issuer, self.policy, cutoff) or {}
                )
            else:
                route = routes.get(followup.get("stage")) or {}
                if route and followup.get("stage") in {"official_profile", "investment_archive"}:
                    route["candidate_review_allowed"] = bool(issuer_annual_cover(text, issuer))
        if (
            not route
            or task.tool != TOOL_SEARCH_RECORDS
            or route["card"] != task.card_id
            or tuple(task.sources) != (route["source"],)
        ):
            raise PolicyDenied(
                "产业档案回查须绑定本机会已回读的发布方原件",
                detail={"reason_code": RC.P_DEPENDENCY_UNMET},
            )
        return route

    def _industry_read(
        self, task: QueryTask, opportunity: Opportunity, entity: Entity, source: str, url: str
    ) -> bool:
        """Match a follow-up hit to its exact search before the academic grant checks."""
        params = task.params
        origin = params.get("evidence_followup_search_task_id")
        key = origin or params.get("search_task_id")
        if not key or not self.store or str(getattr(opportunity, "track", "")) != "industry":
            return False
        try:
            search = self.store.get_task(key, task.run_id)
        except StoreError:
            if not origin:
                return False
            raise PolicyDenied(
                "产业回读缺少对应补查任务", detail={"reason_code": RC.P_DEPENDENCY_UNMET}
            ) from None
        proof = search.params.get("evidence_followup")
        if not isinstance(proof, Mapping) or proof.get("kind") != "industry_original":
            return False
        route = self._verified_industry_route(search, proof, opportunity, entity)
        if not (
            task.opportunity_id == search.opportunity_id
            and source == route["source"]
            and tuple(task.sources) == (source,)
            and params.get("search_task_id", key) == key
            and url
            and not params.get("document_ref")
            and not params.get("fixture_id")
            and any(
                hit.url == url and hit.source_id == source
                for obs in self.store.list_observations(task.run_id, task.opportunity_id)
                if obs.task_id == key and obs.tool == TOOL_SEARCH_RECORDS and obs.status.usable
                for hit in obs.items
            )
        ):
            raise PolicyDenied(
                "产业原件回读须匹配本机会同源检索命中的链接",
                detail={"reason_code": RC.P_DEPENDENCY_UNMET},
            )
        return True

    def _candidate_issuer_host(
        self, task: QueryTask, opportunity: Opportunity, entity: Entity,
    ) -> str:
        """Resolve one issuer website from the same opportunity's verified annual reports."""
        from ..evidence.financial_tables import issuer_annual_cover
        from ..runtime.candidate_review import candidate_scope_allowed
        from .industry_originals import issuer_original_routes

        if not (
            self.store and opportunity and entity and candidate_scope_allowed(opportunity)
            and util.norm_for_match(opportunity.execution_unit)
            == util.norm_for_match(entity.canonical_name)
            and util.norm_for_match(opportunity.buyer or "")
            in {"", util.norm_for_match(entity.canonical_name)}
        ):
            return ""
        observations = self.store.list_observations(task.run_id, task.opportunity_id)
        cutoff = self.store.get_run(task.run_id).cutoff_date
        hosts = set()
        for ref in {ref for obs in observations if obs.tool == TOOL_READ_DOCUMENT
                    for ref in obs.document_ids}:
            original = self.store.find_document(ref)
            if not (
                original and original.run_id == task.run_id
                and original.doc_type is DocType.ANNUAL_REPORT
                and original.publish_date and original.publish_date <= cutoff
            ):
                continue
            try:
                text = self.store.get_verified_document_text(ref)
            except StoreError:
                continue
            if not issuer_annual_cover(text or "", entity.canonical_name):
                continue
            route = issuer_original_routes(
                original, text or "", entity.canonical_name, self.policy,
            ).get("official_profile", {})
            if route and route["domain"] != "gov.cn":
                hosts.add(util.domain_of(f"https://{route['domain']}/"))
        return next(iter(hosts)) if len(hosts) == 1 else ""

    def _candidate_read_scope(
        self, task: QueryTask, opportunity: Opportunity, entity: Entity, source: str, url: str,
    ) -> dict[str, Any]:
        """Replay the scoped hit and host selection before giving it to the reader."""
        marker = task.params.get(KIND)
        search_id = task.params.get("search_task_id")
        if (
            self.offline_only or not self.store or not opportunity or not entity
            or opportunity.run_id != entity.run_id or opportunity.entity_id != entity.entity_id
            or opportunity.opportunity_id != task.opportunity_id
            or not isinstance(marker, Mapping) or not isinstance(search_id, str)
            or task.card_id != "READ" or source != SOURCE or task.sources != (SOURCE,)
            or task.depends_on != (search_id,)
            or task.params.get("document_ref") or task.params.get("fixture_id")
            or task.params.get("historical_paper") or task.params.get("attachment_parent_id")
            or task.params.get("expected_type") != "html"
            or not public_candidate_url(url, self.policy)
        ):
            return {}
        try:
            search = self.store.get_task(search_id, task.run_id)
        except StoreError:
            return {}
        card = self.config.cards.get(search.card_id)
        if not card or SOURCE not in card.source_ids:
            return {}
        observations = self.store.list_observations(task.run_id, task.opportunity_id)
        claims = self.store.list_claims(task.opportunity_id, task.run_id)
        if candidate_read_blocked(url, observations, claims):
            return {}
        staged = self.store.staged_tool_result(task.run_id, search_id)
        cutoff = self.store.get_run(task.run_id).cutoff_date
        _, refused = self.store.external_request_activity(task.run_id, task.opportunity_id)
        related = [obs for obs in observations if obs.task_id == search_id]
        if staged:
            related.append(staged[0])
        for obs in related:
            if obs.observation_id != marker.get("observation_id"):
                continue
            for candidate in eligible_candidates(
                obs, search, opportunity, self.policy, cutoff, refused,
            ):
                if candidate["url"] == url and candidate["id"] == marker.get("candidate_id"):
                    break
            else:
                continue
            break
        else:
            return {}
        entries = self.store.list_events(
            task.run_id, opportunity_id=task.opportunity_id, event_type=EventType.SEMANTIC_REVIEW,
        )
        if not any(
            event.get("task_id") == search_id and event["payload"].get("kind") == KIND
            and event["payload"].get("model_requests") == 1
            and event["payload"].get("selected") == {
                "read_task_id": task.task_id, "search_task_id": search_id, **marker,
            }
            for event in entries
        ):
            return {}
        proof = search.params.get("evidence_followup") or {}
        if str(opportunity.track) == "industry":
            if proof:
                route = self._verified_industry_route(search, proof, opportunity, entity)
                domain = util.domain_of(f"https://{route['domain']}/")
                host = util.domain_of(url)
                if not (
                    route.get("candidate_review_allowed") and (
                        host == domain and proof.get("stage") == "official_profile"
                        or proof.get("stage") == "investment_archive"
                        and (host == domain or host.endswith(f".{domain}"))
                    )
                ):
                    return {}
            elif util.domain_of(url) != self._candidate_issuer_host(search, opportunity, entity):
                return {}
        else:
            from .connectors.academic_portal import campus_root

            subject = util.norm_for_match(entity.primary_unit or opportunity.execution_unit)
            if (not subject or subject != util.norm_for_match(opportunity.execution_unit)
                    or not campus_root(url, self.policy)):
                return {}
        return {
            "kind": KIND, **marker, "search_task_id": search_id,
            "subject": entity.canonical_name if str(opportunity.track) == "industry"
            else entity.primary_unit or opportunity.execution_unit,
            "publisher": candidate["publisher"],
        }

    def _candidate_reader(self, connector: Any, url: str) -> Any:
        """Limit the registered original reader to the selected URL and its exact host."""
        from .reader import DocumentReaderConnector

        if not isinstance(connector, DocumentReaderConnector):
            return None
        reader = copy(connector.reader)
        original_transport = reader.transport

        def transport(request: HttpRequest) -> HttpResponse:
            def allowed(target: str) -> bool:
                return (
                    public_candidate_url(target, self.policy)
                    and util.url_key(target) == util.url_key(url)
                    and (request.redirect_allowed is None or request.redirect_allowed(target))
                )

            return original_transport(replace(request, redirect_allowed=allowed))

        reader.transport = transport
        return DocumentReaderConnector(reader)

    def _academic_evidence_read_scope(self, task: QueryTask, search_id: str, url: str, opportunity, entity) -> dict:
        search = next((candidate for candidate in self.store.list_tasks(task.opportunity_id, task.run_id)
                       if candidate.task_id == search_id and candidate.card_id in {"Q03", "Q05", "Q14", "Q27"}
                       and candidate.tool == TOOL_SEARCH_RECORDS), None)
        if search is None:
            return {}
        followup = search.params.get("evidence_followup")
        if not isinstance(followup, Mapping):
            return {}
        kind = str(followup.get("kind") or "")
        original = self._linked_original(task, followup.get("origin_document_id"),
                                         allow_undated=(kind == "named_funding_program" or
                                                        (kind == "project_number"
                                                         and followup.get("funding_profile") is True)))
        campus_route = followup.get("stage") == "grant_campus"
        institution_scope = followup.get("stage") == "grant_institution" and bool(followup.get("campus_document_id"))
        source = "S33" if campus_route else "S29"
        if (campus_route or institution_scope) and (
                task.params.get("source_id") or (task.sources[0] if task.sources else "")) != source:
            raise PolicyDenied("院系资助原件回读须沿同一登记来源",
                               detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        candidates = [item for obs in self.store.list_observations(task.run_id, task.opportunity_id)
                      if obs.task_id == search_id and obs.tool == TOOL_SEARCH_RECORDS
                      for item in obs.items if item.url == url and item.source_id == source]
        if kind in _ACADEMIC_WORK_CARDS:
            work_scope = self._verified_academic_work(search, followup, original, opportunity, entity)
            if not work_scope or not any(academic_work_source(item.url, work_scope, self.policy, self.config)
                                         and academic_work_matches(f"{item.title}\n{item.snippet}", work_scope)
                                         for item in candidates):
                raise PolicyDenied("项目或现场补查回读须关联同一标识的已执行检索",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            return {**work_scope, "search_task_id": search_id, "titles": (work_scope["identifier"],)}
        if search.card_id == "Q03":
            return {}
        if kind == "named_funding_program":
            program = self._verified_funding_program(search, followup, original, opportunity, entity)
            if not program or not any(item.identifiers.get("funding_program") == program for item in candidates):
                raise PolicyDenied("资助类别原件须来自同一类别的已执行检索",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            return {"kind": "funding_program", "program": program, "search_task_id": search_id,
                    "origin_document_id": original.document_id, "person": entity.canonical_name}
        reference, _ = (self._verified_grant_reference(task, followup, original, entity=entity)
                        if kind == "project_number" else ("", ""))
        if not reference or not any(item.identifiers.get("grant_reference") == reference for item in candidates):
            raise PolicyDenied("资助项目补查回读须关联同编号的已执行检索",
                               detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        scope = {"kind": "research_grant", "project_id": reference,
                "origin_document_id": followup["origin_document_id"], "search_task_id": search_id}
        if campus_route or institution_scope:
            from .connectors.academic_portal import campus_root

            campus = self._verified_grant_campus(search, followup, reference, opportunity, entity)
            if (not campus or campus_root(url, self.policy) != campus["root"]
                    or not any(item.identifiers.get("grant_campus_root") == campus["root"] for item in candidates)):
                raise PolicyDenied("资助原件须属于同一已核校园域",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            scope["grant_campus"] = campus
        return scope

    def _verified_funding_program(self, task, followup, original, opportunity, entity) -> str:
        from ..runtime.academic_seeds import academic_funding_programs

        if not original:
            return ""
        cutoff = self.store.get_run(task.run_id).cutoff_date
        seeds = academic_funding_programs(original, self.store.get_document_text(original.document_id) or "",
                                          entity=entity, opportunity=opportunity, config=self.config, cutoff=cutoff)
        return next((seed.identifier for seed in seeds if seed.identifier == followup.get("identifier")
                     and seed.award_year == (followup.get("award_year") or "")
                     and seed.quote in (followup.get("quotes") or ())), "")

    def _funding_department_hint(self, task, unit: str) -> str:
        from .connectors.academic_portal import faculty_candidate_campus

        if not unit:
            return ""
        tasks = self.store.list_tasks(task.opportunity_id, task.run_id)
        identity_tasks = {t.task_id for t in tasks if t.card_id == "Q01"}
        identity_reads = {t.task_id for t in tasks if t.params.get("search_task_id") in identity_tasks}
        pattern = re.compile(rf"{re.escape(unit)}\s*([\u3400-\u9fff]{{1,12}}?(?:学院|学部|研究院))")
        heading = re.compile(r"^\s*([\u3400-\u9fff]{1,12}?(?:学院|学部|研究院))")
        for observation in self.store.list_observations(task.run_id, task.opportunity_id):
            if observation.task_id in identity_reads:
                for document_id in observation.document_ids:
                    if match := pattern.search(self.store.get_document_text(document_id) or ""):
                        return match[1]
            if observation.task_id not in identity_tasks:
                continue
            for item in observation.items:
                if not faculty_candidate_campus(unit, item.url, item.title, item.publisher, self.policy,
                                                directory_verified=item.source_id == "S33"):
                    continue
                if match := pattern.search(f"{item.title}\n{item.snippet}") or heading.match(item.snippet):
                    return match[1]
        return ""

    def _plan_read(self, task: QueryTask, opportunity, entity) -> "_Plan":
        params = dict(task.params or {})
        url = str(params.get("url") or "")
        document_ref = str(params.get("document_ref") or "")
        fixture_id = str(params.get("fixture_id") or "")
        if not (url or document_ref or fixture_id):
            raise PolicyDenied("read 任务需要 url/document_ref/fixture_id",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        if url and not self._domain_allowed(url):
            raise PolicyDenied(
                f"域白名单不允许读取: {util.domain_of(url)}",
                detail={"reason_code": RC.P_POLICY_DENIED})
        source_id = str(params.get("source_id") or (task.sources[0] if task.sources else ""))
        if source_id and not self._source_known(source_id):
            raise PolicyDenied(
                f"来源不在本批配置: {source_id}",
                detail={"reason_code": RC.P_POLICY_DENIED})
        if profile_id := params.get("faculty_link_origin_id"):
            from ..evidence.academic_originals import faculty_research_link

            origin = self._linked_original(task, profile_id, allow_undated=True)
            if (source_id != "S29" or origin is None
                    or faculty_research_link(origin, self.store.get_document_text(origin.document_id) or "", entity,
                                             self.config, cutoff=self.store.get_run(task.run_id).cutoff_date,
                                             quote=str(params.get("faculty_link_quote") or ""),
                                             value=str(params.get("faculty_link_value") or "")) != url):
                raise PolicyDenied("团队或实验室入口须来自本机会已回读的同校官网原文",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        if source_id == "S40" and url and not self.offline_only:
            from .connectors.lab_operations import official_lab_url

            if not official_lab_url(url, self.policy):
                raise PolicyDenied("实验室运行原件需要公开官方来源",
                                   detail={"reason_code": RC.P_POLICY_DENIED})
        lab_attachment_hints = False
        if source_id == "S40" and params.get("experiment_attachment_exploration") and self.store:
            search_id = str(params.get("search_task_id") or "")
            lab_attachment_hints = any(candidate.task_id == search_id and candidate.card_id == PROBE_CARD
                                       and candidate.params.get("experiment_probe") and source_id in candidate.sources
                                       for candidate in self.store.list_tasks(task.opportunity_id, task.run_id))
        if source_id == "S40" and params.get("search_task_id") and (lab_parent := params.get("lab_parent_id")):
            parent = self._linked_original(task, lab_parent, allow_undated=True)
            if (parent is None or parent.source_id != source_id
                    or not any(link.get("url") == url for link in parent.identifiers.get("lab_links", ()))):
                raise PolicyDenied("实验记录附件须关联本机会同源原件公开的链接",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        read_project_scope = {}
        attachment_parent_id = str(params.get("attachment_parent_id") or "")
        lot_search_task_id = str(params.get("lot_search_task_id") or "")
        institution_search_id = str(params.get("institution_procurement_search_task_id") or "")
        evidence_search_id = str(params.get("evidence_followup_search_task_id") or "")
        environment_parent = str(params.get("environmental_parent_id") or "")
        if KIND in params:
            read_project_scope = self._candidate_read_scope(
                task, opportunity, entity, source_id, url,
            )
            if not read_project_scope:
                raise PolicyDenied("探索回读须匹配本机会已复判的公开候选",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        elif (params.get("candidate_scope") == "affiliation_diagnosis"
                or params.get("affiliation_candidate_id") or params.get("affiliation_observation_id")):
            from ..runtime.affiliation_conflict import academic_affiliation_candidates

            observations = (self.store.list_observations(task.run_id, task.opportunity_id)
                            if self.store is not None else ())
            candidates = (academic_affiliation_candidates(entity, observations, self.policy)
                          if entity is not None and str(getattr(opportunity, "track", "")) == "academic" else ())
            candidate = next((lead for lead in candidates if lead.url == url
                              and lead.candidate_id == params.get("affiliation_candidate_id")
                              and lead.observation_id == params.get("affiliation_observation_id")), None)
            if candidate is None or source_id != "S29" or document_ref or fixture_id:
                raise PolicyDenied("任职冲突补读须对应本机会的同名官方候选",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            read_project_scope = {"kind": "affiliation_diagnosis", "url": url,
                                  "affiliation_candidate_id": candidate.candidate_id,
                                  "affiliation_observation_id": candidate.observation_id}
        elif environment_parent:
            parent = self._linked_original(task, environment_parent)
            if (str(getattr(opportunity, "track", "")) != "industry" or not parent
                    or parent.source_id != source_id or not util.domain_of(parent.url).endswith(".gov.cn")
                    or parent.access_level not in {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT}
                    or not any(link.get("url") == url for link in (parent.identifiers or {}).get("environmental_attachments", ()))):
                raise PolicyDenied("环评附件须来自本机会的同源官方公示",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            read_project_scope = {"kind": "environmental_attachment", "origin_document_id": parent.document_id,
                                  "publication_date": parent.publish_date}
        elif institution_search_id:
            tasks = self.store.list_tasks(task.opportunity_id, task.run_id) if self.store else ()
            search = next((candidate for candidate in tasks if candidate.task_id == institution_search_id
                           and candidate.card_id == "Q15" and candidate.tool == TOOL_SEARCH_RECORDS), None)
            if search is not None and source_id == "S29":
                read_project_scope = self._institution_procurement_scope(search, opportunity, entity)
            lead = (item for obs in self.store.list_observations(task.run_id, task.opportunity_id)
                    if obs.task_id == institution_search_id and obs.tool == TOOL_SEARCH_RECORDS
                    for item in obs.items if item.url == url and item.source_id == source_id) if read_project_scope else ()
            if not any(institution_procurement_candidate(item.url, item.title, item.snippet,
                           read_project_scope, self.policy)[0] for item in lead):
                raise PolicyDenied("机构采购补查回读须来自同编号的已执行检索",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            read_project_scope["search_task_id"] = institution_search_id
            read_project_scope["project_id"] = read_project_scope["project_ref"]
        elif self._industry_read(task, opportunity, entity, source_id, url):
            # A public issuer original has no academic funding or procurement scope.
            read_project_scope = {}
        elif evidence_search_id and source_id in {"S29", "S33"} and self.store:
            search = next((item for item in self.store.list_tasks(task.opportunity_id, task.run_id)
                           if item.task_id == evidence_search_id), None)
            discovery = search.params.get("academic_discovery", {}) if search else {}
            if source_id == "S33":
                if search and (search.params.get("evidence_followup") or {}).get("stage") == "grant_campus":
                    read_project_scope = self._academic_evidence_read_scope(task, evidence_search_id, url, opportunity, entity)
            elif discovery.get("kind") in {"reference", "profile"}:
                lead = any(obs.task_id == search.task_id and any(item.url == url and item.source_id == source_id
                           for item in obs.items) for obs in self.store.list_observations(task.run_id, task.opportunity_id))
                if not lead:
                    raise PolicyDenied("原件需绑定补查的候选链接", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
                if discovery["kind"] == "reference":
                    read_project_scope = {"kind": "academic_reference", "title": discovery["identifier"],
                                          "origin_document_id": discovery["origin_document_id"]}
            else:
                read_project_scope = self._academic_evidence_read_scope(task, evidence_search_id, url, opportunity, entity)
        elif evidence_search_id and source_id == "S40" and self.store:
            search = next((candidate for candidate in self.store.list_tasks(task.opportunity_id, task.run_id)
                           if candidate.task_id == evidence_search_id and candidate.tool == TOOL_SEARCH_RECORDS), None)
            if search and isinstance(followup := search.params.get("evidence_followup"), Mapping):
                if followup.get("kind") == "grant_equipment_budget":
                    original = self._linked_original(search, followup.get("origin_document_id"))
                    reference = followup.get("identifier")
                    if (not self._academic_resource_scope(search, followup, original, opportunity, entity)
                            or not any(item.url == url and item.source_id == source_id
                                       and item.identifiers.get("grant_reference") == reference
                                       for obs in self.store.list_observations(task.run_id, task.opportunity_id)
                                       if obs.task_id == evidence_search_id for item in obs.items)):
                        raise PolicyDenied("设备专项回读须来自同资助编号的检索结果",
                                           detail={"reason_code": RC.P_DEPENDENCY_UNMET})
                    read_project_scope = {"kind": "research_grant", "project_id": reference,
                                          "origin_document_id": original.document_id,
                                          "search_task_id": evidence_search_id}
        elif source_id == "S43" and not self.offline_only:
            from .connectors.regional_projects import regional_publisher

            origin = str(params.get("regional_search_task_id") or "")
            observations = self.store.list_observations(task.run_id, task.opportunity_id) if self.store and origin else ()
            lead = next((item for obs in observations if obs.task_id == origin
                         for item in obs.items if item.url == url and item.source_id == "S43"), None)
            if lead is None or not regional_publisher(url, self.policy):
                raise PolicyDenied("地方项目回读须来自本机会的正式发布方候选",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            info = lead.identifiers
            read_project_scope = {"titles": info.get("regional_names", ()), "topic": info.get("evidence_topic"),
                                  "project": info.get("regional_project"), "unit": info.get("regional_unit"),
                                  "scholar": info.get("regional_scholar"), "search_task_id": origin}
        elif lot_search_task_id and not self.offline_only:
            if not self.store:
                raise PolicyDenied("履约补证原件需有本批检索记录", detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            original_task = next((candidate for candidate in self.store.list_tasks(task.opportunity_id, task.run_id)
                                  if candidate.task_id == lot_search_task_id and source_id in candidate.sources), None)
            verified_lot = self._verified_lot_scope(original_task, opportunity) if original_task else {}
            found = any(obs.task_id == lot_search_task_id and obs.tool == "search_records"
                        and any(item.url == url and item.source_id == source_id for item in obs.items)
                        for obs in self.store.list_observations(task.run_id, task.opportunity_id))
            if not verified_lot or not found:
                raise PolicyDenied("履约补证原件须来自同标包已执行的定向检索",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            read_project_scope = {"subject": verified_lot["buyer"], "kind": "lot", "titles": (),
                                  "origin_document_id": verified_lot["origin_document_id"]}
        elif source_id in {"S41", "S42"} and not self.offline_only and not attachment_parent_id:
            original_task_id = str(params.get("project_search_task_id") or "")
            original_task = next((candidate for candidate in self.store.list_tasks(task.opportunity_id, task.run_id)
                                  if candidate.task_id == original_task_id), None) if self.store and original_task_id else None
            if original_task and original_task.opportunity_id == task.opportunity_id and source_id in original_task.sources:
                read_project_scope = self._project_scope_for(original_task, opportunity, entity)
                if read_project_scope.get("evidence_topic"):
                    observations = self.store.list_observations(task.run_id, task.opportunity_id)
                    found = any(obs.task_id == original_task_id and obs.tool == TOOL_SEARCH_RECORDS
                                and any(item.url == url and item.source_id == source_id for item in obs.items)
                                for obs in observations)
                    parent_id = str(params.get("lab_parent_id") or "")
                    if not found and parent_id and any(parent_id in obs.document_ids for obs in observations):
                        parent = self.store.find_document(parent_id)
                        identifiers = parent.identifiers if parent and parent.source_id == source_id else {}
                        trace = identifiers.get("project_trace") or {}
                        found = ((trace.get("bound") or trace.get("parent_project_only"))
                                 and trace.get("search_task_id") == original_task_id
                                 and any(link.get("url") == url for link in identifiers.get("project_links", ())))
                    if not found:
                        read_project_scope = {}
            if not read_project_scope:
                raise PolicyDenied("项目补证原件须关联同机会的已验证项目检索",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            read_project_scope["search_task_id"] = original_task_id
        if attachment_parent_id:
            opportunity_scope = self._as_dict(opportunity)
            parent = self.store.find_document(attachment_parent_id) if self.store else None
            if (opportunity_scope.get("opportunity_type") != "procurement_lot" or parent is None
                    or parent.run_id != task.run_id or parent.source_id != source_id):
                raise PolicyDenied("附件必须关联本标包已核验的同源原公告",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
            claims = self.store.list_claims(task.opportunity_id, task.run_id)
            verified = {cl.document_id for cl in claims if str(cl.status) == "accepted"}
            parent_opportunity_id = opportunity_scope.get("parent_opportunity_id")
            family = self.store.list_observations(task.run_id, parent_opportunity_id) if parent_opportunity_id else ()
            family = [*family, *self.store.list_observations(task.run_id, task.opportunity_id)]
            linked = {doc_id for observation in family if observation.tool == TOOL_READ_DOCUMENT
                      for doc_id in observation.document_ids}
            originals = [doc for doc_id in verified | linked if (doc := self.store.find_document(doc_id)) is not None]
            binding = procurement_attachment_binding(parent, self.store.get_document_text(parent.document_id) or "",
                                                       documents=originals, text_for=self.store.get_document_text)
            expected_scope = tuple(util.norm_for_match(str(opportunity_scope.get(key) or "")).casefold()
                                   for key in ("buyer", "project_ref"))
            if (attachment_parent_id not in verified | linked or not verified or not binding
                    or tuple(util.norm_for_match(value).casefold() for value in binding[:2]) != expected_scope
                    or not any(str(candidate.get("url") or "") == url for candidate in
                               (parent.identifiers or {}).get("procurement_attachments", ()))):
                raise PolicyDenied("附件发布记录与当前标包的采购人或编号无法核对",
                                   detail={"reason_code": RC.P_DEPENDENCY_UNMET})
        institution_read = bool(institution_search_id)
        institution_candidate = read_project_scope.get("publisher") == "academic_institution"
        request = ReadRequest(
            url=url,
            document_ref=document_ref,
            fixture_id=fixture_id,
            expected_type=(DocType.PROCUREMENT_NOTICE.value if institution_read
                           else str(params.get("expected_type") or "html")),
            max_chars=int(params.get("max_chars") or 20000),
            source_id=source_id,
            attachment_parent_id=attachment_parent_id,
            project_scope=read_project_scope,
            candidate_scope=(
                "institution_lead" if institution_read or institution_candidate
                else str(params.get("candidate_scope") or "")
            ),
            inventory_scope=self._inventory_scope(task, source_id, url),
            lab_attachment_hints=lab_attachment_hints,
        )
        connector = self._read_connector(request)
        if KIND in params:
            connector = self._candidate_reader(connector, url)
        if connector is None:
            raise PolicyDenied("本批没有可用的读原件连接器",
                               detail={"reason_code": RC.P_TOOL_NOT_ALLOWED})
        return _Plan(action="read", request=request,
                     calls=[(source_id or "read_document", connector)],
                     policy_blocked={},
                     budget_tokens={"run_id": str(task.run_id),
                                    "opportunity_id": str(task.opportunity_id)})

    def _inventory_scope(self, task: QueryTask, source_id: str, url: str) -> dict:
        if source_id != "S08" or self.store is None or self.offline_only:
            return {}
        source = self._source_decl(source_id)
        if not source or not source.supports.get("discover_official"):
            return {}
        for observation in self.store.list_observations(task.run_id, task.opportunity_id):
            if not observation.tool.startswith("search_"):
                continue
            for item in observation.items:
                ids = item.identifiers or {}
                if (item.url == url and item.source_id == source_id and ids.get("facility_scope") == "shared_inventory"
                        and ids.get("catalog_url") and ids.get("catalog_institution")):
                    return {"catalog_url": ids["catalog_url"], "catalog_institution": ids["catalog_institution"],
                            "portal_adapter": ids.get("portal_adapter"), "facility_label": item.title}
        return {}

    def _action_of(self, task: QueryTask) -> str:
        params = dict(task.params or {})
        if task.tool == TOOL_READ_DOCUMENT:
            return "read"
        if any(params.get(key) for key in ("url", "document_ref", "fixture_id")) and not any(
                params.get(key) for key in ("query", "q", "query_text", "search_query")):
            return "read"
        return "search"

    def _card(self, task: QueryTask):
        if not task.card_id:
            raise PolicyDenied("search 任务缺少 card_id",
                               detail={"reason_code": RC.P_ACTION_INVALID})
        try:
            return self.config.card(task.card_id)
        except Exception as exc:
            raise PolicyDenied(
                f"检索卡未登记: {task.card_id}", detail={"reason_code": RC.P_ACTION_INVALID}
            ) from exc

    @staticmethod
    def _explicit_query(params: Mapping[str, Any]) -> str:
        for key in ("query", "q", "query_text", "search_query"):
            value = params.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def _query_for(self, task: QueryTask, card, opportunity, entity,
                   params: Mapping[str, Any]) -> str:
        if explicit := self._explicit_query(params):
            return explicit
        templates = dict(getattr(card, "query_templates", {}) or {})
        template = str(templates.get("zh") or templates.get("en") or "")
        if not template:
            return ""
        return self._render_query(template, opportunity, entity, params)

    @staticmethod
    def _render_query(template: str, opportunity, entity, params: Mapping[str, Any]) -> str:
        attrs = getattr(entity, "attrs", None) or {}
        project_title = str((params.get("filters") or {}).get("project_title") or "")
        if not project_title and getattr(opportunity, "opportunity_type", "") in {"project_research", "site_research"}:
            project_title = str(getattr(opportunity, "title", "") or "")
        values = {
            "name": str(getattr(entity, "canonical_name", "") or ""),
            "legal_name": str(getattr(entity, "canonical_name", "")
                              or getattr(entity, "group_name", "") or ""),
            "unit": str(getattr(opportunity, "execution_unit", "")
                        or getattr(entity, "primary_unit", "") or ""),
            "site": str(getattr(opportunity, "execution_unit", "") or ""),
            "material": str(params.get("material")
                            or getattr(entity, "material_direction", "") or ""),
            "direction": str(getattr(entity, "material_direction", "") or ""),
            "project_ref": str(getattr(opportunity, "project_ref", "") or ""),
            "project_title": project_title,
            "buyer": str(getattr(opportunity, "buyer", "") or ""),
            "doi": str(params.get("doi") or ""),
            "instrument": str(params.get("instrument") or attrs.get("instrument") or ""),
            "sample": str(params.get("sample") or ""),
        }
        try:
            rendered = " ".join(template.format_map(_SafeFormat(values)).split())
        except Exception:
            rendered = template
        from ..runtime.query_guard import clean_rendered_query

        cleaned, _ = clean_rendered_query(rendered)
        return cleaned or rendered

    @staticmethod
    def _max_results(task: QueryTask, card, params: Mapping[str, Any]) -> int:
        for value in (params.get("max_results"), getattr(card, "max_results", None), 10):
            try:
                if value:
                    return max(1, int(value))
            except (TypeError, ValueError):
                continue
        return 10

    @staticmethod
    def _as_dict(value: Any) -> dict:
        if value is None:
            return {}
        if isinstance(value, Mapping):
            return dict(value)
        to_dict = getattr(value, "to_dict", None)
        if callable(to_dict):
            try:
                return dict(to_dict())
            except Exception:  # pragma: no cover - defensive
                return {}
        return {}

    @classmethod
    def _entity_context(cls, entity, params: Mapping[str, Any] | None = None) -> dict:
        """请求里的 entity 上下文：主体名称/单位（offline 主体门控与定位用）。"""
        data = cls._as_dict(entity)
        params = params or {}
        merged = dict(data)
        for key in ("canonical_name", "primary_unit", "group_name", "legal_name"):
            if not merged.get(key) and getattr(entity, key, None):
                merged[key] = getattr(entity, key)
        if params.get("legal_name") and not merged.get("legal_name"):
            merged["legal_name"] = str(params["legal_name"])
        if params.get("material") and not merged.get("material_direction"):
            merged["material_direction"] = str(params["material"])
        return merged

    @classmethod
    def _opportunity_context(cls, opportunity, params: Mapping[str, Any] | None = None) -> dict:
        """请求里的 opportunity 上下文：执行单元、买方、项目/标包号（Lead 集成修 1）。"""
        data = cls._as_dict(opportunity)
        params = params or {}
        merged = dict(data)
        for key in ("execution_unit", "buyer", "project_ref"):
            if not merged.get(key) and getattr(opportunity, key, None):
                merged[key] = getattr(opportunity, key)
        for key in ("execution_unit", "buyer", "project_ref", "project_id",
                    "project_no", "package_no"):
            if params.get(key) and not merged.get(key):
                merged[key] = str(params[key])
        return merged

    # ================================================================== #
    # dedupe / budget
    # ================================================================== #
    def _dedupe(self, task: QueryTask, plan: "_Plan", *, now: str,
                started: float) -> ExecutionResult | None:
        store = self.store
        key = str(task.idempotency_key or "").strip()
        if store is None or not key:
            return None
        run_id = str(task.run_id)
        # 只有账本已登记过该幂等键的任务才占用去重键：运行时先 add_task 再
        # execute；未登记的临时调用（测试/工具探针）不互相去重。
        known_task = None
        finder = getattr(store, "find_task_by_key", None)
        if callable(finder):
            try:
                known_task = finder(run_id, key)
            except Exception:
                known_task = None
        if known_task is None:
            return None
        try:
            first = bool(store.claim_idempotency(
                run_id, key, IDEMPOTENCY_KIND,
                ref=str(task.task_id or ""), now=now))
        except Exception:
            # 账本异常不折叠成空结果：按降级观察返回（运行时记录后重试）
            result = make_result(
                str(task.tool), ObsStatus.DEGRADED,
                error="幂等检查失败：账本不可用，本次未执行",
                request=plan.request.to_dict() if hasattr(plan.request, "to_dict") else {},
                request_count=0, stop_reason=RC.S_TOOL_FAILED)
            return self._finalize(task, plan, result, documents=(), now=now,
                                  started=started, retry_count=0)
        if first:
            return None
        result = make_result(
            str(task.tool), ObsStatus.EMPTY,
            per_source={}, request={}, request_count=0,
            error="重复任务已合并（幂等键已占用）",
            stop_reason=RC.P_DUPLICATE_TASK,
        )
        return self._finalize(task, plan, result, documents=(), now=now,
                              started=started, retry_count=0, forced_dedup=True)

    def _budget_remaining(self, run_id: str, opportunity_id: str) -> dict[str, int | None]:
        """返回剩余请求预算（``None`` 表示该层不限额）。"""
        limits = self._budget_limits(run_id)
        used_opportunity, used_run = self._budget_used(run_id, opportunity_id)
        remaining: dict[str, int | None] = {
            "opportunity": None if limits["opportunity"] is None
            else max(0, int(limits["opportunity"]) - used_opportunity),
            "run": None if limits["run"] is None
            else max(0, int(limits["run"]) - used_run),
        }
        return remaining

    def _budget_used(self, run_id: str, opportunity_id: str) -> tuple[int, int]:
        store = self.store
        if store is None:
            return 0, 0
        try:
            used_opportunity = int(
                store.budget_used(run_id, opportunity_id).get("requests", 0))
            used_run = int(store.budget_used(run_id).get("requests", 0))
        except Exception:  # pragma: no cover - defensive
            return 0, 0
        return used_opportunity, used_run

    def _budget_precheck(self, plan: "_Plan", task: QueryTask) -> bool:
        """执行前预检：剩余预算不足以覆盖本次计划请求数时返回 True。

        预检在幂等键占用之前发生，因此预算恢复后可重新执行同一任务（不产生
        DEDUPED 死锁）。
        """
        needed = len(getattr(plan, "calls", ()) or ())
        if needed <= 0 or self.store is None:
            return False
        if "q_coverage_rank" in task.params:
            needed = 1
            if (self.scheduling and self.scheduling.reserve_first_probes
                    and not self.store.has_first_request(task)):
                return True
        tokens = getattr(plan, "budget_tokens", None) or {}
        run_id = str(tokens.get("run_id") or "")
        opportunity_id = str(tokens.get("opportunity_id") or "")
        if not run_id:
            task = getattr(plan, "task", None)
            run_id = str(getattr(task, "run_id", "") or "") if task else ""
            opportunity_id = str(getattr(task, "opportunity_id", "") or "") if task else ""
        remaining = self._budget_remaining(run_id, opportunity_id)
        for value in remaining.values():
            if value is not None and value < needed:
                return True
        return False

    def _budget_blocked_result(self, task: QueryTask, plan: "_Plan", *, now: str,
                               started: float) -> ExecutionResult:
        """预算预检不足：blocked 观察，零请求，不占用幂等键。"""
        per_source: dict[str, SourceStatus] = {}
        for source_id, _connector in getattr(plan, "calls", ()) or ():
            per_source[source_id] = source_status(
                source_id, ObsStatus.BLOCKED, error="请求预算不足（预检，未执行）",
                limited=True)
        for source_id, status in (getattr(plan, "policy_blocked", None) or {}).items():
            per_source.setdefault(source_id, status)
        tokens = getattr(plan, "budget_tokens", None) or {}
        run_id = str(tokens.get("run_id") or "")
        opportunity_id = str(tokens.get("opportunity_id") or "")
        remaining = self._budget_remaining(run_id, opportunity_id) if run_id else {}
        error = ("请求预算不足以覆盖本任务全部计划请求（剩余 "
                 f"{remaining}），未执行任何请求")
        result = make_result(
            str(task.tool or ""), ObsStatus.BLOCKED,
            per_source=per_source,
            request=plan.request.to_dict() if hasattr(plan.request, "to_dict") else {},
            request_count=0, error=error, stop_reason=RC.P_BUDGET_EXHAUSTED,
        )
        return self._finalize(task, plan, result, documents=(), now=now,
                              started=started, retry_count=0)

    def reserve_first_requests(
        self, run_id: str, candidates: Mapping[str, Sequence[str]],
    ) -> None:
        if self.store is not None:
            limits = self._budget_limits(run_id)
            self.store.reserve_first_requests(
                run_id, candidates, opportunity_limit=limits["opportunity"],
                run_limit=limits["run"],
            )

    def _charge_request(
        self, task: QueryTask, *, reserve: int = 0, first_card: str = "",
        paper_index_step: bool = False,
    ) -> tuple[bool, str | None]:
        """Reserve budget for the next dispatch and release any unused prior reservation."""
        scope = request_scope.get()
        if scope is not None and self.transport_accounting:
            release_unsent_request("connector_moved_on_before_send")
            if scope.counts["external_sends"]:
                first_card = ""
        if scope is not None:
            scope.check()
        store = self.store
        if store is None:
            return True, None
        limits = self._budget_limits(task.run_id)
        protect = bool(self.scheduling and self.scheduling.reserve_first_probes)
        ticket_card = first_card if protect else ""
        paper_read_reserve = (0 if first_card or paper_index_step
                              else int(task.params.get("paper_read_request_reserve", 0)))
        if not store.charge_tool_request(
            task, opportunity_limit=limits["opportunity"], run_limit=limits["run"],
            reserve=reserve, protect_first=protect, first_card=ticket_card,
            paper_read_reserve=paper_read_reserve,
        ):
            return False, RC.P_BUDGET_EXHAUSTED
        if scope is not None and not self.offline_only:
            def refund() -> None:
                store.refund_unsent_tool_request(task, first_card=ticket_card)

            if self.transport_accounting:
                reserve_external_request(scope, refund)
            else:
                unsent_request.set(refund)
        return True, None

    def _budget_limits(self, run_id: str) -> dict[str, int | None]:
        limits: dict[str, int | None] = {
            "opportunity": _DEFAULT_REQUESTS_PER_OPPORTUNITY,
            "run": _DEFAULT_REQUESTS_PER_RUN,
        }
        thresholds = getattr(self.config, "thresholds", None)
        getter = getattr(thresholds, "get", None)
        if callable(getter):
            try:
                value = getter("budgets.requests_per_opportunity",
                               _DEFAULT_REQUESTS_PER_OPPORTUNITY)
                if value is not None:
                    limits["opportunity"] = int(value)
                value = getter("budgets.requests_per_run", _DEFAULT_REQUESTS_PER_RUN)
                if value is not None:
                    limits["run"] = int(value)
            except Exception:  # pragma: no cover - defensive
                pass
        run = None
        if self.store is not None and run_id:
            try:
                run = self.store.get_run(run_id)
            except Exception:
                run = None
        budget = getattr(run, "budget", None) if run is not None else None
        if isinstance(budget, Mapping):
            for key in ("requests_per_opportunity", "opportunity_requests"):
                if budget.get(key) is not None:
                    limits["opportunity"] = int(budget[key])
            for key in ("requests_per_run", "run_requests", "requests"):
                if budget.get(key) is not None:
                    limits["run"] = int(budget[key])
            if budget.get("unlimited"):
                limits["opportunity"] = None
                limits["run"] = None
        for key in list(limits):
            if limits[key] is not None and int(limits[key]) <= 0:
                limits[key] = None
        return limits

    # ================================================================== #
    # search execution
    # ================================================================== #
    def _execute_search(self, task: QueryTask, plan: "_Plan", ctx: ConnectorContext, *,
                        now: str, started: float) -> ExecutionResult:
        run_id = str(task.run_id)
        opportunity_id = str(task.opportunity_id)
        optional_reserve = int(task.params.get("q_coverage_optional_reserve", 0))
        reserve = max(optional_reserve, int(task.params.get("q_coverage_reserve", 0)))
        index_step = False
        scope = request_scope.get() if self.transport_accounting else None
        first_card = task.card_id if "q_coverage_rank" in task.params else ""

        def reserve_request() -> bool:
            nonlocal index_step
            first_unsent = scope is not None and not scope.counts["external_sends"]
            own_first = first_card if first_unsent else ""
            allowed, _ = self._charge_request(
                task, reserve=optional_reserve if own_first else reserve,
                paper_index_step=index_step, first_card=own_first,
            )
            if allowed:
                index_step = False
            return allowed

        ctx.reserve_request = reserve_request
        results: list[ToolResult] = []
        documents: list[ToolDocument] = []
        completed: dict[str, ToolResult] = {}
        retry_count = 0
        budget_blocked = False
        # These searches apply their scope to the combined results below.
        show_source_hits = not any(plan.request.filters.get(key) for key in (
            "verified_institution_procurement_scope", "verified_academic_work",
        ))
        # 白名单拒绝的来源先记为 blocked（没有发请求，不计预算）
        for source_id, status in plan.policy_blocked.items():
            results.append(make_result(
                task.tool, ObsStatus.BLOCKED, per_source={source_id: status},
                request=plan.request.to_dict(), request_count=0,
                error=status.error, stop_reason=RC.P_POLICY_DENIED,
            ))
        for source_index, (source_id, connector) in enumerate(plan.calls):
            if not self._offline_call_allowed(connector, action="search"):
                results.append(make_result(
                    task.tool, ObsStatus.BLOCKED,
                    per_source={source_id: source_status(
                        source_id, ObsStatus.BLOCKED, error="offline_only 禁止调用 live 连接器",
                        limited=True)},
                    request=plan.request.to_dict(), request_count=0,
                    error="offline_only 禁止调用 live 连接器", stop_reason="OFFLINE_ONLY",
                ))
                continue
            try:
                allowed, reason = self._charge_request(
                    task, reserve=optional_reserve if first_card else reserve,
                    first_card=first_card,
                )
            except (DispatchDeadlineReached, RunCancelled):
                if not completed:
                    raise
                break
            if not allowed:
                budget_blocked = True
                results.append(make_result(
                    task.tool, ObsStatus.BLOCKED,
                    per_source={source_id: source_status(
                        source_id, ObsStatus.BLOCKED, error="预算耗尽", limited=True)},
                    request=plan.request.to_dict(), request_count=0,
                    error="请求预算耗尽", stop_reason=reason or RC.P_BUDGET_EXHAUSTED,
                ))
                continue
            refund = unsent_request.get()
            per_source_request = plan.request.for_source(
                source_id, max_results=self._source_limit(source_id, plan.request.max_results))
            if query := plan.source_queries.get(source_id):
                per_source_request.query = query
            # An author/affiliation search can need one follow-on request before it returns works.
            index_step = (source_index == 0 and source_id == "S03" and task.card_id == "Q02"
                          and task.tool == TOOL_SEARCH_PAPERS
                          and "q_coverage_rank" in task.params
                          and bool(task.params.get("paper_read_request_reserve")))
            try:
                result = self._safe_call_search(connector, per_source_request, ctx)
            except (DispatchDeadlineReached, RunCancelled):
                if not completed:
                    raise
                break
            finally:
                index_step = False
            if result.request_count > 0 or (
                scope is None and not self._refund_zero_search(task, result, first_card, refund)
            ):
                first_card = ""
            result, retried, retry_budget_blocked = self._maybe_retry(
                connector, per_source_request, ctx, result,
                search=True, task=task, reserve=reserve, first_card=first_card)
            if result.request_count > 0:
                first_card = ""
            if retried:
                retry_count += 1
            if retry_budget_blocked:
                budget_blocked = True
            results.append(result)
            documents.extend(result.documents)
            completed[source_id] = result
            if show_source_hits:
                self._publish_hits(task, result.items, tuple(doc.document for doc in result.documents))

        fallbacks = {}
        if not (self.offline_only or task.params.get("q_coverage_revisit")
                or task.params.get("q_first_source")):
            for source_id, result in tuple(completed.items()):
                alternatives = self._search_alternatives(plan.request, source_id, result)
                if not alternatives:
                    continue
                try:
                    audit, extra = self._use_search_alternative(
                        plan.request, alternatives, completed, ctx,
                    )
                except (DispatchDeadlineReached, RunCancelled):
                    break
                fallbacks[source_id] = audit
                if extra is not None:
                    results.append(extra)
                    documents.extend(extra.documents)
                    if show_source_hits:
                        self._publish_hits(task, extra.items, tuple(doc.document for doc in extra.documents))
                budget_blocked |= audit["status"] == RC.P_BUDGET_EXHAUSTED
        merged_request = plan.request.to_dict()
        merged_request["source_receipts"] = {
            source_id: {"requests": result.request_count, "stop_reason": result.stop_reason}
            for source_id, result in completed.items()
        }
        if plan.source_queries:
            merged_request["source_queries"] = plan.source_queries
        # Preserve per-source discovery diagnostics (e.g. Bocha relevance
        # filtering) through aggregation; otherwise the audit only sees counts
        # and cannot explain why a source was empty.
        for result in results:
            request_meta = result.request if isinstance(result.request, Mapping) else {}
            if request_meta.get("discovery_routes"):
                merged_request.setdefault("discovery_routes", {}).update(request_meta["discovery_routes"])
            for key in ("relevance_filtered", "relevance_rejected"):
                if key not in request_meta:
                    continue
                if key not in merged_request:
                    merged_request[key] = request_meta[key]
                elif key == "relevance_rejected":
                    merged_request[key] = (
                        list(merged_request.get(key) or [])
                        + list(request_meta.get(key) or []))[:10]
        for source_id, audit in fallbacks.items():
            merged_request.setdefault("discovery_routes", {}).setdefault(source_id, {})["fallback"] = audit
        merged = aggregate_results(task.tool, results, request=merged_request)
        if institution_scope := plan.request.filters.get("verified_institution_procurement_scope"):
            items = []
            for item in merged.items:
                score, reason = institution_procurement_candidate(
                    item.url, item.title, item.snippet, institution_scope, self.policy)
                if score:
                    item.doc_type = DocType.PROCUREMENT_NOTICE.value
                    item.identifiers.update(candidate_scope="institution_lead",
                                            institution_procurement_search=True)
                    items.append(item)
                else:
                    merged.request["relevance_filtered"] = merged.request.get("relevance_filtered", 0) + 1
                    rejected = merged.request.setdefault("relevance_rejected", [])
                    if len(rejected) < 10:
                        rejected.append({"source_id": item.source_id, "title": util.clip(util.redact_pii(item.title), 160),
                                         "url": util.clip(util.redact_pii(item.url.split("?")[0].split("#")[0]), 300),
                                         "reason": reason})
            merged.items = items
            # Exact results carry URLs only. The read-side original must be bound before verification sees it.
            documents = []
        elif work_scope := plan.request.filters.get("verified_academic_work"):
            items = [item for item in merged.items
                     if academic_work_source(item.url, work_scope, self.policy, self.config)
                     and academic_work_matches(f"{item.title}\n{item.snippet}", work_scope)]
            for item in items:
                item.identifiers["academic_work_followup"] = work_scope
            merged.items = items
            documents = []
        seen = {util.url_key(item.url) for item in merged.items}
        candidates = []
        for result in results:
            for candidate in (result.request or {}).get(POOL, ()):
                key = util.url_key(candidate["url"])
                if key not in seen and len(candidates) < MAX_CANDIDATES:
                    seen.add(key)
                    candidates.append(candidate)
        if candidates:
            merged.request[POOL] = candidates
        budget_constrained = budget_blocked or self._any_budget_exhausted(results)
        if merged.status.usable:
            # 已成功/部分成功的观察不写预算停止原因（Lead 集成修 3）
            if str(merged.stop_reason or "") in {RC.P_BUDGET_EXHAUSTED, RC.S_BUDGET}:
                merged.stop_reason = None
        elif budget_constrained:
            merged.stop_reason = RC.P_BUDGET_EXHAUSTED
        finalized_docs = finalize_documents(documents, run_id=run_id, now=now)
        return self._finalize(task, plan, merged, documents=finalized_docs, now=now,
                              started=started, retry_count=retry_count)

    @staticmethod
    def _search_alternatives(request: SearchRequest, source_id: str, result: ToolResult) -> tuple[str, ...]:
        if (request.filters.get("verified_institution_procurement_scope")
                or request.filters.get("verified_evidence_followup")
                or request.filters.get("verified_q_coverage_revisit")):
            return ()
        if source_id == "S29" and result.stop_reason in _BOCHA_FAILURES:
            return _WEB_SEARCH_ALTERNATIVES.get((request.track, request.card_id), ())
        if (source_id == "S31" and result.status in
                {ObsStatus.DEGRADED, ObsStatus.BLOCKED, ObsStatus.UNKNOWN_EMPTY}
                and not str(result.stop_reason or "").startswith("P_")):
            return ("S03", "S04")
        return ()

    def _use_search_alternative(self, request: SearchRequest, alternatives: tuple[str, ...],
                                completed: dict[str, ToolResult], ctx: ConnectorContext
                                ) -> tuple[dict[str, Any], ToolResult | None]:
        def route(source_id, result, reused):
            return {"source_id": source_id, "status": result.status.value, "reused": reused}

        for source_id in alternatives:
            if (existing := completed.get(source_id)) and existing.status.usable and existing.items:
                return route(source_id, existing, True), None

        for source_id in alternatives:
            if source_id in request.sources or source_id in completed:
                continue
            declaration = self._source_decl(source_id)
            connector = self._connector_for_source(source_id)
            if (not declaration or not declaration.enabled_by_default or not connector
                    or not self._domain_allowed(declaration.url)
                    or self._source_connector_type(source_id) != connector.connector_type):
                continue
            branch = request.for_source(source_id, max_results=self._source_limit(source_id, request.max_results))
            if source_id in {"S08", "S33"}:
                unit = str(request.entity.get("primary_unit") or request.opportunity.get("execution_unit") or "")
                if declaration.supports.get("discover_official") or not connector.directory_for(
                        declaration.supports, request.card_id, unit):
                    continue
            supports_search = getattr(connector, "supports_search", None)
            if callable(supports_search) and not supports_search(branch):
                continue
            if source_id == "S37" and self.store is not None:
                branch.filters = {**branch.filters, "cutoff_date": self.store.get_run(ctx.run_id).cutoff_date}
            if ctx.reserve_request is not None and not ctx.reserve_request():
                return {"source_id": source_id, "status": RC.P_BUDGET_EXHAUSTED}, None
            result = self._safe_call_search(connector, branch, ctx)
            completed[source_id] = result
            return route(source_id, result, False), result

        for source_id in alternatives:
            if (existing := completed.get(source_id)) is not None:
                return route(source_id, existing, True), None
        return {"status": "unavailable"}, None

    def _safe_call_search(self, connector: Any, request: SearchRequest,
                          ctx: ConnectorContext) -> ToolResult:
        return self._call_connector(connector.search, request, ctx, request.sources)

    def _call_connector(
        self, call: Callable[[Any, ConnectorContext], ToolResult], request: Any,
        ctx: ConnectorContext, sources: Sequence[str], *, tool: str = "",
    ) -> ToolResult:
        """Normalize connector diagnostics to the sends recorded during its call."""
        started = time.perf_counter()
        scope = request_scope.get() if self.transport_accounting else None
        before = scope.counts["external_sends"] if scope is not None else 0
        binding = request_source.set(sources[0] if len(sources) == 1 else "")
        result = None
        try:
            result = self._ensure_tool_result(sources, call(request, ctx), started, tool=tool)
        except (DispatchDeadlineReached, RunCancelled):
            raise
        except PolicyDenied as exc:
            result = self._connector_error_result(sources, exc, "blocked",
                                                RC.P_POLICY_DENIED, started)
        except BlockedSource as exc:
            result = self._connector_error_result(sources, exc, "blocked",
                                                "ACCESS_DENIED", started)
        except Exception as exc:
            result = self._connector_error_result(sources, exc, "degraded",
                                                RC.S_TOOL_FAILED, started)
        finally:
            try:
                if scope is not None:
                    release_unsent_request((result.stop_reason if result else "") or "not_sent")
            finally:
                request_source.reset(binding)
        if scope is not None:
            result.request_count = scope.counts["external_sends"] - before
        return result

    def _ensure_tool_result(self, sources: Sequence[str], result: Any, started: float, *,
                            tool: str = "") -> ToolResult:
        latency = int((time.perf_counter() - started) * 1000)
        if not isinstance(result, ToolResult):
            return make_result(
                tool or str(getattr(result, "tool", "") or ""),
                ObsStatus.DEGRADED,
                per_source={sid: source_status(
                    sid, ObsStatus.DEGRADED, error="连接器返回值不合契约",
                    latency_ms=latency) for sid in (sources or ("unknown",))},
                error=f"连接器返回值不合契约: {type(result).__name__}",
                request_count=0, stop_reason=RC.S_TOOL_FAILED,
            )
        if not result.per_source and sources:
            result.per_source = {
                sid: source_status(sid, result.status, count=len(result.items),
                                   error=result.error,
                                   limited=result.status is ObsStatus.BLOCKED)
                for sid in sources
            }
        if not result.latency_ms:
            result.latency_ms = latency
        return result

    def _connector_error_result(self, sources: Sequence[str], exc: Exception, status: str,
                                stop_reason: str, started: float) -> ToolResult:
        latency = int((time.perf_counter() - started) * 1000)
        mapped = ObsStatus.DEGRADED if status == "degraded" else ObsStatus.BLOCKED
        error = f"连接器异常 {type(exc).__name__}: {exc}"
        return make_result(
            "", mapped,
            per_source={sid: source_status(
                sid, mapped, error=error, limited=mapped is ObsStatus.BLOCKED,
                latency_ms=latency) for sid in (sources or ("unknown",))},
            error=error, request_count=1, stop_reason=stop_reason,
        )

    def _refund_zero_search(
        self, task: QueryTask, result: ToolResult, first_card: str,
        refund: Callable[[], None] | None,
    ) -> bool:
        """Keep the first allowance when the connector returns before sending."""
        if not first_card or result.request_count or self.store is None:
            return False
        if refund is not None and unsent_request.get() is refund:
            unsent_request.set(None)
            refund()
            return True
        if request_scope.get() is None or self.offline_only:
            durable = self.scheduling and self.scheduling.reserve_first_probes
            self.store.refund_unsent_tool_request(task, first_card=first_card if durable else "")
            return True
        return False

    def _maybe_retry(self, connector: Any, request: Any, ctx: ConnectorContext,
                     result: ToolResult, *, search: bool, task: QueryTask,
                     reserve: int = 0, first_card: str = "") -> tuple[ToolResult, bool, bool]:
        """degraded 有界重试一次；返回 (结果, 是否重试, 是否因预算放弃重试)。"""
        if not retryable(result):
            return result, False, False
        try:
            allowed, _reason = self._charge_request(task, reserve=0 if first_card else reserve,
                                                    first_card=first_card)
        except (DispatchDeadlineReached, RunCancelled):
            return result, False, False
        if not allowed:
            return result, False, True
        try:
            self._sleep(_RETRY_DELAY_SECONDS)
        except Exception:  # pragma: no cover - defensive: sleep 注入不应失败
            pass
        try:
            if search:
                refund = unsent_request.get()
                retry_result = self._safe_call_search(connector, request, ctx)
                if not self.transport_accounting or request_scope.get() is None:
                    self._refund_zero_search(task, retry_result, first_card, refund)
            else:
                retry_result = self._safe_call_read(
                    connector, request, ctx, source_id=(request.source_id or "read_document"))
        except (DispatchDeadlineReached, RunCancelled):
            return result, False, False
        retry_result.request_count += result.request_count
        retry_result.latency_ms = int(result.latency_ms or 0) + int(
            retry_result.latency_ms or 0)
        if not retry_result.documents:
            retry_result.documents = list(result.documents)
        return retry_result, True, False

    @staticmethod
    def _any_budget_exhausted(results: Iterable[ToolResult]) -> bool:
        for result in results:
            if str(result.stop_reason or "") == RC.P_BUDGET_EXHAUSTED:
                return True
            for status in result.per_source.values():
                error = status.error if isinstance(status, SourceStatus) else \
                    str((status or {}).get("error") if isinstance(status, Mapping) else "")
                if error and "预算耗尽" in str(error):
                    return True
        return False

    # ================================================================== #
    # read execution
    # ================================================================== #
    def _execute_read(self, task: QueryTask, plan: "_Plan", ctx: ConnectorContext, *,
                      now: str, started: float) -> ExecutionResult:
        from .connectors.academic_portal import campus_root

        run_id = str(task.run_id)
        opportunity_id = str(task.opportunity_id)
        source_id, connector = plan.calls[0]
        reserve = int(task.params.get("q_coverage_optional_reserve", 0))
        if not self._offline_call_allowed(connector, action="read"):
            result = blocked_result(
                str(task.tool or ""), "offline_only 禁止调用 live 读原件连接器",
                stop_reason="OFFLINE_ONLY", request=plan.request.to_dict(),
                per_source={source_id: source_status(
                    source_id, ObsStatus.BLOCKED, error="offline_only", limited=True)},
            )
            return self._finalize(task, plan, result, documents=(), now=now,
                                  started=started, retry_count=0)
        allowed, reason = self._charge_request(task, reserve=reserve)
        if not allowed:
            result = make_result(
                task.tool, ObsStatus.BLOCKED,
                per_source={source_id: source_status(
                    source_id, ObsStatus.BLOCKED, error="预算耗尽", limited=True)},
                request=plan.request.to_dict(), request_count=0,
                error="请求预算耗尽", stop_reason=reason or RC.P_BUDGET_EXHAUSTED,
            )
            return self._finalize(task, plan, result, documents=(), now=now,
                                  started=started, retry_count=0)
        ctx.reserve_request = lambda: self._charge_request(task, reserve=reserve)[0]
        scope = plan.request.project_scope
        if scope.get("kind") == KIND:
            ctx.reserve_request = lambda: False
        result = self._safe_call_read(connector, plan.request, ctx, source_id=source_id)
        retry_count = 0
        # Q05 has independent official originals for different fact types. Keep the
        # remaining requests available for the other facets if one publisher is down.
        if source_id != "S43" and scope.get("kind") != KIND and retryable(result):
            result, retried, _budget_blocked = self._maybe_retry(
                connector, plan.request, ctx, result, search=False,
                task=task, reserve=reserve)
            if retried:
                retry_count = 1
        documents = finalize_documents(result.documents, run_id=run_id, now=now,
                                       fallback_source_id=source_id)
        # Parsing failures retain metadata and their actionable diagnosis. Evidence binding needs text.
        binding_kind = scope.get("kind") if (
            result.stop_reason != "PDF_PARSE_FAILED" or scope.get("kind") == KIND
        ) else None
        if binding_kind == KIND and documents:
            from .connectors.academic_portal import publisher_matches
            from .industry_originals import issuer_candidate_conflict

            subject = scope["subject"]
            cutoff = self.store.get_run(run_id).cutoff_date
            bound = []
            for original in documents:
                document = original.document
                excerpt = f"{document.title} {original.text[:1500]}"
                if (
                    not public_candidate_url(document.url, self.policy)
                    or util.url_key(document.url) != util.url_key(plan.request.url)
                    or document.access_level not in (
                        AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT,
                    )
                    or document.publish_date and document.publish_date > cutoff
                    or HARD_STOP.search(excerpt)
                ):
                    continue
                if scope["publisher"] == "academic_institution":
                    if not publisher_matches(subject, document.title, original.text):
                        continue
                elif (
                    issuer_candidate_conflict(excerpt, subject)
                    or scope["publisher"] == "issuer_disclosure"
                    and util.norm_for_match(subject) not in util.norm_for_match(
                        original.text[:3500]
                    )
                ):
                    continue
                document.identifiers[KIND] = {
                    key: scope[key] for key in ("candidate_id", "observation_id", "search_task_id")
                }
                bound.append(original)
            documents = bound
            if not documents:
                result = make_result(
                    task.tool, ObsStatus.EMPTY, request_count=result.request_count,
                    request=plan.request.to_dict(), stop_reason=RC.P_DEPENDENCY_UNMET,
                )
        elif binding_kind == "affiliation_diagnosis" and documents:
            root = campus_root(scope["url"], self.policy)
            documents = [original for original in documents if root and original.text
                         and campus_root(original.document.url, self.policy) == root]
            for original in documents:
                document = original.document
                # The same original can also be acquired for a different scoped opportunity.
                document.document_id = util.make_id("D", document.document_id, opportunity_id, "affiliation")
                document.identifiers.update(candidate_scope="affiliation_diagnosis",
                                            affiliation_candidate_id=scope["affiliation_candidate_id"],
                                            affiliation_observation_id=scope["affiliation_observation_id"])
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="未从候选官方机构读到任职正文")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        elif binding_kind == "institution_procurement" and documents:
            cutoff = self.store.get_run(run_id).cutoff_date
            bound = []
            for original in documents:
                document = original.document
                binding = institution_procurement_read_binding(document, original.text, scope, self.policy)
                if binding and document.publish_date and document.publish_date <= cutoff:
                    document.doc_type = DocType.PROCUREMENT_NOTICE
                    document.identifiers.update(candidate_scope="institution_lead", institution_procurement=binding)
                    bound.append(original)
            documents = bound
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="原件无可核对的同一采购人、编号、包号或发布日期")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        elif binding_kind == "academic_reference" and documents:
            from .connectors.open_paper_methods import scholarly_title_key

            key = scholarly_title_key(scope["title"])
            documents = [original for original in documents if
                         key and scholarly_title_key(original.document.title).startswith(key)
                         and util.domain_of(original.document.url) in self.policy.get("academic_paper_publishers", ())]
            for original in documents:
                original.document.identifiers["reference_origin_document_id"] = scope["origin_document_id"]
                if util.domain_of(original.document.url) == "proceedings.mlr.press":
                    original.document.access_level = AccessLevel.ABSTRACT
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="出版方原件未核对到参考文献题名")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        elif binding_kind == "research_grant" and documents:
            reference = scope["project_id"]
            campus = scope.get("grant_campus") or {}
            documents = [original for original in documents if
                         original.document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                         and official_grant_source(original.document.url, self.policy, self.config)
                         and (not campus or campus_root(original.document.url, self.policy) == campus["root"])
                         and util.citations_match_project_ref((original.text,), reference)]
            for original in documents:
                original.document.identifiers["grant_followup_reference"] = reference
                if campus:
                    original.document.identifiers["grant_campus_profile_id"] = campus["profile_document_id"]
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="原件未核对到与论文相同的资助编号")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        elif binding_kind == "funding_program" and documents:
            documents = [original for original in documents
                         if original.document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                         and any(scope["person"] in clause and scope["program"] in clause
                                 for clause in re.split(r"[。！？；;\n]", original.text))]
            for original in documents:
                original.document.identifiers["funding_program_origin_id"] = scope["origin_document_id"]
                original.document.identifiers["funding_program"] = scope["program"]
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="原件没有在同一段落对应本人和该资助类别")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        elif binding_kind in _ACADEMIC_WORK_CARDS and documents:
            cutoff = self.store.get_run(run_id).cutoff_date
            documents = [original for original in documents
                         if original.document.access_level in (AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT)
                         and (not original.document.publish_date or original.document.publish_date <= cutoff)
                         and academic_work_source(original.document.url, scope, self.policy, self.config)
                         and academic_work_matches(f"{original.document.title}\n{original.text}", scope)]
            for original in documents:
                original.document.identifiers["academic_work_followup"] = scope
                if binding_kind in {"project_procurement", "procurement_original", "paper_procurement"}:
                    original.document.identifiers["candidate_scope"] = "institution_lead"
            if not documents:
                result = make_result(task.tool, ObsStatus.EMPTY, per_source={source_id: source_status(
                    source_id, ObsStatus.EMPTY, error="原件未核对到同一项目题名或试验现场标识")},
                    request=plan.request.to_dict(), request_count=result.request_count,
                    stop_reason=RC.P_DEPENDENCY_UNMET)
        result.documents = documents
        return self._finalize(task, plan, result, documents=documents, now=now,
                              started=started, retry_count=retry_count)

    def _safe_call_read(self, connector: Any, request: ReadRequest,
                        ctx: ConnectorContext, *, source_id: str) -> ToolResult:
        return self._call_connector(connector.read, request, ctx, (source_id,),
                                    tool="read_document")

    # ================================================================== #
    # observation assembly
    # ================================================================== #
    def _publish_hits(self, task: QueryTask, items: Sequence[ObservationItem],
                      documents: Sequence[DocumentVersion] = ()) -> None:
        bus = getattr(self.store, "event_bus", None)
        if bus is None or not (items or documents):
            return
        hits = [
            {"title": hit.title, "url": hit.url,
             "type": hit.doc_type, "access": hit.access_level, "document": document,
             "doi": (hit.identifiers or {}).get("doi")
             or (hit.source_family if (hit.source_family or "").startswith("doi:") else "")}
            for sources, document in ((items, False), (documents, True))
            for hit in sources
        ]
        # Display only. The final observation and verification keep their normal commit order.
        bus.publish(Event("", task.run_id, "executing", EventType.TOOL_HITS_RETURNED,
                          {"tool": task.tool, "hits": hits}, util.utc_now_iso(),
                          task.opportunity_id, task.task_id))

    def _finalize(self, task: QueryTask, plan: "_Plan", result: ToolResult, *,
                  documents: Sequence[ToolDocument], now: str, started: float,
                  retry_count: int, forced_dedup: bool = False) -> ExecutionResult:
        run_id = str(task.run_id)
        docs = dedupe_documents(list(documents))
        if forced_dedup:
            status = ObsStatus.EMPTY
        elif getattr(plan, "action", "search") == "read":
            # 读原件的成功判据是“拿到原件版本/正文”，不是命中条目数
            status = result.status
            if status is ObsStatus.EMPTY and result.documents:
                status = ObsStatus.OK
        elif not result.per_source:
            status = result.status
        else:
            result.per_source = self._reconcile_per_source(
                result.per_source, result.items,
                tuple(getattr(plan.request, "sources", ()) or ()))
            status = combine_status(result.per_source, item_count=len(result.items))
        per_source_dict = {
            source_id: (value.to_dict() if isinstance(value, SourceStatus)
                        else dict(value) if isinstance(value, Mapping) else {})
            for source_id, value in result.per_source.items()
        }
        error = result.error or summarize_errors(result.per_source)
        stop_reason = result.stop_reason
        if forced_dedup:
            stop_reason = RC.P_DUPLICATE_TASK
        elif stop_reason is None:
            stop_reason = stop_reason_for(status)
        actual_params = plan.request.to_dict() if hasattr(plan.request, "to_dict") else {}
        if isinstance(result.request, Mapping):
            for key in ("discovery_routes", "relevance_filtered", "relevance_rejected", POOL,
                        "source_queries", "source_receipts", "historical_original"):
                if key in result.request:
                    actual_params[key] = result.request[key]
        if self.offline_only and result.request_count > 0:
            actual_params["fixture_requests"] = result.request_count
        observation = ToolObservation(
            observation_id=self._observation_id(task),
            run_id=run_id,
            opportunity_id=str(task.opportunity_id),
            task_id=str(task.task_id),
            tool=str(task.tool or result.tool or ""),
            actual_params=to_jsonable(actual_params),
            status=status,
            per_source=per_source_dict,
            items=tuple(result.items),
            document_ids=tuple(util.distinct_ordered(
                [doc.document.document_id for doc in docs])),
            request_count=int(result.request_count or 0),
            latency_ms=int((time.perf_counter() - started) * 1000),
            retry_count=int(retry_count or 0),
            error=error or None,
            stop_reason=stop_reason,
            created_at=now,
        )
        texts: dict[str, str] = {}
        for tool_document in docs:
            if tool_document.text:
                texts[tool_document.document.document_id] = tool_document.text
        self._publish_hits(task, observation.items, tuple(doc.document for doc in docs))
        return ExecutionResult(
            observation=observation,
            documents=tuple(doc.document for doc in docs),
            texts=texts,
        )

    def _observation_id(self, task: QueryTask) -> str:
        run_id = str(task.run_id)
        seq = None
        if self.store is not None:
            try:
                seq = int(self.store.next_seq(run_id, "observation", run_id))
            except Exception:
                seq = None
        if seq is None:
            seq = self._seq_fallback.get(run_id, 0) + 1
            self._seq_fallback[run_id] = seq
        return util.make_id("TO", run_id, str(getattr(task, "task_id", "") or ""), seq)

    def _early_blocked(self, task: QueryTask, exc: PolicyDenied, *, now: str,
                       started: float) -> ExecutionResult:
        reason_code = str((getattr(exc, "detail", None) or {}).get(
            "reason_code") or RC.P_POLICY_DENIED)
        sources: tuple[str, ...] = ()
        try:
            sources = tuple(task.sources or ())
            if not sources and task.card_id:
                sources = tuple(self.config.card(task.card_id).source_ids)
        except Exception:
            sources = ()
        per_source = {
            sid: source_status(sid, ObsStatus.BLOCKED, error=str(exc), limited=True)
            for sid in sources
        }
        result = blocked_result(
            str(task.tool or ""), str(exc), stop_reason=reason_code,
            per_source=per_source,
            request={"task_id": str(getattr(task, "task_id", "") or ""),
                     "card_id": str(getattr(task, "card_id", "") or ""),
                     "sources": list(sources)},
        )
        className = _Plan(action="search", request=_NullRequest(sources=sources),
                          calls=[], policy_blocked={})
        return self._finalize(task, className, result, documents=(), now=now,
                              started=started, retry_count=0)

    # ================================================================== #
    # per-source reconciliation / offline guard
    # ================================================================== #
    @staticmethod
    def _reconcile_per_source(per_source: Mapping[str, Any],
                              items: Sequence[Any],
                              requested_sources: Sequence[str] = ()
                              ) -> dict[str, SourceStatus]:
        """让 ``per_source`` 的计数/状态与 items 真实归属一致（Lead 集成修 2）。

        * items 来自哪个 ``source_id`` 就以哪个来源计数（缺失则补 ok 条目）；
        * 连接器声明 ok 但该来源没有条目 → 归一为 empty；
        * 保留 degraded/blocked/unknown_empty 等失败状态与错误信息。
        """
        normalized: dict[str, dict] = {}
        for source_id, value in (per_source or {}).items():
            if isinstance(value, SourceStatus):
                data = value.to_dict()
            elif isinstance(value, Mapping):
                data = dict(value)
            else:  # pragma: no cover - defensive
                data = {"status": ObsStatus.DEGRADED.value, "error": "invalid source status"}
            data["source_id"] = str(source_id)
            data.setdefault("status", ObsStatus.DEGRADED.value)
            try:
                data["count"] = int(data.get("count") or 0)
            except (TypeError, ValueError):
                data["count"] = 0
            normalized[str(source_id)] = data
        counts: dict[str, int] = {}
        for item in items:
            source_id = str(getattr(item, "source_id", "") or "")
            if not source_id:
                continue
            counts[source_id] = counts.get(source_id, 0) + 1
        for source_id, count in counts.items():
            entry = normalized.get(source_id)
            if entry is None:
                normalized[source_id] = source_status(
                    source_id, ObsStatus.OK, count=count).to_dict()
            else:
                entry["count"] = count
                if str(entry.get("status")) in (ObsStatus.OK.value, ObsStatus.EMPTY.value):
                    entry["status"] = ObsStatus.OK.value
        for source_id, entry in normalized.items():
            if (items and str(entry.get("status")) == ObsStatus.OK.value
                    and int(entry.get("count") or 0) == 0):
                # 有条目但该来源声称 ok 且无归属条目：归一为 empty
                entry["status"] = ObsStatus.EMPTY.value
        ordered: list[str] = []
        for source_id in requested_sources:
            source_id = str(source_id)
            if source_id in normalized and source_id not in ordered:
                ordered.append(source_id)
        for source_id in sorted(normalized):
            if source_id not in ordered:
                ordered.append(source_id)
        return {source_id: SourceStatus.from_dict(normalized[source_id])
                for source_id in ordered}

    def _offline_call_allowed(self, connector: Any, *, action: str) -> bool:
        """``offline_only`` 时只允许 offline 夹具连接器（读原件还允许账本 reader）。"""
        if not self.offline_only:
            return True
        connector_type = str(getattr(connector, "connector_type", ""))
        if connector_type == "offline":
            return True
        return action == "read" and connector_type == "reader"

    # ================================================================== #
    # connector selection
    # ================================================================== #
    def _connector_for_source(self, source_id: str) -> Any | None:
        connector = self._by_source.get(str(source_id))
        if connector is not None:
            return connector
        connector_type = self._source_connector_type(source_id)
        if not connector_type:
            return None
        for key in sorted(self.connectors):
            candidate = self.connectors[key]
            if str(getattr(candidate, "connector_type", "")) == connector_type:
                return candidate
        return None

    def _offline_connector(self) -> Any | None:
        return self._offline_connectors[0] if self._offline_connectors else None

    def _read_connector(self, request: ReadRequest) -> Any | None:
        candidates = [self.connectors[key] for key in sorted(self.connectors)]
        candidates = [connector for connector in candidates
                      if callable(getattr(connector, "read", None))]
        if request.fixture_id:
            for connector in candidates:
                if str(getattr(connector, "connector_type", "")) == "offline":
                    return connector
        # source-specific read adapter: an OpenAlex/Crossref read produces a
        # typed document version, the generic reader cannot know the metadata
        declared = self._source_connector_type(request.source_id) if request.source_id else ""
        if getattr(request, "attachment_parent_id", ""):
            return next((connector for connector in candidates
                         if str(getattr(connector, "connector_type", "")) == "reader"), None)
        if not self.offline_only and util.guangdong_trade_notice_url(request.url):
            for connector in candidates:
                if str(getattr(connector, "connector_type", "")) == "guangdong_public_trading":
                    return connector
        if declared in {"openalex", "crossref", "http_html", "open_paper_methods", "shared_instrument", "cnbm_procurement"}:
            for connector in candidates:
                if str(getattr(connector, "connector_type", "")) == declared:
                    return connector
        if request.fixture_id:
            for connector in candidates:
                if str(getattr(connector, "connector_type", "")) == "offline":
                    return connector
        if self.offline_only and not request.document_ref:
            for connector in candidates:
                if str(getattr(connector, "connector_type", "")) == "offline":
                    return connector
        for connector in candidates:
            if str(getattr(connector, "name", "")) == TOOL_READ_DOCUMENT:
                return connector
        for connector in candidates:
            if str(getattr(connector, "connector_type", "")) == "offline":
                return connector
        return candidates[0] if candidates else None

    def _source_decl(self, source_id: str) -> Any | None:
        config = self.config
        if config is None:
            return None
        try:
            return config.source(source_id)
        except Exception:
            return None

    def _source_known(self, source_id: str) -> bool:
        return self._source_decl(source_id) is not None

    def _source_connector_type(self, source_id: str) -> str:
        declaration = self._source_decl(source_id)
        return str(getattr(declaration, "connector", "") or "")

    def _source_limit(self, source_id: str, requested: int) -> int:
        declaration = self._source_decl(source_id)
        supports = getattr(declaration, "supports", None) if declaration is not None else None
        limit = 0
        if isinstance(supports, Mapping):
            try:
                limit = int(supports.get("per_source_limit") or 0)
            except (TypeError, ValueError):
                limit = 0
        if limit > 0:
            return max(1, min(int(requested), limit))
        return max(1, int(requested))

    def _domain_allowed(self, url: str) -> bool:
        if not url:
            return True
        policy = self.policy
        if policy is None:
            return True
        checker = getattr(policy, "domain_allowed", None)
        if callable(checker):
            try:
                return bool(checker(url))
            except Exception:  # pragma: no cover - defensive
                return True
        allowed = list(getattr(policy, "allowed_domains", ()) or ())
        if not allowed:
            return True
        host = util.domain_of(url)
        if not host:
            return False
        return any(host == domain or host.endswith("." + domain) for domain in allowed)

    def _tool_allowlist(self) -> tuple[str, ...]:
        policy = self.policy
        allowlist = getattr(policy, "tool_allowlist", ()) if policy is not None else ()
        try:
            return tuple(str(name) for name in (allowlist or ()))
        except TypeError:  # pragma: no cover - defensive
            return ()

    # ================================================================== #
    # lifecycle
    # ================================================================== #
    def close(self) -> None:
        closure_error: list[str] = []
        for key in sorted(self.connectors):
            closer = getattr(self.connectors[key], "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception as exc:  # pragma: no cover - defensive
                    closure_error.append(f"{key}: {exc}")
        if closure_error:
            raise ToolError("关闭连接器失败: " + "; ".join(closure_error))

    def __enter__(self) -> "ToolRegistry":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class _Plan:
    """一次执行的内部计划（动作、请求、待调用来源、策略拒绝来源）。"""

    __slots__ = ("action", "request", "calls", "policy_blocked", "budget_tokens", "source_queries")

    def __init__(self, *, action: str, request: Any, calls: list[tuple[str, Any]],
                 policy_blocked: dict[str, SourceStatus],
                 budget_tokens: dict[str, str] | None = None,
                 source_queries: dict[str, str] | None = None) -> None:
        self.action = action
        self.request = request
        self.calls = calls
        self.policy_blocked = policy_blocked
        self.budget_tokens = dict(budget_tokens or {})
        self.source_queries = dict(source_queries or {})


class _NullRequest:
    """早失败观察的占位请求。"""

    __slots__ = ("sources",)

    def __init__(self, sources: Sequence[str] = ()) -> None:
        self.sources = tuple(sources or ())

    def to_dict(self) -> dict:
        return {"sources": list(self.sources)}


class _SafeFormat(dict):
    """``str.format_map`` 的安全字典：缺字段填空串，不抛 KeyError。"""

    def __missing__(self, key: str) -> str:
        return ""


__all__ = ["IDEMPOTENCY_KIND", "ToolRegistry"]
