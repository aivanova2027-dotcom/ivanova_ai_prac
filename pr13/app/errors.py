from typing import Literal


ErrorKind = Literal[
    "validation_error",
    "unauthorized",
    "rate_limited",
    "budget_exhausted",
    "ai_disabled",
    "provider_timeout",
    "provider_rate_limit",
    "provider_auth",
    "provider_rejected",
    "provider_unavailable",
    "provider_invalid_json",
    "provider_mid_stream",
    "invalid_output",
    "request_timeout",
    "circuit_open",
    "storage_unavailable",
    "not_found",
    "internal_error",
]


class ProviderFailure(Exception):
    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        retryable: bool = False,
        retry_after: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retryable = retryable
        self.retry_after = retry_after
