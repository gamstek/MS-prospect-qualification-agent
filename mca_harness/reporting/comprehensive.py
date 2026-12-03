"""Comprehensive human-readable execution report (``reports/report.md``).

Unlike the strict eight-section report, this file is decision-first and traces
*all* tool calls/observations, model events, source blocks and Bocha rejection
reasons in one place.  It is generated automatically with the other reports.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from .. import util
from .publish import inventory_observed_date
from .report import (
    business_workflow_lines,
    _accepted_claims,
    _active_gaps,
    _closed_window_action,
    _document_access_label,
    _md_plain,
    _opportunity_overview_rows,
    _opportunity_scope,
    _score_map,
    _source_label,
    _paper_manual_review_section,
    _source_status_lines,
    _stop_reason_text,
    _table,
    _window_deadline_text,
)


def _payload(event: Mapping[str, Any]) -> Mapping[str, Any]:
    value = event.get("payload")
    return value if isinstance(value, Mapping) else {}


def _value(value: Any, default: str = "—") -> str:
    if value is None or value == "":
        return default
    enum_value = getattr(value, "value", None)
    if enum_value is not None:
        return str(enum_value)
    return str(value)


def _model_summary(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    durations: list[int] = []
    errors: list[str] = []
    for event in events:
        kind = str(event.get("event_type") or "")
        counts[kind] += 1
        payload = _payload(event)
        if kind == "model_call_finished":
            try:
                durations.append(int(payload.get("duration_ms") or 0))
            except (TypeError, ValueError):
                pass
            error = str(payload.get("error") or "").strip()
            if error:
                errors.append(error[:240])
    return {
        "proposals": counts.get("model_call_started", 0),
        "finished": counts.get("model_call_finished", 0),
        "cancelled": counts.get("model_call_cancelled", 0),
        "fallback": counts.get("llm_fallback", 0),
        "agent_fallback": counts.get("agent_fallback", 0),
        "timeouts": sum(1 for error in errors if "timeout" in error.lower()),
        "budget_exceeded": counts.get("model_budget_exceeded", 0),
        "durations": durations,
        "errors": errors,
    }


def _source_summary(observation: Any) -> str:
    per_source = getattr(observation, "per_source", {}) or {}
    bits: list[str] = []
    for source_id, status in per_source.items():
        if isinstance(status, Mapping):
            name = str(status.get("status") or "")
            count = status.get("count", 0)
            error = str(status.get("error") or "")
        elif isinstance(status, str):
            name, count, error = status, 0, ""
        else:
            name = str(getattr(status, "status", ""))
            count = getattr(status, "count", 0)
            error = str(getattr(status, "error", "") or "")
        try:
            count = int(count)
        except (TypeError, ValueError):
            count = 0
        bit = f"{source_id}:{name}({count})"
        if error:
            bit += f" [{error[:80]}]"
        bits.append(bit)
    return "；".join(bits) if bits else "—"


def _rejected_rows(raw_observations: Sequence[Mapping[str, Any]]) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = []
    for payload in raw_observations:
        request = (payload.get("actual_params") or payload.get("request")) if isinstance(payload, Mapping) else None
        if not isinstance(request, Mapping):
            continue
        rejected = request.get("relevance_rejected") or []
        if not isinstance(rejected, list):
            continue
        for item in rejected:
            if not isinstance(item, Mapping):
                continue
            rows.append((
                _value(payload.get("task_id")),
                _value(item.get("title")),
                _value(item.get("url")),
                _value(item.get("reason")),
            ))
    return rows


def _overall_analysis(*, run: Any, config: Any, counts: Mapping[str, Any],
                      scores: Mapping[str, Any], claims: Sequence[Any],
                      model: Mapping[str, Any], tasks: Sequence[Any],
                      observations: Sequence[Any], gaps: Sequence[Any],
                      rejected: Sequence[tuple[Any, ...]]) -> list[str]:
    accepted = _accepted_claims(claims)
    formal = sum(1 for score in scores.values() if getattr(score, "s", None) is not None)
    blocked_sources = []
    for observation in observations:
        for source_id, status in (getattr(observation, "per_source", {}) or {}).items():
            state = status.get("status") if isinstance(status, Mapping) else getattr(status, "status", "")
            if str(state) in ("blocked", "limited", "degraded"):
                blocked_sources.append(str(source_id))
    blocked_sources = list(dict.fromkeys(blocked_sources))
    lines = ["## 0. 总体分析（Agent 本次审查结论）", ""]
    lines.append(
        f"- 批次 **{_md_plain(getattr(run, 'run_id', '—'))}**："
        f"机会 **{counts.get('opportunities', 0)}** 个，任务 **{counts.get('tasks', 0)}**，"
        f"观察 **{counts.get('observations', 0)}**，原件 **{counts.get('documents', 0)}**，"
        f"已核事实 **{len(accepted)}** 条，正式分 **{formal}** 个。")
    if accepted:
        lines.append("- **结论**：已形成可核事实；请按各机会评分/证据表复核后再作商业判断。")
    else:
        lines.append(
            "- **结论**：本次审查**未形成可核事实，不能下客户/采购结论**。"
            "报告只说明查了什么、返回了什么、为什么不足。")
    if blocked_sources:
        lines.append("- **来源阻塞**：" + "、".join(blocked_sources))
    if rejected:
        lines.append(f"- **网页候选被过滤**：{len(rejected)} 条；详见第 3.3 节。")
    lines.append(
        f"- **模型状态**：提案 {model.get('proposals', 0)} 次，完成 {model.get('finished', 0)} 次，"
        f"超时 {model.get('timeouts', 0)} 次，LLM fallback {model.get('fallback', 0)} 次。"
        "模型失败不等于没有资料，但会阻止事实抽取。")
    retries = sum(task.query_version > 1 for task in tasks)
    lines.append(f"- **卡片重试**：重试任务 {retries} 个。")
    lines.append(f"- **开放缺口**：{len(gaps)} 个；见第 5 节。")
    lines.append("")
    lines.append("**阅读顺序**：本节 → 1 执行状态 → 2 机会速览 → 3 工具调用/返回 → 4 原件/事实 → 5 缺口与下一步。")
    lines.append("")
    return lines


def render_comprehensive_report(
    *, run: Any, config: Any, views: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]] | None = None,
    raw_observations: Sequence[Mapping[str, Any]] | None = None,
    generated_at: str = "",
) -> str:
    """Render one all-in-one execution report for humans and auditors."""
    entities = list(views.get("entities") or ())
    opportunities = list(views.get("opportunities") or ())
    claims = list(views.get("claims") or ())
    raw_docs = views.get("documents") or {}
    if isinstance(raw_docs, Mapping):
        docs_map = dict(raw_docs)
    else:
        docs_map = {str(getattr(doc, "document_id", index)): doc
                    for index, doc in enumerate(raw_docs)}
    scores = _score_map(views.get("scores") or {})
    opp_map = {str(opportunity.opportunity_id): opportunity for opportunity in opportunities}
    gaps = _active_gaps(list(views.get("gaps") or ()), opp_map)
    tasks = list(views.get("tasks") or ())
    observations = list(views.get("observations") or ())
    counts = {
        "entities": len(entities), "opportunities": len(opportunities),
        "tasks": len(tasks), "observations": len(observations),
        "documents": len(docs_map), "claims": len(claims),
        "accepted_claims": len(_accepted_claims(claims)),
        "gaps_public": len(gaps),
    }
    events = list(events or ())
    raw_observations = list(raw_observations or ())
    model = _model_summary(events)
    rejected = _rejected_rows(raw_observations)
    scores_map = scores
    outcome = next((_payload(event) for event in reversed(events)
                    if event.get("event_type") == "batch_end"), {})
    failures = outcome.get("failed_opportunities")
    pending = outcome.get("pending_opportunities")

    lines = [
        "# 研究执行综合报告（report.md）",
        "",
        f"- run_id：**{_md_plain(getattr(run, 'run_id', '—'))}**",
        f"- 研究截止日：{_md_plain(getattr(run, 'cutoff_date', '—'))}"
        f"（{_md_plain(getattr(run, 'cutoff_tz', '—'))}）",
        f"- 生成时间：{_md_plain(generated_at or '—')}",
        f"- 配置摘要：{_md_plain(getattr(run, 'config_digest', '—'))}",
        f"- 免责声明：本报告只汇总冻结账本与工具返回，不把搜索摘要当作证据；"
        "未形成事实处一律标“证据不足/待核”。",
        "",
    ]
    lines.extend(_overall_analysis(
        run=run, config=config, counts=counts, scores=scores_map, claims=claims,
        model=model, tasks=tasks, observations=observations, gaps=gaps,
        rejected=rejected))

    lines += ["## 1. 执行状态", ""]
    lines += _table(["项目", "值"], [
        ("run 状态", _value(getattr(run, "status", ""), "—")),
        ("机会", counts["opportunities"]), ("任务", counts["tasks"]),
        ("观察", counts["observations"]), ("读到的原件", counts["documents"]),
        ("候选事实", counts["claims"]), ("已核事实", counts["accepted_claims"]),
        ("开放缺口", counts["gaps_public"]),
    ])
    if failures:
        lines.append("- 运行异常待恢复：" + "、".join(_md_plain(value) for value in failures))
    if pending:
        lines.append("- 本批尚未执行：" + "、".join(_md_plain(value) for value in pending))
    if outcome.get("cancelled"):
        lines.append("- 批次已取消，已提交的原件和证据可从检查点续跑。")
    if model["durations"]:
        lines.append(f"- 模型调用耗时（ms）：{', '.join(str(x) for x in model['durations'])}")
    if model["errors"]:
        lines.append("- 模型错误：")
        for error in model["errors"][:6]:
            lines.append(f"  - `{error}`")
    lines.append("")
    lines += ["### 来源与阻塞", ""]
    lines += _source_status_lines(config, tasks, observations)
    lines.append("")

    lines += ["## 2. 机会速览", ""]
    entity_map = {str(getattr(entity, "entity_id", "")): entity for entity in entities}
    stops = {event.get("opportunity_id"): _payload(event).get("stop_reason")
             for event in events if event.get("event_type") == "score"}
    rows = []
    overview = _opportunity_overview_rows(opp_map, entity_map, scores_map, _accepted_claims(claims), config)
    for opp_id, name, unit, scope, project, window, tier, score, coverage, count, missing, action in overview:
        deadline = _window_deadline_text(opp_map[opp_id], getattr(run, "cutoff_date", None))
        rows.append((opp_id, name, unit, scope, project, tier, score, coverage, count, window,
                     deadline, _stop_reason_text(stops.get(opp_id)), missing, action))
    lines += _table(["机会 ID", "对象", "执行单元", "研究范围", "项目/标包", "档位", "总分/区间",
                     "覆盖率", "已核事实", "窗口", "窗口截止日", "停止原因", "关键缺口", "下一步"], rows)
    lines.append("")
    lines.extend(business_workflow_lines(opp_map, scores_map, {claim.claim_id: claim for claim in claims}, config))

    decisions = [(event, _payload(event)) for event in events if event.get("event_type") == "evidence_decision"]
    if decisions:
        lines += ["### 按证据选择的补查", ""]
        lines += _table(["决策", "机会及轮次", "缺口", "选中的问题", "依据", "为何先查", "预期及停止条件"], [
            (data.get("decision_id"), f"{event.get('opportunity_id')} 第{int(data.get('round_index') or 0) + 1}轮",
             data.get("gap_code") or "—", "；".join(
                 f"{row.get('card_id')} {row.get('question')}"
                 + (f"（预计缺失维度权重 {row['estimated_new_weight']}，请求 {row['estimated_requests']}）"
                    if "estimated_new_weight" in row else "")
                 + (f"（同入口 {row['historical_attempts']} 次，回读 {row['historical_readbacks']} 次，"
                    f"实际请求 {row['historical_requests']} 次）" if row.get("historical_attempts") else "")
                 for row in data.get("selected", [])),
             "、".join(data.get("evidence_ids", [])), f"{data.get('method')} · {data.get('reason')}",
             "；".join(filter(None, (data.get("expected_change"), data.get("stop_if")))))
            for event, data in decisions
        ])
        lines.append("")
        results = [_payload(event) for event in events if event.get("event_type") == "evidence_decision_result"]
        if results:
            lines += _table(["决策", "入口", "这一步取得什么", "核对原件", "已核事实", "未接纳原因", "请求"], [
                (data.get("decision_id"), f"{data.get('card_id')} / {data.get('tool')}",
                 data.get("outcome"), "、".join(data.get("documents", ())),
                 "；".join(f"{row.get('claim_id')}（{row.get('support')}）{row.get('fact')}" for row in data.get("accepted", ())),
                 "、".join(f"{key} × {count}" for key, count in (data.get("unaccepted") or {}).items()) or data.get("stop_reason"),
                 data.get("requests", 0)) for data in results
            ])
            lines.append("")

    lines += ["## 3. 工具调用与返回", "", "### 3.1 任务", ""]
    task_rows = []
    for task in tasks:
        params = getattr(task, "params", {}) or {}
        task_rows.append((
            getattr(task, "task_id", ""),
            getattr(task, "card_id", ""),
            task.query_version,
            getattr(task, "tool", ""),
            "、".join(getattr(task, "sources", ()) or ()),
            str(params.get("query") or "")[:100],
            _value(getattr(task, "status", "")),
            _value(getattr(task, "stop_reason", "")),
        ))
    lines += _table(["任务", "卡", "尝试版本", "工具", "来源", "query", "状态", "停止原因"], task_rows)
    lines += ["", "### 3.2 观察与逐源返回", ""]
    obs_rows = []
    for obs in observations:
        obs_rows.append((
            getattr(obs, "task_id", ""),
            getattr(obs, "tool", ""),
            _value(getattr(obs, "status", "")),
            len(getattr(obs, "items", ()) or ()),
            _source_summary(obs),
            _value(getattr(obs, "error", "")),
            _value(getattr(obs, "stop_reason", "")),
        ))
    lines += _table(["任务", "工具", "状态", "命中数", "逐源状态", "错误", "停止原因"], obs_rows)
    lines.append("")

    lines += ["### 3.3 网页候选被拒绝原因", ""]
    if rejected:
        lines += _table(["任务", "标题", "URL", "原因"], rejected[:50])
    else:
        lines.append("本批次无网页候选过滤明细。")
    lines.append("")

    lines += ["### 3.4 工具返回的命中样例", ""]
    hit_rows = []
    for obs in observations:
        for item in list(getattr(obs, "items", ()) or ())[:5]:
            hit_rows.append((
                getattr(obs, "task_id", ""),
                getattr(item, "source_id", ""),
                getattr(item, "title", "")[:100],
                getattr(item, "url", "")[:120],
                getattr(item, "publish_date", "") or "—",
                "域受限，待补证" if (getattr(item, "identifiers", {}) or {}).get("read_access") == "domain_restricted"
                else "—",
            ))
    if hit_rows:
        lines += _table(["任务", "来源", "标题", "URL", "日期", "回读限制"], hit_rows[:60])
    else:
        lines.append("无／不适用：工具没有返回可列出的命中项。")
    lines.append("")

    academic_ids = {opp.opportunity_id for opp in opportunities if _value(opp.track) == "academic"}
    lines.extend(_paper_manual_review_section([obs for obs in observations if obs.opportunity_id in academic_ids],
                                             list(docs_map.values()), getattr(run, "cutoff_date", None)))
    lines += ["## 4. 原件与事实", ""]
    focused = [data for event in events if event.get("event_type") == "model_call_finished"
               and (data := _payload(event)).get("additional_reads")]
    if focused:
        lines += ["### 定向补读", ""]
        lines += _table(["原件", "核对问题", "补读次数", "位置", "仍待核"], [
            ("、".join(data.get("document_refs", [])), data.get("target_gap"), data.get("additional_reads"),
             "、".join(data.get("section_refs", [])),
             "；".join(f"{item.get('field')} · {item.get('reason')}" for item in data.get("missing_fields", [])))
            for data in focused
        ])
        lines.append("")
    reviewed = [row for event in events if event.get("event_type") == "semantic_review"
                for row in _payload(event).get("findings", ())]
    if reviewed:
        lines += ["### 语义复核", ""]
        lines += _table(["原件", "判断键", "复核处理", "依据", "原候选", "保留的候选"], [
            (row.get("document_id"), row.get("judgment_key"),
             {"narrowed": "缩小结论", "withheld": "转待核", "kept": "交规则核验"}.get(row.get("status"), "—"),
             row.get("reason"), row.get("before"), row.get("after")) for row in reviewed
        ])
        lines.append("")
    lines += ["### 4.1 已读原件", ""]
    doc_rows = []
    for doc in docs_map.values():
        observed = inventory_observed_date(doc, getattr(run, "cutoff_date", None))
        doc_rows.append((
            getattr(doc, "document_id", ""),
            getattr(doc, "source_id", ""),
            getattr(doc, "title", "")[:110],
            util.clip(str(getattr(doc, "url", "")), 120),
            getattr(doc, "publish_date", "") or (f"{observed.isoformat()}（目录查阅）" if observed else "—"),
            _document_access_label(doc, localized=False),
            getattr(doc, "text_chars", 0),
        ))
    lines += _table(["文档", "来源", "标题", "URL", "公开日或目录查阅日", "读取层级", "字符数"], doc_rows) \
        if doc_rows else ["无／不适用：本批没有成功读取的原件。"]
    lines += ["", "### 4.2 候选/已核事实", ""]
    claim_rows = []
    for claim in claims:
        claim_rows.append((
            getattr(claim, "claim_id", ""),
            getattr(claim, "judgment_key", ""),
            _value(getattr(claim, "status", "")),
            getattr(claim, "fact", "")[:100],
            getattr(claim, "document_id", ""),
            "历史背景" if "HISTORICAL_BACKGROUND" in (getattr(claim, "reasons", ()) or ())
            else "背景" if _value(getattr(claim, "support", "")) == "background" else "—",
        ))
    lines += _table(["claim", "判断键", "状态", "事实", "文档", "用途"], claim_rows) \
        if claim_rows else ["无／不适用：本批没有候选事实，因此没有可核事实。"]
    lines.append("")

    lines += ["## 5. 缺口与下一步", ""]
    closed_rows = [(opp_id, _opportunity_scope(opportunity), getattr(opportunity, "project_ref", None) or "—", action)
                   for opp_id, opportunity in sorted(opp_map.items())
                   if (action := _closed_window_action(opportunity))]
    if closed_rows:
        lines += ["### 已关闭窗口", ""]
        lines += _table(["机会 ID", "研究范围", "项目/标包", "窗口处置"], closed_rows)
        lines.append("")
    lines += ["### 开放补证队列", ""]
    gap_rows = []
    for gap in gaps:
        opp_id = str(gap.opportunity_id)
        opportunity = opp_map.get(opp_id)
        gap_rows.append((
            opp_id,
            _opportunity_scope(opportunity),
            getattr(opportunity, "project_ref", None) or "—",
            getattr(gap, "reason_code", ""),
            _value(getattr(gap, "dimension", "")),
            getattr(gap, "description", "")[:120],
            "、".join(getattr(gap, "suggested_cards", ()) or ()),
        ))
    lines += _table(["机会 ID", "研究范围", "项目/标包", "理由码", "维度", "说明", "建议卡"], gap_rows) \
        if gap_rows else ["无／不适用：没有开放缺口。"]
    if gap_rows:
        lines += ["", "- 根据上表的机会与建议卡补证。主体、基地和采购标包分别复核。"]
    lines += [
        "",
        f"> 本报告由 {_md_plain(getattr(run, 'run_id', '—'))} 的冻结账本确定性生成；"
        "完整审计明细见 run_journal.jsonl / academic_report.md。",
        "",
    ]
    return "\n".join(lines)


__all__ = ["render_comprehensive_report"]
