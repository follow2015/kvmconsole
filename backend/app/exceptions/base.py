"""异常分类（移植 ipip app/exceptions 分层，适配 FastAPI 异步）。"""

from __future__ import annotations

from app.core.errors import BizError


class AppError(BizError):

    category = "application"
    log_level = "info"


class BusinessError(AppError):
    category = "business"
    log_level = "warning"


class ValidationError(AppError):
    category = "validation"
    log_level = "warning"


class DataAccessError(AppError):
    category = "data_access"
    log_level = "error"


class SystemError(AppError):
    category = "system"
    log_level = "error"
