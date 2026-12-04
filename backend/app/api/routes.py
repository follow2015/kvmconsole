"""User auth lifecycle and read-only instance/operation endpoints."""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr

from app.core.errors import BizError
from app.domain.operations import Actor
from app.persistence.queries import ResourceQueries
from app.schemas.images import (
    CreateImageRequest,
    FetchImageRequest,
    ImageNode,
    ImageResponse,
    ImageSettings,
    NodeTargets,
    PoolAssignment,
    ReplicaResponse,
    SourceHosts,
    StoreRelocation,
    SyncRequest,
    UploadChunkResult,
    UploadOffset,
)
from app.schemas.instances import AcceptedOperation, CreateInstanceRequest
from app.security.tokens import unauthorized
from app.services.auth import AuthService
from app.services.images import ImageService
from app.services.instances import InstanceService

router = APIRouter(prefix="/api/v1")
internal_router = APIRouter(prefix="/internal/v1")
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
    lifecycle: str
    desired: dict
    observed_generation: int
    observed_state: str
    conditions: list


class ProjectResponse(BaseModel):
    id: UUID
    name: str
    status: str
    role: Literal["VIEWER", "OPERATOR"]


class SiteResponse(BaseModel):
    id: UUID
    code: str
    region_id: UUID
    region_code: str
    region_name: str


class InstanceListResponse(BaseModel):
    items: list[InstanceResponse]
    next_cursor: UUID | None


class OperationResponse(BaseModel):
    id: UUID
    type: str
    state: str
    attempt: int
    result: dict | None
    error_class: str | None


class OperationListResponse(BaseModel):
    items: list[OperationResponse]
    next_cursor: UUID | None


def auth_service(request: Request) -> AuthService:
    service = getattr(request.app.state, "auth_service", None)
    if service is None:
        raise BizError(9999, "身份服务未配置", http_status=503)
    return service


def trace_id(request: Request) -> UUID:
    return request.state.identity_trace


def instance_service(request: Request) -> InstanceService:
    service = getattr(request.app.state, "instance_service", None)
    if service is None:
        raise BizError(9999, "实例服务未配置", http_status=503)
    return service


def image_service(request: Request) -> ImageService:
    service = getattr(request.app.state, "image_service", None)
    if service is None:
        raise BizError(9999, "镜像服务未配置", http_status=503)
    return service


Images = Annotated[ImageService, Depends(image_service)]
Sha256Header = Annotated[str | None, Header(alias="X-Content-SHA256", pattern=r"^[0-9a-f]{64}$")]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)]


async def current_identity(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    service: Annotated[AuthService, Depends(auth_service)],
    request: Request,
) -> tuple[Actor, UUID]:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise unauthorized()
    return await service.authenticate(credentials.credentials, trace_id(request))


Identity = Annotated[tuple[Actor, UUID], Depends(current_identity)]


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


@router.get("/projects", tags=["项目"])
async def list_projects(
    identity: Identity, service: Annotated[AuthService, Depends(auth_service)]
) -> list[ProjectResponse]:
    return [
        ProjectResponse(**row)
        for row in await ResourceQueries(service.database).projects(*identity)
    ]


@router.get("/sites", tags=["机房"])
async def list_sites(
    identity: Identity, service: Annotated[AuthService, Depends(auth_service)]
) -> list[SiteResponse]:
    return [SiteResponse(**row) for row in await ResourceQueries(service.database).sites(*identity)]


@router.get("/instances", tags=["实例"])
async def list_instances(
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[AuthService, Depends(auth_service)],
    project_id: UUID | None = None,
    lifecycle: Literal["PENDING", "ACTIVE", "DELETING", "DELETED"] | None = None,
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> InstanceListResponse:
    return InstanceListResponse(
        **await ResourceQueries(service.database).instances(
            *identity, project_id=project_id, lifecycle=lifecycle, cursor=cursor, limit=limit
        )
    )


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


@router.get("/instances/{instance_id}/operations", tags=["操作"])
async def instance_operations(
    instance_id: UUID,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[AuthService, Depends(auth_service)],
    cursor: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> OperationListResponse:
    return OperationListResponse(
        **await ResourceQueries(service.database).instance_operations(
            *identity, instance_id, cursor=cursor, limit=limit
        )
    )


@router.post("/instances", tags=["实例"], status_code=202)
async def create_instance(
    body: CreateInstanceRequest,
    key: IdempotencyKey,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[InstanceService, Depends(instance_service)],
) -> AcceptedOperation:
    return AcceptedOperation(
        **await service.create(
            *identity, key, body.project_id, body.spec, site_id=body.site_id, node_id=body.node_id
        )
    )


@router.delete("/instances/{instance_id}", tags=["实例"], status_code=202)
async def delete_instance(
    instance_id: UUID,
    key: IdempotencyKey,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[InstanceService, Depends(instance_service)],
) -> AcceptedOperation:
    return AcceptedOperation(**await service.delete(*identity, key, instance_id))


POWER_ACTIONS = {"start": "INSTANCE_START", "stop": "INSTANCE_STOP", "reboot": "INSTANCE_REBOOT"}


@router.post("/instances/{instance_id}/{action}", tags=["实例"], status_code=202)
async def power_instance(
    instance_id: UUID,
    action: Literal["start", "stop", "reboot"],
    key: IdempotencyKey,
    identity: Annotated[tuple[Actor, UUID], Depends(current_identity)],
    service: Annotated[InstanceService, Depends(instance_service)],
) -> AcceptedOperation:
    return AcceptedOperation(
        **await service.operate(*identity, key, instance_id, POWER_ACTIONS[action])
    )


@router.get("/images", tags=["镜像"])
async def list_images(identity: Identity, service: Images) -> list[ImageResponse]:
    return [ImageResponse(**row) for row in await service.list(*identity)]


@router.get("/image-settings", tags=["镜像"])
async def image_settings(identity: Identity, service: Images) -> ImageSettings:
    return ImageSettings(**await service.settings(*identity))


@router.put("/image-settings/sources", tags=["镜像"])
async def set_image_sources(
    body: SourceHosts, identity: Identity, service: Images
) -> ImageSettings:
    return ImageSettings(**await service.set_sources(*identity, body.hosts))


@router.put("/image-settings/store", tags=["镜像"])
async def relocate_image_store(
    body: StoreRelocation, identity: Identity, service: Images
) -> ImageSettings:
    return ImageSettings(**await service.relocate(*identity, body.path, body.migrate))


@router.post("/images", tags=["镜像"], status_code=201)
async def create_image(
    body: CreateImageRequest, identity: Identity, service: Images
) -> ImageResponse:
    return ImageResponse(**await service.create(*identity, body.name, body.description))


@router.post("/images/fetch", tags=["镜像"], status_code=202)
async def fetch_image(
    body: FetchImageRequest, identity: Identity, service: Images
) -> ImageResponse:
    return ImageResponse(
        **await service.fetch(*identity, body.name, body.description, body.url, body.sha256)
    )


@router.get("/images/{image_id}", tags=["镜像"])
async def get_image(image_id: UUID, identity: Identity, service: Images) -> ImageResponse:
    return ImageResponse(**await service.get(*identity, image_id))


@router.put("/images/{image_id}/content", tags=["镜像"])
async def upload_image(
    image_id: UUID,
    request: Request,
    identity: Identity,
    service: Images,
    expected_sha256: Sha256Header = None,
) -> ImageResponse:
    return ImageResponse(
        **await service.upload(*identity, image_id, request.stream(), expected_sha256)
    )


@router.get("/images/{image_id}/upload", tags=["镜像"])
async def upload_progress(image_id: UUID, identity: Identity, service: Images) -> UploadOffset:
    return UploadOffset(offset=await service.upload_offset(*identity, image_id))


@router.patch("/images/{image_id}/content", tags=["镜像"])
async def upload_image_chunk(
    image_id: UUID,
    request: Request,
    identity: Identity,
    service: Images,
    upload_offset: Annotated[int, Header(alias="Upload-Offset", ge=0)],
    upload_complete: Annotated[bool, Header(alias="Upload-Complete")] = False,
    expected_sha256: Sha256Header = None,
) -> UploadChunkResult:
    result = await service.upload_chunk(
        *identity,
        image_id,
        upload_offset,
        request.stream(),
        upload_complete,
        expected_sha256,
    )
    return UploadChunkResult(
        offset=result["offset"], complete=result["complete"], image=ImageResponse(**result["image"])
    )


@router.post("/images/{image_id}/retry", tags=["镜像"], status_code=202)
async def retry_image(image_id: UUID, identity: Identity, service: Images) -> ImageResponse:
    return ImageResponse(**await service.retry(*identity, image_id))


@router.post("/images/{image_id}/verify", tags=["镜像"])
async def verify_image(image_id: UUID, identity: Identity, service: Images) -> ImageResponse:
    return ImageResponse(**await service.verify(*identity, image_id))


@router.delete("/images/{image_id}", tags=["镜像"], status_code=204)
async def delete_image(image_id: UUID, identity: Identity, service: Images) -> Response:
    await service.delete(*identity, image_id)
    return Response(status_code=204)


@router.get("/image-nodes", tags=["镜像"])
async def image_nodes(identity: Identity, service: Images) -> list[ImageNode]:
    return [ImageNode(**row) for row in await service.nodes(*identity)]


@router.put("/image-settings/pools", tags=["镜像"])
async def assign_image_pool(
    body: PoolAssignment, identity: Identity, service: Images
) -> list[ImageNode]:
    return [ImageNode(**r) for r in await service.assign_pool(*identity, body.pool, body.node_ids)]


@router.get("/images/{image_id}/replicas", tags=["镜像"])
async def list_replicas(
    image_id: UUID, identity: Identity, service: Images
) -> list[ReplicaResponse]:
    return [ReplicaResponse(**row) for row in await service.replica_list(*identity, image_id)]


@router.post("/images/{image_id}/sync", tags=["镜像"], status_code=202)
async def sync_image(
    image_id: UUID, body: SyncRequest, identity: Identity, service: Images
) -> list[ReplicaResponse]:
    rows = await service.sync(*identity, image_id, body.node_ids, body.all_nodes)
    return [ReplicaResponse(**row) for row in rows]


@router.post("/images/{image_id}/replicas/verify", tags=["镜像"], status_code=202)
async def verify_replicas(
    image_id: UUID, body: NodeTargets, identity: Identity, service: Images
) -> list[ReplicaResponse]:
    rows = await service.act_on_replicas(
        *identity, image_id, body.node_ids, body.all_nodes, "VERIFY"
    )
    return [ReplicaResponse(**row) for row in rows]


@router.post("/images/{image_id}/replicas/remove", tags=["镜像"], status_code=202)
async def remove_replicas(
    image_id: UUID, body: NodeTargets, identity: Identity, service: Images
) -> list[ReplicaResponse]:
    rows = await service.act_on_replicas(
        *identity, image_id, body.node_ids, body.all_nodes, "REMOVE"
    )
    return [ReplicaResponse(**row) for row in rows]


@internal_router.get("/images/{image_id}/blob", include_in_schema=False)
async def image_blob(
    image_id: UUID, token: Annotated[str, Query(min_length=1, max_length=300)], service: Images
) -> FileResponse:
    path, sha256, _ = await service.blob(image_id, token)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        headers={"X-Content-SHA256": sha256, "Cache-Control": "no-store"},
    )
