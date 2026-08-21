"""Project persistence models."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .types import DataLevel, DeploymentMode


class ProjectStatus(StrEnum):
    ACTIVE = "active"
    ARCHIVED = "archived"


class ProjectCreateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    data_level: DataLevel
    deployment_mode: DeploymentMode | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("name must not be blank")
        return normalized


@dataclass(frozen=True, slots=True)
class ProjectRecord:
    project_id: str
    name: str
    data_level: DataLevel
    deployment_mode: DeploymentMode
    status: ProjectStatus
    created_at: str
    updated_at: str

