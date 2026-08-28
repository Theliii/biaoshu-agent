"""Provider-facing contracts and safe error classification."""

from __future__ import annotations

from typing import Any

from domain import ProviderFailureClass
from domain.provider_contract import (
    ContractProvider,
    ProviderCallContext,
    ProviderContractError,
)

__all__ = [
    "ContractProvider",
    "ProviderCallContext",
    "ProviderContractError",
    "classify_provider_error",
    "redact_provider_log",
]


def classify_provider_error(exc: BaseException) -> ProviderContractError:
    if isinstance(exc, TimeoutError):
        return ProviderContractError("PROVIDER_TIMEOUT", ProviderFailureClass.TIMEOUT)
    if isinstance(exc, ProviderContractError):
        return exc
    if isinstance(exc, (ConnectionError, OSError)):
        return ProviderContractError("PROVIDER_UNAVAILABLE", ProviderFailureClass.TRANSIENT)
    return ProviderContractError("PROVIDER_FAILED", ProviderFailureClass.PERMANENT)


def redact_provider_log(fields: dict[str, Any]) -> dict[str, str | int | float | bool | None]:
    allowed = {
        "task_id",
        "project_id",
        "provider_name",
        "operation",
        "status",
        "error_code",
        "attempt",
    }
    return {key: value for key, value in fields.items() if key in allowed}
