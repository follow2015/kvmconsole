"""日志与异常测试（对齐 ipip 的脱敏/注入防护/上下文贯穿判据）。"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi import Request

from app.exceptions.base import AppError, BusinessError, DataAccessError
from app.exceptions.handlers import biz_error_handler
from app.logging.context import bind_context, clear_context, current_context
from app.logging.formatters import JSONFormatter
from app.logging.sanitize import (
    need_redact,
    redact_text,
    redact_value,
    sanitize_log_text,
)

pytestmark = pytest.mark.smoke


def test_sanitize_log_text_single_line():
    text = sanitize_log_text("hello\nworld\r\nfake log entry")
    assert "\n" not in text
    assert "\r" not in text
    assert "\\x0a" in text
    assert "\\x0d" in text


def test_sanitize_log_text_length_bound():
    assert len(sanitize_log_text("x" * 5000)) == 2000


@pytest.mark.parametrize(
    "raw",
    [
        "password=secret123",
        '{"password": "p@ss word"}',
        'api_key="a b c"',
        "SECRET_KEY=abcdef",
        "token: Bearer abc.def",
        "postgres://kvm:mypassword@localhost/db",
    ],
)
def test_redact_covers_credential_forms(raw):
    redacted = redact_text(raw)
    assert "***" in redacted, f"未脱敏: {raw} -> {redacted}"
    assert "secret123" not in redacted
    assert "mypassword" not in redacted
    assert "abcdef" not in redacted


def test_redact_preserves_json_quotes():
    raw = '{"password": "xyz", "user": "u1"}'
    redacted = redact_text(raw)
    parsed = json.loads(redacted)
    assert parsed["password"] == "***"
    assert parsed["user"] == "u1"


def test_redact_does_not_touch_token_counts():
    text = "tokens=100 max_tokens=2048 prompt_tokens=512"
    assert redact_text(text) == text


def test_redact_value_recursive():
    value = {
        "nested": {"api_key": "abc123", "count": 5},
        "list": ["password=p", "ok"],
    }
    out = redact_value(value)
    assert out["nested"]["api_key"] == "***"
    assert out["nested"]["count"] == 5
    assert out["list"][0] == "password=***"
    assert out["list"][1] == "ok"


def test_need_redact_quick_scan():
    assert need_redact("password=abc")
    assert need_redact("-----BEGIN PRIVATE KEY-----")  # pragma: allow-secret-fixture
    assert not need_redact("user login ok")


def test_context_isolation():
    clear_context()
    bind_context(request_id="r1", trace_id="t1")
    assert current_context()["request_id"] == "r1"
    clear_context()
    assert current_context() == {}


def test_json_formatter_includes_context_and_redacts():
    clear_context()
    bind_context(request_id="req-1", trace_id="trace-1", user_id=42)
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="login password=%s",
        args=("hunter2",),
        exc_info=None,
    )
    for key, value in current_context().items():
        setattr(record, key, value)
    out = JSONFormatter().format(record)
    data = json.loads(out)
    assert data["request_id"] == "req-1"
    assert data["trace_id"] == "trace-1"
    assert "hunter2" not in out
    assert "***" in out
    clear_context()


def test_json_formatter_captures_extra_fields():
    record = logging.LogRecord(
        name="test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg="business error",
        args=(),
        exc_info=None,
    )
    record.request_id = "req-x"
    record.code = 1003
    record.category = "business"
    record.password = "hunter2"
    data = json.loads(JSONFormatter().format(record))
    assert data["request_id"] == "req-x"
    assert data["extra"]["code"] == 1003
    assert data["extra"]["category"] == "business"
    assert data["extra"]["password"] == "***"
    assert "request_id" not in data["extra"], "上下文字段重复落进 extra"


@pytest.mark.asyncio
async def test_biz_error_logged_and_request_id_shared():
    clear_context()
    bind_context(request_id="req-shared")
    request = Request({"type": "http", "headers": [], "method": "GET", "path": "/"})
    exc = BusinessError(1003, "无权限")
    response = await biz_error_handler(request, exc)
    body = json.loads(response.body)
    assert body["request_id"] == "req-shared"
    assert body["code"] == 1003
    clear_context()


def test_error_categories():
    assert BusinessError(1, "x").log_level == "warning"
    assert DataAccessError(2, "x").log_level == "error"
    assert AppError(3, "x").log_level == "info"


@pytest.mark.asyncio
async def test_request_id_fallback_to_header():
    clear_context()
    request = Request(
        {
            "type": "http",
            "headers": [(b"x-request-id", b"header-id")],
            "method": "GET",
            "path": "/",
        }
    )
    response = await biz_error_handler(request, AppError(1001, "expired"))
    body = json.loads(response.body)
    assert body["request_id"] == "header-id"
    clear_context()


@pytest.mark.asyncio
async def test_request_id_header_body_log_aligned(caplog):
    clear_context()
    from fastapi import FastAPI
    from httpx import AsyncClient, ASGITransport
    from app.main import request_context_middleware

    test_app = FastAPI()
    test_app.middleware("http")(request_context_middleware)
    test_app.add_exception_handler(AppError, biz_error_handler)

    @test_app.post("/_test/business-error")
    async def fail():
        raise BusinessError(1003, "无权限", http_status=403)

    async with AsyncClient(transport=ASGITransport(app=test_app), base_url="http://test") as client:
        response = await client.post("/_test/business-error", json={})
    header_id = response.headers.get("X-Request-Id")
    body = response.json()
    assert header_id
    assert body["request_id"] == header_id, "响应头与响应体的 request_id 不一致"
    assert any(
        header_id in rec.getMessage() or header_id in str(rec.__dict__) for rec in caplog.records
    ), "日志未携带同一 request_id"
    clear_context()


@pytest.mark.asyncio
async def test_trace_id_propagated_from_header(client):
    response = await client.get("/healthz", headers={"X-Trace-ID": "upstream-trace-9"})
    assert response.headers.get("X-Trace-ID") == "upstream-trace-9"
