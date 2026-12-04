"""Run a paired native model reading on checksum-verified archived originals."""

from __future__ import annotations

import json
from collections import Counter
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable
from urllib.parse import urlsplit

from . import util
from .app import _freeze_config_snapshot
from .config import load_config
from .domain import AccessLevel, ClaimProposal, ClaimStatus, DIMENSIONS, Support, WindowStatus
from .errors import StoreError
from .events import EventType
from .read_ranking_replay import _archive_copy, _payload
from .runtime.async_runtime import CancellationToken, ModelBudgetExceeded
from .runtime.context_budget import TRUNCATION_MARKER
from .runtime.planner import LlmConfig
from .runtime.react import ReActPlanner, _source_excerpts
from .runtime.runner import ResearchRunner
from .store import Store
from .tools.base import ExecutionResult

_ARMS = {"A": "旧版相关性排序", "B": "新版按字段平衡"}
_ORIGINALS = {AccessLevel.FULL_TEXT, AccessLevel.ARTICLE_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
_SOURCE_LABELS = {"model": "智谱阅读", "reader_rule": "阅读器规则", "catalog": "核验前原件规则"}
_STATUS_LABELS = {"booked": "可入账", "background": "背景", "denied": "未入账"}


def _llm_config() -> LlmConfig:
    llm = LlmConfig.from_env()
    endpoint = urlsplit(llm.base_url) if llm else None
    if not llm or not llm.api_key or not endpoint or (
        endpoint.scheme != "https" or endpoint.hostname != "open.bigmodel.cn"
    ):
        raise ValueError("冻结对照需要项目已配置的智谱 API 和模型。")
    return llm


class _ObservedPlanner(ReActPlanner):
    """Capture the actual model input using the project's native reading transport."""

    def begin_document(self) -> None:
        self.input_payloads: list[dict] = []
        self.model_proposals: list[dict] = []
        self.native_rule_quotes: set[tuple] = set()
        self.response_received = False
        self.attempts = 0

    def _chat_claims(self, system: str, user: str) -> dict:
        self.input_payloads.append(json.loads(user))
        data = super()._chat_claims(system, user)
        self.response_received = True
        claims = data.get("claims", []) if isinstance(data, dict) else []
        if isinstance(claims, dict):
            claims = [claims]
        if isinstance(claims, list):
            self.model_proposals.extend(item for item in claims[:20] if isinstance(item, dict))
        return data

    def _with_annual_revenue(self, ctx, proposals):
        output = super()._with_annual_revenue(ctx, proposals)
        self.native_rule_quotes.update(_proposal_key(item) for item in output
                                       if all(item is not model for model in proposals))
        return output


def _proposal_key(proposal):
    return proposal.document_id, proposal.judgment_key, util.norm_for_match(proposal.quote)


def _model_submission(item):
    keys = ("document_id", "judgment_key", "fact", "quote", "locator", "dimension",
            "fact_class", "support", "applicable_unit", "claim_scope")
    result = {key: (util.public_event_text(item[key], 450) if isinstance(item[key], str)
                    else {"field_type": type(item[key]).__name__}) for key in keys if key in item}
    if "additional_citations" in item:
        extra = item["additional_citations"]
        result["additional_citations"] = (
            [{key: util.public_event_text(citation[key], 450)
              for key in ("quote", "locator") if isinstance(citation.get(key), str)}
             if isinstance(citation, dict) else {"field_type": type(citation).__name__} for citation in extra[:4]]
            if isinstance(extra, list) else {"field_type": type(extra).__name__}
        )
    return result


def _frozen_inputs(archive, run, opportunity):
    observations = archive.list_observations(run.run_id, opportunity.opportunity_id)
    by_doc = {}
    for observation in observations:
        for document_id in observation.document_ids:
            previous = by_doc.get(document_id)
            if previous is None or (previous.tool != "read_document" and observation.tool == "read_document"):
                by_doc[document_id] = observation
    originals, excluded = [], []
    for document in archive.list_documents(run.run_id):
        if document.document_id not in by_doc:
            continue
        row = {"document_id": document.document_id, "title": document.title, "url": document.url,
               "access": document.access_level.value, "source_id": document.source_id}
        if document.access_level not in _ORIGINALS:
            excluded.append({**row, "reason": "仅摘要或元数据"})
            continue
        try:
            body = archive.get_verified_document_text(document.document_id)
        except StoreError as exc:
            excluded.append({**row, "reason": str(exc)})
            continue
        if not body.strip():
            excluded.append({**row, "reason": "冻结正文为空"})
            continue
        frozen = by_doc[document.document_id]
        observation = replace(frozen, document_ids=(document.document_id,), request_count=0,
                              retry_count=0, article_reading={})
        row.update(characters=len(body), sha256=util.sha256_text(body),
                   observation_id=frozen.observation_id, task_id=frozen.task_id)
        originals.append((ExecutionResult(observation, (document,), {document.document_id: body}), row))
    if not originals:
        raise ValueError("该冻结账本没有可按指纹核验的原件正文。")
    tasks = archive.list_tasks(opportunity.opportunity_id, run.run_id)
    return originals, excluded, tasks, observations


def _spans(planner, document_id, text):
    rows = []
    seen = set()
    for payload in planner.input_payloads:
        for part in _source_excerpts(payload).get(document_id, ()):
            body = part["text"].removesuffix(TRUNCATION_MARKER)
            start = part.get("start", 0)
            end = start + len(body)
            if text[start:end] != body:
                raise ValueError(f"模型输入与冻结正文的字符定位不一致（{document_id}）。")
            if (start, end) in seen:
                continue
            seen.add((start, end))
            rows.append({"passage_id": part.get("passage_id", ""),
                         "section": part.get("section") or part.get("label") or "定向摘录",
                         "pdf_page": part.get("pdf_page"), "start": start, "end": end,
                         "characters": len(body), "sha256": util.sha256_text(body)})
    return rows


def _visible_citations(citations, spans, text):
    return all(any(util.find_quote(citation["quote"], text[span["start"]:span["end"]]).found
                   for span in spans) for citation in citations)


class _Arm:
    def __init__(self, arm, store, config, llm, run, opportunity, entity,
                 originals, tasks, observations, cancel, progress):
        self.arm = arm
        self.store = store
        self.run = run
        self.opportunity = replace(opportunity, window_status=WindowStatus.UNKNOWN, window_deadline=None)
        self.entity = entity
        self.progress = progress
        self.rows = []
        self.planner = _ObservedPlanner(config, llm, diversify_passages=arm == "B", cancel_token=cancel)
        self.runner = ResearchRunner(config=config, store=store, registry=None, planner=self.planner,
                                     cancel_token=cancel)
        enforcer = self.runner.enforcer
        if enforcer.model_calls_per_opportunity < len(originals):
            raise ValueError("冻结的模型预算不足以让两组各阅读每份原件一次。")
        self.attempts_per_document = 2 if enforcer.model_calls_per_opportunity >= 2 * len(originals) else 1
        self.limits = {"archive_model_calls": enforcer.model_calls_per_opportunity,
                       "archive_requests_per_opportunity": enforcer.requests_per_opportunity,
                       "archive_requests_per_run": enforcer.requests_per_run,
                       "effective_source_requests": 0,
                       "effective_model_calls": self.attempts_per_document * len(originals),
                       "model_attempts_per_document": self.attempts_per_document,
                       "context": self.planner.context_budget.to_dict(),
                       "reading_max_tokens": llm.reading_max_tokens, "max_tokens": llm.max_tokens,
                       "temperature": llm.temperature, "top_p": llm.top_p, "stream": llm.stream}
        enforcer.model_calls_per_opportunity = self.limits["effective_model_calls"]
        store.create_run(run)
        store.add_entity(entity)
        store.add_opportunity(self.opportunity)
        for task in tasks:
            store.add_task(task)
        for observation in observations:
            store.record_observation(replace(observation, request_count=0, retry_count=0, article_reading={}))
        for execution, _ in originals:
            document, = execution.documents
            store.upsert_document(document, execution.texts[document.document_id])
        self.runner._install_model_budget_hook(run.run_id, opportunity.opportunity_id)
        reserve = self.planner._model_call_hook

        def reserve_attempt():
            if self.planner.attempts >= self.attempts_per_document:
                raise ModelBudgetExceeded(self.attempts_per_document, self.planner.attempts)
            reserve()
            self.planner.attempts += 1

        self.planner.set_model_call_hook(reserve_attempt)

    def read(self, execution, document_row, *, allow_additional=False):
        runner, planner = self.runner, self.planner
        runner.cancel_token.check()
        document_id = document_row["document_id"]
        now = runner.clock()
        context = runner._reading_context_for_execution(self.run, self.opportunity, self.entity, execution, now=now)
        if context is None:
            raise ValueError("冻结规则禁止提交证据，无法执行阅读对照。")
        planner.begin_document()
        label = f"{self.arm} 组｜{_ARMS[self.arm]}"
        self.progress(f"{label}开始阅读", f"{document_row['title']}。问题：{context.question or '核对原件中的可归属事实'}")
        proposals, reading = runner._read_original(context, allow_additional=allow_additional, now=now)
        model_event = next((_payload(row) for row in reversed(self.store.list_event_rows(self.run.run_id))
                            if row["event_type"] == EventType.MODEL_CALL_FINISHED.value), {})
        model_valid = planner.response_received and not model_event.get("fallback") and not model_event.get("error")
        retained_first_read = planner.response_received and reading.get("impact") == "kept_first_read"
        native_proposals = proposals if model_valid or retained_first_read else ()
        reviewed = runner._review_reading_proposals(context, native_proposals, now=now, allow_model=False).proposals
        spans = _spans(planner, document_id, execution.texts[document_id])
        receipt = {"document_id": document_id, "question": context.question,
                          "model_attempts": planner.attempts, "model_valid": model_valid, "model_event": model_event,
                          "spans": spans, "model_claims_returned": len(planner.model_proposals),
                          "model_submissions": [_model_submission(item) for item in planner.model_proposals],
                          "reader_proposals": len(native_proposals), "reviewed_proposals": len(reviewed),
                          "reading": reading}
        origins = dict.fromkeys(planner.native_rule_quotes, "reader_rule")
        counts = self._verify_reading(execution, reviewed, receipt, origins)
        status = "已收到可核验的智谱响应" if model_valid else "未获得有效模型输出"
        self.progress(f"{label}结束阅读并核验",
                      f"{document_row['title']}。{status}，模型请求记账 {planner.attempts} 次，"
                      f"送入 {len(spans)} 段、{sum(span['characters'] for span in spans)} 字符。"
                      f"模型证据可入账 {counts.get('model.booked', 0)} 条，背景 {counts.get('model.background', 0)} 条。")

    def replay_reading(self, execution, recorded):
        """Resubmit recorded proposals through the verifier without copying their decisions."""
        receipt = {key: value for key, value in recorded.items() if key not in {"facts", "counts"}}
        inputs = [(ClaimProposal.from_dict(fact["proposal"]), fact["origin"])
                  for fact in recorded["facts"] if fact["origin"] != "catalog"]
        proposals = [proposal for proposal, _ in inputs]
        return self._verify_reading(execution, proposals, receipt,
                                    {_proposal_key(proposal): origin for proposal, origin in inputs})

    def _verify_reading(self, execution, proposals, receipt, origins):
        trace = []
        decisions = self.runner._claims_for_execution(self.run, self.opportunity, self.entity, execution,
                                                      now=self.runner.clock(), proposals=proposals, submission_trace=trace)
        body = execution.texts[receipt["document_id"]]
        facts, claims = [], []
        for (origin, proposal), decision in zip(trace, decisions, strict=True):
            evidence_origin = "catalog" if origin == "catalog" else origins.get(_proposal_key(proposal), "model")
            claim = decision.claim
            citations = [{"quote": ref.quote, "locator": ref.locator}
                         for ref in (claim.citations if claim else proposal.citations)]
            facts.append({"origin": evidence_origin, "status": decision.status.value,
                          "reason": decision.reason_code, "reasons": list(decision.reasons),
                          "proposal": proposal.to_dict(), "claim": claim.to_dict() if claim else None,
                          "citations": citations, "all_citations_visible": _visible_citations(citations, receipt["spans"], body)})
            if claim:
                claims.append(claim)
        # Persist both arms' decisions only in finish(), so all reader calls start with the same prior claims.
        self.rows.append(dict(receipt, facts=facts, decisions=decisions, claims=claims,
                              observation=execution.observation))
        return _counts(facts)

    def finish(self):
        runner, store, run, opportunity = self.runner, self.store, self.run, self.opportunity
        now = runner.clock()
        for row in self.rows:
            inserted = []
            store.add_claims(row.pop("claims"), inserted_claims=inserted)
            runner._log_verification(run, opportunity, row.pop("decisions"), inserted,
                                     now=now, observation=row.pop("observation"))
        claims = runner._verify_conflicts(opportunity, run.run_id, now=now)
        runner._update_window(opportunity, claims, now=now, cutoff=run.cutoff_date)
        frozen = runner._freeze(run, opportunity, self.entity, stop_reason="FROZEN_READING_COMPARISON",
                                rounds=0, errors=[])
        final = {claim.claim_id: claim.to_dict() for claim in store.list_claims(opportunity.opportunity_id, run.run_id)}
        score = frozen.score.to_dict()
        scoring_claim_ids = {claim_id for dimension in score["dimensions"].values() for claim_id in dimension["claim_ids"]}
        for row in self.rows:
            for fact in row["facts"]:
                if fact["claim"]:
                    fact["final_claim"] = final.get(fact["claim"]["claim_id"])
                    fact["used_in_dimension_score"] = fact["claim"]["claim_id"] in scoring_claim_ids
            row["counts"] = _counts(row["facts"])
        gaps = store.list_gaps(opportunity.opportunity_id, run.run_id, "open")
        self.progress(f"{self.arm} 组评分完成",
                      f"七维覆盖率 {_coverage(score)}，采购窗口 {opportunity.window_status.value_cn}，"
                      f"仍有 {len(gaps)} 条待核缺口。")
        budget = runner.enforcer.budget(run.run_id, opportunity.opportunity_id)
        return {"label": _ARMS[self.arm], "budget": self.limits, "model_calls": budget.model_calls_used,
                "source_requests": budget.requests_used, "score": score, "window": opportunity.window_status.value_cn,
                "gaps": [gap.to_dict() for gap in sorted(gaps, key=lambda gap: -gap.priority)],
                "counts": _counts([fact for row in self.rows for fact in row["facts"]]),
                "unique_scoring_claims": len(scoring_claim_ids),
                "documents": self.rows, "ledger": str(store.path)}


def _category(fact):
    claim = fact.get("final_claim", fact["claim"])
    if not claim or claim["status"] != ClaimStatus.ACCEPTED.value:
        return "denied"
    return "background" if claim["support"] == Support.BACKGROUND.value else "booked"


def _counts(facts):
    return dict(Counter(f"{fact['origin']}.{_category(fact)}" for fact in facts))


def _coverage(score):
    value = score.get("coverage")
    return f"{value:.1%}" if value is not None else "待核"


def _gap_key(gap):
    return gap["reason_code"], gap["dimension"], gap["judgment_key"]


def _compare(arms, originals):
    before, after = arms["A"], arms["B"]
    read_comparison, newly_supported, new_leads = [], [], []
    for (execution, original), a, b in zip(originals, before["documents"], after["documents"], strict=True):
        document_id = original["document_id"]
        text = execution.texts[document_id]
        a_locs = {(span["start"], span["end"]) for span in a["spans"]}
        b_locs = {(span["start"], span["end"]) for span in b["spans"]}
        read_comparison.append({"document_id": document_id,
                                "only_a": [span for span in a["spans"] if (span["start"], span["end"]) not in b_locs],
                                "only_b": [span for span in b["spans"] if (span["start"], span["end"]) not in a_locs]})
        for fact in b["facts"]:
            if (fact["origin"] == "model" and _category(fact) == "booked" and fact["all_citations_visible"]
                    and not _visible_citations(fact["citations"], a["spans"], text)):
                newly_supported.append(fact)
        for lead in b["reading"].get("leads", ()):
            if not _visible_citations([lead], a["spans"], text):
                new_leads.append(lead)
    old_gaps = {_gap_key(gap): gap for gap in before["gaps"]}
    new_gaps = {_gap_key(gap): gap for gap in after["gaps"]}
    return {"comparable": all(row["model_valid"] for arm in arms.values() for row in arm["documents"]),
            "passages": read_comparison, "new_passage_booked_facts": newly_supported,
            "new_passage_model_leads": new_leads,
            "closed_gaps": [gap for key, gap in old_gaps.items() if key not in new_gaps],
            "new_gaps": [gap for key, gap in new_gaps.items() if key not in old_gaps],
            "remaining_gaps": [gap for key, gap in new_gaps.items() if key in old_gaps]}


def _report(result):
    a, b = result["arms"]["A"], result["arms"]["B"]
    diff = result["comparison"]
    rule_label = "本次冻结的候选规则" if result.get("archive_config_digest") != result["config_digest"] else "历史冻结规则"
    lines = [f"# {result['subject']}冻结原件阅读对照", "",
             f"两组均使用项目内置智谱阅读（{result['model']}）、{rule_label}和证据核验。"
             f"每份原件一次阅读，只在连接或输出限制触发项目自身重试时增加模型调用。冻结来源请求均为 0。",
             f"共对照 {len(result['originals'])} 份通过指纹核验的原件，排除 {len(result['excluded'])} 份不能作为冻结正文的记录。"
             "两组从空证据账本开始，沿用相同七维、分档和采购窗口规则。"
             "可入账数量包含资格事实，是否进入七维评分由评分器另行判定。", "",
             "| 指标 | A 旧版 | B 新版 |", "| --- | --- | --- |",
             f"| 有效智谱响应 | {sum(row['model_valid'] for row in a['documents'])} | {sum(row['model_valid'] for row in b['documents'])} |",
             f"| 模型请求记账 | {a['model_calls']} | {b['model_calls']} |",
             f"| 七维加权覆盖率 | {_coverage(a['score'])} | {_coverage(b['score'])} |",
             f"| 参与七维评分的去重证据 | {a['unique_scoring_claims']} | {b['unique_scoring_claims']} |",
             f"| 分档 | {a['score']['tier'] or '待核'} | {b['score']['tier'] or '待核'} |",
             f"| 采购窗口 | {a['window']} | {b['window']} |"]
    for dim in DIMENSIONS:
        left, right = (arm["score"]["dimensions"].get(dim.value, {}).get("anchor") for arm in (a, b))
        lines.append(f"| {dim.value_cn} | {left if left is not None else '待核'} | {right if right is not None else '待核'} |")
    for origin, label in _SOURCE_LABELS.items():
        for key, status in _STATUS_LABELS.items():
            cells = [arm["counts"].get(f"{origin}.{key}", 0) for arm in (a, b)]
            lines.append(f"| {label} · {status} | {cells[0]} | {cells[1]} |")

    lines += ["", "## 新读到的内容与入账证据", ""]
    if not diff["comparable"]:
        lines += ["至少一份原件缺少有效模型响应，以下差异包含不完整的模型阅读，暂不能据此判断版本增益。", ""]
    improved = diff["new_passage_booked_facts"]
    if not improved:
        lines += ["未发现依赖 B 组新增片段并通过原有核验入账的模型证据。", ""]
    originals = {row["document_id"]: row for row in result["originals"]}
    for fact in improved:
        claim = fact["final_claim"]
        original = originals[claim["document_id"]]
        usage = "参与七维评分" if fact.get("used_in_dimension_score") else "未进入七维计分所用证据"
        lines.append(f"- {claim['fact']}（{claim['judgment_key']}，{usage}）。"
                     f"引文「{claim['quote']}」〔{claim['locator']}〕。[原件]({original['url']})")
    for lead in diff["new_passage_model_leads"]:
        original = originals[lead["document_id"]]
        lines.append(f"- 新片段中的模型线索「{lead['value']}」〔{lead['locator']}〕。"
                     f"引文「{lead['quote']}」。需补直接证据核验。[原件]({original['url']})")
    for comparison in diff["passages"]:
        original = originals[comparison["document_id"]]
        if not comparison["only_a"] and not comparison["only_b"]:
            continue
        sections = "、".join(f"{span['section']} [{span['start']}, {span['end']})" for span in comparison["only_b"])
        lines.append(f"- {original['title']}（{original['document_id']}）"
                     f"在 B 组独有 {len(comparison['only_b'])} 段，在 A 组独有 {len(comparison['only_a'])} 段。"
                     f"{('  B 组独有片段 ' + sections) if sections else ''}")
    lines += ["", "## 逐份原件的核验结果", ""]
    for left, right in zip(a["documents"], b["documents"], strict=True):
        original = originals[left["document_id"]]
        lines += [f"### {original['title']}", "", f"[冻结原件的网址]({original['url']})", ""]
        for label, row in zip(("A", "B"), (left, right), strict=True):
            findings = [fact for fact in row["facts"] if _category(fact) == "booked"]
            if not findings:
                lines.append(f"- {label} 组无可入账事实。")
            for fact in findings:
                claim = fact["final_claim"]
                source = _SOURCE_LABELS[fact["origin"]]
                lines.append(f"- {label} 组【{source}】{claim['fact']}。引文「{claim['quote']}」〔{claim['locator']}〕。")
            remaining = Counter(f"{_STATUS_LABELS[_category(fact)]} {fact['reason']}" for fact in row["facts"]
                                if _category(fact) != "booked")
            if remaining:
                reasons = "、".join(f"{reason} × {count}" for reason, count in remaining.items())
                lines.append(f"- {label} 组其他核验结果为 {reasons}。")
        lines.append("")
    if result["excluded"]:
        lines += ["### 未进入原件对照的记录", ""]
        lines += [f"- {row['title']}（{row['reason']}）。[来源]({row['url']})" for row in result["excluded"]]
    lines += ["", "## 关键缺口", ""]
    for label, key in (("B 组少了的缺口", "closed_gaps"), ("B 组新出现的缺口", "new_gaps"),
                       ("两组仍有的缺口", "remaining_gaps")):
        lines += [f"### {label}", ""]
        lines += [f"- {gap['description']}（{gap['reason_code']}）" for gap in diff[key]] or ["无。"]
        lines.append("")
    lines += ["逐份原件的 SHA-256、模型实际读到的字符位置、模型提出的证据、核验理由与证据定位见同目录的分析 JSON。"]
    return "\n".join(lines) + "\n"


def run_frozen_read_comparison(archive_dir, *, progress: Callable[[str, str], None] | None = None,
                               cancel_token: CancellationToken | None = None, output_dir=None, rules_dir=None) -> dict:
    """Replay both first-read policies without using source connectors or archive claims."""
    progress = progress or (lambda title, detail: None)
    cancel = cancel_token or CancellationToken()
    archive_path = Path(archive_dir).resolve()
    cancel.check()
    archived_config = load_config(archive_path / "config_snapshot")
    with TemporaryDirectory() as temporary, _archive_copy(archive_path, Path(temporary) / "archive") as archive:
        runs = archive.list_runs()
        if len(runs) != 1:
            raise ValueError("冻结对照需要一个历史批次。")
        run, = runs
        if run.config_digest and archived_config.digest != run.config_digest:
            raise ValueError("冻结配置摘要与账本不一致。")
        opportunities = archive.list_opportunities(run.run_id)
        if len(opportunities) != 1:
            raise ValueError("冻结对照需要仅包含一个研究对象的历史批次。")
        opportunity, = opportunities
        entity = archive.get_entity(opportunity.entity_id, run.run_id)
        originals, excluded, tasks, observations = _frozen_inputs(archive, run, opportunity)
    config = archived_config if rules_dir is None else load_config(rules_dir)
    if config.thresholds.budgets != archived_config.thresholds.budgets:
        raise ValueError("候选规则的预算与历史预算不同，无法进行同预算对照。")
    run = replace(run, config_digest=config.digest, config_versions=dict(config.versions),
                  policy_digest=config.policy.version)
    llm = _llm_config()
    if output_dir is None:
        name = util.utc_now_iso().replace(":", "").replace("-", "")
        output_dir = Path.cwd() / "runs" / f"冻结阅读对照-{archive_path.name}-{name}"
    output = Path(output_dir).resolve()
    if output.is_relative_to(archive_path):
        raise ValueError("对照结果须写入冻结归档之外。")
    output.mkdir(parents=True, exist_ok=False)
    _freeze_config_snapshot(config, output)
    progress("冻结输入已核对", f"{entity.canonical_name}。{len(originals)} 份正文 SHA-256 通过，"
             f"另有 {len(excluded)} 份记录排除。两组使用相同原件、采购截止口径、配置和智谱 {llm.model}。")
    results = {}
    with ExitStack() as stack:
        arms = {}
        for name in _ARMS:
            destination = output / name
            destination.mkdir()
            store = stack.enter_context(Store(destination / "ledger.sqlite"))
            arm = _Arm(name, store, config, llm, run, opportunity, entity, originals, tasks, observations, cancel, progress)
            stack.callback(arm.planner.close)
            arms[name] = arm
        for execution, document in originals:
            for arm in arms.values():
                arm.read(execution, document)
        cancel.check()
        for name, arm in arms.items():
            results[name] = arm.finish()
    result = {"subject": entity.canonical_name, "archive": str(archive_path), "archive_run_id": run.run_id,
              "cutoff": run.cutoff_date, "config_digest": config.digest,
              "archive_config_digest": archived_config.digest, "model": llm.model,
              "originals": [row for _, row in originals], "excluded": excluded, "arms": results,
              "comparison": _compare(results, originals)}
    json_path = output / "分析.json"
    report_path = output / "冻结阅读对照.md"
    result.update(analysis_json=str(json_path), report_md=str(report_path))
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_path.write_text(_report(result), encoding="utf-8")
    progress("新旧版对照已保存", f"A 组覆盖率 {_coverage(results['A']['score'])}，"
             f"B 组 {_coverage(results['B']['score'])}。"
             f"B 组新增片段支持的可入账模型证据 {len(result['comparison']['new_passage_booked_facts'])} 条。")
    return result
