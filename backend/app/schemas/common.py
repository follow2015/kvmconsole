"""统一响应格式（设计稿 6.1）：code/message/data/request_id。"""

from __future__ import annotations

import uuid

from pydantic import BaseModel, Field


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


class APIResponse[T](BaseModel):
    code: int = 0
    message: str = "success"
    data: T | None = None
    request_id: str = Field(default_factory=new_request_id)


class PageParams(BaseModel):
    page: int = Field(default=1, ge=1, le=10000)
    page_size: int = Field(default=20, ge=1, le=200)


class PageData[T](BaseModel):
    items: list[T]
    total: int
    page: int
    page_size: int
