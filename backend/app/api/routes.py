"""User auth lifecycle and read-only instance/operation endpoints."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr

from app.core.errors import BizError
from app.domain.operations import Actor
from app.persistence.queries import ResourceQueries
from app.security.tokens import unauthorized
from app.services.auth import AuthService

router = APIRouter(prefix="/api/v1")
bearer = HTTPBearer(auto_error=False)


class LoginRequest(BaseModel):
    tenant_id: UUID
    username: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(min_length=1, max_length=1024)


class RefreshRequest(BaseModel):
    refresh_token: SecretStr = Field(min_length=1, max_length=8192)


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str
    expires_in: int


class InstanceResponse(BaseModel):
    id: UUID
    project_id: UUID
    generation: int
    resource_version: int
    desired: dict
    observed_generation: int
    observed_state: str
    conditions: list


class OperationResponse(BaseModel):
    id: UUID
    type: str
    state: str
    attempt: int
    result: dict | None
    error_class: str | None


def auth_service(request: Request) -> AuthService:
    service = getattr(request.app.state, "auth_service", None)
    if service is None:
        raise BizError(9999, "身份服务未配置", http_status=503)
    return service


def trace_id(request: Request) -> UUID:
    return request.state.identity_trace


async def current_identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    service: Annotated[AuthService, Depends(auth_service)],
    request: Request,
) -> tuple[Actor, UUID]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized()
    return await service.authenticate(credentials.credentials, trace_id(request))


@router.post("/auth/login", tags=["身份"])
async def login(
    body: LoginRequest,
    service: Annotated[AuthService, Depends(auth_service)],
    request: Request,
    response: Response,
) -> TokenResponse:
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        **await service.login(
            body.tenant_id, body.username, body.password.get_secret_value(), trace_id(request)
        )
    )


@router.post("/auth/refresh", tags=["身份"])
async def refresh(
    body: RefreshRequest,
    service: Annotated[AuthService, Depends(auth_service)],
    request: Request,
    response: Response,
) -> TokenResponse:
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        **await service.refresh(body.refresh_token.get_secret_value(), trace_id(request))
    )


@router.post("/auth/logout", tags=["身份"], status_code=204)
async def logout(
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[AuthService, Depends(auth_service)],
) -> None:
    await service.logout(*identity)


@router.get("/instances/{instance_id}", tags=["实例"])
async def instance(
    instance_id: UUID,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[AuthService, Depends(auth_service)],
) -> InstanceResponse:
    return InstanceResponse(
        **await ResourceQueries(service.database).instance(*identity, instance_id)
    )


@router.get("/operations/{operation_id}", tags=["操作"])
async def operation(
    operation_id: UUID,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[AuthService, Depends(auth_service)],
) -> OperationResponse:
    return OperationResponse(
        **await ResourceQueries(service.database).operation(*identity, operation_id)
    )
