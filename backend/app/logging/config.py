"""日志配置：程序化 setup，FastAPI lifespan 与 worker 入口各调一次。"""

from __future__ import annotations

import logging
import sys

from app.logging.formatters import JSONFormatter, TextFormatter, attach_context_filter


def setup_logging(*, json_format: bool = False, level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    if getattr(root, "_kvm_logging_configured", False):
        return

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JSONFormatter() if json_format else TextFormatter())
    attach_context_filter(handler)
    root.addHandler(handler)
    root._kvm_logging_configured = True  # type: ignore[attr-defined]


def setup_worker_logging(*, level: str = "INFO") -> None:
    setup_logging(json_format=True, level=level)
