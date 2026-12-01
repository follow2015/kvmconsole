"""统一异常处理器（FastAPI 版，对齐 ipip app/exceptions/handlers.py）。"""

from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.config import settings
from app.core.errors import INTERNAL_ERROR, PARAM_INVALID, BizError
from app.exceptions.base import AppError
from app.logging import get_logger
from app.logging.context import current_context
from app.schemas.common import new_request_id

logger = get_logger(__name__)


def _request_id(request: Request) -> str:
    ctx_id = current_context().get("request_id")
    if ctx_id:
        return str(ctx_id)
    header = request.headers.get("X-Request-Id")
    return header or new_request_id()


def _payload(code: int, message: str, data: Any, request_id: str) -> dict:
    return {"code": code, "message": message, "data": data, "request_id": request_id}


async def biz_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, BizError):
        raise TypeError("Expected BizError")
    rid = _request_id(request)
    if isinstance(exc, AppError):
        level = exc.log_level
        category = exc.category
    else:
        level, category = "warning", "business"
    log = getattr(logger, level, logger.warning)
    log(
        "%s error: code=%s message=%s",
        category,
        exc.code,
        exc.message,
        extra={"request_id": rid, "code": exc.code, "category": category},
    )
    return JSONResponse(
        status_code=exc.http_status,
        content=_payload(exc.code, exc.message, exc.data, rid),
    )


async def validation_error_handler(request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise TypeError("Expected RequestValidationError")
    rid = _request_id(request)
    errors = [
        {"type": error["type"], "loc": error["loc"], "msg": error["msg"]} for error in exc.errors()
    ]
    logger.warning("validation error: %s", errors, extra={"request_id": rid})
    return JSONResponse(
        status_code=422,
        content=_payload(
            PARAM_INVALID[0],
            PARAM_INVALID[1],
            {"errors": errors},
            rid,
        ),
    )


async def db_error_handler(request: Request, exc: Exception) -> JSONResponse:
    rid = _request_id(request)
    logger.error("database error", exc_info=True, extra={"request_id": rid})
    return JSONResponse(
        status_code=500,
        content=_payload(INTERNAL_ERROR[0], INTERNAL_ERROR[1], None, rid),
    )


async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
    rid = _request_id(request)
    logger.error("unhandled error", exc_info=True, extra={"request_id": rid})
    data = {"detail": str(exc)} if settings.debug else None
    return JSONResponse(
        status_code=500,
        content=_payload(INTERNAL_ERROR[0], INTERNAL_ERROR[1], data, rid),
    )
