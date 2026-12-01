"""统一异常体系。"""

from app.exceptions.base import (
    AppError,
    BusinessError,
    DataAccessError,
    SystemError,
    ValidationError,
)
from app.exceptions.handlers import (
    biz_error_handler,
    db_error_handler,
    unhandled_error_handler,
    validation_error_handler,
)

__all__ = [
    "AppError",
    "BusinessError",
    "ValidationError",
    "DataAccessError",
    "SystemError",
    "biz_error_handler",
    "validation_error_handler",
    "db_error_handler",
    "unhandled_error_handler",
]
