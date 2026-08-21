"""Application service for project lifecycle."""

from __future__ import annotations

from dataclasses import dataclass

from domain import DataLevel, DeploymentMode, PolicyEngine, ProjectCreateInput, ProjectRecord
from infrastructure.project_repository import ProjectRepository


@dataclass(frozen=True, slots=True)
class ProjectService:
    repository: ProjectRepository
    policy_engine: PolicyEngine = PolicyEngine()

    def create_project(
        self,
        *,
        name: str,
        data_level: DataLevel,
        deployment_mode: DeploymentMode | None = None,
    ) -> ProjectRecord:
        decision = self.policy_engine.resolve_mode(
            project_id=f"pending-{name}",
            request_id="project-create",
            data_level=data_level,
            requested_mode=deployment_mode,
        )
        if not decision.allowed or decision.value is None:
            if decision.error is None:
                raise ValueError("project creation was denied")
            raise ValueError(f"{decision.error.code.value}: {decision.error.message}")
        return self.repository.create_project(
            ProjectCreateInput(
                name=name,
                data_level=data_level,
                deployment_mode=decision.value,
            )
        )

    def get_project(self, *, project_id: str) -> ProjectRecord:
        project = self.repository.get_project(project_id=project_id)
        if project is None:
            raise KeyError(project_id)
        return project
