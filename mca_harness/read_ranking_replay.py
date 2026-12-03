"""Paired, network-free replay of the first archived ordinary read queue."""

from __future__ import annotations

import argparse
import json
import shutil
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import util
from .academic_papers import paper_identity
from .config import load_config
from .domain import AccessLevel, ClaimStatus, ToolObservation, WindowStatus
from .errors import StoreError
from .runtime.runner import ResearchRunner
from .store import Store
from .tools.base import ExecutionResult


_ORIGINAL = {AccessLevel.ARTICLE_TEXT, AccessLevel.FULL_TEXT, AccessLevel.MANUAL_TRANSCRIPTION}
_SEARCHES = {"search_records", "search_papers"}
_MODES = ("baseline", "rules")
_STATUS = {"archived_original": "冻结正文", "archived_partial": "仅摘要或元数据",
           "archived_failure": "原读请求失败", "unavailable": "缺可回放响应",
           "budget_blocked": "超过剩余预算"}
_DIRECT = {"reader_executed": "已直供正文并重新核验", "partial_access": "仅有摘要或元数据",
           "unavailable_frozen_text": "冻结正文未能读取", "no_frozen_original": "缺可直供的冻结原件"}


@dataclass
class FirstBatch:
    tasks: tuple
    observations: tuple
    historical_reads: tuple[str, ...]
    audit_seq: int | None


class _ReplayOnly:
    # Exercise the live selector. There is no connector, so execution cannot
    # access the network. The replay supplies its own frozen read responses.
    offline_only = False


@contextmanager
def _archive_copy(path: Path, work: Path):
    """Open a copy and keep archive text lookup checksum-verified and read-only."""
    if not (path / "config_snapshot" / "manifest.json").is_file():
        raise ValueError(f"缺冻结规则快照：{path}")
    work.mkdir()
    source = path / "ledger.sqlite"
    if not source.is_file():
        raise ValueError(f"缺冻结账本：{path}")
    wal = path / "ledger.sqlite-wal"

    def version(file):
        if file.exists():
            stat = file.stat()
            return stat.st_size, stat.st_mtime_ns
        return None

    revision = [version(file) for file in (source, wal)]
    shutil.copyfile(source, work / source.name)
    if revision[1]:
        shutil.copyfile(wal, work / wal.name)
    if revision != [version(file) for file in (source, wal)]:
        raise ValueError(f"复制期间归档仍在变化：{path}")
    with Store(work / source.name) as archive:
        archive.documents_dir = path / "documents"
        yield archive


def _payload(row):
    return json.loads(row["payload"])["payload"]


def _first_batch(events, tasks, observations):
    """Use the persisted execution order, which can differ from worker start order."""
    opening = next((i for i, row in enumerate(events) if row["event_type"] == "stage_transition"
                    and _payload(row).get("to") == "executing"), None)
    if opening is None:
        return FirstBatch((), (), (), None)
    ending = next((i for i in range(opening + 1, len(events))
                   if events[i]["event_type"] == "stage_transition"), len(events))
    scope = events[opening + 1:ending]
    first_read = next((i for i, row in enumerate(scope) if row["event_type"] == "read_planned"), len(scope))
    initial_ids = {row["task_id"] for row in scope[:first_read] if row["event_type"] == "tool_call_started"}
    historical = tuple(str(_payload(row).get("url")) for row in scope if row["event_type"] == "read_planned"
                       and _payload(row).get("url"))
    by_observation = {observation.observation_id: observation for observation in observations}
    ordered = {}
    for row in events[ending:]:
        if row["event_type"] == "stage_transition" and _payload(row).get("to") in {"gap_check", "planning", "freezing"}:
            break
        if row["event_type"] == "observation" and row["task_id"] in initial_ids:
            if observation := by_observation.get(_payload(row).get("observation_id")):
                ordered.setdefault(observation.task_id, observation)
    return FirstBatch(tuple(task for task in tasks if task.task_id in initial_ids), tuple(ordered.values()), historical,
                      events[opening]["seq"])


def _docs_for(observation, documents, read_text):
    retained = tuple(documents[ref] for ref in observation.document_ids if ref in documents)
    texts = {doc.document_id: text for doc in retained if (text := read_text(doc.document_id))}
    return ExecutionResult(observation, retained, texts)


def _read_responses(events, tasks, observations):
    """Map an exact normalised URL and source to the first saved read response."""
    task_by_id = {task.task_id: task for task in tasks if task.tool == "read_document"}
    order = {_payload(row).get("observation_id"): row["seq"] for row in events if row["event_type"] == "observation"}
    responses = {}
    for observation in sorted(observations, key=lambda obs: (order.get(obs.observation_id, 10**12), obs.observation_id)):
        task = task_by_id.get(observation.task_id)
        if task and (url := str(task.params.get("url") or "")):
            source = task.params.get("source_id") or (task.sources[0] if task.sources else "")
            responses.setdefault((util.url_key(url), source), observation)
    return responses


def _read_row(task, responses, documents, text_for):
    url = task.params["url"]
    source = task.params.get("source_id", "")
    prior = responses.get((util.url_key(url), source))
    row = {"url": url, "source": source, "task_id": task.task_id, "search_task_id": task.params.get("search_task_id"),
           "status": "unavailable", "recorded_requests": None, "original_ids": [], "document_ids": [], "verified": []}
    if prior is None:
        return row, None
    row.update(recorded_requests=prior.request_count, archived_observation_id=prior.observation_id,
               archived_status=prior.status.value, stop_reason=prior.stop_reason)
    observation = replace(prior, task_id=task.task_id, read_at=None, article_reading={})
    execution = _docs_for(observation, documents, text_for)
    row["document_ids"] = list(observation.document_ids)
    row["original_ids"] = [doc.document_id for doc in execution.documents
                           if doc.access_level in _ORIGINAL and doc.document_id in execution.texts]
    if row["original_ids"]:
        row["status"] = "archived_original"
    elif any(doc.access_level in _ORIGINAL for doc in execution.documents) or set(observation.document_ids) - set(documents):
        row["status"] = "unavailable"
    elif execution.documents:
        row["status"] = "archived_partial"
    elif prior.status.value not in {"ok", "cached", "partial"}:
        row["status"] = "archived_failure"
    return row, execution


def _entry_diagnostic(target, responses, documents, text_for):
    """Replay the original URL path only where the actual link response was archived."""
    url = str(target.get("original_url") or "")
    if not url:
        return "no_labeled_url"
    candidates = [obs for (key, _), obs in responses.items() if key == util.url_key(url)]
    if not candidates:
        return "unavailable"
    observed = [_docs_for(obs, documents, text_for) for obs in candidates]
    if any(doc.access_level in _ORIGINAL and doc.document_id in result.texts
           for result in observed for doc in result.documents):
        return "archived_original"
    if any(doc.access_level in _ORIGINAL for result in observed for doc in result.documents):
        return "unavailable"
    if any(result.documents for result in observed):
        return "archived_partial"
    return "archived_failure"


def _decision_row(decision):
    claim = decision.claim
    return {"status": decision.status.value, "reason_code": decision.reason_code,
            **({"claim_id": claim.claim_id, "document_id": claim.document_id, "key": claim.judgment_key,
                "fact": util.public_event_text(claim.fact, 220), "scope": claim.claim_scope,
                "unit": claim.applicable_unit, "anchor": claim.validated_anchor, "support": claim.support.value}
               if claim else {})}


def _arm(mode, destination, config, run, opportunity, entity, batch, responses, documents, text_for):
    destination.mkdir()
    with Store(destination / "ledger.sqlite") as store:
        store.create_run(run)
        store.add_entity(entity)
        store.add_opportunity(opportunity)
        for task in batch.tasks:
            store.add_task(task)
        now = run.created_at
        runner = ResearchRunner(config=config, store=store, registry=_ReplayOnly(), read_ranking=mode, clock=lambda: now)
        common = [_docs_for(obs, documents, text_for) for obs in batch.observations]
        selected = runner._auto_read_tasks(common, run, opportunity, entity, now=now) if batch.audit_seq is not None else []
        selection_events = {row["task_id"]: _payload(row) for row in store.list_event_rows(run.run_id)
                            if row["event_type"] == "read_planned"}
        common_cost = sum(obs.request_count for obs in batch.observations)
        budget = min(runner.enforcer.requests_per_opportunity, runner.enforcer.requests_per_run)
        remaining = max(0, budget - common_cost)
        rows, replayable = [], []
        for task in selected:
            row, execution = _read_row(task, responses, documents, text_for)
            selected_from = selection_events.get(task.task_id, {})
            row.update(title=selected_from.get("title", ""), question=selected_from.get("target_gap", ""),
                       ranking=selected_from.get("read_ranking"), planned_reason=selected_from.get("decision_summary", ""))
            if execution:
                row["text_fingerprints"] = {ref: util.sha256_text(text) for ref, text in execution.texts.items()}
            rows.append(row)
            if execution is None:
                continue
            cost = row["recorded_requests"]
            if cost > remaining:
                row["status"] = "budget_blocked"
                continue
            remaining -= cost
            replayable.append((row, execution))
        executions = [*common, *(execution for _, execution in replayable)]
        verified = runner._claims_for_executions(run, opportunity, entity, executions, now=now)
        for (row, _), decisions in zip(replayable, verified[len(common):]):
            row["verified"] = [_decision_row(decision) for decision in decisions]
        for execution, decisions in zip(executions, verified):
            store.record_observation(execution.observation, execution.documents, execution.texts,
                                     claims=[decision.claim for decision in decisions if decision.claim])
        score = (runner._evaluate(opportunity, store.list_claims(opportunity.opportunity_id, run.run_id),
                                  {doc.document_id: doc for doc in store.list_documents(run.run_id)}, cutoff=run.cutoff_date)
                 if batch.audit_seq is not None else None)
        all_decisions = [decision for batch in verified for decision in batch]
        return {"selected": rows, "request_cap": budget, "per_observation_cap": runner.reads_per_observation,
                "per_round_cap": runner.reads_per_round, "common_recorded_requests": common_cost,
                "read_recorded_requests": budget - common_cost - remaining if common_cost <= budget else 0,
                "unknown_read_costs": sum(row["recorded_requests"] is None for row in rows),
                "document_counts": dict(Counter(row["status"] for row in rows)),
                "first_batch_score": {"coverage": score.coverage,
                                      "anchors": {key: dim.anchor for key, dim in score.dimensions.items()}}
                                     if score is not None else None}, all_decisions


def _same_evidence(candidate, expected):
    if not candidate or not expected or expected.status is not ClaimStatus.ACCEPTED:
        return False
    def scope(claim):
        return (claim.document_id, claim.judgment_key, claim.support, claim.claim_scope,
                util.norm_for_match(claim.applicable_unit))

    if scope(candidate) != scope(expected):
        return False
    seen = tuple(util.norm_for_match(citation.quote) for citation in candidate.citations)
    required = tuple(util.norm_for_match(citation.quote) for citation in expected.citations)
    return bool(required) and all(old_quote and any(old_quote in new_quote for new_quote in seen)
                                  for old_quote in required)


def _target_results(target, candidate_urls, candidate_dois, output, decisions, recorded_claims, comparable):
    url_keys = {util.url_key(url) for url in [target.get("original_url"), *target.get("original_urls", [])] if url}
    doi = str(target.get("identifier") or "").strip().lower()
    expected = [recorded_claims.get(ref) for ref in target.get("claim_ids", [])]
    picked = [row for row in output["selected"] if util.url_key(row["url"]) in url_keys
              or target.get("document_id") in row["document_ids"]]
    accepted = [decision.claim for decision in decisions if decision.accepted]
    matched = [ref.claim_id for ref in expected if ref and any(_same_evidence(claim, ref) for claim in accepted)]
    any_unknown = any(row["status"] == "unavailable" for row in picked)
    return {"candidate_present": bool(url_keys & candidate_urls) if url_keys else None,
            "paper_index_present": doi in candidate_dois if doi.startswith("10.") else None,
            "selected": bool(picked) if url_keys else None,
            "read_statuses": sorted({row["status"] for row in picked}), "matched_claim_ids": matched,
            "closure": (None if not comparable or not expected or any(ref is None for ref in expected) or any_unknown
                        else len(matched) == len(expected))}


def _replay_case(root, item, tmp):
    from .read_ranking_direct import _original_documents, replay_known_original

    archive_path = (root / item["run_dir"]).resolve()
    config = load_config(archive_path / "config_snapshot")
    with _archive_copy(archive_path, tmp / "archive") as archive:
        runs = archive.list_runs()
        if len(runs) != 1:
            raise ValueError(f"预期独立归档批次：{archive_path}")
        run = runs[0]
        if run.config_digest and config.digest != run.config_digest:
            raise ValueError(f"规则摘要与归档不一致：{archive_path}")
        opportunities = archive.list_opportunities(run.run_id)
        if specified := item.get("opportunity_id"):
            opportunity = archive.get_opportunity(specified, run.run_id)
        elif len(opportunities) == 1:
            opportunity = opportunities[0]
        else:
            raise ValueError(f"需指定单个 opportunity_id：{archive_path}")
        entity = archive.get_entity(opportunity.entity_id, run.run_id)
        opportunity = replace(opportunity, window_status=WindowStatus.UNKNOWN, window_deadline=None)
        tasks = archive.list_tasks(opportunity.opportunity_id, run.run_id)
        observations = archive.list_observations(run.run_id, opportunity.opportunity_id)
        events = [row for row in archive.list_event_rows(run.run_id) if row["opportunity_id"] == opportunity.opportunity_id]
        batch = _first_batch(events, tasks, observations)
        documents = {doc.document_id: doc for doc in archive.list_documents(run.run_id)}
        recorded_claims = {claim.claim_id: claim for claim in archive.list_claims(opportunity.opportunity_id, run.run_id)}
        responses = _read_responses(events, tasks, observations)
        text_cache = {}

        def text_for(document_id):
            if document_id not in text_cache:
                try:
                    text_cache[document_id] = archive.get_verified_document_text(document_id)
                except StoreError:
                    text_cache[document_id] = None
            return text_cache[document_id]

        hits = [hit for obs in batch.observations if obs.tool in _SEARCHES and not obs.document_ids
                for hit in obs.items if hit.url]
        candidate_urls = {util.url_key(hit.url) for hit in hits}
        candidate_dois = {ref for hit in hits if (ref := paper_identity(hit)).startswith("10.")}
        search_tasks = {task.task_id: task for task in batch.tasks if task.tool in _SEARCHES}
        candidate_trace = [{"task_id": obs.task_id, "observation_id": obs.observation_id,
                            "card_id": search_tasks[obs.task_id].card_id, "status": obs.status.value,
                            "requested_sources": list(search_tasks[obs.task_id].sources),
                            "observed_urls": [{"url": hit.url, "title": util.public_event_text(hit.title),
                                               "source": hit.source_id} for hit in obs.items if hit.url],
                            "supplied_document_ids": list(obs.document_ids)}
                           for obs in batch.observations if obs.task_id in search_tasks]
        outputs = {}
        decisions = {}
        for mode in _MODES:
            outputs[mode], decisions[mode] = _arm(mode, tmp / mode, config, run, opportunity, entity, batch,
                                                  responses, documents, text_for)
        targets = []
        for number, target in enumerate(item["targets"]):
            direct_dir = tmp / f"direct-{number}"
            direct_dir.mkdir()
            with Store(direct_dir / "ledger.sqlite") as direct_store:
                direct_store.create_run(run)
                direct_store.add_entity(entity)
                direct_store.add_opportunity(opportunity)
                known = _original_documents(archive, run, target)
                supplied = ToolObservation(util.make_id("OBS-CATALOG", run.run_id, target["id"]), run.run_id,
                                           opportunity.opportunity_id, "", "read_document", request_count=0)
                direct_store.record_observation(supplied, known)
                control = ({**target, "document_id": known[0].document_id} if known and not target.get("document_id")
                           else target)
                direct = replay_known_original(config, direct_store, run, opportunity, entity, control,
                                               read_text=text_for)
            direct["entry_status"] = _entry_diagnostic(target, responses, documents, text_for)
            targets.append({**target, "direct": direct, **{mode: _target_results(
                target, candidate_urls, candidate_dois, outputs[mode], decisions[mode], recorded_claims,
                batch.audit_seq is not None) for mode in _MODES}})
        decoys = {util.url_key(decoy["url"]): decoy for decoy in item.get("decoys", [])}
        for output in outputs.values():
            output["selected_labeled_decoys"] = [decoys[util.url_key(row["url"])] for row in output["selected"]
                                                 if util.url_key(row["url"]) in decoys]
            output["labeled_decoy_scored_claims"] = [decision for row in output["selected"]
                if util.url_key(row["url"]) in decoys for decision in row["verified"]
                if decision["status"] == "accepted" and decision.get("anchor") is not None]
        union = {}
        for mode, arm in outputs.items():
            for row in arm["selected"]:
                key = (util.url_key(row["url"]), row["source"])
                item_row = union.setdefault(key, {"url": row["url"], "source": row["source"], "outcomes": {}})
                item_row["outcomes"][mode] = row["status"]
        return {"case": item["run_dir"], "entity": entity.canonical_name, "opportunity_id": opportunity.opportunity_id,
                "track": opportunity.track.value, "config_digest": config.digest, "cutoff": run.cutoff_date,
                "split": item["split"], "candidate_url_count": len(candidate_urls), "selection_event_seq": batch.audit_seq,
                "historical_reads": list(batch.historical_reads), "search_observations": candidate_trace,
                "selected_union": list(union.values()), "targets": targets, **outputs}


def _summary(cases):
    comparable = []
    matched_original_urls = dict.fromkeys(_MODES, 0)
    original_url_denominator = 0
    for case in cases:
        units = [target for target in case["targets"] if all(target[mode]["closure"] is not None for mode in _MODES)]
        gains = sum(target["rules"]["closure"] - target["baseline"]["closure"] for target in units)
        if case["split"] == "holdout":
            comparable.append((len(units), gains))
        for target in case["targets"]:
            if target["baseline"]["candidate_present"] and case["selection_event_seq"] is not None:
                original_url_denominator += 1
                for mode in _MODES:
                    matched_original_urls[mode] += bool(target[mode]["selected"])
    wins = sum(delta > 0 for _, delta in comparable)
    losses = sum(delta < 0 for _, delta in comparable)
    missing = {mode: sum(case[mode]["document_counts"].get("unavailable", 0) for case in cases) for mode in _MODES}
    risk = {mode: sum(len(case[mode]["labeled_decoy_scored_claims"]) for case in cases) for mode in _MODES}
    return {"cases": len(cases), "holdout_comparable_targets": sum(num for num, _ in comparable),
            "holdout_wins": wins, "holdout_losses": losses, "missing_selected_responses": missing,
            "labeled_decoy_scored_claims": risk, "pool_known_url_targets": original_url_denominator,
            "selected_known_url_targets": matched_original_urls,
            "readiness": ("further_acceptance" if wins >= 2 and not losses and not any(missing.values())
                          and risk["rules"] <= risk["baseline"] else "insufficient")}


def _markdown(result):
    summary = result["summary"]
    lines = ["# 普通原件回读排序离线对照", "",
             "每个对象重建归档首轮执行阶段的检索返回，使用同一生产选择器和冻结预算。"
             "读取使用同一批次保存的响应与经指纹验证的正文，提取以确定性阅读规则和原核验器完成。"
             "线上模型阅读、下一轮检索和整体分档属于后续验收。", "",
             f"回放 {summary['cases']} 个对象。留出组可比较缺口 {summary['holdout_comparable_targets']} 个，"
             f"改善对象 {summary['holdout_wins']} 个，退化对象 {summary['holdout_losses']} 个。"
             f"无法回放的入选响应量 A 为 {summary['missing_selected_responses']['baseline']}，"
             f"B 为 {summary['missing_selected_responses']['rules']}。", "",
             f"在已标记干扰候选上产生可评分事实的条数，A 为 {summary['labeled_decoy_scored_claims']['baseline']}，"
             f"B 为 {summary['labeled_decoy_scored_claims']['rules']}。该项需按事实用途人工核对。", "",
             f"有 {summary['pool_known_url_targets']} 个标注缺口的原件 URL 出现在普通候选池中。"
             f"经各项配额后，A 选中 {summary['selected_known_url_targets']['baseline']} 个，"
             f"B 选中 {summary['selected_known_url_targets']['rules']} 个。", "",
             "| 对象 | 分组 | 候选 URL | A 入选／正文／缺档 | B 入选／正文／缺档 | 有据缺口闭合 A → B | 首轮已核权重 A → B |",
             "| --- | --- | ---: | ---: | ---: | --- | --- |"]
    for case in result["cases"]:
        totals = [f"{len(case[mode]['selected'])}／{case[mode]['document_counts'].get('archived_original', 0)}／"
                  f"{case[mode]['document_counts'].get('unavailable', 0)}" for mode in _MODES]
        outcomes = [str(sum(t[mode]["closure"] is True for t in case["targets"]))
                    if any(t[mode]["closure"] is not None for t in case["targets"]) else "待评估" for mode in _MODES]
        scores = [f"{score['coverage']:.0%}" if (score := case[mode]["first_batch_score"]) and score["coverage"] is not None
                  else "待评估" for mode in _MODES]
        lines.append(f"| {case['entity']} | {case['split']} | {case['candidate_url_count']} | {' | '.join(totals)} |"
                     f" {' → '.join(outcomes)} | {' → '.join(scores)} |")
    for case in result["cases"]:
        lines.extend(["", f"## {case['entity']}", "", f"归档 {case['case']}，机会 {case['opportunity_id']}，截止日 {case['cutoff']}。"])
        if case["selection_event_seq"] is None:
            lines.extend(["", "本机会没有普通首轮执行阶段，仅保留已知原件诊断。"])
        for mode, label in zip(_MODES, ("A", "B")):
            arm = case[mode]
            lines.extend(["", f"**{label} 组** 录得回读请求 {arm['read_recorded_requests']} 次，"
                          f"另有 {arm['unknown_read_costs']} 个缺请求记录的候选。", ""])
            for row in arm["selected"]:
                accepted = [d.get("fact") for d in row["verified"] if d["status"] == "accepted" and d.get("fact")]
                note = "。核验接纳 " + "、".join(accepted) if accepted else ""
                title = row.get("title", "")
                lines.append(f"- {title + ' ' if title else ''}<{row['url']}> · {_STATUS[row['status']]}{note}")
        lines.extend(["", "**预先标记的缺口和已知原件诊断**", ""])
        for t in case["targets"]:
            outcome = ["关闭" if t[mode]["closure"] else "未关闭" if t[mode]["closure"] is False else "未能比较"
                       for mode in _MODES]
            pool = t["baseline"]["candidate_present"]
            present = "池中有已知原件 URL" if pool else "池中缺已知原件 URL" if pool is False else "无已知原件"
            if t["baseline"]["paper_index_present"]:
                present += "，有同 DOI 索引候选"
            direct = t["direct"]
            entry = _STATUS.get(direct["entry_status"], "未标记原件 URL")
            body = _DIRECT[direct["status"]]
            accepted = sum(row["status"] == "accepted" for row in direct["decisions"])
            lines.append(f"- {t['question']} · {present} · A {outcome[0]} · B {outcome[1]} · 原件入口 {entry} · {body}。")
            if direct["status"] == "reader_executed":
                lines.append(f"  直供经确定性阅读接纳 {accepted} 条事实。")
            if t.get("note"):
                lines.append(f"  标注依据 {t['note']}")
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=Path("fixtures/read_ranking_cases.json"))
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Root for paths in the case manifest")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    manifest = json.loads(args.cases.read_text(encoding="utf-8"))
    cases = []
    seen = set()
    with TemporaryDirectory(prefix="mca-read-ranking-") as scratch:
        for index, item in enumerate(manifest["cases"]):
            if item.get("split") not in {"tuning", "holdout"}:
                raise ValueError(f"无效的回放分组：{item.get('split')}")
            destination = Path(scratch) / str(index)
            destination.mkdir()
            case = _replay_case(args.root, item, destination)
            identity = (case["track"], util.norm_for_match(case["entity"]))
            if identity in seen:
                raise ValueError(f"对象重复，无法独立验收：{case['entity']}")
            seen.add(identity)
            cases.append(case)
    result = {"schema_version": 1, "mode": "first_archived_ordinary_read_queue", "network_requests": 0,
              "reader": "heuristic_and_production_verifier", "summary": _summary(cases), "cases": cases}
    args.output_dir.mkdir(parents=True, exist_ok=True)
    util.write_text(args.output_dir / "read_ranking_replay.json", json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    util.write_text(args.output_dir / "read_ranking_replay.md", _markdown(result))
    print(json.dumps(result["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
