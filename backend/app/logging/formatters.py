"""结构化日志格式化器：JSON / 文本两种，都含脱敏。"""

from __future__ import annotations

import json
import logging
from datetime import datetime, UTC

from app.logging.context import current_context
from app.logging.sanitize import redact_value, sanitize_log_text

CONTEXT_FIELDS = ("trace_id", "request_id", "task_id", "user_id", "method", "path")

_STANDARD_RECORD_KEYS = frozenset(
    logging.LogRecord("", logging.NOTSET, "", 0, "", (), None).__dict__
)


def _extra_fields(record: logging.LogRecord) -> dict[str, object]:
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_RECORD_KEYS
        and key not in CONTEXT_FIELDS
        and not key.startswith("_")
    }


class ContextFilter(logging.Filter):

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = current_context()
        for key in CONTEXT_FIELDS:
            if not hasattr(record, key):
                setattr(record, key, ctx.get(key, ""))
        return True


def attach_context_filter(handler: logging.Handler) -> None:
    if any(isinstance(f, ContextFilter) for f in handler.filters):
        return
    handler.addFilter(ContextFilter())


class JSONFormatter(logging.Formatter):

    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": sanitize_log_text(record.getMessage()),
            "module": record.module,
            "function": record.funcName,
            "line": record.lineno,
        }
        for key in CONTEXT_FIELDS:
            value = getattr(record, key, "")
            if value not in (None, ""):
                data[key] = value
        if record.exc_info:
            data["exception"] = {
                "type": record.exc_info[0].__name__ if record.exc_info[0] else None,
                "message": sanitize_log_text(str(record.exc_info[1]))
                if record.exc_info[1]
                else None,
            }
        extra = _extra_fields(record)
        if extra:
            data["extra"] = extra
        return json.dumps(redact_value(data), ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):

    FMT = (
        "%(asctime)s %(levelname)-5s [%(name)s] %(message)s | trace=%(trace_id)s req=%(request_id)s"
    )

    def __init__(self) -> None:
        super().__init__(self.FMT, datefmt="%Y-%m-%d %H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        for key in CONTEXT_FIELDS:
            if not hasattr(record, key):
                setattr(record, key, "")
        line = super().format(record)
        return redact_text_for_log(line)


def redact_text_for_log(text: str) -> str:
    from app.logging.sanitize import need_redact, redact_text

    return redact_text(text) if need_redact(text) else text
