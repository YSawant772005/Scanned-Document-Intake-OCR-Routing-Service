from __future__ import annotations


class AP0086Error(Exception):
    """Base application exception with HTTP status metadata."""

    status_code: int = 500
    error_code: str = "internal_error"

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        if status_code is not None:
            self.status_code = status_code


class AuthenticationError(AP0086Error):
    status_code = 401
    error_code = "authentication_failed"


class AuthorizationError(AP0086Error):
    status_code = 403
    error_code = "forbidden"


class NotFoundError(AP0086Error):
    status_code = 404
    error_code = "not_found"


class ConflictError(AP0086Error):
    status_code = 409
    error_code = "conflict"


class PayloadTooLargeError(AP0086Error):
    status_code = 413
    error_code = "payload_too_large"


class UnsupportedMediaTypeError(AP0086Error):
    status_code = 415
    error_code = "unsupported_media_type"


class UploadTimeoutError(AP0086Error):
    status_code = 408
    error_code = "upload_timeout"


class RateLimitExceededError(AP0086Error):
    status_code = 429
    error_code = "rate_limit_exceeded"

    def __init__(self, message: str = "Rate limit exceeded", *, retry_after: int = 1) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class CapacityExhaustedError(AP0086Error):
    status_code = 503
    error_code = "capacity_exhausted"

    def __init__(
        self, message: str = "Service capacity exhausted", *, retry_after: int = 5
    ) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class PDFValidationError(AP0086Error):
    status_code = 400
    error_code = "invalid_pdf"


class StorageError(AP0086Error):
    status_code = 503
    error_code = "storage_error"


class OCRExecutionError(AP0086Error):
    status_code = 500
    error_code = "ocr_execution_error"
