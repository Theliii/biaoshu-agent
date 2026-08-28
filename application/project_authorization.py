"""Project membership authorization."""

from __future__ import annotations

from dataclasses import dataclass

from domain import AuthPrincipal, Permission, ProjectRole, permissions_for_role
from infrastructure.identity_repository import IdentityRepository
from infrastructure.project_repository import ProjectRepository


class ProjectNotVisibleError(RuntimeError):
    code = "PROJECT_NOT_FOUND"


class PermissionDeniedError(RuntimeError):
    code = "PERMISSION_DENIED"


@dataclass(frozen=True, slots=True)
class ProjectAccess:
    role: ProjectRole | None
    permissions: frozenset[Permission]

    def allows(self, permission: Permission) -> bool:
        return permission in self.permissions


@dataclass(frozen=True, slots=True)
class ProjectAuthorizationService:
    project_repository: ProjectRepository
    identity_repository: IdentityRepository
    auth_config: object

    def authorize(
        self, *, principal: AuthPrincipal, project_id: str, permission: Permission
    ) -> ProjectAccess:
        if principal.is_local_development_identity:
            return ProjectAccess(ProjectRole.PROJECT_ADMIN, frozenset(Permission))
        if not principal.is_authenticated:
            if getattr(self.auth_config, "allow_anonymous_read", False) and permission in {
                Permission.PROJECT_READ,
                Permission.DOCUMENT_READ,
                Permission.REQUIREMENT_READ,
                Permission.RESPONSE_MATRIX_READ,
            }:
                return ProjectAccess(None, frozenset({permission}))
            raise ProjectNotVisibleError()
        if self.project_repository.get_project(project_id=project_id) is None:
            raise ProjectNotVisibleError()
        role = self.identity_repository.get_project_role(
            project_id=project_id, user_id=principal.user_id
        )
        if role is None:
            raise ProjectNotVisibleError()
        access = ProjectAccess(role, permissions_for_role(role))
        if not access.allows(permission):
            raise PermissionDeniedError()
        return access
