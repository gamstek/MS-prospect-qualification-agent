"""Company device-table mapping and integration-level gates.

The rubric's device rule is deliberately two-sided:

* without a company device table the integration dimension can only reach 3,
  and only from customer-side sample/carrier/interface evidence;
* 4 requires a device-table version + row + both interfaces + documented basis;
* 5 additionally requires a joint-validation record.

Standard protocol names, demo videos and brand names never substitute for the
documented row.  Everything the product manual does not state stays "待核"
(``limitations``/``missing``) instead of being inferred.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

from ..config import Config, DeviceRow, DeviceTable
from ..domain import RC

_DEFAULT_NO_TABLE_MAX = 3
_DEFAULT_LEVEL4 = ("device_table_version", "row_no", "both_interfaces", "documented_basis")
_DEFAULT_LEVEL5 = ("joint_validation_record",)
_INTEGRATION_BOTH_SIDES_FACT = "integration.both_sides_docs"
_INTEGRATION_JOINT_FACT = "integration.joint_validation"


# --------------------------------------------------------------------------- #
# records
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DeviceMapping:
    """One documented mapping record: 版本/行号/样品/载具/接口/部署/最弱环节."""

    model: str = ""
    device_version: str = ""
    row_no: int | None = None
    product_line: str = ""
    product_name: str = ""
    sample_forms: tuple[str, ...] = ()
    carriers: tuple[str, ...] = ()
    interfaces: tuple[str, ...] = ()
    software: tuple[str, ...] = ()
    deployment: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    page: str = ""
    source_ref: str = ""
    documented: bool = False
    interface_verified: bool = False
    weakest_link: str = ""
    weakest_level: int = 0
    missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    @property
    def version_matches(self) -> bool:
        return bool(self.device_version) and {"device_table", "device_table_version"}.isdisjoint(self.missing)

    def to_dict(self) -> dict:
        return {
            "model": self.model,
            "device_version": self.device_version,
            "row_no": self.row_no,
            "product_line": self.product_line,
            "product_name": self.product_name,
            "sample_forms": list(self.sample_forms),
            "carriers": list(self.carriers),
            "interfaces": list(self.interfaces),
            "software": list(self.software),
            "deployment": list(self.deployment),
            "limitations": list(self.limitations),
            "capabilities": list(self.capabilities),
            "page": self.page,
            "source_ref": self.source_ref,
            "documented": self.documented,
            "interface_verified": self.interface_verified,
            "weakest_link": self.weakest_link,
            "weakest_level": self.weakest_level,
            "missing": list(self.missing),
            "notes": list(self.notes),
        }


@dataclass(frozen=True)
class GateResult:
    ok: bool
    level: int
    reason_code: str = ""
    missing: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "level": self.level,
            "reason_code": self.reason_code,
            "missing": list(self.missing),
            "notes": list(self.notes),
        }


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _value(value: Any) -> Any:
    return getattr(value, "value", value)


def no_table_max_level(config: Config | None) -> int:
    if config is None:
        return _DEFAULT_NO_TABLE_MAX
    try:
        return int(config.thresholds.get("device_table.no_table_integration_max", _DEFAULT_NO_TABLE_MAX))
    except (TypeError, ValueError):
        return _DEFAULT_NO_TABLE_MAX


def _level4_requirements(config: Config | None) -> tuple[str, ...]:
    raw = config.thresholds.get("device_table.level4_requires", _DEFAULT_LEVEL4) if config else _DEFAULT_LEVEL4
    return tuple(str(x) for x in (raw or _DEFAULT_LEVEL4))


def _level5_requirements(config: Config | None) -> tuple[str, ...]:
    raw = config.thresholds.get("device_table.level5_requires", _DEFAULT_LEVEL5) if config else _DEFAULT_LEVEL5
    return tuple(str(x) for x in (raw or _DEFAULT_LEVEL5))


def _device_table(config: Config | None, device_table: DeviceTable | None = None) -> DeviceTable | None:
    if device_table is not None:
        return device_table
    return config.device_table if config is not None else None


def _looks_like_row_no(value: Any) -> bool:
    text = str(value or "").strip()
    return text.isdigit()


def resolve_row(
    config: Config | None,
    model_or_row: Any = None,
    *,
    row_no: Any = None,
    device_table: DeviceTable | None = None,
) -> DeviceRow | None:
    """Resolve a documented device row by row number or model name/substring."""
    table = _device_table(config, device_table)
    if table is None:
        return None
    target_no: int | None = None
    for raw in (row_no, model_or_row):
        if raw is not None and _looks_like_row_no(raw):
            target_no = int(str(raw).strip())
            break
    if target_no is not None:
        for row in table.rows:
            if row.row_no == target_no:
                return row
        return None
    model = str(model_or_row or "").strip()
    if not model:
        return None
    return table.find(model)


def _row_has_interfaces(row: DeviceRow | None) -> bool:
    if row is None:
        return False
    return bool(row.interface_verified or row.interfaces)


def _row_has_documented_basis(row: DeviceRow | None) -> bool:
    if row is None:
        return False
    return bool(row.page or row.source_ref) and bool(row.capabilities)


def _row_has_joint_validation(row: DeviceRow | None) -> bool:
    return bool(row is not None and row.verified_links)


# --------------------------------------------------------------------------- #
# mapping record
# --------------------------------------------------------------------------- #
def device_mapping(
    model: str,
    config: Config,
    *,
    device_version: str | None = None,
    row_no: Any = None,
    device_table: DeviceTable | None = None,
    joint_validation: bool = False,
) -> DeviceMapping:
    """Build the documented mapping record for one model, marking 待核 gaps."""
    table = _device_table(config, device_table)
    version = str(device_version if device_version is not None else (table.version if table else "") or "")
    if table is None:
        return DeviceMapping(
            model=model, device_version=version, weakest_link="device_table",
            missing=("device_table",), notes=("本批无公司设备表，只能凭客户侧证据评至 3 分",),
        )
    if version != table.version:
        return DeviceMapping(
            model=model, device_version=version, weakest_link="device_table_version",
            missing=("device_table_version",), notes=("设备表已换版，重新核验该映射",),
        )
    row = resolve_row(config, model, row_no=row_no, device_table=table)
    notes: list[str] = []
    missing: list[str] = []
    if row is None:
        missing.append("row_no")
        notes.append("设备表无对应行，型号级映射不成立")
        return DeviceMapping(
            model=str(model or ""),
            device_version=version,
            row_no=None,
            documented=False,
            weakest_link="row_no",
            weakest_level=0,
            missing=tuple(missing),
            notes=tuple(notes),
        )
    if not _row_has_interfaces(row):
        missing.append("both_interfaces")
        notes.append("接口/授权文档未披露，待核；不得按标准名补推")
    if not _row_has_documented_basis(row):
        missing.append("documented_basis")
    has_joint_validation = joint_validation or _row_has_joint_validation(row)
    if not has_joint_validation:
        missing.append("joint_validation_record")
    if not row.sample_forms:
        notes.append("样品形态未在文档披露，待核")
    if not row.carriers:
        notes.append("载具未在文档披露，待核")
    if not row.deployment:
        notes.append("数据部署未在文档披露，待核")

    level4_ok = _row_has_interfaces(row) and _row_has_documented_basis(row)
    weakest_link = ""
    weakest_level = 3
    if level4_ok:
        if has_joint_validation:
            weakest_level = 5
        else:
            weakest_level = 4
            weakest_link = "joint_validation_record"
    else:
        weakest_link = "both_interfaces" if not _row_has_interfaces(row) else "documented_basis"
    return DeviceMapping(
        model=row.model or str(model or ""),
        device_version=version,
        row_no=row.row_no,
        product_line=row.product_line,
        product_name=row.product_name,
        sample_forms=row.sample_forms,
        carriers=row.carriers,
        interfaces=row.interfaces,
        software=row.software,
        deployment=row.deployment,
        limitations=row.limitations,
        capabilities=row.capabilities,
        page=row.page,
        source_ref=row.source_ref,
        documented=_row_has_documented_basis(row),
        interface_verified=row.interface_verified,
        weakest_link=weakest_link,
        weakest_level=weakest_level,
        missing=tuple(missing),
        notes=tuple(notes),
    )


def mapping_from_claim(claim: Any, config: Config, *, device_table: DeviceTable | None = None) -> DeviceMapping | None:
    """Mapping record for an integration claim (uses its device_row/version)."""
    model = str(_attr(claim, "device_row", "") or "")
    version = str(_attr(claim, "device_version", "") or "")
    if not model and not version:
        return None
    joint_validation = (
        _value(_attr(claim, "status")) == "accepted"
        and _attr(claim, "fact_class") == _INTEGRATION_JOINT_FACT
        and _attr(claim, "validated_anchor") == 5
    )
    return device_mapping(
        model, config, device_version=version, device_table=device_table,
        joint_validation=joint_validation,
    )


def weakest_required(
    requirements: Mapping[str, int] | Iterable[tuple[str, int]],
    *,
    default_level: int = 3,
) -> tuple[str, int]:
    """The weakest required module decides the overall integration maturity."""
    items = list(requirements.items()) if isinstance(requirements, Mapping) else list(requirements)
    if not items:
        return ("", default_level)
    name, level = items[0]
    weakest_name, weakest_level = str(name), int(level)
    for item_name, item_level in items[1:]:
        if int(item_level) < weakest_level:
            weakest_name, weakest_level = str(item_name), int(item_level)
    return weakest_name, weakest_level


# --------------------------------------------------------------------------- #
# gates
# --------------------------------------------------------------------------- #
def check_level(
    level: int,
    config: Config,
    *,
    device_version: str | None = None,
    row_no: Any = None,
    model: Any = None,
    joint_validation: bool = False,
    documented_only: bool | None = None,
    device_table: DeviceTable | None = None,
    strict: bool = True,
) -> GateResult:
    """Check whether the documented material can support integration ``level``.

    Strict mode enforces interface and documentary basis for the same row.
    Level 5 also requires a joint-validation record. Structural checks can
    use ``strict=False`` when they only need to resolve the device-table row.
    """
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 0
    cap = no_table_max_level(config)
    if level <= cap:
        return GateResult(True, level)
    table = _device_table(config, device_table)
    if table is None:
        return GateResult(False, level, RC.R_DEVICE_TABLE_REQUIRED, ("device_table",))
    if documented_only is None:
        documented_only = bool(getattr(table, "documented_only", True))
    version = str(device_version or "")
    if not version or version != table.version:
        return GateResult(False, level, RC.R_DEVICE_TABLE_REQUIRED, ("device_table_version",))
    row = resolve_row(config, model, row_no=row_no, device_table=table)
    if row is None:
        return GateResult(False, level, RC.R_DEVICE_ROW_MISSING, ("row_no",))
    if level >= 5:
        joint = bool(joint_validation or _row_has_joint_validation(row))
        if not joint:
            return GateResult(False, level, RC.R_JOINT_VALIDATION_REQUIRED, ("joint_validation_record",))
    if strict:
        missing: list[str] = []
        availability = {
            "device_table_version": True,
            "row_no": True,
            "both_interfaces": _row_has_interfaces(row),
            "documented_basis": _row_has_documented_basis(row),
        }
        if documented_only is False:
            availability["documented_basis"] = True
        for name in _level4_requirements(config):
            if not availability.get(name, True):
                missing.append(name)
        if missing:
            return GateResult(False, level, RC.R_DEVICE_TABLE_REQUIRED, tuple(missing))
        if level >= 5:
            for name in _level5_requirements(config):
                if name == "joint_validation_record" and not bool(
                    joint_validation or _row_has_joint_validation(row)
                ):
                    missing.append(name)
            if missing:
                return GateResult(False, level, RC.R_JOINT_VALIDATION_REQUIRED, tuple(missing))
    return GateResult(True, level)


def integration_level(
    config: Config,
    *,
    device_version: str | None = None,
    row_no: Any = None,
    model: Any = None,
    joint_validation: bool = False,
    strict: bool = True,
) -> int:
    """Highest integration level documented for this model (3/4/5)."""
    best = no_table_max_level(config)
    for candidate in (3, 4, 5):
        if candidate > best and check_level(
            candidate,
            config,
            device_version=device_version,
            row_no=row_no,
            model=model,
            joint_validation=joint_validation,
            strict=strict,
        ).ok:
            best = candidate
    return best


def gate_for_claims(
    level: int,
    claims: Sequence[Any] | Iterable[Any],
    config: Config,
    *,
    device_table: DeviceTable | None = None,
    strict: bool = False,
) -> GateResult:
    """Check the device-table gate from the claims that would justify an anchor."""
    try:
        level = int(level)
    except (TypeError, ValueError):
        level = 0
    cap = no_table_max_level(config)
    if level <= cap:
        return GateResult(True, level)
    table = _device_table(config, device_table)
    if table is None:
        return GateResult(False, level, RC.R_DEVICE_TABLE_REQUIRED, ("device_table",))
    required_fact_class = _INTEGRATION_JOINT_FACT if level >= 5 else _INTEGRATION_BOTH_SIDES_FACT
    matching = [claim for claim in claims or () if _attr(claim, "fact_class") == required_fact_class]
    if level >= 5 and not matching:
        return GateResult(False, level, RC.R_JOINT_VALIDATION_REQUIRED, ("joint_validation_record",))
    versioned = [claim for claim in matching if _attr(claim, "device_version") == table.version]
    if not versioned:
        return GateResult(False, level, RC.R_DEVICE_TABLE_REQUIRED, ("device_table_version",))
    checks = [
        check_level(
            level, config, device_version=table.version, model=_attr(claim, "device_row"),
            joint_validation=level >= 5, device_table=table, strict=strict,
        )
        for claim in versioned
    ]
    return next((check for check in checks if check.ok), checks[0])


__all__ = [
    "DeviceMapping",
    "GateResult",
    "check_level",
    "device_mapping",
    "gate_for_claims",
    "integration_level",
    "mapping_from_claim",
    "no_table_max_level",
    "resolve_row",
    "weakest_required",
]
