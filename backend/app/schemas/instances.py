"""Wire schema for declarative instance creation and deletion."""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class InstanceSpecIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=63, pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    vcpu: int = Field(ge=1, le=256)
    memory_mb: int = Field(ge=128, le=4_194_304)
    disk_gb: int = Field(ge=1, le=65_536)
    image: str = Field(min_length=1, max_length=200)


class CreateInstanceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: UUID
    site_id: UUID
    node_id: UUID | None = None
    spec: InstanceSpecIn


class AcceptedOperation(BaseModel):
    operation_id: UUID
    instance_id: UUID
    state: str
