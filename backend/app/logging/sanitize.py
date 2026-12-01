"""日志注入防护 + 凭证脱敏（移植 ipip app/utils/logging/sanitize.py 的核心）。"""

from __future__ import annotations

import re
from typing import Any
from collections.abc import Callable

__all__ = ["sanitize_log_text", "redact_text", "need_redact", "redact_value"]

DEFAULT_LOG_FIELD_MAX_LENGTH = 2000
_REDACTED = "***"


def sanitize_log_text(value: Any, max_length: int = DEFAULT_LOG_FIELD_MAX_LENGTH) -> str:
    text = "".join(ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in str(value))
    return text[:max_length]


_VALUE = r'("(?:[^"\\]|\\.)*"|\'(?:[^\'\\]|\\.)*\'|[^\s,;&}]+)'


def _kv_rule(keyword: str) -> Callable[[str], str]:
    pattern = re.compile(rf'(?i)(["\']?{keyword}(?:[_-][\w-]*)?["\']?\s*[:=]\s*){_VALUE}')

    def _replace(match: re.Match[str]) -> str:
        head, value = match.group(1), match.group(2)
        if value[:1] in ('"', "'"):
            quote = value[0]
            return f"{head}{quote}{_REDACTED}{quote}"
        return f"{head}{_REDACTED}"

    return lambda text: pattern.sub(_replace, text)


_KEYWORD_RULES: dict[str, Callable[[str], str]] = {
    "password": _kv_rule("password"),
    "passwd": _kv_rule("passwd"),
    "pwd": _kv_rule("pwd"),
    "secret": _kv_rule("secret"),
    "token": _kv_rule("token"),
    "api_key": _kv_rule("api[_-]?key"),
    "auth_key": _kv_rule("auth[_-]?key"),
    "private_key": _kv_rule("priv[_-]?key"),
}

_QUICK_SCAN = tuple(_KEYWORD_RULES.keys()) + ("://", "-----BEGIN")


def need_redact(text: str) -> bool:
    lowered = text.lower()
    return any(k.lower() in lowered for k in _QUICK_SCAN)


def redact_text(text: str) -> str:
    result = text
    for rule in _KEYWORD_RULES.values():
        result = rule(result)
    return re.sub(r"(?i)(://[^\s:/@]+:)[^\s@/]+@", rf"\1{_REDACTED}@", result)


_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "auth_key",
        "private_key",
        "privatekey",
        "credential",
        "access_token",
        "refresh_token",
        "jwt_secret",
    }
)


def _is_sensitive_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.lower().replace("-", "_")
    return normalized in _SENSITIVE_KEYS or any(
        normalized.endswith("_" + s) or normalized.startswith(s + "_") for s in _SENSITIVE_KEYS
    )


def redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value) if need_redact(value) else value
    if isinstance(value, dict):
        return {k: _REDACTED if _is_sensitive_key(k) else redact_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_value(v) for v in value]
    return value
