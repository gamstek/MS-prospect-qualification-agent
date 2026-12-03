"""Typed errors used across the harness.

The harness distinguishes *policy* failures (a caller is not allowed to do
something), *input* failures (the batch or an entity is not usable) and
*operational* failures (a tool/source did not answer).  Only the last group is
retryable, and even then only when the connector declares the failure
retryable.
"""

from __future__ import annotations


class McaError(Exception):
    """Base class for all harness errors."""

    code = "E_MCA"

    def __init__(self, message: str, *, detail: dict | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail or {}

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "detail": self.detail}


class ConfigError(McaError):
    """A versioned configuration file is missing, malformed or inconsistent."""

    code = "E_CONFIG"


class InputError(McaError):
    """The batch input cannot be accepted (no legal roster, broken workbook...)."""

    code = "E_INPUT"


class ClarificationRequired(InputError):
    """An entity/opportunity cannot be identified without user clarification."""

    code = "E_CLARIFY"


class PolicyDenied(McaError):
    """An action is outside the batch policy (permissions, allowlist, budget)."""

    code = "E_POLICY"


class BudgetExhausted(PolicyDenied):
    """A request/card/model budget ran out; the harness must stop and report."""

    code = "E_BUDGET"


class ToolError(McaError):
    """A tool connector failed in a way that is not a legitimate observation."""

    code = "E_TOOL"


class BlockedSource(ToolError):
    """The source refused access (403/captcha/robots); record, never retry."""

    code = "E_BLOCKED"


class ReadOnlyViolation(PolicyDenied):
    """An attempt to write outside the read/verify/ledger boundaries."""

    code = "E_READONLY"


class StoreError(McaError):
    """The ledger rejected an operation (constraint, missing row, tx failure)."""

    code = "E_STORE"


class VerificationError(McaError):
    """A claim cannot be verified because required context is missing."""

    code = "E_VERIFY"


class ContractError(McaError):
    """A structured object (action proposal, tool result) violates its contract."""

    code = "E_CONTRACT"
