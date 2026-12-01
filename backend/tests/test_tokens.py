"""JWT validation rejects expiry, wrong issuer/audience/signature/type and weak keys."""

import secrets
from datetime import timedelta
from uuid import uuid4

import jwt
import pytest
from pydantic import SecretStr

from app.core.errors import BizError
from app.security.tokens import TokenCodec, password_hash, verify_password

pytestmark = pytest.mark.smoke


def test_token_validation_and_secret_strength():
    key = SecretStr(secrets.token_urlsafe(48))
    codec = TokenCodec(key)
    ids = uuid4(), uuid4(), uuid4()
    token = codec.issue(*ids, "access", 0, timedelta(minutes=5))
    assert codec.decode(token, "access")["sub"] == str(ids[1])
    for bad, kind in [
        (token, "refresh"),
        (token + "x", "access"),
        (codec.issue(*ids, "access", 0, timedelta(seconds=-1)), "access"),
        (TokenCodec(key, issuer="other").issue(*ids, "access", 0, timedelta(minutes=5)), "access"),
        (
            TokenCodec(key, audience="other").issue(*ids, "access", 0, timedelta(minutes=5)),
            "access",
        ),
    ]:
        with pytest.raises(BizError):
            codec.decode(bad, kind)
    claims = codec.decode(token, "access")
    for field, value in [("sid", "bad"), ("gen", True), ("gen", -1)]:
        changed = jwt.encode(claims | {field: value}, key.get_secret_value(), algorithm="HS256")
        with pytest.raises(BizError):
            codec.decode(changed, "access")
    with pytest.raises(ValueError, match="32 bytes"):
        TokenCodec(SecretStr("short"))
    with pytest.raises(ValueError, match="entropy"):
        TokenCodec(SecretStr("a" * 32))


def test_argon_hash_is_salted_and_verifies():
    value = secrets.token_urlsafe(24)
    first, second = password_hash(value), password_hash(value)
    assert first != second
    assert first.startswith("$argon2id$")
    assert verify_password(first, value)
    assert not verify_password(first, "wrong")
    assert not verify_password("invalid", value)


async def test_validation_errors_never_echo_credentials(client):
    from app.api.routes import auth_service
    from app.main import app

    value = secrets.token_urlsafe(32)
    app.dependency_overrides[auth_service] = lambda: None
    try:
        result = await client.post(
            "/api/v1/auth/login",
            json={"tenant_id": "invalid", "username": value, "password": value},
        )
    finally:
        app.dependency_overrides.pop(auth_service)
    assert result.status_code == 422
    assert value not in result.text
    assert "input" not in result.json()["data"]["errors"][0]
