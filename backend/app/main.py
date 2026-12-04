"""可运行的工程基础入口；尚未接入领域服务。"""

from contextlib import asynccontextmanager
from uuid import uuid4

from app.api.routes import internal_router, router
from app.persistence.database import TenantDatabase
from app.security.tokens import TokenCodec
from app.domain.catalog import build_registry
from app.services.auth import AuthService
from app.services.images import ImageService
from app.services.instances import InstanceService
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import SQLAlchemyError
from app.config import settings
from app.core.errors import BizError
from app.exceptions import (
    biz_error_handler,
    db_error_handler,
    validation_error_handler,
    unhandled_error_handler,
)
from app.logging import setup_logging
from app.logging.context import TRACE_HEADER, bind_context, clear_context
from app.schemas.common import new_request_id


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_logging(json_format=not settings.debug)
    database = None
    if settings.database_url is not None or settings.jwt_signing_key is not None:
        if settings.database_url is None or settings.jwt_signing_key is None:
            raise ValueError("database URL and JWT key must both be configured")
        codec = TokenCodec(settings.jwt_signing_key)
        database = TenantDatabase(settings.database_url.get_secret_value())
        app.state.auth_service = AuthService(database, codec)
        app.state.instance_service = InstanceService(
            database,
            build_registry(),
            require_registered_image=settings.image_require_registered,
        )
        app.state.image_service = ImageService(
            database,
            default_store_dir=settings.image_store_dir,
            max_bytes=settings.image_max_bytes,
            blob_key=settings.jwt_signing_key.get_secret_value().encode(),
        )
    try:
        yield
    finally:
        if database is not None:
            await database.close()


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.include_router(router)
app.include_router(internal_router)
app.add_exception_handler(Exception, unhandled_error_handler)
app.add_exception_handler(SQLAlchemyError, db_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(BizError, biz_error_handler)


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    request.state.identity_trace = uuid4()
    request_id = request.headers.get("X-Request-Id") or new_request_id()
    trace_id = request.headers.get(TRACE_HEADER) or request_id
    bind_context(
        request_id=request_id,
        trace_id=trace_id,
        method=request.method,
        path=request.url.path,
        client_ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    try:
        response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        if response.status_code == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        response.headers["X-Request-Id"] = request_id
        response.headers[TRACE_HEADER] = trace_id
        return response
    finally:
        clear_context()


@app.get("/healthz", tags=["运维"])
async def healthz():
    return {"status": "ok"}
