"""Wire schema for the node sync exchange: observations up, desired set down."""

from typing import Literal
from uuid import UUID

import json

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_CONDITION_BYTES = 2048


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    instance_id: UUID
    observed_generation: int = Field(ge=0)
    observed_state: Literal["UNKNOWN", "RUNNING", "STOPPED", "ABSENT"]
    conditions: list[dict] = Field(default_factory=list, max_length=16)

    @field_validator("conditions")
    @classmethod
    def _bound_condition_size(cls, conditions: list[dict]) -> list[dict]:
        for index, condition in enumerate(conditions):
            try:
                size = len(json.dumps(condition, separators=(",", ":"), sort_keys=True))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"condition[{index}] is not JSON serializable") from exc
            if size > MAX_CONDITION_BYTES:
                raise ValueError(f"condition[{index}] exceeds {MAX_CONDITION_BYTES} bytes ({size})")
        return conditions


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
