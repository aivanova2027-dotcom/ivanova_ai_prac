import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from .config import settings
from .errors import ProviderFailure
from .init_data import initialize_demo_data
from .prompting import load_prompt
from .providers import MockProvider, get_provider
from .schemas import ClassifyRequest, ClassifyResponse, ErrorResponse, HealthResponse
from .security import check_request_limit, get_storage, initialize_budget, reserve_provider_call
from .service import ClassificationService
from .reliability import runtime
from .storage import JsonFileStorage


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    storage = JsonFileStorage(settings.data_dir)
    application.state.storage = storage
    initialize_demo_data(storage)
    initialize_budget(storage)
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-Demo-Token", "X-Request-ID", "X-Cache-Bypass"],
    expose_headers=["X-Request-ID", "X-Cache"],
)
ROOT = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)


def selected_model_name() -> str:
    if settings.ai_provider == "mock":
        return MockProvider.model
    if settings.ai_provider == "recorded" and settings.recorded_mode == "replay":
        return "recorded-fixtures-v1"
    return settings.llm_model


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    supplied_id = request.headers.get("X-Request-ID", "")
    try:
        request_id = str(uuid.UUID(supplied_id))
    except ValueError:
        request_id = str(uuid.uuid4())
    request.state.request_id = request_id
    try:
        response = await call_next(request)
    except Exception:
        logger.error(
            "Unhandled request error",
            extra={"event": "unhandled_error", "request_id": request_id, "kind": "internal_error"},
        )
        response = JSONResponse(
            status_code=500,
            content=error_payload(request, "internal_error", "An unexpected error occurred", False),
        )
    response.headers["X-Request-ID"] = request_id
    return response


def error_payload(
    request: Request,
    kind: str,
    message: str,
    retryable: bool,
    field_errors: list[str] | None = None,
) -> dict:
    return ErrorResponse(
        kind=kind,
        message=message,
        retryable=retryable,
        request_id=getattr(request.state, "request_id", "unknown"),
        field_errors=field_errors or [],
    ).model_dump(exclude_defaults=True)


@app.exception_handler(ProviderFailure)
async def provider_failure_handler(request: Request, exc: ProviderFailure) -> JSONResponse:
    status_code = {
        "provider_timeout": 504,
        "provider_rate_limit": 503,
        "provider_unavailable": 503,
        "provider_invalid_json": 502,
        "provider_mid_stream": 502,
        "provider_auth": 502,
        "provider_rejected": 502,
        "invalid_output": 502,
        "request_timeout": 504,
        "circuit_open": 503,
        "storage_unavailable": 503,
        "budget_exhausted": 429,
    }.get(exc.kind, 502)
    logger.warning(
        "Provider failure",
        extra={"event": "provider_failure", "request_id": request.state.request_id, "kind": exc.kind},
    )
    headers = {"Retry-After": exc.retry_after} if exc.retry_after else None
    return JSONResponse(
        status_code=status_code,
        content=error_payload(request, exc.kind, exc.message, exc.retryable),
        headers=headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    field_errors = []
    for error in exc.errors():
        location = error.get("loc", ())
        field = str(location[-1]) if location else "request"
        error_type = error.get("type", "")
        context = error.get("ctx", {})
        if field == "text" and error_type == "string_too_short":
            message = f"Введіть щонайменше {context.get('min_length', 'дозволену кількість')} символів."
        elif field == "text" and error_type == "string_too_long":
            message = f"Скоротіть текст до {context.get('max_length', 'дозволеної довжини')} символів."
        else:
            message = "Перевірте формат цього поля."
        field_errors.append(f"{field}: {message}")
    logger.warning(
        "Request validation failed",
        extra={"event": "validation_error", "request_id": request.state.request_id, "kind": "validation_error", "status_code": 422},
    )
    return JSONResponse(
        status_code=422,
        content=error_payload(
            request,
            "validation_error",
            "Перевірте введені дані.",
            False,
            field_errors,
        ),
    )


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = str(exc.detail)
    if exc.status_code in (401, 403):
        kind, message, retryable = "unauthorized", "Authentication required", False
    elif exc.status_code == 429:
        kind = "budget_exhausted" if "бюджет" in detail.casefold() else "rate_limited"
        message, retryable = detail, True
    elif exc.status_code == 503 and "disabled" in detail.casefold():
        kind, message, retryable = "ai_disabled", detail, False
    elif exc.status_code == 404:
        kind, message, retryable = "not_found", "Resource not found", False
    else:
        kind = "internal_error"
        message = "An unexpected error occurred" if exc.status_code >= 500 else "Request failed"
        retryable = False

    logger.warning(
        "HTTP request rejected",
        extra={
            "event": "http_error",
            "request_id": request.state.request_id,
            "kind": kind,
            "status_code": exc.status_code,
        },
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=error_payload(request, kind, message, retryable),
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, _: Exception) -> JSONResponse:
    logger.error(
        "Unhandled request error",
        extra={"event": "unhandled_error", "request_id": request.state.request_id, "kind": "internal_error"},
    )
    return JSONResponse(
        status_code=500,
        content=error_payload(request, "internal_error", "An unexpected error occurred", False),
    )


@app.get("/health", response_model=HealthResponse)
@app.get("/api/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    try:
        storage = get_storage(request)
        storage_ready = storage.health_check()
        try:
            load_prompt(settings.prompt_version)
            prompt_ready = True
        except (OSError, ValueError):
            prompt_ready = False
        if not storage_ready or not prompt_ready:
            raise RuntimeError("Readiness dependency is unavailable")
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=503, detail="Application is not ready") from None

    is_mock = settings.ai_provider == "mock"
    is_recorded = settings.ai_provider == "recorded"
    return HealthResponse(
        status="ready",
        version=settings.app_commit,
        provider=settings.ai_provider,
        model=selected_model_name(),
        mode="mock" if is_mock else "recorded" if is_recorded else "real",
        storage=f"{storage.kind}:ready",
        additional_component="faq_context:ready",
        provider_circuit=runtime.breaker.state,
    )


@app.get("/version")
def version() -> dict:
    return {
        "commit": settings.app_commit,
        "model": selected_model_name(),
        "prompt_version": settings.prompt_version,
        "provider": settings.ai_provider,
    }


@app.post("/api/classify", response_model=ClassifyResponse)
async def classify(
    payload: ClassifyRequest,
    request: Request,
    response: Response,
    _user: str = Depends(check_request_limit),
) -> ClassifyResponse:
    provider = get_provider()
    storage = get_storage(request)
    service = ClassificationService(
        provider,
        settings.prompt_version,
        before_provider_call=lambda: reserve_provider_call(storage),
    )
    bypass_cache = request.headers.get("X-Cache-Bypass", "").casefold() == "true"
    try:
        result = await service.classify(
            payload.text,
            request.state.request_id,
            owner=_user,
            bypass_cache=bypass_cache,
        )
        response.headers["X-Cache"] = "BYPASS" if bypass_cache else "HIT" if result.provider == "cache" else "MISS"
        logger.info(
            "Classification completed",
            extra={
                "event": "classification_completed",
                "request_id": request.state.request_id,
                "provider": result.provider,
                "model": result.model,
                "category": result.category,
                "sentiment": result.sentiment,
                "cache": response.headers["X-Cache"],
            },
        )
        return result
    except ProviderFailure:
        raise
    except HTTPException:
        raise
    except TimeoutError as exc:
        failure = ProviderFailure("provider_timeout", "The model provider timed out", True)
        raise failure from exc


@app.get("/")
def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")
