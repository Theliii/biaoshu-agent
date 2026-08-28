"""Domain contracts for durable asynchronous task runs."""

from __future__ import annotations

from enum import StrEnum


class TaskRunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    RETRY_WAIT = "RETRY_WAIT"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    STALE = "STALE"


class TaskType(StrEnum):
    OCR = "OCR"
    LLM = "LLM"
    EMBEDDING = "EMBEDDING"


class ProviderFailureClass(StrEnum):
    TIMEOUT = "TIMEOUT"
    TRANSIENT = "TRANSIENT"
    PERMANENT = "PERMANENT"
    POLICY_DENIED = "POLICY_DENIED"
    CANCELLED = "CANCELLED"
