from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import Settings, get_settings
from app.core.security import verify_bearer_token, verify_gpu_signer_token
from app.services.admission import AdmissionController
from app.services.outbox import OutboxService
from app.storage import StorageBackend, get_storage_backend

_bearer_scheme = HTTPBearer(auto_error=False)


def get_app_settings() -> Settings:
    return get_settings()


def get_current_tenant(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    settings: Settings = Depends(get_app_settings),
) -> str:
    raw_header = request.headers.get("authorization")
    if raw_header is not None:
        return verify_bearer_token(raw_header, settings)
    if credentials is not None:
        return verify_bearer_token(f"{credentials.scheme} {credentials.credentials}", settings)
    return verify_bearer_token(None, settings)


def require_gpu_signer(
    x_gpu_signer_token: Annotated[str | None, Header(alias="X-GPU-Signer-Token")] = None,
    settings: Settings = Depends(get_app_settings),
) -> None:
    verify_gpu_signer_token(x_gpu_signer_token, settings)


def get_admission_controller(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> AdmissionController:
    admission = getattr(request.app.state, "admission", None)
    if admission is None:
        admission = AdmissionController(settings)
        request.app.state.admission = admission
    return admission


def get_storage(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> StorageBackend:
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        storage = get_storage_backend(settings)
        request.app.state.storage = storage
    return storage


def get_outbox_service(
    request: Request,
    settings: Settings = Depends(get_app_settings),
) -> OutboxService:
    outbox = getattr(request.app.state, "outbox", None)
    if outbox is None:
        outbox = OutboxService(settings)
        request.app.state.outbox = outbox
    return outbox
