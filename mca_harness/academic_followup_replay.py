"""Replay academic original recovery and verify evidence without source API calls."""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from . import util
from .app import _freeze_config_snapshot
from .config import load_config
from .domain import DIMENSIONS, ObsStatus, QueryTask, Track
from .frozen_read_comparison import _Arm, _frozen_inputs, _llm_config
from .read_ranking_replay import _archive_copy
from .runtime.async_runtime import CancellationToken
from .runtime.evidence_recovery import original_recoveries
from .runtime.planner import LlmConfig
from .store import Store
from .tools import build_registry
from .tools.paper_archive import HistoricalPaperArchive


def _followup_routes(runner, run, opportunity, entity, observations, added_ids):
    grants, platforms = [], []
    for card, source, question, query, proof, params in runner._evidence_followup_specs(
            run, opportunity, entity, observations):
        if not proof.get("funding_acknowledgment") and not (
                source in {"S08", "S40"} and proof.get("origin_document_id") in added_ids):
            continue
        row = dict(card=card, source=source, question=question, query=query, identifier=proof["identifier"],
                   kind=proof.get("kind", ""), stage=proof.get("stage", ""),
                   origin_document_id=proof["origin_document_id"], publisher_host=proof.get("publisher_host", ""),
                   campus_document_id=proof.get("campus_document_id", ""), params=params)
        (grants if proof.get("funding_acknowledgment") else platforms).append(row)
    return grants, platforms


def _recorded_grant_routes(tasks, observations):
    indexed = {observation.task_id: observation for observation in observations}
    rows = []
    for task in tasks:
        proof = task.params.get("evidence_followup") or {}
        observation = indexed.get(task.task_id)
        if observation and proof.get("funding_acknowledgment"):
            rows.append(dict(identifier=proof["identifier"], subject_stage=proof.get("stage", ""),
                             sources=list(task.sources), query=task.params.get("query", ""),
                             outcome=observation.status.value, documents=list(observation.document_ids)))
    return rows


def _historical_execution(arm, registry, original, saved):
    run, opportunity, store = arm.run, arm.opportunity, arm.store
    task_id = util.make_id("QT", run.run_id, opportunity.opportunity_id, "frozen_history", original.identifier)
    task = QueryTask(task_id, run.run_id, opportunity.opportunity_id, "", original.goal,
                     "read_document", (original.source,), dict(original.read_params), idempotency_key=task_id)
    store.add_task(task)
    execution = registry.execute(task, opportunity, arm.entity)
    if (execution.observation.request_count or execution.observation.status != ObsStatus.OK
            or len(execution.documents) != 1):
        raise ValueError(f"本地原件恢复失败 {original.identifier} · {execution.observation.error}")
    document, = execution.documents
    text = execution.texts[document.document_id]
    if util.sha256_text(text) != saved.scope["text_sha256"]:
        raise ValueError(f"原件回读与冻结指纹不一致（{original.identifier}）。")
    store.upsert_document(document, text)
    return execution, {
        "document_id": document.document_id, "title": document.title, "url": document.url,
        "doi": original.identifier, "source_id": document.source_id, "origin_run_id": saved.origin_run_id,
        "sha256": util.sha256_text(text), "scope": saved.scope, "characters": len(text),
        "read_reason": original.goal,
    }


def _evidence_origins(arm, added):
    return [dict(fact, document_id=document["document_id"])
            for document in arm["documents"] if document["document_id"] in added
            for fact in document["facts"]]


def run_replay(archive_path, baseline_path, history_roots, output, *, rules_dir="config", zhipu=False,
               recovered_reading_path=None):
    archive_path, output = Path(archive_path).resolve(), Path(output).resolve()
    if output.is_relative_to(archive_path):
        raise ValueError("回放结果须写入冻结归档之外。")
    config = load_config(rules_dir)
    archived_config = load_config(archive_path / "config_snapshot")
    if config.thresholds.budgets != archived_config.thresholds.budgets:
        raise ValueError("当前规则的预算与冻结预算不同。")
    baseline = json.loads(Path(baseline_path).read_text(encoding="utf-8"))
    prior = json.loads(Path(recovered_reading_path).read_text(encoding="utf-8")) if recovered_reading_path else None
    if prior and (zhipu or Path(prior["archive"]).resolve() != archive_path):
        raise ValueError("历史阅读回执须来自同一冻结样本，复核时无需再次调用智谱。")
    prior_papers = {row["doi"]: row for row in prior["recovered_originals"]} if prior else {}
    prior_receipts = {row["document_id"]: row for row in prior["arms"]["B"]["documents"]} if prior else {}
    with TemporaryDirectory() as temporary, _archive_copy(archive_path, Path(temporary) / "archive") as archive:
        run, = archive.list_runs()
        opportunity, = archive.list_opportunities(run.run_id)
        if opportunity.track is not Track.ACADEMIC or archived_config.digest != run.config_digest:
            raise ValueError("回放需要一份规则摘要匹配的单对象学术归档。")
        entity = archive.get_entity(opportunity.entity_id, run.run_id)
        originals, _, tasks, observations = _frozen_inputs(archive, run, opportunity)
        historical_use = archive.budget_used(run.run_id, opportunity.opportunity_id)
    if (baseline["archive_run_id"] != run.run_id
            or [(row["document_id"], row["sha256"]) for _, row in originals]
            != [(row["document_id"], row["sha256"]) for row in baseline["originals"]]):
        raise ValueError("基线阅读的对象或原件指纹与冻结样本不一致。")
    recorded = {row["document_id"]: row for row in baseline["arms"]["B"]["documents"]}
    run = replace(run, config_digest=config.digest, config_versions=dict(config.versions),
                  policy_digest=config.policy.version)
    paper_archive = HistoricalPaperArchive(history_roots)
    cap = int(config.thresholds.get("budgets.read_tasks_per_round", 6))
    llm = _llm_config() if zhipu else LlmConfig(base_url="https://open.bigmodel.cn", api_key="unused", model="offline")
    output.mkdir(parents=True, exist_ok=False)
    _freeze_config_snapshot(config, output)

    results, added_originals = {}, []
    for name in ("A", "B"):
        with Store(output / name / "ledger.sqlite") as store:
            arm = _Arm(name, store, config, llm, run, opportunity, entity, originals, tasks, observations,
                       CancellationToken(), lambda title, detail: print(title, detail, flush=True))
            try:
                store.add_budget(run.run_id, opportunity.opportunity_id, "requests", historical_use.get("requests", 0))
                for execution, row in originals:
                    arm.replay_reading(execution, recorded[row["document_id"]])
                if name == "B":
                    registry = build_registry(config, config.policy, store, offline_only=True, paper_archive=paper_archive)
                    historical = registry.historical_papers(arm.opportunity, entity, observations)
                    by_doi = {entry.doi: entry for entry in historical}
                    candidates = original_recoveries(
                        observations, tasks, {doc.document_id: doc for doc in store.list_documents(run.run_id)},
                        cutoff=run.cutoff_date, track=opportunity.track, domain_allowed=config.policy.domain_allowed,
                        enabled_sources=set(config.sources), historical=historical)
                    counts_by_origin = {}
                    recoveries = []
                    per_observation = int(config.thresholds.get("budgets.read_tasks_per_observation", 3))
                    for item in candidates:
                        if len(recoveries) >= cap:
                            break
                        if item.requests != 0 or item.identifier not in by_doi:
                            continue
                        origin = by_doi[item.identifier].scope["matched_observation_id"]
                        if counts_by_origin.get(origin, 0) < per_observation:
                            recoveries.append(item)
                            counts_by_origin[origin] = counts_by_origin.get(origin, 0) + 1
                    for original in recoveries:
                        execution, row = _historical_execution(arm, registry, original, by_doi[original.identifier])
                        added_originals.append(row)
                        if zhipu:
                            arm.read(execution, row, allow_additional=True)
                        elif prior:
                            previous = prior_papers.get(row["doi"], {})
                            if any(previous.get(key) != row[key] for key in ("document_id", "sha256")):
                                raise ValueError(f"复读回执与历史原件摘要不一致（{row['doi']}）。")
                            arm.replay_reading(execution, prior_receipts[row["document_id"]])
                        else:
                            arm.replay_reading(execution, {"document_id": row["document_id"], "facts": [], "spans": [],
                                                           "reading": {"mode": "deterministic_original_rules"}})
                        execution.observation.article_reading = arm.rows[-1]["reading"]
                        store.record_observation(execution.observation, execution.documents, execution.texts)
                results[name] = arm.finish()
                if name == "B":
                    updated_observations = store.list_observations(run.run_id, opportunity.opportunity_id)
                    grant_routes, platform_routes = _followup_routes(
                        arm.runner, run, arm.opportunity, entity, updated_observations,
                        {row["document_id"] for row in added_originals})
                    attribution_routes = [dict(doi=item.identifier, url=item.url, question=item.goal,
                                               estimated_requests=item.requests)
                                          for item in original_recoveries(
                                              updated_observations, store.list_tasks(opportunity.opportunity_id, run.run_id),
                                              arm.runner._documents(run.run_id), cutoff=run.cutoff_date,
                                              track=opportunity.track, domain_allowed=config.policy.domain_allowed,
                                              enabled_sources=set(config.sources))
                                          if item.read_params.get("paper_attribution_refresh")]
            finally:
                arm.planner.close()
    if any(row["source_requests"] != historical_use.get("requests", 0) for row in results.values()):
        raise ValueError("冻结回放意外消耗了来源请求。")
    added_ids = {row["document_id"] for row in added_originals}
    result = {"subject": entity.canonical_name, "archive": str(archive_path), "cutoff": run.cutoff_date,
              "config_digest": config.digest, "budget_caps": dict(config.thresholds.budgets),
              "historical_requests": historical_use.get("requests", 0), "historical_original_read_cap": cap,
              "new_source_requests": 0, "bocha_requests": 0, "zhipu_historical_paper_read": zhipu,
              "recovered_reading_receipt": str(Path(recovered_reading_path).resolve()) if prior else None,
              "recorded_paper_model_calls": (sum(prior_receipts[row["document_id"]]["model_attempts"]
                                                   for row in added_originals) if prior else 0),
              "recorded_grant_routes": _recorded_grant_routes(tasks, observations), "planned_grant_routes": grant_routes,
              "planned_platform_routes": platform_routes, "planned_attribution_reads": attribution_routes,
              "recovered_originals": added_originals, "recovered_original_facts": _evidence_origins(results["B"], added_ids),
              "arms": results}
    util.save_json(output / "分析.json", result)
    (output / "覆盖回放.md").write_text(_report(result), encoding="utf-8")
    return result


def _report(result):
    a, b = result["arms"]["A"], result["arms"]["B"]
    enabled = "复用正文由原件规则和核验器离线处理"
    if result["zhipu_historical_paper_read"]:
        enabled = "复用正文由项目智谱阅读器重新阅读"
    elif result["recovered_reading_receipt"]:
        enabled = f"复用正文的候选来自先前 {result['recorded_paper_model_calls']} 次实际智谱请求，现重新核验"
    lines = [f"# {result['subject']}冻结补证回放", "", f"两组重验相同的基线阅读候选。B 组先复用历史论文，{enabled}。"
             f"两组冻结来源请求基线 {result['historical_requests']}，新增来源和博查请求均为 0。",
             "基金入口仅排队，得不到冻结同号原件时标记待核。", "",
             "| 指标 | A 原流程 | B 新流程 |", "| --- | --- | --- |",
             f"| 七维加权覆盖率 | {a['score']['coverage']:.0%} | {b['score']['coverage']:.0%} |",
             f"| 分档 | {a['score']['tier']} | {b['score']['tier']} |",
             f"| 采购窗口 | {a['window']} | {b['window']} |",
             f"| 新增模型请求 | {a['model_calls']} | {b['model_calls']} |"]
    for dimension in DIMENSIONS:
        left, right = (arm["score"]["dimensions"][dimension.value]["anchor"] for arm in (a, b))
        lines.append(f"| {dimension.value_cn} | {left if left is not None else '待核'} | {right if right is not None else '待核'} |")
    lines += ["", "## 复用论文与核验", ""]
    for paper in result["recovered_originals"]:
        lines += [f"- {paper['title']}（{paper['doi']}）。归档批次 {paper['origin_run_id']}，保留正文 {paper['characters']} 字符。"]
        for fact in result["recovered_original_facts"]:
            if fact["document_id"] != paper["document_id"]:
                continue
            p = fact["proposal"]
            lines.append(f"  - {p['judgment_key']} · {fact['status']} · {fact['reason']}。{p['fact']}〔{p['locator']}〕")
    lines += ["", "## 基金查找入口", ""]
    for row in result["planned_grant_routes"]:
        host = f" · {row['publisher_host']}" if row["publisher_host"] else ""
        lines.append(f"- {row['identifier']} · {row['stage']} · {row['source']}{host}。{row['query']}")
    lines += ["", "## 平台与执行记录查找入口", ""]
    lines.extend(f"- {row['doi']} · {row['question']}。预计 {row['estimated_requests']} 次来源请求。"
                 for row in result["planned_attribution_reads"])
    lines.extend(f"- {row['source']} · {row['question']}。{row['query']}" for row in result["planned_platform_routes"])
    if not result["planned_platform_routes"]:
        lines.append("当前回放无可规划的具名平台入口。")
    lines += ["", "## B 组待核缺口", ""]
    lines.extend(f"- {gap['description']}" for gap in b["gaps"])
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("baseline", type=Path, help="同一原件集既有阅读对照的分析 JSON")
    parser.add_argument("output", type=Path)
    parser.add_argument("--history-root", action="append", type=Path, default=[])
    parser.add_argument("--rules-dir", type=Path, default=Path("config"))
    parser.add_argument("--zhipu-historical-papers", action="store_true")
    parser.add_argument("--recorded-historical-reading", type=Path)
    args = parser.parse_args(argv)
    if args.zhipu_historical_papers:
        from .env import load_dotenv

        load_dotenv()
    run_replay(args.archive, args.baseline, args.history_root or [args.archive.parent], args.output,
               rules_dir=args.rules_dir, zhipu=args.zhipu_historical_papers,
               recovered_reading_path=args.recorded_historical_reading)


if __name__ == "__main__":
    main()
