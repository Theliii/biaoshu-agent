"""Authentication-independent authorization vocabulary."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Permission(StrEnum):
    PROJECT_READ = "project:read"
    PROJECT_MANAGE_MEMBERS = "project:manage_members"
    PROJECT_DELETE = "project:delete"
    DOCUMENT_UPLOAD = "document:upload"
    DOCUMENT_DELETE = "document:delete"
    ANALYSIS_RUN = "analysis:run"
    RESPONSE_MATRIX_EDIT = "response_matrix:edit"
    RESPONSE_MATRIX_REVIEW = "response_matrix:review"
    EXPORT_CREATE = "export:create"
    EXPORT_DOWNLOAD = "export:download"
    AUDIT_READ = "audit:read"


class ProjectRole(StrEnum):
    OWNER = "OWNER"
    ADMIN = "ADMIN"
    ANALYST = "ANALYST"
    REVIEWER = "REVIEWER"
    VIEWER = "VIEWER"


class AuthenticationMethod(StrEnum):
    ANONYMOUS = "anonymous"
    LOCAL_DEVELOPMENT = "local-development"
    BEARER_TOKEN = "bearer-token"
    OIDC_JWT = "oidc-jwt"


@dataclass(frozen=True, slots=True)
class AuthIdentity:
    user_id: str
    display_name: str
    email: str | None
    tenant_id: str
    roles: tuple[str, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class CurrentUser:
    user_id: str
    display_name: str
    is_authenticated: bool
    authentication_method: AuthenticationMethod
    email: str | None = None
    tenant_id: str = "default"
    roles: tuple[str, ...] = field(default=())
    auth_mode: str = "anonymous"
    is_local_development_identity: bool = False
    issuer: str | None = None
    subject: str | None = None

    @property
    def identity(self) -> AuthIdentity:
        return AuthIdentity(
            user_id=self.user_id,
            display_name=self.display_name,
            email=self.email,
            tenant_id=self.tenant_id,
            roles=self.roles,
        )


AuthPrincipal = CurrentUser


_PROJECT_READ = frozenset(
    {
        Permission.PROJECT_READ,
        Permission.EXPORT_DOWNLOAD,
    }
)

_ANALYSIS_AUTHOR = _PROJECT_READ | {
    Permission.DOCUMENT_UPLOAD,
    Permission.DOCUMENT_DELETE,
    Permission.ANALYSIS_RUN,
    Permission.RESPONSE_MATRIX_EDIT,
    Permission.EXPORT_CREATE,
}

_PROJECT_ADMIN = _ANALYSIS_AUTHOR | {
    Permission.PROJECT_MANAGE_MEMBERS,
    Permission.RESPONSE_MATRIX_REVIEW,
    Permission.AUDIT_READ,
}

ROLE_PERMISSIONS = {
    ProjectRole.VIEWER: _PROJECT_READ,
    ProjectRole.REVIEWER: _PROJECT_READ | {Permission.RESPONSE_MATRIX_REVIEW},
    ProjectRole.ANALYST: _ANALYSIS_AUTHOR,
    ProjectRole.ADMIN: _PROJECT_ADMIN,
    ProjectRole.OWNER: frozenset(Permission),
}


ANONYMOUS_PRINCIPAL = AuthPrincipal(
    user_id="anonymous",
    display_name="Anonymous",
    is_authenticated=False,
    authentication_method=AuthenticationMethod.ANONYMOUS,
    tenant_id="anonymous",
    auth_mode="anonymous",
)


def permissions_for_role(role: ProjectRole) -> frozenset[Permission]:
    return ROLE_PERMISSIONS[role]
