"""Client portal token generation, hashing, and verification.

Implements unguessable, 256-bit client portal tokens scoped to a single
invoice. Raw tokens are never logged or persisted; only SHA-256 digests are
stored (on ``invoices.portal_token_hash``).

Standard library only.
"""

import base64
import hashlib
import hmac
import secrets

_PORTAL_TOKEN_BYTES = 32
_EXPECTED_DIGEST_LEN = 64  # SHA-256 lowercase hex digest length


def generate_portal_token() -> str:
    """Generate an opaque 256-bit portal token.

    Returns an unpadded URL-safe Base64 string derived from 32
    cryptographically secure random bytes. The raw token may be returned to
    the caller for delivery; it must never be logged or persisted.
    """
    raw = secrets.token_bytes(_PORTAL_TOKEN_BYTES)
    encoded = base64.urlsafe_b64encode(raw).rstrip(b"=")
    return encoded.decode("ascii")


def hash_portal_token(token: str) -> str:
    """Return the SHA-256 lowercase hex digest of a portal token."""
    if not isinstance(token, str) or not token:
        raise ValueError("portal token must be a non-empty string")
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_portal_token(candidate: str, expected_digest: str) -> bool:
    """Verify a candidate portal token against an expected digest.

    Uses :func:`hmac.compare_digest` for constant-length digest comparison.
    Returns ``False`` for invalid formats and mismatches. Error conditions
    never include token values.
    """
    if not isinstance(candidate, str) or not candidate:
        return False
    if not isinstance(expected_digest, str) or not expected_digest:
        return False
    if len(expected_digest) != _EXPECTED_DIGEST_LEN:
        return False
    try:
        int(expected_digest, 16)
    except ValueError:
        return False
    candidate_digest = hashlib.sha256(candidate.encode("utf-8")).hexdigest()
    return hmac.compare_digest(candidate_digest, expected_digest)
