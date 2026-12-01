"""日志上下文：用 ContextVar 传递关联字段（对齐 ipip app/utils/trace_context.py）。"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

TRACE_HEADER = "X-Trace-ID"

_log_context: ContextVar[dict[str, Any] | None] = ContextVar("kvm_log_context", default=None)


def bind_context(**fields: Any) -> None:
    current = dict(_log_context.get() or {})
    current.update({k: v for k, v in fields.items() if v is not None})
    _log_context.set(current)


def current_context() -> dict[str, Any]:
    return dict(_log_context.get() or {})


def clear_context() -> None:
    _log_context.set({})
