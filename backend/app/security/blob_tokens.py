"""Short-lived, content-bound download tokens for agents fetching image blobs."""

import hashlib
import hmac
import time
from uuid import UUID

PURPOSE = b"kvm-image-blob-v1"


def _mac(key: bytes, image_id: UUID, sha256: str, expires: int) -> str:
    message = b"|".join([PURPOSE, str(image_id).encode(), sha256.encode(), str(expires).encode()])
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def sign(
    key: bytes, image_id: UUID, sha256: str, ttl_seconds: int, now: float | None = None
) -> str:
    expires = int((time.time() if now is None else now) + ttl_seconds)
    return f"{expires}.{sha256}.{_mac(key, image_id, sha256, expires)}"


def verify(key: bytes, image_id: UUID, token: str, now: float | None = None) -> str | None:
    try:
        expires_text, sha256, mac = token.split(".")
        expires = int(expires_text)
    except ValueError:
        return None
    if len(sha256) != 64 or not hmac.compare_digest(mac, _mac(key, image_id, sha256, expires)):
        return None
    if expires <= (time.time() if now is None else now):
        return None
    return sha256
