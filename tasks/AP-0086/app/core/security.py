from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import PurePosixPath

from app.core.config import Settings
from app.core.exceptions import AuthenticationError

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _parse_api_tokens(settings: Settings) -> dict[str, str]:
    try:
        raw_map = json.loads(settings.API_TOKENS_JSON)
    except json.JSONDecodeError as exc:
        raise AuthenticationError("Invalid API token configuration") from exc

    if not isinstance(raw_map, dict):
        raise AuthenticationError("Invalid API token configuration")

    token_hashes: dict[str, str] = {}
    for tenant_id, tokens in raw_map.items():
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            continue
        if isinstance(tokens, str):
            token_list = [tokens]
        elif isinstance(tokens, list):
            token_list = [t for t in tokens if isinstance(t, str) and t]
        else:
            continue
        for token in token_list:
            token_hashes[hash_token(token)] = tenant_id
    return token_hashes


def verify_bearer_token(auth_header: str | None, settings: Settings) -> str:
    if not auth_header:
        raise AuthenticationError("Missing Authorization header")

    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise AuthenticationError("Invalid Authorization header format")

    presented_hash = hash_token(parts[1].strip())
    token_map = _parse_api_tokens(settings)

    matched_tenant: str | None = None
    for expected_hash, tenant_id in token_map.items():
        if hmac.compare_digest(presented_hash, expected_hash):
            matched_tenant = tenant_id

    if matched_tenant is None:
        raise AuthenticationError("Invalid API token")
    return matched_tenant


def verify_gpu_signer_token(token: str | None, settings: Settings) -> None:
    if not token or not token.strip():
        raise AuthenticationError("Missing X-GPU-Signer-Token header")

    presented = token.strip()
    valid_tokens = [t.strip() for t in settings.GPU_SIGNER_TOKENS.split(",") if t.strip()]
    matched = False
    for expected in valid_tokens:
        if hmac.compare_digest(presented, expected):
            matched = True
    if not matched:
        raise AuthenticationError("Invalid GPU signer token")


def sanitize_filename(name: str) -> str:
    if not name:
        return "document.pdf"
    normalized = name.replace("\\", "/").strip()
    base = PurePosixPath(normalized).name
    cleaned = _CONTROL_CHARS_RE.sub("", base)
    cleaned = _UNSAFE_FILENAME_RE.sub("_", cleaned).strip(" .")
    if not cleaned:
        return "document.pdf"
    if len(cleaned) > 255:
        if cleaned.lower().endswith(".pdf"):
            cleaned = cleaned[:251] + ".pdf"
        else:
            cleaned = cleaned[:255]
    return cleaned
