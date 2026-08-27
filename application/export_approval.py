"""Export approval configuration.

Export approval is a plain deterministic check, not an LLM decision (AGENTS.md section 9).
The repository has no authentication layer, so a per-user approval workflow cannot be
implemented honestly here. The minimal safe policy is a pre-shared approval secret that an
operator configures per deployment: without it, every export that policy marks as
``REQUIRED`` is denied. ``docs/security.md`` states the limitation explicitly.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Mapping
from dataclasses import dataclass

EXPORT_APPROVAL_ENV_VAR = "BID_AGENT_EXPORT_APPROVAL_TOKEN"
EXPORT_APPROVAL_HEADER = "x-export-approval"

# Short secrets are guessable, and a guessable approval secret is worse than none because
# it looks like a control while behaving like an open door.
EXPORT_APPROVAL_MIN_TOKEN_LENGTH = 16


class ExportApprovalConfigError(RuntimeError):
    """Raised when the configured approval secret cannot be trusted."""


@dataclass(frozen=True, slots=True)
class ExportApprovalConfig:
    """Deployment level approval secret.

    ``token=None`` means no approval can ever be granted. That is deliberate: a PRIVATE
    project requires approval, so an unconfigured deployment fails closed instead of
    exporting internal data.
    """

    token: str | None = None

    def __post_init__(self) -> None:
        if self.token is None:
            return
        if self.token != self.token.strip():
            raise ExportApprovalConfigError(
                f"{EXPORT_APPROVAL_ENV_VAR} must not have leading or trailing whitespace"
            )
        if len(self.token) < EXPORT_APPROVAL_MIN_TOKEN_LENGTH:
            raise ExportApprovalConfigError(
                f"{EXPORT_APPROVAL_ENV_VAR} must be at least "
                f"{EXPORT_APPROVAL_MIN_TOKEN_LENGTH} characters"
            )
        if not self.token.isprintable():
            raise ExportApprovalConfigError(
                f"{EXPORT_APPROVAL_ENV_VAR} must contain printable characters only"
            )

    @property
    def configured(self) -> bool:
        return self.token is not None

    def approves(self, presented: str | None) -> bool:
        """Compare a presented approval secret in constant time."""
        if self.token is None or presented is None:
            return False
        candidate = presented.strip()
        if not candidate:
            return False
        return hmac.compare_digest(candidate, self.token)


def build_export_approval_config_from_environment(
    *,
    environment: Mapping[str, str] | None = None,
) -> ExportApprovalConfig:
    env = os.environ if environment is None else environment
    raw = env.get(EXPORT_APPROVAL_ENV_VAR)
    if raw is None or not raw.strip():
        # An empty value is treated as "not configured" rather than as an error so that a
        # PUBLIC_DEMO deployment needs no extra configuration at all.
        return ExportApprovalConfig()
    return ExportApprovalConfig(token=raw)
