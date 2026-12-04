"""Wire schema for the image catalogue."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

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
    created_at: datetime
    updated_at: datetime
    last_verified_at: datetime | None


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
