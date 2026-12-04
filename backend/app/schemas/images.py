"""Wire schema for the image catalogue."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

NAME = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
SHA256 = r"^[0-9a-f]{64}$"


class CreateImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=NAME)
    description: str = Field(default="", max_length=500)


class FetchImageRequest(CreateImageRequest):
    url: str = Field(min_length=8, max_length=2000)
    sha256: str | None = Field(default=None, pattern=SHA256)


class ImageResponse(BaseModel):
    id: UUID
    name: str
    description: str
    status: Literal["UPLOADING", "FETCHING", "READY", "FAILED", "CORRUPT"]
    size_bytes: int | None
    sha256: str | None
    hash_source: Literal["EXPECTED", "COMPUTED"] | None
    source_url: str | None
    error: str | None
    progress_bytes: int
    use_count: int = 0
    created_at: datetime
    updated_at: datetime
    last_verified_at: datetime | None


class UploadOffset(BaseModel):
    offset: int


class UploadChunkResult(BaseModel):
    offset: int
    complete: bool
    image: ImageResponse


class ImageSettings(BaseModel):
    store_dir: str
    source_hosts: list[str]


class StoreRelocation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=512)
    migrate: bool = True


class SourceHosts(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hosts: list[str] = Field(max_length=100)


class SyncRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_ids: list[UUID] | None = Field(default=None, max_length=1000)
    all_nodes: bool = False

    @model_validator(mode="after")
    def _one_target(self) -> SyncRequest:
        if self.all_nodes == bool(self.node_ids):
            raise ValueError("pass either all_nodes=true or a non-empty node_ids list")
        return self


class ReplicaResponse(BaseModel):
    image_id: UUID
    pool_key: str
    node_ids: list[UUID]
    action: Literal["SYNC", "VERIFY", "REMOVE"]
    state: Literal["PENDING", "RUNNING", "PRESENT", "FAILED", "CORRUPT"]
    present: bool
    error: str | None
    attempts: int
    sha256_seen: str | None
    size_seen: int | None
    synced_at: datetime | None
    verified_at: datetime | None
    updated_at: datetime


class PoolAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pool: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    node_ids: list[UUID] = Field(min_length=1, max_length=1000)


class ImageNode(BaseModel):
    id: UUID
    agent_endpoint: str
    status: str
    image_pool: str | None
    pool_key: str


class NodeTargets(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_ids: list[UUID] | None = Field(default=None, max_length=1000)
    all_nodes: bool = False

    @model_validator(mode="after")
    def _one_target(self) -> NodeTargets:
        if self.all_nodes == bool(self.node_ids):
            raise ValueError("pass either all_nodes=true or a non-empty node_ids list")
        return self
