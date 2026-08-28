"""Provider contract primitives that do not depend on application services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .context import ExecutionContext
from .task_run import ProviderFailureClass


@dataclass(frozen=True, slots=True)
class ProviderCallContext:
    execution_context: ExecutionContext
    timeout_seconds: float
    attempt: int


class ContractProvider(Protocol):
    provider_name: str
    endpoint: str

    def call(
        self,
        *,
        payload: dict[str, object],
        context: ProviderCallContext,
    ) -> dict[str, object]:
        """Return validated, structured metadata."""


class ProviderContractError(RuntimeError):
    def __init__(self, code: str, failure_class: ProviderFailureClass) -> None:
        super().__init__(code)
        self.code = code
        self.failure_class = failure_class
