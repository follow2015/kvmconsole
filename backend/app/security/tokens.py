"""Fixed-algorithm JWTs and Argon2id password hashes; no default signing secret."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from pydantic import SecretStr

from app.core.errors import BizError

HASHER = PasswordHasher()


def unauthorized() -> BizError:
    return BizError(1002, "凭据无效或会话已撤销", http_status=401)


def password_hash(password: str) -> str:
    return HASHER.hash(password)


def verify_password(encoded: str, password: str) -> bool:
    try:
        return HASHER.verify(encoded, password)
    except VerificationError, InvalidHashError:
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenCodec:
    def __init__(
        self, secret: SecretStr, *, issuer: str = "kvmconsole", audience: str = "kvmconsole-users"
    ):
        value = secret.get_secret_value()
        if len(value.encode()) < 32:
            raise ValueError("JWT signing key must contain at least 32 bytes")
        # Length alone accepts trivially guessable keys ("a"*32), which would
        # let anyone forge access/refresh tokens. Reject obvious low-entropy
        # inputs; deployment still must inject a CSPRNG-generated secret.
        if len(set(value)) < 8:
            raise ValueError("JWT signing key has insufficient entropy")
        self._secret = secret
        self.issuer = issuer
        self.audience = audience

    def issue(
        self,
        tenant: UUID,
        user: UUID,
        session: UUID,
        kind: str,
        generation: int,
        lifetime: timedelta,
    ) -> str:
        now = datetime.now(UTC)
        return jwt.encode(
            {
                "iss": self.issuer,
                "aud": self.audience,
                "sub": str(user),
                "tid": str(tenant),
                "sid": str(session),
                "kind": kind,
                "gen": generation,
                "jti": secrets.token_urlsafe(24),
                "iat": now,
                "nbf": now,
                "exp": now + lifetime,
            },
            self._secret.get_secret_value(),
            algorithm="HS256",
        )

    def decode(self, token: str, kind: str) -> dict:
        try:
            claims = jwt.decode(
                token,
                self._secret.get_secret_value(),
                algorithms=["HS256"],
                audience=self.audience,
                issuer=self.issuer,
                options={
                    "require": ["exp", "iat", "nbf", "sub", "tid", "sid", "kind", "gen", "jti"]
                },
            )
            for field in ("sub", "tid", "sid"):
                UUID(claims[field])
            if claims["kind"] != kind or type(claims["gen"]) is not int or claims["gen"] < 0:
                raise ValueError("invalid token kind or generation")
            return claims
        except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError) as exc:
            raise unauthorized() from exc
