"""Wire schema and local validation for ReAct action proposals."""

from __future__ import annotations

import json
from typing import Any, Literal

from ..domain import ActionName, ActionProposal

PlanningOutput = Literal["json", "structured"]
_PLANNING_ACTIONS = tuple(action.value for action in (
    ActionName.SEARCH, ActionName.READ, ActionName.REQUEST_REVIEW, ActionName.FINISH,
))
_STRING_ARRAY: dict[str, Any] = {"type": "array", "items": {"type": "string"}}
_PARAM_FIELDS = {
    "query": {"type": "string"},
    "sources": _STRING_ARRAY,
    "filters": {"type": "object"},
    "passage_ids": _STRING_ARRAY,
}
_FIELDS = {
    "action": "string",
    "target_gap": "string",
    "card_id": "string",
    "tool": "string",
    "params": "object",
    "depends_on": "array",
    "expected_evidence": "array",
    "stop_reason": "string",
    "rationale_tags": "array",
    "query_version": "integer",
    "decision_summary": "string",
}


def planning_tool(max_actions: int) -> dict[str, Any]:
    """Describe the single proposal function offered to the model."""
    fields: dict[str, Any] = {name: {"type": kind} for name, kind in _FIELDS.items()}
    fields["action"]["enum"] = list(_PLANNING_ACTIONS)
    fields["query_version"]["minimum"] = 1
    fields["params"]["properties"] = _PARAM_FIELDS
    for name in ("depends_on", "expected_evidence", "rationale_tags"):
        fields[name] = _STRING_ARRAY
    return {
        "name": "propose_actions",
        "description": "提交本轮待审批动作。宿主核准后才会执行。",
        "parameters": {
            "type": "object",
            "required": ["actions"],
            "additionalProperties": False,
            "properties": {
                "decision_summary": {"type": "string"},
                "actions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": max_actions,
                    "items": {
                        "type": "object",
                        "required": ["action"],
                        "additionalProperties": False,
                        "properties": fields,
                    },
                },
            },
        },
    }


def _matches_type(value: Any, kind: str, *, wire: bool) -> bool:
    if kind == "string":
        return isinstance(value, str)
    if kind == "object":
        return isinstance(value, dict)
    if kind == "array":
        collection = list if wire else (list, tuple)
        return isinstance(value, collection) and all(isinstance(item, str) for item in value)
    return kind == "integer" and type(value) is int and value > 0


def invalid_action_parameters(params: Any, *, wire: bool = False) -> tuple[str, ...]:
    """Identify malformed parameters before host routing or source lookups."""
    if not isinstance(params, dict):
        return ("params",)
    return tuple(
        field for field, schema in _PARAM_FIELDS.items()
        if field in params and not _matches_type(params[field], schema["type"], wire=wire)
    )


def _matches_action_fields(value: Any, *, wire: bool) -> bool:
    if not isinstance(value, dict) or not isinstance(value.get("action"), str):
        return False
    for field, item in value.items():
        kind = _FIELDS.get(field)
        if kind is None:
            return False
        # Legacy JSON accepts an omitted optional field as null and single-string lists.
        if not wire and (item is None or (kind == "array" and isinstance(item, str))):
            continue
        if not _matches_type(item, kind, wire=wire):
            return False
    if (params := value.get("params")) is not None:
        if invalid_action_parameters(params, wire=wire):
            return False
        try:
            # json.loads also accepts NaN, Infinity, and overflowing finite exponents.
            json.dumps(params, allow_nan=False)
        except (ValueError, TypeError, RecursionError):
            return False
    return True


def parse_planned_action(value: Any) -> ActionProposal | None:
    """Decode an individual model action while accepting legacy JSON shorthands."""
    if not _matches_action_fields(value, wire=False):
        return None
    fields = {key: item for key, item in value.items() if item is not None}
    try:
        return ActionProposal.from_dict(fields)
    except ValueError:
        return None


def matches_planning_schema(value: dict[str, Any], max_actions: int) -> bool:
    """Check types and bounds locally before the shared card and policy checks."""
    actions = value.get("actions")
    if (value.keys() - {"actions", "decision_summary"}
            or not isinstance(value.get("decision_summary", ""), str)
            or not isinstance(actions, list) or not 1 <= len(actions) <= max_actions):
        return False
    return all(
        _matches_action_fields(action, wire=True) and action["action"] in _PLANNING_ACTIONS
        for action in actions
    )
