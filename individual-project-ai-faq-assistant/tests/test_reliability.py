import asyncio
import json
import logging
import os
import time
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DEMO_TOKEN", "test-demo-token")

from app import security
from app.config import Settings, configure_logging, settings
from app.errors import ProviderFailure
from app.main import app
from app.providers import MockProvider
from app.reliability import CircuitBreaker, ReliabilityRuntime, TTLCache, runtime
from app.schemas import ProviderRequest, ProviderResult
from app.security import reserve_provider_call
from app.service import ClassificationService
from app.storage import InMemoryStorage, JsonFileStorage


@pytest.fixture(autouse=True)
def reset_reliability(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    app.state.storage = JsonFileStorage(tmp_path)
    security.user_requests.clear()
    security.daily_request_count = 0
    security.daily_provider_call_count = 0
    security.usage_day = None
    runtime.reset()
    yield
    runtime.reset()


def test_cache_is_owner_scoped_and_can_be_bypassed() -> None:
    class CountingProvider(MockProvider):
        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def classify(self, request: ProviderRequest) -> ProviderResult:
            self.calls += 1
            return await super().classify(request)

    provider = CountingProvider()
    reliability = ReliabilityRuntime()
    service = ClassificationService(provider, "v1.0", reliability)

    async def exercise():
        first = await service.classify("Дякую за чудовий сервіс!", "cache-1", owner="alice")
        hit = await service.classify("Дякую за чудовий сервіс!", "cache-2", owner="alice")
        other_owner = await service.classify("Дякую за чудовий сервіс!", "cache-3", owner="bob")
        bypass = await service.classify(
            "Дякую за чудовий сервіс!", "cache-4", owner="alice", bypass_cache=True
        )
        return first, hit, other_owner, bypass

    first, hit, other_owner, bypass = asyncio.run(exercise())
    assert first.provider == other_owner.provider == bypass.provider == "mock"
    assert hit.provider == "cache"
    assert provider.calls == 3


def test_ttl_cache_expires_entries_and_enforces_capacity() -> None:
    cache = TTLCache(ttl_seconds=0.01, max_entries=1)
    cache.put("first", {"value": "one"})
    assert cache.get("first") == {"value": "one"}
    cache.put("second", {"value": "two"})
    assert cache.get("first") is None
    assert cache.get("second") == {"value": "two"}
    time.sleep(0.02)
    assert cache.get("second") is None


def test_network_retry_is_bounded_and_auth_does_not_count_as_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "retry_max_attempts", 2)
    monkeypatch.setattr(settings, "retry_base_delay_seconds", 0)

    class RetryProvider:
        name = "openai"
        model = "test-model"
        networked = True

        def __init__(self) -> None:
            self.calls = 0

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.calls += 1
            if self.calls == 1:
                raise ProviderFailure("provider_unavailable", "offline", True, "0")
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Перевіримо інформацію щодо доставки.",
                insufficient_data=False,
            )

    provider = RetryProvider()
    reliability = ReliabilityRuntime()
    reserved_calls = 0

    async def reserve() -> None:
        nonlocal reserved_calls
        reserved_calls += 1

    result = asyncio.run(
        ClassificationService(provider, "v1.0", reliability, reserve).classify(
            "Де моя посилка?", "transient-retry"
        )
    )
    assert provider.calls == reserved_calls == 2
    assert result.category == "Доставка"
    assert reliability.breaker.state == "closed"

    class AuthFailure(RetryProvider):
        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.calls += 1
            raise ProviderFailure("provider_auth", "authentication rejected", False)

    auth_provider = AuthFailure()
    with pytest.raises(ProviderFailure) as error:
        asyncio.run(
            ClassificationService(auth_provider, "v1.0", reliability).classify(
                "Де моя посилка?", "auth-failure", owner="auth-test-owner"
            )
        )
    assert error.value.kind == "provider_auth"
    assert auth_provider.calls == 1
    assert reliability.breaker.failures == 0
    with pytest.raises(ProviderFailure):
        asyncio.run(
            ClassificationService(auth_provider, "v1.0", reliability).classify(
                "Де моя посилка?", "auth-failure-again", owner="auth-test-owner"
            )
        )
    assert auth_provider.calls == 2


def test_circuit_breaker_transitions_and_health_does_not_call_provider() -> None:
    breaker = CircuitBreaker(failure_threshold=2, recovery_seconds=60)
    breaker.record_failure()
    breaker.record_failure()
    assert breaker.state == "open"
    with pytest.raises(ProviderFailure) as error:
        breaker.allow_request()
    assert error.value.kind == "circuit_open"

    breaker.opened_at -= 61
    breaker.allow_request()
    assert breaker.state == "half_open"
    breaker.record_success()
    assert breaker.state == "closed"

    runtime.breaker.state = "open"
    response = TestClient(app).get("/health")
    assert response.status_code == 200
    assert response.json()["provider_circuit"] == "open"


def test_daily_provider_call_limit_is_persisted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_provider_calls", 1)
    storage = InMemoryStorage()
    security.initialize_budget(storage)

    asyncio.run(reserve_provider_call(storage))
    with pytest.raises(ProviderFailure) as error:
        asyncio.run(reserve_provider_call(storage))

    assert error.value.kind == "budget_exhausted"
    assert storage.budget.provider_calls == 1


def test_request_id_is_forwarded_and_cache_is_marked() -> None:
    client = TestClient(app)
    trace_id = "d321d403-973e-4e16-a332-9f2d9fab7cb1"
    headers = {"X-Demo-Token": settings.demo_token.get_secret_value(), "X-Request-ID": trace_id}
    payload = {"text": "Дякую за чудовий сервіс!"}

    first = client.post("/api/classify", json=payload, headers=headers)
    second = client.post("/api/classify", json=payload, headers=headers)
    assert first.headers["x-request-id"] == trace_id
    assert second.headers["x-request-id"] == trace_id
    assert first.headers["x-cache"] == "MISS"
    assert second.headers["x-cache"] == "HIT"
    assert second.json()["provider"] == "cache"

    bypass = client.post(
        "/api/classify", json=payload, headers={**headers, "X-Cache-Bypass": "true"}
    )
    assert bypass.headers["x-cache"] == "BYPASS"
    assert bypass.json()["provider"] == "mock"

    invalid_id = client.post(
        "/api/classify",
        json=payload,
        headers={**headers, "X-Request-ID": "customer@example.com"},
    )
    generated_id = invalid_id.headers["x-request-id"]
    assert str(uuid.UUID(generated_id)) == generated_id
    assert generated_id != "customer@example.com"


def test_json_log_formatter_omits_raw_text_secrets_and_paths() -> None:
    from app.config import JsonLinesFormatter

    record = logging.makeLogRecord({
        "name": "app.test",
        "levelname": "INFO",
        "created": 1_800_000_000.0,
        "msg": "private customer message and API key",
        "event": "classification_completed",
        "request_id": "trace-1",
        "provider": "mock",
        "text": "Користувач 1234567890",
        "api_key": "secret-test-value",
        "path": "C:\\private\\file",
    })
    line = JsonLinesFormatter().format(record)
    payload = json.loads(line)
    assert payload["event"] == "classification_completed"
    assert payload["request_id"] == "trace-1"
    assert "private customer" not in line
    assert "1234567890" not in line
    assert "secret-test-value" not in line
    assert "C:\\private" not in line


def test_rotating_logs_are_external_and_repo_paths_are_rejected(tmp_path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    with pytest.raises(ValueError, match="LOG_FILE must be outside the repository"):
        Settings(_env_file=None, demo_token="test-token", log_file=repo_root / "local.log")

    target = tmp_path / "logs" / "app.jsonl"
    with patch("app.config.logging.basicConfig") as basic_config:
        configure_logging("production", target, max_bytes=128, backup_count=2)
    handler = basic_config.call_args.kwargs["handlers"][1]
    assert handler.baseFilename == str(target.resolve())
    assert handler.maxBytes == 128
    assert handler.backupCount == 2
    handler.close()


def test_api_unknown_error_is_generic_and_never_returns_exception_details(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenProvider:
        name = "mock"
        model = "mock-rules-v1"
        networked = False

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            raise RuntimeError("C:\\private\\secret-path api-key=do-not-show")

    monkeypatch.setattr("app.main.get_provider", lambda: BrokenProvider())
    response = TestClient(app, raise_server_exceptions=False).post(
        "/api/classify",
        json={"text": "Дякую за чудовий сервіс!"},
        headers={"X-Demo-Token": settings.demo_token.get_secret_value()},
    )
    assert response.status_code == 500
    assert response.json()["kind"] == "internal_error"
    assert response.json()["message"] == "An unexpected error occurred"
    assert "secret-path" not in response.text
    assert "do-not-show" not in response.text
    assert "secret-path" not in caplog.text
    assert "do-not-show" not in caplog.text
    assert not any(record.exc_info for record in caplog.records if record.name.startswith("app."))


def test_overall_deadline_is_reported_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_request_timeout_seconds", 0.02)

    class SlowProvider:
        name = "openai"
        model = "test-model"
        networked = True
        calls = 0

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.calls += 1
            await asyncio.sleep(0.1)
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Перевіримо інформацію щодо доставки.",
                insufficient_data=False,
            )

    provider = SlowProvider()
    with pytest.raises(ProviderFailure) as error:
        asyncio.run(
            ClassificationService(provider, "v1.0", ReliabilityRuntime()).classify(
                "Де моя посилка?", "deadline-test", owner="deadline-owner"
            )
        )
    assert error.value.kind == "request_timeout"
    assert provider.calls == 1


def test_provider_semaphore_limits_parallel_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    class ConcurrentProvider:
        name = "openai"
        model = "test-model"
        networked = True

        def __init__(self) -> None:
            self.active = 0
            self.maximum_active = 0

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
            await asyncio.sleep(0.01)
            self.active -= 1
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Перевіримо інформацію щодо доставки.",
                insufficient_data=False,
            )

    provider = ConcurrentProvider()
    reliability = ReliabilityRuntime()
    reliability.semaphore = asyncio.Semaphore(1)
    service = ClassificationService(provider, "v1.0", reliability)

    async def exercise():
        return await asyncio.gather(
            service.classify("Де моя посилка?", "parallel-one", owner="one"),
            service.classify("Коли прибуде доставка?", "parallel-two", owner="two"),
        )

    asyncio.run(exercise())
    assert provider.maximum_active == 1
