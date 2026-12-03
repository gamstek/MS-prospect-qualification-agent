"""Versioned configuration loading and validation.

All business rules that a batch depends on live in ``config/`` and are frozen
into the run record: rubric weights and anchors, judgment-key taxonomy, cards,
sources, playbooks, scenarios, thresholds, policy and the optional company
device table.  The loader rejects a config that breaks the cross-references the
decision engine relies on, so a batch can never start on a half-valid ruleset.
"""

from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from . import util
from .domain import DIMENSIONS, Dimension, Track, to_jsonable
from .errors import ConfigError

CONFIG_SCHEMA_VERSION = "1"

REQUIRED_CARD_IDS = tuple(f"Q{i:02d}" for i in range(1, 27))
# 冻结基线 S01–S28 中，S06/S12/S13/S17/S23/S26 因官方登录、实名或授权限制无法
# 直接取得信息，已从来源表与卡片引用中移除；其余编号仍是兼容契约的必需项。
REQUIRED_SOURCE_IDS = tuple(
    f"S{i:02d}" for i in range(1, 29)
    if i not in (6, 12, 13, 17, 23, 26)
)
REQUIRED_DIMENSION_IDS = tuple(d.value for d in DIMENSIONS)


# --------------------------------------------------------------------------- #
# typed views
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Card:
    card_id: str
    task: str
    track: str
    source_ids: tuple[str, ...]
    query_templates: Mapping[str, str]
    expected_facts: tuple[str, ...]
    misjudgments: tuple[str, ...]
    judgment_keys: tuple[str, ...]
    stages: tuple[str, ...]
    priority: int
    max_results: int
    target_gap: str
    stop_conditions: tuple[str, ...]
    requires_fields: tuple[str, ...] = ()
    source_queries: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Card":
        return cls(
            card_id=str(d["card_id"]),
            task=str(d.get("task", "")),
            track=str(d.get("track", "both")),
            source_ids=tuple(d.get("source_ids", ())),
            query_templates=dict(d.get("query_templates", {})),
            expected_facts=tuple(d.get("expected_facts", ())),
            misjudgments=tuple(d.get("misjudgments", ())),
            judgment_keys=tuple(d.get("judgment_keys", ())),
            stages=tuple(d.get("stages", ())),
            priority=int(d.get("priority", 50)),
            max_results=int(d.get("max_results", 10)),
            target_gap=str(d.get("target_gap", "")),
            stop_conditions=tuple(d.get("stop_conditions", ())),
            requires_fields=tuple(d.get("requires_fields", ())),
            source_queries=dict(d.get("source_queries", {})),
        )


@dataclass(frozen=True)
class Source:
    source_id: str
    name: str
    url: str
    connector: str
    access: str
    access_level: str
    supports: Mapping[str, Any]
    doc_types: tuple[str, ...]
    enabled_by_default: bool
    notes: str = ""

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Source":
        return cls(
            source_id=str(d["source_id"]),
            name=str(d.get("name", "")),
            url=str(d.get("url", "")),
            connector=str(d.get("connector", "manual")),
            access=str(d.get("access", "public_web")),
            access_level=str(d.get("access_level", "metadata")),
            supports=dict(d.get("supports", {})),
            doc_types=tuple(d.get("doc_types", ())),
            enabled_by_default=bool(d.get("enabled_by_default", False)),
            notes=str(d.get("notes", "")),
        )


@dataclass(frozen=True)
class JudgmentKey:
    key: str
    dimension: str
    fact_class: str
    description: str
    scope: str = "unit"
    base_anchor: int = 1

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "JudgmentKey":
        return cls(
            key=str(d["key"]),
            dimension=str(d["dimension"]),
            fact_class=str(d["fact_class"]),
            description=str(d.get("description", "")),
            scope=str(d.get("scope", "unit")),
            base_anchor=int(d.get("base_anchor", 1)),
        )


@dataclass(frozen=True)
class FactClass:
    fact_class: str
    dimension: str
    description: str
    level_hint: int = 1

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "FactClass":
        return cls(
            fact_class=str(d["fact_class"]),
            dimension=str(d["dimension"]),
            description=str(d.get("description", "")),
            level_hint=int(d.get("level_hint", 1)),
        )


@dataclass(frozen=True)
class Anchor:
    score: int
    fact_classes: tuple[str, ...]          # all required classes
    any_of: tuple[str, ...] = ()           # at least one of these
    min_claims: int = 1
    requires_rebuttal: bool = False
    device_table_level: int = 0
    notes: str = ""

    @classmethod
    def from_dict(cls, score: int, d: Mapping[str, Any]) -> "Anchor":
        return cls(
            score=int(score),
            fact_classes=tuple(d.get("fact_classes", ())),
            any_of=tuple(d.get("any_of", ())),
            min_claims=int(d.get("min_claims", 1)),
            requires_rebuttal=bool(d.get("requires_rebuttal", False)),
            device_table_level=int(d.get("device_table_level", 0)),
            notes=str(d.get("notes", "")),
        )


@dataclass(frozen=True)
class Rubric:
    version: str
    weights: Mapping[str, Mapping[str, int]]
    dimensions: Mapping[str, Mapping[str, Any]]
    judgment_keys: Mapping[str, JudgmentKey]
    fact_classes: Mapping[str, FactClass]
    anchors: Mapping[str, Mapping[int, Anchor]]
    evidence_rule: str = ""
    device_table_rule: str = ""

    def weight(self, track: str, dimension: str) -> int:
        try:
            return int(self.weights[track][dimension])
        except KeyError as exc:  # pragma: no cover - validated at load
            raise ConfigError(f"missing weight {track}/{dimension}") from exc

    def anchor(self, dimension: str, score: int) -> Anchor | None:
        return self.anchors.get(dimension, {}).get(score)

    def keys_for_dimension(self, dimension: str) -> list[JudgmentKey]:
        return [k for k in self.judgment_keys.values() if k.dimension == dimension]

    def fact_class(self, name: str) -> FactClass | None:
        return self.fact_classes.get(name)

    def dimension_table(self) -> dict[str, dict]:
        return {d: dict(self.dimensions[d]) for d in REQUIRED_DIMENSION_IDS}


@dataclass(frozen=True)
class Thresholds:
    version: str
    raw: Mapping[str, Any]

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def priority_min(self) -> float:
        return float(self.get("tiers.priority_min", 70))

    @property
    def verify_min(self) -> float:
        return float(self.get("tiers.verify_min", 40))

    @property
    def default_window_months(self) -> int:
        return int(self.get("time_windows.default_months", 36))

    @property
    def project_window_months(self) -> int:
        return int(self.get("time_windows.project_months", 60))

    @property
    def confidence_window_months(self) -> int:
        return int(self.get("time_windows.confidence_months", 36))

    @property
    def high_min_sources(self) -> int:
        return int(self.get("confidence.high_min_independent_sources", 2))

    @property
    def medium_min_sources(self) -> int:
        return int(self.get("confidence.medium_min_independent_sources", 1))

    @property
    def large_batch_threshold(self) -> int:
        return int(self.get("batch.large_batch_threshold", 100))

    @property
    def first_check(self) -> int:
        return int(self.get("batch.first_check", 20))

    @property
    def low_publicity_quota(self) -> int:
        return int(self.get("batch.low_publicity_quota", 4))

    @property
    def budgets(self) -> Mapping[str, Any]:
        return dict(self.get("budgets", {}) or {})

    @property
    def stop_conditions(self) -> Mapping[str, Any]:
        return dict(self.get("stop_conditions", {}) or {})

    @property
    def ordering(self) -> tuple[str, ...]:
        return tuple(self.get("ordering", ()))


@dataclass(frozen=True)
class Policy:
    version: str
    raw: Mapping[str, Any]

    def get(self, path: str, default: Any = None) -> Any:
        node: Any = self.raw
        for part in path.split("."):
            if not isinstance(node, Mapping) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def permissions(self) -> Mapping[str, bool]:
        return dict(self.get("permissions", {}) or {})

    def permitted(self, name: str) -> bool:
        return bool(self.permissions.get(name, False))

    @property
    def tool_allowlist(self) -> tuple[str, ...]:
        return tuple(self.get("tool_allowlist", ()))

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return tuple(self.get("allowed_domains", ()))

    def domain_allowed(self, url: str) -> bool:
        host = util.domain_of(url)
        if not host:
            return False
        if any(host == d or host.endswith("." + d) for d in (self.get("denied_domains", ()) or ())):
            return False
        allow = self.allowed_domains
        if not allow:
            return True
        return any(host == d or host.endswith("." + d) for d in allow)

    @property
    def pii(self) -> Mapping[str, Any]:
        return dict(self.get("pii", {}) or {})

    @property
    def retention_days(self) -> Mapping[str, int]:
        return dict(self.get("retention_days", {}) or {})

    @property
    def outreach_allowed(self) -> bool:
        return self.permitted("outreach")


@dataclass(frozen=True)
class PlaybookStage:
    stage_id: str
    name: str
    entry_conditions: tuple[str, ...] = ()
    outputs: tuple[str, ...] = ()
    allowed_cards: tuple[str, ...] = ()
    exit_conditions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Playbook:
    track: str
    version: str
    stages: tuple[PlaybookStage, ...]
    first_round: tuple[str, ...] = ()
    targeted_rounds: tuple[str, ...] = ()
    handoff_fields: tuple[str, ...] = ()
    hard_gates: tuple[str, ...] = ()
    exclusion_rules: tuple[str, ...] = ()
    stop_conditions: tuple[str, ...] = ()

    def stage(self, stage_id: str) -> PlaybookStage | None:
        for stage in self.stages:
            if stage.stage_id == stage_id:
                return stage
        return None


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    name: str
    material_direction: str
    first_pass_checks: tuple[str, ...]
    phase1_config: str
    change_criteria: tuple[str, ...]
    cards: tuple[str, ...]

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "Scenario":
        return cls(
            scenario_id=str(d["scenario_id"]),
            name=str(d.get("name", "")),
            material_direction=str(d.get("material_direction", "")),
            first_pass_checks=tuple(d.get("first_pass_checks", ())),
            phase1_config=str(d.get("phase1_config", "")),
            change_criteria=tuple(d.get("change_criteria", ())),
            cards=tuple(d.get("cards", ())),
        )


@dataclass(frozen=True)
class DeviceRow:
    row_no: int
    product_line: str
    model: str
    product_name: str
    sample_forms: tuple[str, ...] = ()
    carriers: tuple[str, ...] = ()
    interfaces: tuple[str, ...] = ()
    software: tuple[str, ...] = ()
    deployment: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    page: str = ""
    source_ref: str = ""
    verified_links: tuple[str, ...] = ()
    interface_verified: bool = False
    notes: str = ""

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> "DeviceRow":
        return cls(
            row_no=int(d["row_no"]),
            product_line=str(d.get("product_line", "")),
            model=str(d["model"]),
            product_name=str(d.get("product_name", "")),
            sample_forms=tuple(d.get("sample_forms", ())),
            carriers=tuple(d.get("carriers", ())),
            interfaces=tuple(d.get("interfaces", ())),
            software=tuple(d.get("software", ())),
            deployment=tuple(d.get("deployment", ())),
            limitations=tuple(d.get("limitations", ())),
            capabilities=tuple(d.get("capabilities", ())),
            page=str(d.get("page", "")),
            source_ref=str(d.get("source_ref", "")),
            verified_links=tuple(d.get("verified_links", ())),
            interface_verified=bool(d.get("interface_verified", False)),
            notes=str(d.get("notes", "")),
        )


@dataclass(frozen=True)
class DeviceTable:
    version: str
    vendor: str
    source_document: str
    published_date: str
    rows: tuple[DeviceRow, ...]
    documented_only: bool = True
    notes: str = ""

    @property
    def by_model(self) -> dict[str, DeviceRow]:
        return {r.model: r for r in self.rows}

    def find(self, model: str) -> DeviceRow | None:
        target = util.norm_for_match(model)
        for row in self.rows:
            if util.norm_for_match(row.model) == target:
                return row
        # allow substring matches (SEM5000 matches SEM5000X family text)
        for row in self.rows:
            if target and (target in util.norm_for_match(row.model) or util.norm_for_match(row.model) in target):
                return row
        return None


@dataclass
class Config:
    root: Path
    manifest: Mapping[str, Any]
    cards: Mapping[str, Card]
    sources: Mapping[str, Source]
    rubric: Rubric
    thresholds: Thresholds
    policy: Policy
    playbooks: Mapping[str, Playbook]
    scenarios: Mapping[str, Scenario]
    report_map: Mapping[str, Any]
    device_table: DeviceTable | None
    digest: str
    versions: Mapping[str, str]
    raw: Mapping[str, Any] = field(default_factory=dict)

    # -- accessors -------------------------------------------------------- #
    def card(self, card_id: str) -> Card:
        try:
            return self.cards[card_id]
        except KeyError as exc:
            raise ConfigError(f"unknown card: {card_id}") from exc

    def source(self, source_id: str) -> Source:
        try:
            return self.sources[source_id]
        except KeyError as exc:
            raise ConfigError(f"unknown source: {source_id}") from exc

    def cards_for(self, track: str, stage: str | None = None) -> list[Card]:
        out = []
        for card in self.cards.values():
            if card.track not in (track, "both"):
                continue
            if stage and stage not in card.stages:
                continue
            out.append(card)
        return sorted(out, key=lambda c: (c.priority, c.card_id))

    def judgment_key(self, key: str) -> JudgmentKey:
        try:
            return self.rubric.judgment_keys[key]
        except KeyError as exc:
            raise ConfigError(f"unknown judgment key: {key}") from exc

    def enabled_sources(self) -> list[Source]:
        return [s for s in self.sources.values() if s.enabled_by_default]

    def tool_capability_snapshot(self) -> dict[str, Any]:
        """Frozen per batch: what the host could actually call (design §1.2)."""
        snapshot: dict[str, Any] = {}
        for source in self.sources.values():
            snapshot[source.source_id] = {
                "name": source.name,
                "connector": source.connector,
                "access": source.access,
                "access_level": source.access_level,
                "enabled_by_default": source.enabled_by_default,
                "supports": to_jsonable(dict(source.supports)),
                "doc_types": list(source.doc_types),
            }
        return snapshot

    def device_row(self, model: str) -> DeviceRow | None:
        return self.device_table.find(model) if self.device_table else None


# --------------------------------------------------------------------------- #
# loading
# --------------------------------------------------------------------------- #
def _read_json(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"config file missing: {path}")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {path}: {exc}") from exc


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


def load_config(config_dir: str | Path, *, device_table_path: str | Path | None = None,
                require_device_table: bool = False) -> Config:
    root = Path(config_dir).resolve()
    manifest = _read_json(root / "manifest.json")
    _require("files" in manifest, "manifest.json must contain 'files'")
    files: Mapping[str, Any] = manifest["files"]
    versions: dict[str, str] = dict(manifest.get("versions", {}))
    raw: dict[str, Any] = {}

    def read_path(key: str) -> Any:
        rel = files.get(key)
        if isinstance(rel, Mapping):
            return {name: _read_json(root / path) for name, path in rel.items()}
        if not rel:
            raise ConfigError(f"manifest.files.{key} missing")
        return _read_json(root / rel)

    cards_raw = read_path("cards")
    sources_raw = read_path("sources")
    rubric_raw = read_path("rubric")
    thresholds_raw = read_path("thresholds")
    policy_raw = read_path("policy")
    playbooks_raw = read_path("playbooks")
    scenarios_raw = read_path("scenarios")
    report_map_raw = read_path("report_map")
    raw.update({"cards": cards_raw, "sources": sources_raw, "rubric": rubric_raw,
                "thresholds": thresholds_raw, "policy": policy_raw,
                "playbooks": playbooks_raw, "scenarios": scenarios_raw,
                "report_map": report_map_raw})

    cards = {c["card_id"]: Card.from_dict(c) for c in cards_raw.get("cards", [])}
    sources = {s["source_id"]: Source.from_dict(s) for s in sources_raw.get("sources", [])}

    rubric = _load_rubric(rubric_raw)
    thresholds = Thresholds(version=str(thresholds_raw.get("version", "0")), raw=thresholds_raw)
    policy = Policy(version=str(policy_raw.get("version", "0")), raw=policy_raw)
    playbooks = {
        track: Playbook(
            track=track,
            version=str(pb.get("version", "0")),
            stages=tuple(
                PlaybookStage(
                    stage_id=str(st.get("stage_id", st.get("name", ""))),
                    name=str(st.get("name", "")),
                    entry_conditions=tuple(st.get("entry_conditions", ())),
                    outputs=tuple(st.get("outputs", ())),
                    allowed_cards=tuple(st.get("allowed_cards", ())),
                    exit_conditions=tuple(st.get("exit_conditions", ())),
                )
                for st in pb.get("stages", ())
            ),
            first_round=tuple(pb.get("first_round", ())),
            targeted_rounds=tuple(pb.get("targeted_rounds", ())),
            handoff_fields=tuple(pb.get("handoff_fields", ())),
            hard_gates=tuple(pb.get("hard_gates", ())),
            exclusion_rules=tuple(pb.get("exclusion_rules", ())),
            stop_conditions=tuple(pb.get("stop_conditions", ())),
        )
        for track, pb in playbooks_raw.items()
    }
    scenarios = {s["scenario_id"]: Scenario.from_dict(s) for s in scenarios_raw.get("scenarios", [])}
    device_table = None
    if device_table_path:
        device_table = load_device_table(device_table_path)
    elif files.get("device_table"):
        candidate = root / files["device_table"]
        if candidate.exists():
            device_table = load_device_table(candidate)
    if require_device_table:
        _require(device_table is not None, "a company device table is required for this batch")

    config = Config(
        root=root,
        manifest=manifest,
        cards=cards,
        sources=sources,
        rubric=rubric,
        thresholds=thresholds,
        policy=policy,
        playbooks=playbooks,
        scenarios=scenarios,
        report_map=report_map_raw,
        device_table=device_table,
        digest="",
        versions=versions,
        raw=raw,
    )
    _validate_cross_references(config)
    config.digest = util.digest_obj({
        "versions": versions,
        "manifest": manifest,
        "raw": raw,
        "device_table_version": device_table.version if device_table else None,
        "device_table_digest": util.digest_obj(to_jsonable(device_table)) if device_table else None,
    })
    return config


def _load_rubric(raw: Mapping[str, Any]) -> Rubric:
    judgment_keys = {k["key"]: JudgmentKey.from_dict(k) for k in raw.get("judgment_keys", [])}
    fact_classes = {f["fact_class"]: FactClass.from_dict(f) for f in raw.get("fact_classes", [])}
    anchors: dict[str, dict[int, Anchor]] = {}
    for dim, table in raw.get("anchors", {}).items():
        anchors[dim] = {int(score): Anchor.from_dict(int(score), spec) for score, spec in table.items()}
    return Rubric(
        version=str(raw.get("version", "0")),
        weights={track: dict(w) for track, w in raw.get("weights", {}).items()},
        dimensions=dict(raw.get("dimensions", {})),
        judgment_keys=judgment_keys,
        fact_classes=fact_classes,
        anchors=anchors,
        evidence_rule=str(raw.get("evidence_rule", "")),
        device_table_rule=str(raw.get("device_table_rule", "")),
    )


def load_device_table(path: str | Path) -> DeviceTable:
    raw = _read_json(Path(path))
    rows = tuple(DeviceRow.from_dict(r) for r in raw.get("rows", []))
    _require(bool(rows), f"device table has no rows: {path}")
    row_nos = [r.row_no for r in rows]
    _require(len(row_nos) == len(set(row_nos)), f"duplicate row_no in device table: {path}")
    return DeviceTable(
        version=str(raw.get("version", "")),
        vendor=str(raw.get("vendor", "")),
        source_document=str(raw.get("source_document", "")),
        published_date=str(raw.get("published_date", "")),
        rows=rows,
        documented_only=bool(raw.get("documented_only", True)),
        notes=str(raw.get("notes", "")),
    )


def _validate_cross_references(config: Config) -> None:
    # cards / sources
    _require(config.cards, "no cards loaded")
    _require(config.sources, "no sources loaded")
    missing_cards = [c for c in REQUIRED_CARD_IDS if c not in config.cards]
    _require(not missing_cards, f"cards missing from Q01..Q26: {missing_cards}")
    missing_sources = [s for s in REQUIRED_SOURCE_IDS if s not in config.sources]
    _require(not missing_sources, f"required baseline sources missing: {missing_sources}")
    for card in config.cards.values():
        for source_id in card.source_ids:
            _require(source_id in config.sources, f"{card.card_id} references unknown source {source_id}")
        for source_id, template in card.source_queries.items():
            _require(source_id in card.source_ids and isinstance(template, str) and bool(template.strip()),
                     f"{card.card_id} requires a declared source and nonempty query for {source_id}")
        if card.track not in ("academic", "industry", "both"):
            raise ConfigError(f"{card.card_id}: invalid track {card.track!r}")
        for key in card.judgment_keys:
            _require(key in config.rubric.judgment_keys,
                     f"{card.card_id} references unknown judgment key {key}")
    # rubric
    for track in (t.value for t in Track):
        weights = config.rubric.weights.get(track)
        _require(weights is not None, f"rubric weights missing for track {track}")
        missing_dims = [d for d in REQUIRED_DIMENSION_IDS if d not in weights]
        _require(not missing_dims, f"{track} weights missing dimensions: {missing_dims}")
        total = sum(int(weights[d]) for d in REQUIRED_DIMENSION_IDS)
        _require(total == 100, f"{track} weights must sum to 100, got {total}")
        for dim in REQUIRED_DIMENSION_IDS:
            table = config.rubric.anchors.get(dim)
            _require(table is not None, f"rubric anchors missing dimension {dim}")
            missing_scores = [s for s in range(6) if s not in table]
            _require(not missing_scores, f"{dim} anchors missing scores {missing_scores}")
            for anchor in table.values():
                for fc in list(anchor.fact_classes) + list(anchor.any_of):
                    _require(fc in config.rubric.fact_classes, f"{dim}@{anchor.score} references unknown fact_class {fc}")
    for key in config.rubric.judgment_keys.values():
        _require(key.dimension in REQUIRED_DIMENSION_IDS, f"{key.key}: unknown dimension {key.dimension}")
        _require(key.fact_class in config.rubric.fact_classes, f"{key.key}: unknown fact_class {key.fact_class}")
        fc = config.rubric.fact_classes[key.fact_class]
        _require(fc.dimension == key.dimension,
                 f"{key.key}: fact_class {key.fact_class} belongs to {fc.dimension}, not {key.dimension}")
    for fc in config.rubric.fact_classes.values():
        _require(fc.dimension in REQUIRED_DIMENSION_IDS, f"{fc.fact_class}: unknown dimension {fc.dimension}")
    # playbooks
    for track in (t.value for t in Track):
        pb = config.playbooks.get(track)
        _require(pb is not None, f"playbook missing for track {track}")
        for card_id in list(pb.first_round) + list(pb.targeted_rounds):
            _require(card_id in config.cards, f"{track} playbook references unknown card {card_id}")
        for stage in pb.stages:
            for card_id in stage.allowed_cards:
                _require(card_id in config.cards, f"{track} stage {stage.stage_id} references unknown card {card_id}")
    # scenarios
    for scenario in config.scenarios.values():
        for card_id in scenario.cards:
            _require(card_id in config.cards, f"{scenario.scenario_id} references unknown card {card_id}")
    # thresholds / policy
    for track in (t.value for t in Track):
        pass
    _require(config.thresholds.priority_min > config.thresholds.verify_min,
             "tiers.priority_min must exceed tiers.verify_min")
    _require(config.policy.tool_allowlist, "policy.tool_allowlist must not be empty")
    # device table sanity: every row must carry a documented source reference
    if config.device_table:
        for row in config.device_table.rows:
            _require(bool(row.source_ref or row.page), f"device row {row.model} missing source reference")


def config_version_summary(config: Config) -> dict[str, str]:
    summary = dict(config.versions)
    summary.setdefault("rubric", config.rubric.version)
    summary.setdefault("thresholds", config.thresholds.version)
    summary.setdefault("policy", config.policy.version)
    summary.setdefault("config_digest", config.digest)
    if config.device_table:
        summary["device_table"] = config.device_table.version
    return summary


def default_config_dir() -> Path:
    env = os.environ.get("MCA_CONFIG_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent / "config"
