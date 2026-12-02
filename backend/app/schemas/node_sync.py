"""Wire schema for the node sync exchange: observations up, desired set down."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance_id: UUID
    observed_generation: int = Field(ge=0)
    observed_state: Literal["UNKNOWN", "RUNNING", "STOPPED", "ABSENT"]
    conditions: list[dict] = Field(default_factory=list, max_length=16)


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    etag: str | None = Field(default=None, max_length=64)
    observations: list[Observation] = Field(default_factory=list, max_length=500)


class DesiredInstance(BaseModel):
    instance_id: UUID
    resource_ref: UUID
    generation: int
    spec_version: int
    spec: dict
