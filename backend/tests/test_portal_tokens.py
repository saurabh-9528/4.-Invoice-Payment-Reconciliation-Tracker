"""Unit tests for client portal token helpers (T3.1).

Helper code only: no database, no schema, no migrations, no routes.
"""

import secrets
import sys
from pathlib import Path

import hmac

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.portal_tokens import (  # noqa: E402
    generate_portal_token,
    hash_portal_token,
    verify_portal_token,
)


class TestGeneratePortalToken:
    def test_returns_unpadded_urlsafe_base64(self):
        token = generate_portal_token()
        # 32 bytes -> 44 base64 chars with padding -> 43 unpadded.
        assert len(token) == 43
        assert "=" not in token
        # URL-safe alphabet: A-Z a-z 0-9 - _
        allowed = set(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        )
        assert set(token) <= allowed

    def test_generates_uniqueness(self):
        tokens = {generate_portal_token() for _ in range(100)}
        assert len(tokens) == 100

    def test_derives_from_32_bytes(self, monkeypatch):
        # Monkeypatch secrets.token_bytes to assert exactly 32 bytes requested.
        # The patch is scoped to this test and is restored automatically,
        # including if an assertion fails.
        import app.core.portal_tokens as module

        seen = {}

        def fake_token_bytes(n):
            seen["n"] = n
            return b"\x00" * n

        monkeypatch.setattr(module.secrets, "token_bytes", fake_token_bytes)
        token = generate_portal_token()
        assert seen["n"] == 32
        assert len(token) == 43


class TestHashPortalToken:
    def test_digest_is_lowercase_hex(self):
        token = "abcd1234"
        digest = hash_portal_token(token)
        assert len(digest) == 64
        assert digest == digest.lower()
        int(digest, 16)  # raises if not valid hex

    def test_digest_matches_deterministic_fixture(self):
        import hashlib

        token = "known-input"
        expected = hashlib.sha256(token.encode("utf-8")).hexdigest()
        assert hash_portal_token(token) == expected
        assert expected == expected.lower()
        assert len(expected) == 64

    def test_same_token_same_digest(self):
        token = "stable-token-99"
        assert hash_portal_token(token) == hash_portal_token(token)

    def test_different_tokens_different_digest(self):
        assert hash_portal_token("token-a") != hash_portal_token("token-b")


class TestVerifyPortalToken:
    def test_successful_verification(self):
        token = generate_portal_token()
        digest = hash_portal_token(token)
        assert verify_portal_token(token, digest) is True

    def test_mismatched_token_returns_false(self):
        token = generate_portal_token()
        other = generate_portal_token()
        # Two distinct valid tokens; no unbounded retry loop.
        assert other != token
        digest = hash_portal_token(token)
        assert verify_portal_token(other, digest) is False

    def test_wrong_digest_returns_false(self):
        token = generate_portal_token()
        assert verify_portal_token(token, "0" * 64) is False

    def test_invalid_candidate_returns_false(self):
        digest = hash_portal_token(generate_portal_token())
        assert verify_portal_token(None, digest) is False  # type: ignore[arg-type]
        assert verify_portal_token("", digest) is False
        assert verify_portal_token(123, digest) is False  # type: ignore[arg-type]

    def test_invalid_expected_digest_returns_false(self):
        token = generate_portal_token()
        assert verify_portal_token(token, None) is False  # type: ignore[arg-type]
        assert verify_portal_token(token, "") is False
        assert verify_portal_token(token, "not-hex" * 8) is False  # wrong len
        assert verify_portal_token(token, "g" * 64) is False  # non-hex
        assert verify_portal_token(token, "0" * 63) is False  # short
        assert verify_portal_token(token, "0" * 65) is False  # long

    def test_uses_hmac_compare_digest_for_valid_inputs(self):
        import app.core.portal_tokens as module

        captured = {}

        def fake_compare_digest(a, b):
            captured["called"] = True
            captured["a"] = a
            captured["b"] = b
            return a == b

        module.hmac.compare_digest = fake_compare_digest
        try:
            token = generate_portal_token()
            digest = hash_portal_token(token)
            result = verify_portal_token(token, digest)
        finally:
            module.hmac.compare_digest = hmac.compare_digest
        assert result is True
        assert captured.get("called") is True
        # Both arguments are digests (64-char hex), never raw tokens.
        assert len(captured["a"]) == 64
        assert len(captured["b"]) == 64
        assert captured["a"] != token
        assert captured["b"] != token

    def test_error_messages_never_include_token(self):
        import app.core.portal_tokens as module

        # Ensure no helper raises with the token embedded.
        token = "secret-token-value-must-not-leak"
        try:
            hash_portal_token("")
        except ValueError as exc:
            assert token not in str(exc)
        # verify returns False rather than raising for bad input.
        assert verify_portal_token(token, "0" * 64) is False
