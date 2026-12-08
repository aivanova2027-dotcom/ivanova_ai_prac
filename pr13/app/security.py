import asyncio
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, time as datetime_time, timezone

from fastapi import Depends, HTTPException, Request

from .config import settings
from .errors import ProviderFailure
from .schemas import StoredBudget
from .storage import JsonFileStorage, Storage


lock = asyncio.Lock()
user_requests: dict[str, deque[float]] = defaultdict(deque)
daily_request_count = 0
daily_provider_call_count = 0
usage_day: str | None = None


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def get_storage(request: Request) -> Storage:
    storage = getattr(request.app.state, "storage", None)
    if storage is None:
        storage = JsonFileStorage(settings.data_dir)
        request.app.state.storage = storage
    return storage


def initialize_budget(storage: Storage | None = None) -> None:
    """Load persisted daily request and upstream-call usage before serving requests."""
    global daily_request_count, daily_provider_call_count, usage_day

    today = _today()
    try:
        budget = (storage or JsonFileStorage(settings.data_dir)).load_budget(today)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError("Could not initialize the daily request budget") from exc
    daily_request_count = budget.requests
    daily_provider_call_count = budget.provider_calls
    usage_day = today


async def reserve_provider_call(storage: Storage) -> None:
    global daily_provider_call_count, daily_request_count, usage_day

    today = _today()
    async with lock:
        if usage_day != today:
            try:
                budget = storage.load_budget(today)
            except (OSError, RuntimeError) as exc:
                raise ProviderFailure("storage_unavailable", "Daily budget state is unavailable", True) from exc
            daily_request_count = budget.requests
            daily_provider_call_count = budget.provider_calls
            usage_day = today
            user_requests.clear()
        if daily_provider_call_count >= settings.daily_provider_calls:
            now = datetime.now(timezone.utc)
            tomorrow = datetime.combine(now.date(), datetime_time.min, timezone.utc).timestamp() + 86400
            retry_after = str(max(1, int(tomorrow - now.timestamp())))
            raise ProviderFailure(
                "budget_exhausted",
                "Денний ліміт викликів провайдера вичерпано",
                False,
                retry_after,
            )
        next_count = daily_provider_call_count + 1
        try:
            storage.save_budget(
                StoredBudget(date=today, requests=daily_request_count, provider_calls=next_count)
            )
        except OSError as exc:
            raise ProviderFailure("storage_unavailable", "Could not persist provider-call budget", True) from exc
        daily_provider_call_count = next_count


async def check_demo_token(request: Request) -> None:
    supplied_token = request.headers.get("X-Demo-Token", "")
    expected_token = settings.demo_token.get_secret_value()
    if not secrets.compare_digest(supplied_token, expected_token):
        raise HTTPException(status_code=401, detail="Invalid or missing X-Demo-Token")


async def check_request_limit(
    request: Request,
    _: None = Depends(check_demo_token),
    storage: Storage = Depends(get_storage),
) -> str:
    global daily_request_count, daily_provider_call_count, usage_day

    if not settings.ai_enabled:
        raise HTTPException(status_code=503, detail="AI functionality is temporarily disabled")

    client_ip = request.client.host if request.client else "unknown"
    today = _today()
    now = time.monotonic()

    async with lock:
        if usage_day != today:
            try:
                budget = storage.load_budget(today)
            except (OSError, RuntimeError) as exc:
                raise ProviderFailure("storage_unavailable", "Daily budget state is unavailable", True) from exc
            daily_request_count = budget.requests
            daily_provider_call_count = budget.provider_calls
            usage_day = today
            user_requests.clear()

        if daily_request_count >= settings.daily_budget_requests:
            raise HTTPException(status_code=429, detail="Денний бюджет вичерпано")

        requests = user_requests[client_ip]
        while requests and requests[0] <= now - 60:
            requests.popleft()
        if len(requests) >= settings.rate_limit_per_min:
            raise HTTPException(
                status_code=429,
                detail="Per-user request limit exceeded",
                headers={"Retry-After": "60"},
            )

        new_count = daily_request_count + 1
        try:
            storage.save_budget(
                StoredBudget(date=today, requests=new_count, provider_calls=daily_provider_call_count)
            )
        except OSError as exc:
            raise ProviderFailure("storage_unavailable", "Could not persist daily budget state", True) from exc

        requests.append(now)
        daily_request_count = new_count

    return client_ip
