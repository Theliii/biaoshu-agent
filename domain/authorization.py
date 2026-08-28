"""Authentication-independent authorization vocabulary."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Permission(StrEnum):
    PROJECT_READ = "project.read"
    DOCUMENT_READ = "document.read"
    DOCUMENT_WRITE = "document.write"
    DOCUMENT_DELETE = "document.delete"
    REQUIREMENT_READ = "requirement.read"
    REQUIREMENT_WRITE = "requirement.write"
    RESPONSE_MATRIX_READ = "response_matrix.read"
    RESPONSE_MATRIX_WRITE = "response_matrix.write"
    RESPONSE_MATRIX_REVIEW = "response_matrix.review"
    PROJECT_EXPORT = "project.export"
    AUDIT_READ = "audit.read"
    PROJECT_ADMIN = "project.admin"


class ProjectRole(StrEnum):
    PROJECT_VIEWER = "PROJECT_VIEWER"
    PROJECT_EDITOR = "PROJECT_EDITOR"
    REVIEWER = "REVIEWER"
    EXPORTER = "EXPORTER"
    PROJECT_ADMIN = "PROJECT_ADMIN"


class AuthenticationMethod(StrEnum):
    ANONYMOUS = "anonymous"
    LOCAL_DEVELOPMENT = "local-development"
    BEARER_TOKEN = "bearer-token"
    OIDC_JWT = "oidc-jwt"


_READ = frozenset(
    {
        Permission.PROJECT_READ,
        Permission.DOCUMENT_READ,
        Permission.REQUIREMENT_READ,
        Permission.RESPONSE_MATRIX_READ,
    }
)
ROLE_PERMISSIONS = {
    ProjectRole.PROJECT_VIEWER: _READ,
    ProjectRole.PROJECT_EDITOR: _READ
    | {Permission.DOCUMENT_WRITE, Permission.REQUIREMENT_WRITE, Permission.RESPONSE_MATRIX_WRITE},
    ProjectRole.REVIEWER: _READ | {Permission.RESPONSE_MATRIX_REVIEW},
    ProjectRole.EXPORTER: _READ | {Permission.PROJECT_EXPORT},
    ProjectRole.PROJECT_ADMIN: frozenset(Permission),
}


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    user_id: str
    display_name: str
    is_authenticated: bool
    authentication_method: AuthenticationMethod
    roles: tuple[str, ...] = field(default=())
    is_local_development_identity: bool = False
    issuer: str | None = None
    subject: str | None = None
    email: str | None = None


ANONYMOUS_PRINCIPAL = AuthPrincipal(
    user_id="anonymous",
    display_name="Anonymous",
    is_authenticated=False,
    authentication_method=AuthenticationMethod.ANONYMOUS,
)


def permissions_for_role(role: ProjectRole) -> frozenset[Permission]:
    return ROLE_PERMISSIONS[role]
