"""统一日志：结构化输出 + 上下文注入 + 脱敏 + 注入防护。"""

from __future__ import annotations

import logging

from app.logging.config import setup_logging, setup_worker_logging
from app.logging.sanitize import sanitize_log_text, redact_text, need_redact, redact_value
from app.logging.context import (
    bind_context,
    clear_context,
    current_context,
)

__all__ = [
    "get_logger",
    "bind_context",
    "clear_context",
    "current_context",
    "setup_logging",
    "setup_worker_logging",
    "sanitize_log_text",
    "redact_text",
    "need_redact",
    "redact_value",
]


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)
