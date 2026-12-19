"""Application service: batch lifecycle, reporting and environment checks.

The CLI is a thin shell around this module so the same operations are reachable
from tests and from an embedding host.  Every function returns plain data (no
printing); the CLI decides how to present it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import logging
import sys
import tempfile
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import timedelta, timezone
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Literal, Mapping, Sequence
from urllib.parse import urlparse

from . import __version__, util
from .config import Config, config_version_summary, default_config_dir, load_config
from .domain import (
    Claim, DocumentVersion, Entity, Opportunity, OpportunityScore, Run, RunStatus, Snapshot,
    Track, WindowStatus,
)
from .errors import ConfigError, ContractError, InputError, McaError, PolicyDenied, StoreError
from .store import Store, open_store

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .runtime.async_runtime import CancellationToken

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RUNS_DIR = ROOT / "runs"
DEFAULT_FIXTURES_DIR = ROOT / "fixtures" / "public_events"


def _llm_usable(llm: Any) -> bool:
    """Hosted providers need an API key; local OpenAI-compatible services may not."""
    if llm is None:
        return False
    if str(getattr(llm, "api_key", "") or "").strip():
        return True
    try:
        host = (urlparse(str(getattr(llm, "base_url", "") or "")).hostname or "").lower()
    except ValueError:
        host = ""
    if host in {"localhost", "127.0.0.1", "::1"}:
        return True
    return os.environ.get("MCA_LLM_ALLOW_NO_KEY", "").strip() == "1"


def default_paper_mcp_command() -> list[str]:
    """Start the bundled stdio server with the project's Python interpreter."""
    from .tools.connectors.paper_mcp import BUNDLED_PAPER_MCP_ARGS, parse_mcp_command

    return parse_mcp_command(os.environ.get("MCA_PAPER_MCP_COMMAND")) or [sys.executable, *BUNDLED_PAPER_MCP_ARGS]


def runs_root() -> Path:
    return Path(os.environ.get("MCA_RUNS_DIR", str(DEFAULT_RUNS_DIR)))


def fixtures_root() -> Path:
    return Path(os.environ.get("MCA_FIXTURES_DIR", str(DEFAULT_FIXTURES_DIR)))


def device_table_path() -> Path | None:
    candidate = default_config_dir() / "device_table" / "ciqtek_v2026_04.json"
    return candidate if candidate.exists() else None


def load_rules(*, require_device_table: bool = False) -> Config:
    return load_config(default_config_dir(), device_table_path=device_table_path(),
                       require_device_table=require_device_table)


def _now() -> str:
    return util.utc_now_iso()


# --------------------------------------------------------------------------- #
# run creation / ingestion
# --------------------------------------------------------------------------- #
def _input_digest(inputs: Sequence[Any], text: str | None) -> str:
    rows = []
    for item in inputs:
        path = Path(str(item))
        rows.append({"name": path.name, "sha256": util.sha256_file(path) if path.exists() else ""})
    if text:
        rows.append({"text_sha256": util.sha256_text(text)})
    return util.digest_obj(rows)


def _renumber_entities(
    groups: Sequence[tuple[Sequence[Entity], Sequence[Opportunity]]],
) -> tuple[list[Entity], dict[tuple[int, str], str]]:
    """Map each (input group, local ID) to a stable batch-wide ID per track.

    Ingest may already allocate ids, but two inputs of the same track would
    collide, so the batch owner re-numbers in input order and remaps the
    opportunity templates through ``id_map``.
    """
    counters: dict[str, int] = {}
    out: list[Entity] = []
    id_map: dict[tuple[int, str], str] = {}
    for group, (entities, _) in enumerate(groups):
        for entity in entities:
            prefix = "ACA" if entity.track is Track.ACADEMIC else "IND"
            counters[prefix] = counters.get(prefix, 0) + 1
            new_id = util.format_seq_id(f"E-{prefix}", counters[prefix])
            id_map[group, entity.entity_id] = new_id
            entity.entity_id = new_id
            out.append(entity)
    return out, id_map


def _rebuild_opportunities(
    groups: Sequence[tuple[Sequence[Entity], Sequence[Opportunity]]],
    entities: Sequence[Entity], id_map: Mapping[tuple[int, str], str],
    run_id: str, now: str,
) -> list[Opportunity]:
    seeds = {e.entity_id: e for e in entities}
    rebuilt: list[Opportunity] = []
    per_entity_counter: dict[str, int] = {}
    for group, (_, templates) in enumerate(groups):
        for template in templates:
            new_entity_id = id_map.get((group, template.entity_id))
            if new_entity_id is None or new_entity_id not in seeds:
                continue
            entity = seeds[new_entity_id]
            per_entity_counter[new_entity_id] = per_entity_counter.get(new_entity_id, 0) + 1
            seq = per_entity_counter[new_entity_id]
            template.entity_id = new_entity_id
            suffix = entity.entity_id.split("-", 1)[1] if "-" in entity.entity_id else entity.entity_id
            template.opportunity_id = f"O-{suffix}-{seq:02d}"
            template.run_id = run_id
            template.created_at = template.created_at or now
            template.updated_at = now
            rebuilt.append(template)
    return rebuilt


def _merge_receipts(run_id: str, run: Run, receipts: Sequence[dict]) -> dict:
    merged = {
        "run_id": run_id,
        "generated_at": _now(),
        "cutoff_date": run.cutoff_date,
        "cutoff_tz": run.cutoff_tz,
        "tracks": list(run.tracks),
        "material_scope": list(run.material_scope),
        "roster_version": run.roster_version,
        "config_digest": run.config_digest,
        "config_versions": dict(run.config_versions),
        "device_table_version": run.device_table_version,
        "inputs": [],
    }
    numeric = ["raw_rows", "valid_entities", "duplicate_rows", "clarify_rows",
               "unsupported_rows", "not_sampled_rows", "opportunity_splits"]
    for key in numeric:
        merged[key] = 0
    merged["clarify_items"] = []
    merged["unsupported_items"] = []
    merged["duplicate_items"] = []
    merged["not_sampled"] = []
    merged["warnings"] = []
    detail_keys = {
        "clarify_items": ("clarify_items", "clarifications"),
        "unsupported_items": ("unsupported_items", "unsupported"),
        "duplicate_items": ("duplicate_items", "duplicates"),
        "not_sampled": ("not_sampled", "not_sampled_entity_ids"),
        "warnings": ("warnings",),
    }
    closed = True
    for receipt in receipts:
        if not receipt:
            continue
        merged["inputs"].append(receipt)
        for key in numeric:
            merged[key] += int(receipt.get(key, 0) or 0)
        for target, sources in detail_keys.items():
            for source in sources:
                values = receipt.get(source) or []
                if isinstance(values, (list, tuple)):
                    merged[target].extend(values)
                    break
        if receipt.get("closure_ok") is False:
            closed = False
    merged["closure_ok"] = closed
    merged["sampling_note"] = (
        f"首批抽样配置：阈值 {run.budget.get('sampling_threshold')}、首查 {run.budget.get('first_check')}、"
        f"低公开度配额 {run.budget.get('low_publicity_quota')}、随机种子 {run.seed}；"
        f"未抽中对象写“未评估”。"
    )
    return merged


def create_run(*, inputs: Sequence[str | Path] = (), text: str | None = None,
               track: str = "auto", cutoff: str | None = None, material_scope: Sequence[str] = (),
               run_id: str | None = None, out_dir: str | Path | None = None,
               run_name: str | None = None, seed: int | None = None, sampling_enabled: bool = True,
               first_check: int | None = None, max_objects: int | None = None) -> dict:
    """Create a run directory, freeze the ruleset and ingest the roster.

    ``track`` is ``academic`` / ``industry`` / ``auto`` (detect per input) or
    ``both`` when the caller passes one file per track. ``run_name`` names a
    new directory independently of the ledger's ``run_id``.
    If omitted, the cutoff is the Shanghai calendar date at intake. Resumes
    use the saved run.
    """
    started = util.utc_now()
    if cutoff is None:
        cutoff = started.astimezone(timezone(timedelta(hours=8))).date().isoformat()
    config = load_rules(require_device_table=False)
    if not inputs and not text:
        raise InputError("至少需要一份名单（文件或粘贴文本）", detail={})
    digest = _input_digest(list(inputs), text)
    runs = Path(out_dir) if out_dir else runs_root()
    if run_id is None:
        stamp = started.strftime("%Y%m%d-%H%M%S")
        run_id = f"R-{stamp}-{digest[:6]}"
    if run_name is None:
        run_dir = util.ensure_dir(runs / run_id)
    else:
        name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", run_name).rstrip(" .")
        if not name:
            raise InputError("批次目录名不能为空")
        stem = name.partition(".")[0].rstrip(" ")
        if re.fullmatch(r"CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[1-9¹²³]", stem, re.IGNORECASE):
            name = f"_{name}"
        util.ensure_dir(runs)
        run_dir = runs / name
        suffix = 2
        while True:
            try:
                run_dir.mkdir()
                break
            except FileExistsError:
                run_dir = runs / f"{name}-{suffix}"
                suffix += 1
    _freeze_config_snapshot(config, run_dir)
    store_path = run_dir / "ledger.sqlite"
    store = open_store(store_path)

    thresholds = config.thresholds
    batch_cfg = {
        "large_batch_threshold": thresholds.large_batch_threshold,
        "first_check": first_check or thresholds.first_check,
        "low_publicity_quota": thresholds.low_publicity_quota,
        "sampling_enabled": sampling_enabled,
        "requests_per_opportunity": thresholds.budgets.get("requests_per_opportunity"),
        "requests_per_run": thresholds.budgets.get("requests_per_run"),
        "sampling_threshold": thresholds.large_batch_threshold,
    }
    run = Run(
        run_id=run_id,
        cutoff_date=cutoff,
        cutoff_tz=util.TZ_SHANGHAI,
        tracks=(),  # filled after ingest
        material_scope=tuple(material_scope),
        roster_version=";".join(Path(str(p)).name for p in inputs) or "pasted-text",
        config_digest=config.digest,
        config_versions=config_version_summary(config),
        policy_digest=config.policy.version,
        prompt_version="heuristic-v1",
        tool_capability_snapshot=config.tool_capability_snapshot(),
        seed=int(seed or thresholds.get("batch.sampling_seed", 20261125)),
        budget=batch_cfg,
        input_digest=digest,
        device_table_version=config.device_table.version if config.device_table else None,
        created_at=_now(),
        status=RunStatus.INITIALIZED,
    )
    store.create_run(run)

    from . import ingest as ingest_mod

    sampling = ingest_mod.SamplingConfig(
        enabled=bool(sampling_enabled),
        threshold=int(thresholds.large_batch_threshold),
        first_check=int(first_check or thresholds.first_check),
        low_publicity_quota=int(thresholds.low_publicity_quota),
        seed=run.seed,
    )
    # Ingest each file without sampling, then apply one batch-wide plan across both tracks.
    ingest_sampling = ingest_mod.SamplingConfig(
        enabled=False, threshold=sampling.threshold, first_check=sampling.first_check,
        low_publicity_quota=sampling.low_publicity_quota, seed=sampling.seed)
    tracks: list[str] = []
    groups: list[tuple[list[Entity], list[Opportunity]]] = []
    receipts: list[dict] = []
    warnings: list[str] = []
    input_records: list[dict] = []

    def _record(result, declared: str, label: str) -> None:
        tracks.append(declared)
        groups.append((list(result.entities), list(result.opportunities)))
        receipts.append(result.receipt)
        warnings.extend(result.warnings)
        input_records.append({"path": label, "track": declared,
                              "raw_rows": result.receipt.get("raw_rows"),
                              "valid_entities": len(result.entities)})

    for raw_input in inputs:
        path = Path(raw_input)
        detected = track if track in ("academic", "industry") else (ingest_mod.detect_track(path) or "")
        if not detected:
            raise InputError(f"无法识别名单类型：{path}", detail={"path": str(path)})
        declared_tracks = ["academic", "industry"] if detected == "mixed" else [detected]
        for declared in declared_tracks:
            if path.suffix.lower() in (".csv", ".tsv", ".txt"):
                result = ingest_mod.ingest_text(path.read_text(encoding="utf-8-sig"),
                                                run=run, config=config, track=declared,
                                                sampling=ingest_sampling)
            else:
                result = ingest_mod.ingest_workbook(path, run=run, config=config,
                                                    track=declared,
                                                    sampling=ingest_sampling)
            _record(result, declared, str(path))
    if text:
        declared = track if track in ("academic", "industry") else "industry"
        result = ingest_mod.ingest_text(text, run=run, config=config, track=declared,
                                        sampling=ingest_sampling)
        _record(result, declared, "pasted")

    entities, id_map = _renumber_entities(groups)
    valid_before_limit = len(entities)
    if max_objects:
        entities = entities[: int(max_objects)]
    opportunities = _rebuild_opportunities(groups, entities, id_map, run_id, _now())
    keep_entities = {e.entity_id for e in entities}
    opportunities = [o for o in opportunities if o.entity_id in keep_entities]

    plan = ingest_mod.plan_batch_sampling(entities, sampling, config=config)
    sampled_ids = {entity_id for entity_id in plan.sampled_ids if entity_id in keep_entities}
    for entity in entities:
        entity.attrs = dict(entity.attrs or {})
        entity.attrs["sampled"] = entity.entity_id in sampled_ids
        if entity.entity_id not in sampled_ids:
            entity.attrs["not_sampled_reason"] = "未评估（未抽中首轮抽样）"
    opportunities = [o for o in opportunities if o.entity_id in sampled_ids]
    store.add_entities(entities)
    for opportunity in opportunities:
        store.add_opportunity(opportunity)

    run.tracks = tuple(dict.fromkeys(tracks))
    receipt = _merge_receipts(run_id, run, receipts)
    receipt["inputs"] = input_records
    receipt["warnings"] = warnings
    receipt["valid_entities"] = len(entities)
    receipt["opportunity_splits"] = len(opportunities)
    receipt["sampled_entities"] = len(sampled_ids)
    receipt["not_sampled_rows"] = max(0, len(entities) - len(sampled_ids))
    receipt["not_sampled"] = [e.entity_id for e in entities
                              if e.entity_id not in sampled_ids]
    receipt["sampling"] = {
        "applied": plan.applied, "note": plan.note, "strata": plan.strata,
        "sampled": len(sampled_ids),
        "low_publicity_available": plan.low_publicity_available,
        "low_publicity_sampled": plan.low_publicity_sampled,
        "threshold": sampling.threshold, "first_check": sampling.first_check,
        "low_publicity_quota": sampling.low_publicity_quota, "seed": sampling.seed,
        "scope": (f"batch（跨轨统一 {sampling.threshold}/{sampling.first_check}/"
                  f"{sampling.low_publicity_quota}）"),
    }
    receipt["sampling_note"] = plan.note
    limited_out = valid_before_limit - len(entities)
    if limited_out:
        receipt["limited_out_rows"] = limited_out
        receipt["sampling_note"] = (
            f"按对象上限保留 {len(entities)} 个，另有 {limited_out} 个未评估。{plan.note}"
        )
    accounted_rows = (
        len(entities) + limited_out + receipt["duplicate_rows"]
        + receipt["clarify_rows"] + receipt["unsupported_rows"]
    )
    receipt["closure_ok"] = (
        receipt["closure_ok"] and receipt["raw_rows"] == accounted_rows
        and len(entities) == len(sampled_ids) + len(receipt["not_sampled"])
        and sampled_ids == {opportunity.entity_id for opportunity in opportunities}
    )
    store.save_receipt(run_id, receipt)
    store.update_run(run)
    store.log_event(run_id, "intake", "run_created", {
        "inputs": input_records,
        "cutoff_date": cutoff,
        "tracks": list(run.tracks),
        "config_digest": config.digest,
        "entities": len(entities),
        "opportunities": len(opportunities),
        "closure_ok": receipt["closure_ok"],
    }, now=_now())
    store.close()
    return {
        "run_id": run_id, "run_dir": str(run_dir), "receipt": receipt,
        "config_digest": config.digest, "entities": len(entities),
        "opportunities": len(opportunities),
        "tracks": list(run.tracks),
    }


# --------------------------------------------------------------------------- #
# batch execution
# --------------------------------------------------------------------------- #
def _freeze_config_snapshot(config: Config, run_dir: Path) -> str:
    """Copy the versioned ruleset into the run directory (frozen per batch).

    Technical design §1.3: "所有版本随批次保存".  A later config edit must not
    change how an already frozen batch was scored or rendered.
    """
    target = run_dir / "config_snapshot"
    util.ensure_dir(target)
    copied: list[str] = []
    for path in sorted(config.root.rglob("*.json")):
        relative = path.relative_to(config.root)
        destination = target / relative
        util.ensure_dir(destination.parent)
        shutil.copy2(path, destination)
        copied.append(str(relative).replace("\\", "/"))
    util.save_json(target / "_snapshot.json", {
        "config_digest": config.digest,
        "versions": dict(config.versions),
        "files": copied,
        "frozen_at": _now(),
    })
    return config.digest


def _open_run(run_dir: str | Path) -> tuple[Config, Store, Run]:
    path = Path(run_dir)
    if not path.exists():
        raise McaError(f"run directory not found: {path}")
    store = open_store(path / "ledger.sqlite")
    runs = store.list_runs()
    if not runs:
        store.close()
        raise StoreError(f"no run record in {path}")
    run = runs[0]
    snapshot_dir = path / "config_snapshot"
    if (snapshot_dir / "manifest.json").exists():
        config = load_config(snapshot_dir, device_table_path=None)
        if run.config_digest and config.digest != run.config_digest:
            store.close()
            raise ContractError("冻结规则快照与批次记录不一致，拒绝继续（防止规则漂移）")
    else:
        config = load_rules()
    return config, store, run


def _resolve_academic_engine(
    run: Run,
    previous_runtime: Mapping[str, Any],
    requested: str | None,
) -> Literal["native", "langgraph"]:
    frozen = previous_runtime.get("academic_engine")
    if frozen is None and run.status is not RunStatus.INITIALIZED:
        frozen = "native"
    if requested is not None:
        requested = requested.strip().lower()
        if requested not in {"native", "langgraph"}:
            raise ConfigError("学术编排引擎必须为 native 或 langgraph")
        if frozen is not None and requested != frozen:
            raise ConfigError(f"此批次已使用 {frozen}，请沿用该引擎或创建新批次")

    engine = frozen if frozen is not None else requested
    if engine is None:
        engine = os.environ.get("MCA_ACADEMIC_ENGINE", "").strip().lower() or "native"
    if engine == "native":
        return "native"
    if engine != "langgraph":
        raise ConfigError("MCA_ACADEMIC_ENGINE 必须为 native 或 langgraph")
    if Track.ACADEMIC.value in run.tracks:
        try:
            import_module("langgraph.graph")
            import_module("langgraph.checkpoint.sqlite")
        except ImportError as exc:
            raise ConfigError(
                'LangGraph 试点依赖未安装，请执行 python -m pip install -e ".[langgraph]"'
            ) from exc
    return "langgraph"


def _resolve_react_planning_output(
    run: Run, previous_runtime: Mapping[str, Any], requested: str | None, react_requested: bool,
) -> Literal["json", "structured"]:
    frozen = previous_runtime.get("react_planning_output")
    if frozen is None and run.status is not RunStatus.INITIALIZED:
        frozen = "json"
    if requested is not None and requested not in ("json", "structured"):
        raise ConfigError("ReAct 规划输出必须为 json 或 structured")
    if requested is not None and frozen is not None and requested != frozen:
        raise ConfigError(f"此批次的 ReAct 规划输出已固定为 {frozen}，请沿用或创建新批次")
    if not react_requested:
        if (frozen or requested) == "structured":
            raise ConfigError("结构化规划需要启用 ReAct，请使用 --react")
        return "json"
    mode = frozen or requested or os.environ.get("MCA_REACT_PLANNING_OUTPUT", "").strip() or "json"
    if mode == "json":
        return "json"
    if mode == "structured":
        return "structured"
    raise ConfigError("MCA_REACT_PLANNING_OUTPUT 必须为 json 或 structured")


def run_batch(run_dir: str | Path, *, offline: bool = True, resume: bool = False,
              max_opportunities: int | None = None, use_llm: bool = False,
              use_react: bool | None = None,
              use_mcp: bool | None = None, mcp_command: list[str] | None = None,
              stream_model: bool | None = None,
              read_ranking: str | None = None,
              academic_engine: str | None = None,
              react_planning_output: str | None = None,
              scheduling_profile: str | None = None,
              mcp_client: Any | None = None,
              event_bus: Any | None = None,
              cancel_token: Any | None = None) -> dict:
    config, store, run = _open_run(run_dir)
    from .runtime.async_runtime import CancellationToken
    if event_bus is not None:
        store.set_event_bus(event_bus)
    if cancel_token is None:
        cancel_token = CancellationToken()
    from .runtime.runner import ResearchRunner
    from .runtime.planner import HeuristicPlanner, LlmConfig, LlmPlanner
    from .runtime.react import ReActPlanner
    from .runtime.scheduling import Scheduling
    from .tools import build_registry
    from .tools.paper_archive import HistoricalPaperArchive

    previous_runtime = (run.tool_capability_snapshot or {}).get("runtime") or {}
    agent_cfg = config.thresholds.get("agent", {}) or {}
    explicit_react = use_react is not None
    react_requested = bool(use_react if explicit_react else agent_cfg.get("react_enabled", False))
    if read_ranking is None:
        previous_ranking = previous_runtime.get("read_ranking") if resume else None
        default_ranking = "baseline" if resume else "rules"
        read_ranking = previous_ranking or os.environ.get("MCA_READ_RANKING", default_ranking)
    read_ranking = read_ranking.strip().lower()
    try:
        if read_ranking not in {"baseline", "rules"}:
            raise ConfigError(
                "回读排序必须为 baseline 或 rules（--read-ranking / MCA_READ_RANKING）"
            )
        engine = _resolve_academic_engine(run, previous_runtime, academic_engine)
        graph_academic = engine == "langgraph" and Track.ACADEMIC.value in run.tracks
        frozen_planner = previous_runtime.get("research_planner")
        if frozen_planner is None and previous_runtime.get("react_planning_output") == "structured":
            frozen_planner = "react"
        if frozen_planner is not None:
            if frozen_planner not in ("heuristic", "llm", "react"):
                raise ConfigError(f"批次记录的规划器无效：{frozen_planner}")
            requested_planner = "react" if react_requested else ("llm" if use_llm else "heuristic")
            if (explicit_react or use_llm) and requested_planner != frozen_planner:
                raise ConfigError(f"此批次已使用 {frozen_planner} 规划器，请沿用或创建新批次")
            react_requested = frozen_planner == "react"
            use_llm = frozen_planner == "llm"
        planning_output = _resolve_react_planning_output(
            run, previous_runtime, react_planning_output, react_requested,
        )
        scheduling = Scheduling.load(previous_runtime.get(
            "scheduling", config.thresholds.get("scheduling"),
        ))
        if scheduling_profile is not None:
            requested_schedule = (scheduling or Scheduling()).with_profile(scheduling_profile)
            if run.status is not RunStatus.INITIALIZED and requested_schedule != scheduling:
                raise ConfigError("批次已启动，请沿用冻结的编排设置或创建新批次")
            scheduling = requested_schedule
        if graph_academic and run.status is not RunStatus.INITIALIZED and not resume:
            raise ConfigError("该 LangGraph 批次已启动，请使用 --resume 续跑或创建新批次。")
    except ConfigError:
        store.close()
        raise

    policy = config.policy
    command = mcp_command
    paper_sources: tuple[str, ...] = ()
    mcp_enabled = not offline and use_mcp is not False
    if mcp_enabled and (use_mcp or "academic" in run.tracks) and mcp_client is None:
        command = command or default_paper_mcp_command()
    if use_mcp and mcp_enabled:
        # route the two configured academic sources through the MCP channel
        paper_sources = tuple(sid for sid, source in config.sources.items()
                              if source.connector in ("openalex", "crossref"))
    runs_root = store.base_dir.resolve().parent
    if runs_root.name.casefold() == "archive":
        runs_root = runs_root.parent
    archive_roots = [runs_root, *(Path(value).expanduser() for value in
                     os.environ.get("MCA_PAPER_ARCHIVE_ROOTS", "").split(os.pathsep) if value)]
    registry = build_registry(config, policy, store, offline_only=offline,
                              mcp_command=command, mcp_client=mcp_client,
                              mcp_enabled=mcp_enabled, paper_mcp_sources=paper_sources,
                              paper_archive=HistoricalPaperArchive(archive_roots),
                              scheduling=scheduling)
    capabilities = registry.capability_snapshot()
    runtime = {**capabilities, "read_ranking": read_ranking}
    if scheduling is not None:
        runtime["scheduling"] = asdict(scheduling)
    # Keep historical native snapshots compatible when they lack this metadata.
    if run.status is RunStatus.INITIALIZED or "academic_engine" in previous_runtime:
        runtime["academic_engine"] = engine
    if planning_output == "structured" or "react_planning_output" in previous_runtime:
        runtime["react_planning_output"] = planning_output
    llm = None
    planner = HeuristicPlanner(config)
    if react_requested or use_llm:
        llm = LlmConfig.from_env()
        if llm is not None and stream_model is not None:
            llm = replace(llm, stream=stream_model)
        if llm is not None and not _llm_usable(llm):
            llm = None
        if llm is None:
            if explicit_react or use_llm or planning_output == "structured" or frozen_planner:
                store.close()
                flag = "--react" if react_requested else "--llm"
                raise ConfigError(f"MCA_LLM_BASE_URL/MCA_LLM_MODEL 未配置，无法使用 {flag}")
            # ReAct is enabled by configuration, but this machine has no model
            # endpoint: degrade to the deterministic planner for this batch.
            store.log_event(run.run_id, "planning", "agent_fallback", {
                "requested": "react",
                "active": "heuristic",
                "reason": ("MCA_LLM_BASE_URL/MCA_LLM_MODEL not configured "
                           "or hosted base URL has empty MCA_LLM_API_KEY"),
                "hint": "设置 MCA_LLM_* 后默认走 ReAct；或显式使用 --no-react 关闭",
            }, now=util.utc_now_iso())
        elif react_requested:
            planner = ReActPlanner(
                config, llm, fallback=planner,
                max_actions=int(agent_cfg.get("max_actions_per_round", 3)),
                repair_attempts=int(agent_cfg.get("repair_attempts", 1)),
                cancel_token=cancel_token, planning_output=planning_output)
        else:
            planner = LlmPlanner(config, llm, fallback=planner,
                                 cancel_token=cancel_token)
    starting_pilot = run.status is RunStatus.INITIALIZED and (
        graph_academic or planning_output == "structured"
    )
    if starting_pilot or "research_planner" in previous_runtime:
        runtime["research_planner"] = planner.name
        runtime["react_planning_output"] = planning_output
    run.tool_capability_snapshot = {
        **dict(run.tool_capability_snapshot or {}),
        **capabilities["sources"],
        "runtime": runtime,
    }
    result_payload = None
    try:
        runner = ResearchRunner(
            config=config, store=store, registry=registry, planner=planner,
            cancel_token=cancel_token, read_ranking=read_ranking, academic_engine=engine,
            scheduling=scheduling,
        )
        store.update_run(run)
        result = runner.run_batch(run.run_id, resume=resume,
                                  max_opportunities=max_opportunities)
        result_payload = result.to_dict()
        result_payload["read_ranking"] = read_ranking
        result_payload["academic_engine"] = engine
        if scheduling is not None:
            result_payload["scheduling"] = asdict(scheduling)
        if active_planning_output := getattr(planner, "planning_output", None):
            result_payload["react_planning_output"] = active_planning_output
        result_payload["model_runtime"] = _model_runtime_summary(
            store, run.run_id, llm, planner,
            limit=int(runner.enforcer.model_calls_per_opportunity))
    finally:
        close = getattr(planner, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                _logger.debug("planner.close() failed: %s", exc)
        # Configured stdio workers belong to this batch. An injected MCP client
        # belongs to the embedding caller and can be shared across batches.
        if mcp_client is None:
            with suppress(Exception):
                registry.close()
        store.close()
    return result_payload if result_payload is not None else result.to_dict()


def _model_runtime_summary(store: Store, run_id: str, llm, planner,
                           *, limit: int) -> dict[str, Any]:
    """Return explicit model/runtime status for CLI and audit consumers."""
    events = store.list_events(run_id)
    counts: dict[str, int] = {}
    durations: list[int] = []
    errors: list[str] = []
    for event in events:
        kind = str(event.get("event_type") or "")
        counts[kind] = counts.get(kind, 0) + 1
        payload = event.get("payload") or {}
        if kind == "model_call_finished":
            try:
                durations.append(int(payload.get("duration_ms") or 0))
            except (TypeError, ValueError):
                pass
            error = str(payload.get("error") or "").strip()
            if error:
                errors.append(error[:240])
    budget = store.budget_used(run_id)
    used = int(budget.get("model_calls", 0))
    timeouts = sum(1 for error in errors if "timeout" in error.lower())
    return {
        "configured": llm is not None,
        "planner": str(getattr(planner, "name", "") or ""),
        "model": getattr(llm, "model", None),
        "base_url": getattr(llm, "base_url", None),
        "transport": "async_stdlib" if llm is not None else None,
        "stream_requested": llm.stream if llm is not None else False,
        "limits": {
            "max_tokens": getattr(llm, "max_tokens", None),
            "temperature": getattr(llm, "temperature", None),
            "top_p": getattr(llm, "top_p", None),
            "timeout_seconds": getattr(llm, "timeout", None),
            "max_response_bytes": getattr(llm, "max_response_bytes", None),
            "model_calls_per_opportunity": int(limit),
        },
        "calls": {
            # proposal events are logged once per planner proposal; HTTP calls
            # additionally include repair retries (counted by the budget hook)
            "proposal_started": counts.get("model_call_started", 0),
            "proposal_finished": counts.get("model_call_finished", 0),
            "http_calls": used,
            "started": counts.get("model_call_started", 0),
            "finished": counts.get("model_call_finished", 0),
            "cancelled": counts.get("model_call_cancelled", 0),
            "budget_used": used,
            "timeouts": timeouts,
            "errors": errors[:5],
            "durations_ms": durations,
        },
        "fallbacks": {
            "llm": counts.get("llm_fallback", 0),
            "agent": counts.get("agent_fallback", 0),
            "model_budget_exceeded": counts.get("model_budget_exceeded", 0),
        },
        "note": ("proposal_* 是提案级日志；http_calls/budget_used 是真实 HTTP 调用数"
                 "（含非法输出的修复重试）。"),
    }


# --------------------------------------------------------------------------- #
# reporting
# --------------------------------------------------------------------------- #
def _collect_views(store: Store, run_id: str) -> dict[str, Any]:
    receipts = store.get_receipt(run_id) or {}
    entities = store.list_entities(run_id)
    opportunities = store.list_opportunities(run_id)
    claims = store.list_claims_by_run(run_id)
    documents = store.list_documents(run_id)
    scores = {s.opportunity_id: s for s in store.list_scores(run_id)}
    gaps = store.list_gaps(run_id=run_id, status="open")
    conflicts = [c for o in opportunities for c in store.list_conflicts(o.opportunity_id, run_id)]
    observations = []
    rows = store.conn.execute(
        "SELECT payload FROM observations WHERE run_id=? ORDER BY created_at", (run_id,)).fetchall()
    from .domain import ToolObservation
    for row in rows:
        observations.append(ToolObservation.from_dict(json.loads(row["payload"])))
    tasks = []
    rows = store.conn.execute(
        "SELECT payload FROM query_tasks WHERE run_id=? ORDER BY created_at", (run_id,)).fetchall()
    from .domain import QueryTask
    for row in rows:
        tasks.append(QueryTask.from_dict(json.loads(row["payload"])))
    return {
        "receipt": receipts,
        "entities": entities,
        "opportunities": opportunities,
        "claims": claims,
        "documents": {d.document_id: d for d in documents},
        "document_list": documents,
        "scores": scores,
        "gaps": gaps,
        "conflicts": conflicts,
        "observations": observations,
        "tasks": tasks,
        "events": store.list_events(run_id),
        "raw_observations": [json.loads(row["payload"]) for row in store.conn.execute(
            "SELECT payload FROM observations WHERE run_id=? ORDER BY created_at",
            (run_id,)).fetchall()],
    }


def _publication_metrics(views: Mapping[str, Any], run: Run, generated_at: str, *,
                         traceable_claim_ids: set[str]) -> dict:
    claims = list(views.get("claims") or ())
    accepted = [c for c in claims
                if str(getattr(getattr(c, "status", ""), "value",
                               getattr(c, "status", ""))) == "accepted"]
    documents = views.get("documents") or {}
    scores = views.get("scores") or {}
    tiers: dict[str, int] = {}
    for score in scores.values():
        tier = getattr(score, "tier", None)
        key = getattr(tier, "value", "unranked") if tier is not None else "unranked"
        tiers[key] = tiers.get(key, 0) + 1
    per_track: dict[str, int] = {}
    for opportunity in views.get("opportunities") or ():
        per_track[opportunity.track.value] = per_track.get(opportunity.track.value, 0) + 1
    return {
        "run_id": run.run_id,
        "generated_at": generated_at,
        "config_digest": run.config_digest,
        "tracks": list(run.tracks),
        "entities": len(views.get("entities") or ()),
        "opportunities": len(views.get("opportunities") or ()),
        "per_track": per_track,
        "documents": len(documents),
        "claims": len(claims),
        "accepted_claims": len(accepted),
        "evidence_traceability_rate": (round(len(traceable_claim_ids) / len(accepted), 4)
                                        if accepted else None),
        "scores": len(scores),
        "tiers": tiers,
        "gaps_open": len(views.get("gaps") or ()),
        "conflicts": len(views.get("conflicts") or ()),
        "not_computable": ["Precision@K", "原机会误判开放率", "主体误归率", "查漏效率"],
        "note": "Precision@K/误判率/查漏需要人工留出集与标签；本文件只报告冻结账本可复核的结构指标。",
    }


def generate_reports(run_dir: str | Path, *, strict: bool = True,
                     cancel_token: CancellationToken | None = None) -> dict:
    """Publish the brief, detailed report and review artifacts for a frozen run.

    A report may only be rendered from a complete frozen snapshot whose
    evidence digest still matches the ledger (technical design §7.2/§8.3).
    Cancellation is honored only before the first published file is replaced.
    """
    if cancel_token is not None:
        cancel_token.check()
    config, store, run = _open_run(run_dir)
    reports_dir = Path(run_dir) / "reports"
    generation: dict[str, Any] = {}
    from .reporting.review_queue import write_rejected_candidates
    try:
        with tempfile.TemporaryDirectory(prefix=".mca-reports-", dir=Path(run_dir)) as tmp:
            staging = Path(tmp) / "rendered"
            staging.mkdir()
            try:
                manifest = _render_report_files(
                    config, store, run, staging, reports_dir,
                    strict=strict, cancel_token=cancel_token, generation=generation,
                )
            except McaError as error:
                if error.detail.pop("brief_ready", False) and not (reports_dir / "manifest.json").is_file():
                    if cancel_token is not None:
                        cancel_token.check()
                    with suppress(OSError):
                        _publish_report_files(
                            staging, reports_dir, cancel_token=cancel_token, brief_only=True,
                        )
                        error.detail["summary_file"] = str(reports_dir / "summary.md")
                raise
            if cancel_token is not None:
                cancel_token.check()
            _publish_report_files(staging, reports_dir, cancel_token=cancel_token)
            rejected_candidates = ""
            rejected_candidates_error = ""
            try:
                rejected_path = write_rejected_candidates(store, run.run_id, reports_dir)
                rejected_candidates = rejected_path.name if rejected_path is not None else ""
            except Exception as error:  # noqa: BLE001 - 辅助 CSV 失败不能阻断报告发布
                rejected_candidates_error = f"{type(error).__name__}: {error}"[:300]
                store.log_event(run.run_id, "reporting", "rejected_candidates_failed", {
                    "error": rejected_candidates_error,
                }, now=manifest["generated_at"])
        if manifest["validation"]["ok"]:
            run.status = RunStatus.REPORTED
            store.update_run(run)
        rendered_payload = {
            "snapshot_id": manifest["snapshot_id"], "files": manifest["files"],
            "traceability_issues": len(manifest["traceability_issues"]),
            "validation_ok": manifest["validation"]["ok"],
            "rejected_candidates": rejected_candidates,
            "detailed_report_generation": manifest["detailed_report_generation"],
        }
        if rejected_candidates_error:
            rendered_payload["rejected_candidates_error"] = rejected_candidates_error
        store.log_event(run.run_id, "reporting", "reports_rendered", rendered_payload,
                        now=manifest["generated_at"])
        return {"run_id": run.run_id, "reports_dir": str(reports_dir), "files": manifest["files"],
                "snapshot_id": manifest["snapshot_id"], "manifest": manifest}
    except Exception as error:
        # Preserve attempts even if drafting, validation, cancellation or publication fails.
        detail = error.detail if isinstance(error, McaError) else {}
        phase = "report_service" if isinstance(error, ConfigError) else "reporting"
        with suppress(Exception):
            store.log_event(run.run_id, "reporting", "reports_failed", {
                "phase": detail.get("phase") or phase,
                "error_code": error.code if isinstance(error, McaError) else type(error).__name__,
                "http_status": detail.get("http_status"),
                "topics": detail.get("topics", []),
                "summary_published": bool(detail.get("summary_file")),
                **({"detailed_report_generation": generation} if generation else {}),
            }, now=_now())
        raise
    finally:
        store.close()


def _publish_report_files(
    staging: Path, reports_dir: Path, *, cancel_token: CancellationToken | None = None,
    brief_only: bool = False,
) -> None:
    marker = staging / ("summary.md" if brief_only else "manifest.json")
    artifacts = staging.glob("q-radar-*.png") if brief_only else staging.rglob("*")
    files = sorted(path for path in artifacts if path.is_file() and path != marker)
    replaced: list[tuple[Path, Path | None]] = []
    retired: list[tuple[Path, Path]] = []
    try:
        for source in files:
            relative = source.relative_to(staging)
            target = reports_dir / relative
            backup = None
            if target.is_file():
                backup = staging.parent / "previous" / relative
                util.ensure_dir(backup.parent)
                shutil.copy2(target, backup)
            util.ensure_dir(target.parent)
            # Once replacement starts the existing commit/rollback path owns the outcome.
            if not replaced and cancel_token is not None:
                cancel_token.check()
            source.replace(target)
            replaced.append((target, backup))

        legacy_names = (
            () if brief_only else ("academic_report.md", "industry_report.md", "analysis.md")
        )
        reports_path = reports_dir.resolve()
        run_path = reports_dir.parent.resolve()
        archive = run_path / ".mca-report-history" / staging.parent.name
        for name in legacy_names:
            source = reports_dir / name
            if not source.is_file() or source.resolve().parent != reports_path:
                continue
            if not archive.resolve().is_relative_to(run_path):
                raise OSError("旧版报告归档路径超出批次目录")
            util.ensure_dir(archive)
            archived = archive / name
            source.replace(archived)
            retired.append((source, archived))

        util.ensure_dir(reports_dir)
        if not replaced and cancel_token is not None:
            cancel_token.check()
        marker.replace(reports_dir / marker.name)
    except OSError:
        for original, archived in reversed(retired):
            archived.replace(original)
        for target, backup in reversed(replaced):
            if backup is None:
                target.unlink(missing_ok=True)
            else:
                backup.replace(target)
        raise


def _frozen_publication_views(config: Config, store: Store, run: Run) -> tuple[Snapshot, dict[str, Any]]:
    run_id = run.run_id
    snapshot = store.latest_snapshot(run_id)
    if snapshot is None:
        raise McaError("该批次尚未冻结，先生成冻结快照（mca run）后再出报告")
    if snapshot.config_digest != run.config_digest or (run.config_digest and config.digest != run.config_digest):
        raise ContractError("规则在冻结后发生变化，报告不可发布")
    recorded_run = snapshot.payload.get("run") or {}
    current_run = run.to_dict()
    if any(recorded_run[key] != current_run.get(key)
           for key in ("run_id", "cutoff_date", "cutoff_tz", "tracks", "device_table_version")
           if key in recorded_run):
        raise ContractError("批次口径在冻结后发生变化，报告不可发布")
    if snapshot.evidence_digest != store.evidence_digest(run_id):
        raise ContractError("证据在冻结后发生变化，报告不可发布；请重新冻结受影响机会")
    views = _collect_views(store, run_id)
    frozen_scores = [OpportunityScore.from_dict(score) for score in snapshot.payload.get("scores", ())]
    live_scores = sorted(store.list_scores(run_id), key=lambda score: score.score_id)
    expected_rows = [score.to_dict() for score in sorted(frozen_scores, key=lambda score: score.score_id)]
    current_rows = [score.to_dict() for score in live_scores]
    digest_version = 2 if "view_digest_v2" in snapshot.payload else 1
    if digest_version == 2:
        for row in expected_rows + current_rows:
            row.pop("computed_at", None)
    if expected_rows != current_rows:
        raise ContractError("评分在冻结后发生变化，报告不可发布；请重新冻结受影响机会")
    digest = snapshot.payload.get(f"view_digest_v{digest_version}")
    if digest and digest != store.frozen_view_digest(run_id, version=digest_version):
        raise ContractError("批次业务记录在冻结后发生变化，报告不可发布；请重新冻结受影响机会")
    views["scores"] = {score.opportunity_id: score for score in sorted(frozen_scores, key=lambda row: row.computed_at or "")}
    return snapshot, views


def _publication_evidence(config: Config, store: Store, views: Mapping[str, Any],
                          *, cutoff: str) -> tuple[list[str], set[str]]:
    from .reporting import report as report_mod
    from .reporting import publish as publish_mod

    issues = report_mod.traceability_check(
        scores=views["scores"], claims=views["claims"], documents=views["documents"], config=config, cutoff=cutoff)
    original_issues, traceable = publish_mod.check_original_evidence(
        views["claims"], views["documents"], read_text=store.get_verified_document_text,
        min_quote=int(config.thresholds.get("report.min_quote_chars", 8)), cutoff=cutoff)
    return issues + original_issues, traceable


def _add_presales_views(
    config: Config, store: Store, run: Run, views: dict[str, Any], traceable: set[str],
) -> None:
    """Derive the same opportunity assessments for publication and standalone export."""
    from .reporting.information import build_information_profiles
    from .reporting.presales import build_presales_assessments

    views["information_profiles"] = build_information_profiles(
        run, config, views, traceable=traceable, read_text=store.get_verified_document_text,
    )
    views["presales_assessments"] = build_presales_assessments(
        run, config, views, traceable=traceable,
    )


def _render_report_files(config: Config, store: Store, run: Run, staging: Path,
                         reports_dir: Path, *, strict: bool, generation: dict[str, Any],
                         cancel_token: CancellationToken | None = None) -> dict:
    if not config.policy.permitted("report_publish"):
        raise PolicyDenied("本批 policy.permissions.report_publish=false，禁止发布报告",
                           detail={"reason_code": "P_REPORT_PUBLISH_DENIED"})
    run_id = run.run_id
    try:
        snapshot, views = _frozen_publication_views(config, store, run)
    except ContractError as error:
        error.detail.setdefault("phase", "report_evidence")
        raise
    from .reporting import publish as publish_mod
    from .reporting import workbook as workbook_mod
    from .reporting.narrative import zhipu_report_writer
    from .reporting.q_radar import insert_report_intro, stage_q_card_radars
    from .reporting.reader import render_reader_report

    issues, traceable = _publication_evidence(config, store, views, cutoff=run.cutoff_date)
    if issues and strict:
        raise ContractError("报告可追溯性检查未通过：" + "; ".join(issues[:5]),
                            detail={"phase": "report_evidence", "issues": issues[:20]})

    _add_presales_views(config, store, run, views, traceable)
    generated_at = _now()
    radar_charts, images = stage_q_card_radars(
        staging, run, config, views, snapshot_id=snapshot.snapshot_id, traceable=traceable,
    )
    paths = {key: str(path) for key, path in images.items()}
    summary = render_reader_report(
        run=run, config=config, views=views, kind="summary", traceable=traceable,
        read_affiliation_document=store.get_verified_document_text,
    )
    summary = insert_report_intro(summary, radar_charts[:5])
    source_urls = {document.url for document in views["documents"].values()}
    source_urls.update(item.url for observation in views["observations"] for item in observation.items)
    summary_validation = publish_mod.validate_summary_text(summary, source_urls=source_urls, reader_format=True)
    summary_path = staging / "summary.md"
    util.write_text(summary_path, summary)
    paths["summary"] = str(summary_path)

    try:
        with zhipu_report_writer(config, cancel_token) as writer:
            try:
                comprehensive = writer.render(
                    run, config, views, traceable=traceable,
                    read_document=store.get_verified_document_text,
                )
            finally:
                generation.update(provider="zhipu", model=writer.model, calls=writer.calls)
    except McaError as error:
        error.detail["brief_ready"] = not issues and summary_validation.get("ok") is True
        raise
    comprehensive = insert_report_intro(comprehensive, radar_charts)
    comprehensive_path = staging / "report.md"
    util.write_text(comprehensive_path, comprehensive)
    paths["report"] = str(comprehensive_path)

    workbook_path = staging / "candidates.xlsx"
    exported = workbook_mod.export_workbook(
        workbook_path, run=run, receipt=views["receipt"], entities=views["entities"],
        opportunities=views["opportunities"], claims=views["claims"],
        documents=views["documents"], scores=views["scores"], gaps=views["gaps"],
        observations=views["observations"], tasks=views["tasks"], config=config,
        information_profiles=views["information_profiles"],
        presales_assessments=views["presales_assessments"])
    paths["workbook"] = str(exported)

    # publication gate: reports must be structurally valid and only cite
    # evidence that exists in the frozen ledger
    validation: dict[str, dict] = {"summary": summary_validation}
    validation["comprehensive"] = publish_mod.validate_comprehensive_text(
        comprehensive, source_urls=source_urls, reader_format=True)
    validation_errors = [f"{name}: {error}"
                         for name, result in validation.items()
                         if result.get("ok") is not True
                         for error in result.get("errors") or ["校验未通过"]]
    if validation_errors and strict:
        raise ContractError("报告发布校验未通过：" + "; ".join(validation_errors[:8]),
                            detail={"phase": "report_publication", "validation": validation})

    # machine-readable journal (audit rows, no rewriting of evidence)
    journal_rows = store.list_event_rows(run_id)
    journal = publish_mod.build_journal(journal_rows)
    journal_path = staging / "run_journal.jsonl"
    util.write_text(journal_path, publish_mod.journal_jsonl(journal))
    paths["journal"] = str(journal_path)

    metrics = _publication_metrics(views, run, generated_at, traceable_claim_ids=traceable)
    from .reporting.retrieval_funnel import build_retrieval_funnel
    metrics["retrieval_funnel"] = build_retrieval_funnel(
        run, config, views, traceable=traceable, read_text=store.get_verified_document_text,
    )
    # Only counts and levels belong in metrics. Unverified passages stay in the review queue.
    metrics["information_profiles"] = {
        key: {
            "levels": {dim.value: level for dim, level in profile.levels.items()},
            "covered_dimensions": profile.covered,
            "coverage_percent": profile.coverage_percent,
            "review_rows": len(profile.leads),
            "separate_rows": sum(lead.separate for lead in profile.leads),
            "maturity": profile.maturity,
        }
        for key, profile in views["information_profiles"].items()
    }
    metrics["presales_assessments"] = {
        key: {
            "verified_weight": row.verified_weight,
            "available_weight": row.available_weight,
            "information_weight": row.information_weight,
            "match_strength": row.match_strength,
            "lower": row.lower,
            "upper": row.upper,
            "verified_total": row.verified_total,
            "scope_verified": row.scope_verified,
            "compliance": row.compliance,
            "window": row.window.value,
            "business_tier": row.business_tier.value if row.business_tier else None,
            "action": row.action,
            "research_order": row.research_order,
            "representative": row.representative,
        }
        for key, row in views["presales_assessments"].items()
    }
    metrics_path = staging / "metrics.json"
    util.save_json(metrics_path, metrics)
    paths["metrics"] = str(metrics_path)

    # objective analysis document + independent evidence validation
    from .reporting import analysis as analysis_mod
    analysis_doc = analysis_mod.build_analysis(
        run=run, receipt=views["receipt"], entities=views["entities"],
        opportunities=views["opportunities"], claims=views["claims"],
        documents=views["documents"], scores=views["scores"], gaps=views["gaps"],
        conflicts=views["conflicts"], config=config, generated_at=generated_at)
    analysis_validation = analysis_mod.validate_analysis(
        analysis_doc, claims=views["claims"], documents=views["documents"],
        scores=views["scores"], config=config)
    analysis_path = staging / "analysis.json"
    util.save_json(analysis_path, analysis_doc)
    paths["analysis_json"] = str(analysis_path)
    validation["analysis"] = {
        "ok": bool(analysis_validation.get("ok")),
        "errors": list(analysis_validation.get("errors", []))[:20],
        "warnings": list(analysis_validation.get("warnings", []))[:20],
        "stats": analysis_validation.get("stats", {}),
    }
    if not validation["analysis"]["ok"]:
        validation_errors.extend(f"analysis: {error}"
                                 for error in validation["analysis"]["errors"] or ["校验未通过"])
    if validation_errors and strict:
        raise ContractError("报告发布校验未通过：" + "; ".join(validation_errors[:8]),
                            detail={"validation": validation})
    validation["ok"] = not (validation_errors or issues)
    validation["errors"] = validation_errors
    validation["journal_entries"] = len(journal)
    validation["metrics"] = "metrics.json"

    manifest = {
        "run_id": run_id,
        "generated_at": generated_at,
        "snapshot_id": snapshot.snapshot_id,
        "config_digest": run.config_digest,
        "evidence_digest": snapshot.evidence_digest,
        "device_table_version": run.device_table_version,
        "tracks": list(run.tracks),
        "files": {key: str(reports_dir / Path(path).relative_to(staging)) for key, path in paths.items()},
        "traceability_issues": issues[:20],
        "validation": validation,
        "detailed_report_generation": generation,
        "counts": store.counts(run_id),
    }
    for key in ("view_digest_v1", "view_digest_v2"):
        if snapshot.payload.get(key):
            manifest[key] = snapshot.payload[key]
    manifest_path = staging / "manifest.json"
    manifest["files"]["manifest"] = str(reports_dir / manifest_path.name)
    util.save_json(manifest_path, manifest)
    return manifest


def export_workbook(run_dir: str | Path, out_path: str | Path) -> str:
    config, store, run = _open_run(run_dir)
    try:
        if not config.policy.permitted("report_publish"):
            raise PolicyDenied("本批 policy.permissions.report_publish=false，禁止导出候选工作簿",
                               detail={"reason_code": "P_REPORT_PUBLISH_DENIED"})
        _, views = _frozen_publication_views(config, store, run)
        issues, traceable = _publication_evidence(config, store, views, cutoff=run.cutoff_date)
        if issues:
            raise ContractError("工作簿可追溯性检查未通过：" + "; ".join(issues[:5]),
                                detail={"issues": issues[:20]})
        from .reporting import workbook as workbook_mod
        _add_presales_views(config, store, run, views, traceable)
        path = workbook_mod.export_workbook(
            out_path, run=run, receipt=views["receipt"], entities=views["entities"],
            opportunities=views["opportunities"], claims=views["claims"],
            documents=views["documents"], scores=views["scores"], gaps=views["gaps"],
            observations=views["observations"], tasks=views["tasks"], config=config,
            information_profiles=views["information_profiles"],
            presales_assessments=views["presales_assessments"])
        return str(path)
    finally:
        store.close()


# --------------------------------------------------------------------------- #
# review / retention / metrics
# --------------------------------------------------------------------------- #
def resolve_conflict(run_dir: str | Path, *, conflict_id: str, keep_claim_ids: Sequence[str],
                     reviewer: str, reason: str) -> dict:
    """Human adjudication for one conflict; rescores the affected opportunity."""
    config, store, run = _open_run(run_dir)
    now = _now()
    conflict = None
    for opportunity in store.list_opportunities(run.run_id):
        for candidate in store.list_conflicts(opportunity.opportunity_id, run.run_id):
            if candidate.conflict_id == conflict_id:
                conflict = candidate
                opportunity_id = opportunity.opportunity_id
                break
        if conflict is not None:
            break
    if conflict is None:
        store.close()
        raise McaError(f"conflict not found: {conflict_id}")
    ok = store.resolve_conflict(run.run_id, conflict_id, keep_claim_ids=keep_claim_ids,
                                reviewer=reviewer, reason=reason, now=now)
    if not ok:
        store.close()
        raise McaError("冲突裁决未写入")
    from .decision.scoring import evaluate_opportunity
    from .decision.tiers import tier_for
    opportunity = store.get_opportunity(opportunity_id, run.run_id)
    entity = store.get_entity(opportunity.entity_id, run.run_id)
    claims = store.list_claims(opportunity_id, run.run_id)
    documents = {d.document_id: d for d in store.list_documents(run.run_id)}
    score = evaluate_opportunity(
        opportunity, claims, documents, config, now=now, entity=entity, cutoff=run.cutoff_date,
    )
    score.tier = tier_for(score, opportunity, claims, config, cutoff=run.cutoff_date)
    store.save_score(score)
    store.log_event(run.run_id, "verifying", "conflict_resolved", {
        "conflict_id": conflict_id, "reviewer": reviewer, "reason": reason,
        "keep_claim_ids": list(keep_claim_ids), "rescored": True,
    }, opportunity_id=opportunity_id, now=now)
    store.close()
    return {"conflict_id": conflict_id, "opportunity_id": opportunity_id,
            "reviewer": reviewer, "resolved": True,
            "score": score.to_dict()}


def prune_run(run_dir: str | Path, *, apply: bool = False, now: str | None = None) -> dict:
    """Report (and optionally delete) document texts past the retention window.

    Conservative: only the controlled text snapshot files are removed; ledger
    rows and claims stay so the audit trail keeps the original identity and
    fingerprint.  Use ``apply=False`` first (the CLI default) to inspect.
    """
    config, store, run = _open_run(run_dir)
    days = int(config.policy.retention_days.get("documents", 365))
    now_dt = util.parse_datetime(now) or util.parse_datetime(_now())
    candidates: list[str] = []
    for document in store.list_documents(run.run_id):
        fetched = util.parse_datetime(document.fetched_at)
        if fetched is None or now_dt is None:
            continue
        if (now_dt - fetched).days > days:
            candidates.append(document.document_id)
    removed = 0
    skipped = 0
    if apply:
        documents_root = (Path(run_dir) / "documents").resolve()
        for document_id in candidates:
            row = store.conn.execute(
                "SELECT text_path FROM document_texts WHERE document_id=?", (document_id,)).fetchone()
            if row:
                path = Path(row["text_path"])
                # never follow a stale absolute path out of this run directory
                try:
                    path.resolve().relative_to(documents_root)
                    inside_run = True
                except (ValueError, OSError):
                    inside_run = False
                if not inside_run:
                    skipped += 1
                    store.conn.execute("DELETE FROM document_texts WHERE document_id=?",
                                       (document_id,))
                    continue
                if path.exists():
                    path.unlink()
                removed += 1
            store.conn.execute("DELETE FROM document_texts WHERE document_id=?", (document_id,))
        store.log_event(run.run_id, "reporting", "retention_applied", {
            "retention_days": days, "documents_pruned": removed,
        }, now=now or _now())
    store.close()
    return {"run_id": run.run_id, "retention_days": days,
            "candidates": candidates, "count": len(candidates),
            "removed": removed, "skipped_outside_run": skipped, "applied": apply,
            "actions": "apply=False 仅检查；apply=True 删除受控正文快照（账本行与指纹保留）"}


def export_journal(run_dir: str | Path, out_path: str | Path | None = None) -> dict:
    """Export the structured audit journal without touching the ledger."""
    config, store, run = _open_run(run_dir)
    from .reporting import publish as publish_mod
    journal = publish_mod.build_journal(store.list_event_rows(run.run_id))
    target = (Path(out_path) if out_path else
              (Path(run_dir) / "reports" / "run_journal.jsonl"))
    util.ensure_dir(target.parent)
    util.write_text(target, publish_mod.journal_jsonl(journal))
    store.close()
    return {"run_id": run.run_id, "entries": len(journal), "path": str(target)}


def compute_metrics(run_dir: str | Path) -> dict:
    """Structural metrics that can be computed without sales labels."""
    config, store, run = _open_run(run_dir)
    views = _collect_views(store, run.run_id)
    claims = views["claims"]
    documents = views["documents"]
    accepted = [c for c in claims if str(c.status.value) == "accepted"]
    with_doc = [c for c in accepted if c.document_id in documents]
    from .reporting.publish import check_original_evidence

    _, traceable = check_original_evidence(
        accepted, documents, read_text=store.get_verified_document_text,
        min_quote=int(config.thresholds.get("report.min_quote_chars", 8)), cutoff=run.cutoff_date)
    scores = views["scores"]
    tiers = {"priority": 0, "verify": 0, "excluded": 0}
    for score in scores.values():
        if score.tier is not None:
            tiers[score.tier.value] = tiers.get(score.tier.value, 0) + 1
    metrics = {
        "run_id": run.run_id,
        "opportunities": len(views["opportunities"]),
        "entities": len(views["entities"]),
        "documents": len(views["documents"]),
        "claims": len(claims),
        "accepted_claims": len(accepted),
        "evidence_traceability_rate": round(len(traceable) / len(accepted), 4) if accepted else None,
        "claims_with_document_rate": round(len(with_doc) / len(accepted), 4) if accepted else None,
        "accepted_claims_per_opportunity": (
            round(len(accepted) / len(views["opportunities"]), 4)
            if views["opportunities"] else None),
        "tiers": tiers,
        "gaps_open": len(views["gaps"]),
        "not_computable": ["Precision@K", "原机会误判开放率", "主体误归率", "查漏效率"],
        "note": ("Precision@K / 误判率 / 查漏需要人工标注的留出集与真实批次标签；"
                 "本批只报告可由冻结账本直接计算的证据可追溯率与结构指标。"),
    }
    store.close()
    return metrics


# --------------------------------------------------------------------------- #
# diagnostics
# --------------------------------------------------------------------------- #
def doctor() -> dict:
    checks: dict[str, Any] = {
        "version": __version__,
        "python": sys.version.split()[0],
        "root": str(ROOT),
    }
    try:
        config = load_rules()
        checks["config"] = {
            "ok": True,
            "digest": config.digest,
            "cards": len(config.cards),
            "sources": len(config.sources),
            "judgment_keys": len(config.rubric.judgment_keys),
            "playbooks": sorted(config.playbooks),
            "device_table": (
                {"version": config.device_table.version,
                 "rows": len(config.device_table.rows),
                 "source_document": config.device_table.source_document}
                if config.device_table else None),
            "versions": dict(config.versions),
        }
    except McaError as exc:
        checks["config"] = {"ok": False, "error": exc.to_dict()}
    backend = {}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            store = open_store(Path(tmp) / "probe.sqlite")
            backend = store.integrity_check()
            store.close()
    except Exception as exc:  # pragma: no cover
        backend = {"error": str(exc)}
    checks["ledger"] = backend
    checks["optional"] = {}
    for module_name in ("openpyxl", "pypdf"):
        try:
            __import__(module_name)
            checks["optional"][module_name] = True
        except ImportError:
            checks["optional"][module_name] = False
    fixtures = list_fixtures()
    checks["fixtures"] = {"count": len(fixtures), "events": [f["event_id"] for f in fixtures]}
    from .tools.connectors.paper_mcp import bundled_mcp_cwd

    command = default_paper_mcp_command()
    checks["mcp"] = {"paper_search_command": command,
                     "backend": "bundled" if bundled_mcp_cwd(command) else "external",
                     "available": bool(Path(command[0]).is_file() or shutil.which(command[0]))}
    runs_dir = runs_root()
    from .env import llm_credentials
    from .runtime.planner import LlmConfig
    llm = LlmConfig.from_env()
    checks["llm"] = {
        **dict(llm_credentials()),
        "transport": "async_stdlib",
        "cancellable": True,
        "supports_stream": True,
        "stream_requested": llm.stream if llm is not None else False,
        "timeout_seconds": llm.timeout if llm is not None else None,
    }
    checks["runs_dir"] = {"path": str(runs_dir), "exists": runs_dir.exists()}
    return checks


def list_fixtures() -> list[dict]:
    root = fixtures_root()
    if not root.exists():
        return []
    out: list[dict] = []
    for directory in sorted(root.iterdir()):
        meta_path = directory / "meta.json"
        if not meta_path.exists():
            continue
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        claims_path = directory / (meta.get("claims_file") or "claims.json")
        text_path = directory / (meta.get("text_file") or "text.txt")
        claim_count = 0
        if claims_path.exists():
            try:
                claim_count = len(json.loads(claims_path.read_text(encoding="utf-8")).get("claims", []))
            except json.JSONDecodeError:
                claim_count = 0
        out.append({
            "event_id": meta.get("event_id", directory.name),
            "source_id": meta.get("source_id"),
            "doc_type": meta.get("doc_type"),
            "access_level": meta.get("access_level"),
            "publish_date": meta.get("publish_date"),
            "http_status": meta.get("http_status"),
            "source_family": meta.get("source_family"),
            "claims": claim_count,
            "text_chars": len(text_path.read_text(encoding="utf-8")) if text_path.exists() else 0,
            "url": meta.get("url"),
        })
    return out


def mcp_probe(command: Sequence[str] | None = None, *, timeout: float = 30.0) -> dict:
    from .tools.connectors.paper_mcp import bundled_mcp_cwd
    from .tools.mcp_client import McpStdioClient

    cmd = list(command) if command else default_paper_mcp_command()
    cwd = bundled_mcp_cwd(cmd)
    with McpStdioClient(cmd, cwd=cwd, timeout=timeout) as client:
        info = client.initialize()
        tools = client.list_tools()
    return {
        "command": cmd,
        "backend": "bundled" if cwd else "external",
        "server": info.get("serverInfo", {}),
        "protocol_version": info.get("protocolVersion"),
        "tool_count": len(tools),
        "tools": [t.name for t in tools],
    }


def run_acceptance(suite: str = "acceptance", verbose: bool = False) -> dict:
    import unittest

    loader = unittest.TestLoader()
    pattern = "test_acceptance.py" if suite in ("acceptance", "all") else f"test_{suite}.py"
    start = ROOT / "tests"
    discovered = loader.discover(str(start), pattern=pattern)
    runner = unittest.TextTestRunner(verbosity=2 if verbose else 1)
    result = runner.run(discovered)
    return {
        "tests": result.testsRun,
        "failures": [str(t) for t, _ in result.failures],
        "errors": [str(t) for t, _ in result.errors],
        "skipped": len(result.skipped),
        "ok": result.wasSuccessful(),
    }
