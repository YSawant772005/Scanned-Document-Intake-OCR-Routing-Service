from __future__ import annotations

import json

import pytest

from app.core.config import Settings
from app.core.exceptions import AuthenticationError
from app.core.logging import REDACTED, redact_processor, redact_value
from app.core.security import (
    hash_token,
    sanitize_filename,
    verify_bearer_token,
    verify_gpu_signer_token,
)


def test_bearer_token_auth_and_rotation() -> None:
    tokens_json = json.dumps(
        {
            "tenant-alpha": ["alpha-old-token", "alpha-new-token"],
            "tenant-beta": "beta-single-token",
        }
    )
    settings = Settings(API_TOKENS_JSON=tokens_json)

    assert len(hash_token("alpha-old-token")) == 64
    assert verify_bearer_token("Bearer alpha-old-token", settings) == "tenant-alpha"
    assert verify_bearer_token("bearer alpha-new-token", settings) == "tenant-alpha"
    assert verify_bearer_token("Bearer beta-single-token", settings) == "tenant-beta"

    for bad in (None, "", "Basic abc", "Bearer", "Bearer wrong-token"):
        with pytest.raises(AuthenticationError):
            verify_bearer_token(bad, settings)


def test_gpu_signer_token_verification_and_rotation() -> None:
    settings = Settings(GPU_SIGNER_TOKENS="signer-v1, signer-v2")
    verify_gpu_signer_token("signer-v1", settings)
    verify_gpu_signer_token("signer-v2", settings)

    for bad in (None, "", "   ", "signer-v3"):
        with pytest.raises(AuthenticationError):
            verify_gpu_signer_token(bad, settings)


def test_sanitize_filename_guards_traversal_and_length() -> None:
    assert sanitize_filename("") == "document.pdf"
    assert sanitize_filename("../../etc/passwd") == "passwd"
    assert sanitize_filename("C:\\Users\\test\\..\\my\x00file?.pdf") == "myfile_.pdf"
    long_name = "a" * 300 + ".pdf"
    sanitized = sanitize_filename(long_name)
    assert len(sanitized) == 255
    assert sanitized.endswith(".pdf")


def test_logging_redaction_hides_secrets_and_presigned_urls() -> None:
    payload = {
        "event": "presign_issued",
        "authorization": "Bearer super-secret",
        "api_token": "tok-123",
        "db_password": "pw",
        "extracted_text": "confidential medical note",
        "presigned_url": "https://minio:9000/ap0086/p1.png?X-Amz-Signature=deadbeef&Expires=300",
        "nested": [
            {
                "url": "https://minio:9000/obj?X-Amz-Credential=minioadmin&Signature=abc123&foo=bar"
            }
        ],
    }
    redacted = redact_processor(None, "info", payload)
    assert redacted["authorization"] == REDACTED
    assert redacted["api_token"] == REDACTED
    assert redacted["db_password"] == REDACTED
    assert redacted["extracted_text"] == REDACTED
    assert redacted["presigned_url"] == REDACTED
    nested_url = redacted["nested"][0]["url"]
    assert "abc123" not in nested_url
    assert "minioadmin" not in nested_url
    assert redact_value("plain-safe-string") == "plain-safe-string"
