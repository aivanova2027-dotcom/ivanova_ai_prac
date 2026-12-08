import asyncio
import json
import logging
import os
import sys
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError

os.environ.setdefault("DEMO_TOKEN", "test-demo-token")

from app import security
from app.config import Settings, configure_logging, settings
from app.init_data import DEMO_DATA, initialize_demo_data
from app.main import app
from app.providers import PROMPTS, MockProvider, RealLLMProvider
from app.errors import ProviderFailure
from app.prompting import load_prompt, provider_json_schema, render_provider_instruction
from app.recorded import RecordedProvider
from app.schemas import ProviderRequest, ProviderResult
from app.service import ClassificationService
from app.storage import InMemoryStorage, JsonFileStorage


client = TestClient(app)
AUTH_HEADERS = {"X-Demo-Token": settings.demo_token.get_secret_value()}


@pytest.fixture(autouse=True)
def reset_security_state(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    app.state.storage = JsonFileStorage(tmp_path)
    security.user_requests.clear()
    security.daily_request_count = 0
    security.daily_provider_call_count = 0
    security.usage_day = None
    from app.reliability import runtime
    runtime.reset()
    yield
    security.user_requests.clear()
    security.daily_request_count = 0
    security.daily_provider_call_count = 0
    security.usage_day = None
    runtime.reset()


def test_settings_secret_and_provider_key_validation() -> None:
    assert isinstance(settings.demo_token, SecretStr)
    assert settings.demo_token.get_secret_value() not in repr(settings.demo_token)
    with pytest.raises(ValidationError, match="LLM_API_KEY is required"):
        Settings(ai_provider="openai", llm_api_key=None, demo_token="test-token")


def test_recorded_replay_needs_no_key_but_real_recording_does() -> None:
    replay = Settings(
        _env_file=None,
        ai_provider="recorded",
        recorded_mode="replay",
        demo_token="test-token",
    )
    assert replay.llm_api_key is None

    with pytest.raises(ValidationError, match="LLM_API_KEY is required"):
        Settings(
            _env_file=None,
            ai_provider="recorded",
            recorded_mode="passthrough",
            recorded_upstream="openai",
            demo_token="test-token",
        )


def test_demo_token_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_TOKEN", raising=False)
    with pytest.raises(ValidationError, match="demo_token"):
        Settings(_env_file=None, ai_provider="mock")


def test_production_logging_uses_stdout_without_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    with patch("app.config.logging.basicConfig") as basic_config:
        configure_logging("production")

    kwargs = basic_config.call_args.kwargs
    assert kwargs["level"] == logging.INFO
    assert kwargs["handlers"][0].stream is sys.stdout


def test_platform_commit_environment_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_COMMIT", raising=False)
    monkeypatch.setenv("RENDER_GIT_COMMIT", "deploy-sha")
    config = Settings(_env_file=None, demo_token="test-token")
    assert config.app_commit == "deploy-sha"


def test_ui_states_are_accessible_and_use_openapi_constraints() -> None:
    page = client.get("/").text
    spec = client.get("/openapi.json").json()
    text_rules = spec["components"]["schemas"]["ClassifyRequest"]["properties"]["text"]

    assert text_rules["minLength"] == 5
    assert text_rules["maxLength"] == 2000
    assert "fetch('/openapi.json')" in page
    assert 'label for="text"' in page
    assert 'aria-describedby="text-help text-error"' in page
    assert 'aria-live="polite"' in page
    assert 'aria-busy="false"' in page
    assert 'id="empty-state"' in page
    assert 'id="retry"' in page
    assert 'id="copy-request-id"' in page
    assert "innerHTML" not in page
    assert "textContent = data.draft_reply" in page


def test_ui_validation_error_identifies_text_field_and_preserves_input() -> None:
    response = client.post("/api/classify", json={"text": "аб"}, headers=AUTH_HEADERS)

    assert response.status_code == 422
    assert response.json()["field_errors"] == ["text: Введіть щонайменше 5 символів."]
    assert response.json()["request_id"] == response.headers["x-request-id"]


def test_ui_success_path_displays_untrusted_output_as_text_only(monkeypatch: pytest.MonkeyPatch) -> None:
    dangerous_draft = "<img src=x onerror=alert(1)> Вітаю, ми допоможемо розібратися з вашим питанням."

    class SafeTextProvider:
        name = "openai"
        model = "test-model"

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            return ProviderResult(
                category="Техпідтримка",
                sentiment="Нейтральна",
                draft_reply=dangerous_draft,
                insufficient_data=False,
            )

    monkeypatch.setattr("app.main.get_provider", lambda: SafeTextProvider())
    response = client.post(
        "/api/classify",
        json={"text": "Питання про помилку 1"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["draft_reply"] == dangerous_draft
    page = client.get("/").text
    assert "innerHTML" not in page
    assert "textContent = data.draft_reply" in page


def test_ui_reports_insufficient_data_state() -> None:
    response = client.post(
        "/api/classify",
        json={"text": "Незрозуміле питання без контексту"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["insufficient_data"] is True
    assert response.json()["category"] == "Інше"


def test_health_version_and_homepage_are_public() -> None:
    health_response = client.get("/health")
    assert health_response.status_code == 200
    assert health_response.json() == {
        "status": "ready",
        "version": settings.app_commit,
        "provider": "mock",
        "model": MockProvider.model,
        "mode": "mock",
        "storage": "json:ready",
        "additional_component": "faq_context:ready",
        "provider_circuit": "closed",
    }
    assert client.get("/api/health").json() == health_response.json()
    version_response = client.get("/version")
    assert version_response.status_code == 200
    assert version_response.json() == {
        "commit": settings.app_commit,
        "model": MockProvider.model,
        "prompt_version": settings.prompt_version,
        "provider": settings.ai_provider,
    }
    assert client.get("/").status_code == 200


def test_health_fails_when_prompt_version_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "prompt_version", "unknown")
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["kind"] == "internal_error"


def test_health_fails_when_storage_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app.state.storage, "health_check", lambda: False)
    response = client.get("/health")
    assert response.status_code == 503


def test_demo_and_budget_initialization_is_idempotent() -> None:
    demo_file = settings.data_dir / "demo.json"
    budget_file = settings.data_dir / "budget.json"

    assert initialize_demo_data() == DEMO_DATA
    initial_demo = demo_file.read_text(encoding="utf-8")
    initial_budget = budget_file.read_text(encoding="utf-8")

    custom_demo = {"categories": ["Custom"], "examples": {"custom": "preserve this"}}
    demo_file.write_text(json.dumps(custom_demo), encoding="utf-8")
    budget_file.write_text('{"date":"2000-01-01","requests":7}', encoding="utf-8")
    assert initialize_demo_data() == custom_demo
    assert demo_file.read_text(encoding="utf-8") == json.dumps(custom_demo)
    assert budget_file.read_text(encoding="utf-8") == '{"date":"2000-01-01","requests":7}'
    assert initial_demo
    assert initial_budget


def test_mock_classification(caplog: pytest.LogCaptureFixture) -> None:
    private_text = "Дякую, внутрішній номер 12345!"
    caplog.set_level(logging.INFO, logger="app.main")
    response = client.post(
        "/api/classify",
        json={"text": private_text},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "category": "Подяка",
        "sentiment": "Позитивна",
        "draft_reply": "Дякуємо за теплі слова! Раді, що вам усе сподобалося, і будемо раді допомогти знову.",
        "insufficient_data": False,
        "provider": "mock",
        "model": "mock-rules-v1",
    }
    assert "Classification completed" in caplog.text
    assert any(getattr(record, "provider", None) == "mock" for record in caplog.records)
    assert private_text not in caplog.text
    assert settings.demo_token.get_secret_value() not in caplog.text


def test_mock_classifies_support_and_return_keywords() -> None:
    provider = MockProvider()
    support = asyncio.run(
        provider.classify(ProviderRequest(text="Застосунок зовсім не працює", prompt_version="v1.0", request_id="test"))
    )
    refund = asyncio.run(
        provider.classify(ProviderRequest(text="Хочу оформити повернення покупки", prompt_version="v1.0", request_id="test"))
    )

    assert support.category == "Техпідтримка"
    assert support.sentiment == "Негативна"
    assert refund.category == "Оплата"


@pytest.mark.parametrize("token", [None, "wrong-token"])
def test_classification_requires_demo_token(token: str | None) -> None:
    headers = {"X-Demo-Token": token} if token is not None else {}
    response = client.post("/api/classify", json={"text": "Як змінити пароль?"}, headers=headers)
    assert response.status_code in (401, 403)


def test_rate_limit_per_minute_uses_client_ip_not_user_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "rate_limit_per_min", 1)
    payload = {"text": "Як змінити пароль?"}

    first = client.post(
        "/api/classify", json=payload, headers={**AUTH_HEADERS, "X-User-ID": "first-user"}
    )
    second = client.post(
        "/api/classify", json=payload, headers={**AUTH_HEADERS, "X-User-ID": "different-user"}
    )
    assert first.status_code == 200
    assert second.status_code == 429
    assert second.headers["retry-after"] == "60"


def test_daily_request_limit_is_persisted_to_data_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "daily_budget_requests", 1)
    payload = {"text": "Як змінити пароль?"}

    assert client.post("/api/classify", json=payload, headers=AUTH_HEADERS).status_code == 200
    budget_file = settings.data_dir / "budget.json"
    assert budget_file.exists()
    assert json.loads(budget_file.read_text(encoding="utf-8")) == {
        "date": security._today(),
        "requests": 1,
        "provider_calls": 0,
    }

    security.daily_request_count = 0
    security.usage_day = None
    response = client.post("/api/classify", json=payload, headers=AUTH_HEADERS)
    assert response.status_code == 429
    assert response.json()["kind"] == "budget_exhausted"
    assert response.json()["message"] == "Денний бюджет вичерпано"


def test_startup_restores_daily_budget_from_file() -> None:
    budget_file = settings.data_dir / "budget.json"
    budget_file.write_text(
        json.dumps({"date": security._today(), "requests": 3}),
        encoding="utf-8",
    )

    with TestClient(app) as startup_client:
        assert startup_client.get("/health").status_code == 200

    assert security.daily_request_count == 3
    assert security.usage_day == security._today()


def test_corrupt_daily_budget_fails_closed() -> None:
    budget_file = settings.data_dir / "budget.json"
    budget_file.write_text("not-json", encoding="utf-8")

    response = client.post(
        "/api/classify",
        json={"text": "Як змінити пароль?"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 503
    assert response.json()["kind"] == "storage_unavailable"


def test_ai_can_be_disabled_without_stopping_service(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ai_enabled", False)

    assert client.get("/api/health").status_code == 200
    response = client.post(
        "/api/classify",
        json={"text": "Як змінити пароль?"},
        headers=AUTH_HEADERS,
    )
    assert response.status_code == 503
    assert response.json()["kind"] == "ai_disabled"
    assert response.json()["message"] == "AI functionality is temporarily disabled"
    assert security.daily_request_count == 0
    assert not (settings.data_dir / "budget.json").exists()


def test_cors_uses_configured_origin() -> None:
    response = client.options(
        "/api/classify",
        headers={
            "Origin": "http://localhost:8000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-demo-token,content-type",
        },
    )
    assert response.headers["access-control-allow-origin"] == "http://localhost:8000"


@pytest.mark.parametrize("text", ["", "аб"])
def test_validation_rejects_text_shorter_than_five_characters(text: str) -> None:
    response = client.post("/api/classify", json={"text": text}, headers=AUTH_HEADERS)
    assert response.status_code == 422
    assert response.json()["kind"] == "validation_error"
    assert response.json()["retryable"] is False


def test_validation_rejects_text_longer_than_2000_characters() -> None:
    response = client.post("/api/classify", json={"text": "x" * 2001}, headers=AUTH_HEADERS)
    assert response.status_code == 422
    assert response.json()["kind"] == "validation_error"


def test_validation_accepts_minimum_and_maximum_text_lengths() -> None:
    for text in ("12345", "x" * 2000):
        response = client.post("/api/classify", json={"text": text}, headers=AUTH_HEADERS)
        assert response.status_code == 200


@pytest.mark.parametrize(
    ("ai_provider", "llm_response"),
    [
        (
            "openai",
            {"choices": [{"message": {"content": '{"category":"Оплата","sentiment":"Нейтральна","draft_reply":"Уточніть номер замовлення.","insufficient_data":false}'}}]},
        ),
        (
            "gemini",
            {"candidates": [{"content": {"parts": [{"text": '{"category":"Доставка","sentiment":"Негативна","draft_reply":"Перепрошуємо за затримку.","insufficient_data":false}'}]}}]},
        ),
    ],
)
def test_real_provider_parses_json_and_adds_provider_metadata(
    monkeypatch: pytest.MonkeyPatch,
    ai_provider: str,
    llm_response: dict,
) -> None:
    monkeypatch.setattr(settings, "ai_provider", ai_provider)
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("unit-test-key"))
    monkeypatch.setattr(settings, "llm_model", "test-model")
    monkeypatch.setattr(settings, "prompt_version", "v1.0")
    requests: list[dict] = []
    captured_headers: list[dict[str, str]] = []

    class FakeResponse:
        status_code = 200

        def json(self) -> dict:
            return llm_response

    class FakeAsyncClient:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def post(self, url: str, **kwargs: object) -> FakeResponse:
            requests.append({"url": url, **kwargs})
            headers = kwargs["headers"]
            if ai_provider == "openai":
                assert headers["Authorization"] == f"Bearer {settings.llm_api_key.get_secret_value()}"
                captured_headers.append({"Authorization": headers["Authorization"]})
            return FakeResponse()

    monkeypatch.setattr("app.providers.httpx.AsyncClient", FakeAsyncClient)
    provider = RealLLMProvider()
    result = asyncio.run(
        ClassificationService(provider, "v1.0").classify(
            "Перевірте, будь ласка, моє замовлення",
            "test-request-id",
        )
    )

    assert result.provider == ai_provider
    assert result.model == "test-model"
    assert result.category in {"Оплата", "Доставка"}
    sent_payload = requests[0]["json"]
    sent_headers = requests[0]["headers"]
    if ai_provider == "openai":
        assert sent_payload["temperature"] == 0.2
        assert sent_payload["max_tokens"] == 350
        assert sent_payload["response_format"]["type"] == "json_schema"
        assert sent_payload["response_format"]["json_schema"]["strict"] is True
        assert sent_payload["messages"][0] == {"role": "system", "content": PROMPTS["v1.0"]}
        assert "<<<" in sent_payload["messages"][1]["content"]
        assert "Перевірте, будь ласка, моє замовлення" in sent_payload["messages"][1]["content"]
        assert captured_headers[0]["Authorization"] == "Bearer unit-test-key"
    else:
        assert sent_payload["generationConfig"]["temperature"] == 0.2
        assert sent_payload["generationConfig"]["maxOutputTokens"] == 350
        assert sent_payload["generationConfig"]["responseSchema"]["properties"]
        assert sent_payload["systemInstruction"]["parts"][0]["text"] == PROMPTS["v1.0"]
        assert "<<<" in sent_payload["contents"][0]["parts"][0]["text"]
        assert "Перевірте, будь ласка, моє замовлення" in sent_payload["contents"][0]["parts"][0]["text"]
        assert sent_headers["x-goog-api-key"] == settings.llm_api_key.get_secret_value()


@pytest.mark.parametrize(
    ("failure", "status_code", "expected_kind", "retryable"),
    [
        ("timeout", 200, "provider_timeout", True),
        ("http_error", 200, "provider_unavailable", True),
        (None, 429, "provider_rate_limit", True),
        (None, 503, "provider_unavailable", True),
        (None, 400, "provider_rejected", False),
    ],
)
def test_real_provider_maps_transport_and_status_failures(
    monkeypatch: pytest.MonkeyPatch,
    failure: str | None,
    status_code: int,
    expected_kind: str,
    retryable: bool,
) -> None:
    monkeypatch.setattr(settings, "llm_api_key", SecretStr("unit-test-key"))
    monkeypatch.setattr(settings, "llm_model", "test-model")

    class FakeResponse:
        def __init__(self, code: int) -> None:
            self.status_code = code
            self.headers = {"Retry-After": "17"}

    class FakeAsyncClient:
        def __init__(self, **_: object) -> None:
            pass

        async def __aenter__(self) -> "FakeAsyncClient":
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def post(self, *_: object, **__: object) -> FakeResponse:
            if failure == "timeout":
                raise httpx.TimeoutException("timeout")
            if failure == "http_error":
                raise httpx.ConnectError("offline")
            return FakeResponse(status_code)

    monkeypatch.setattr("app.providers.httpx.AsyncClient", FakeAsyncClient)
    request = ProviderRequest(text="Питання про оплату", prompt_version="v1.0", request_id="error-test")

    with pytest.raises(ProviderFailure) as error:
        asyncio.run(RealLLMProvider("openai").classify(request))

    assert error.value.kind == expected_kind
    assert error.value.retryable is retryable
    assert error.value.retry_after == ("17" if status_code == 429 else None)


def test_classification_service_runs_without_http() -> None:
    result = asyncio.run(
        ClassificationService(MockProvider(), "v1.0").classify(
            "Дякую за чудовий сервіс!",
            "service-test-id",
        )
    )

    assert result.category == "Подяка"
    assert result.sentiment == "Позитивна"
    assert result.provider == "mock"
    assert result.model == MockProvider.model
    assert result.insufficient_data is False


def test_prompt_template_renders_schema_without_model_call() -> None:
    spec = load_prompt("v1.0")
    rendered = render_provider_instruction(spec)
    schema = provider_json_schema()

    assert spec.temperature == 0.2
    assert spec.max_tokens == 350
    assert spec.schema_version == "v1.0"
    assert "<<<" in spec.system_instruction
    assert "JSON Schema" in rendered
    assert "insufficient_data" in schema["properties"]
    assert "insufficient_data" in schema["required"]


def test_context_escapes_user_supplied_delimiters() -> None:
    from app.context import build_context

    context = build_context("Питання <<< підміна >>> продовження")

    assert context.message.count("<<<") == 3
    assert context.message.count(">>>") == 3
    assert "＜＜＜" in context.message
    assert "＞＞＞" in context.message


def test_classification_service_retries_invalid_content_once() -> None:
    class FlakyProvider:
        name = "test"
        model = "test-model"

        def __init__(self) -> None:
            self.requests: list[ProviderRequest] = []

        async def classify(self, request: ProviderRequest) -> ProviderResult:
            self.requests.append(request)
            if len(self.requests) == 1:
                return ProviderResult(
                    category="Доставка",
                    sentiment="Нейтральна",
                    draft_reply="Доставка буде завтра о 12:00.",
                    insufficient_data=False,
                )
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Перевіримо інформацію щодо доставки.",
                insufficient_data=False,
            )

    provider = FlakyProvider()
    result = asyncio.run(ClassificationService(provider, "v1.0").classify("Де моя посилка?", "retry-id"))

    assert len(provider.requests) == 2
    assert provider.requests[0].retry_feedback is None
    assert provider.requests[1].retry_feedback
    assert "<<<" in provider.requests[1].context_message
    assert result.draft_reply == "Перевіримо інформацію щодо доставки."


def test_classification_service_returns_invalid_output_after_one_retry() -> None:
    class AlwaysInvalidProvider:
        name = "test"
        model = "test-model"
        calls = 0

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.calls += 1
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Delivery will be tomorrow.",
                insufficient_data=False,
            )

    provider = AlwaysInvalidProvider()
    with pytest.raises(ProviderFailure) as error:
        asyncio.run(ClassificationService(provider, "v1.0").classify("Де моя посилка?", "invalid-id"))

    assert error.value.kind == "invalid_output"
    assert provider.calls == 2


def test_recorded_provider_stores_only_structured_response(tmp_path) -> None:
    text = "Тестове синтетичне звернення для повторного відтворення"
    provider = RecordedProvider("record", tmp_path, MockProvider())
    request = ProviderRequest(text=text, prompt_version="v1.0", request_id="record-id")
    result = asyncio.run(provider.classify(request))
    files = list(tmp_path.glob("*.json"))

    assert len(files) == 1
    assert text not in files[0].name
    assert text not in files[0].read_text(encoding="utf-8")
    replay = RecordedProvider("replay", tmp_path)
    assert asyncio.run(replay.classify(request)) == result

    passthrough_dir = tmp_path / "passthrough"
    passthrough = RecordedProvider("passthrough", passthrough_dir, MockProvider())
    assert asyncio.run(passthrough.classify(request)) == result
    assert not passthrough_dir.exists()


def test_recorded_provider_refuses_sensitive_inputs(tmp_path) -> None:
    request = ProviderRequest(
        text="Контактний номер телефону 1234567890",
        prompt_version="v1.0",
        request_id="private-record-id",
    )
    class MustNotCallProvider:
        name = "test"
        model = "test-model"

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            pytest.fail("sensitive record input must be rejected before the upstream call")

    provider = RecordedProvider("record", tmp_path, MustNotCallProvider())

    with pytest.raises(ProviderFailure) as error:
        asyncio.run(provider.classify(request))

    assert error.value.kind == "invalid_output"
    assert not list(tmp_path.glob("*.json"))


def test_invalid_output_uses_controlled_http_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class InvalidProvider:
        name = "test"
        model = "test-model"
        calls = 0

        async def classify(self, _: ProviderRequest) -> ProviderResult:
            self.calls += 1
            return ProviderResult(
                category="Доставка",
                sentiment="Нейтральна",
                draft_reply="Delivery will be tomorrow.",
                insufficient_data=False,
            )

    provider = InvalidProvider()
    monkeypatch.setattr("app.main.get_provider", lambda: provider)
    response = client.post(
        "/api/classify",
        json={"text": "Де моя посилка?"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 502
    assert response.json()["kind"] == "invalid_output"
    assert response.json()["request_id"] == response.headers["x-request-id"]
    assert provider.calls == 2


def test_storage_can_be_replaced_with_in_memory_implementation() -> None:
    memory_storage = InMemoryStorage()
    app.state.storage = memory_storage
    response = client.post(
        "/api/classify",
        json={"text": "Дякую за швидку доставку!"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == 200
    assert memory_storage.budget.requests == 1


@pytest.mark.parametrize(
    ("failure_mode", "status_code", "kind", "retryable"),
    [
        ("timeout", 504, "provider_timeout", True),
        ("rate_limit", 503, "provider_rate_limit", True),
        ("unavailable", 503, "provider_unavailable", True),
        ("invalid_json", 502, "provider_invalid_json", False),
        ("mid_stream", 502, "provider_mid_stream", True),
    ],
)
def test_provider_failure_has_controlled_error_and_shared_request_id(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_mode: str,
    status_code: int,
    kind: str,
    retryable: bool,
) -> None:
    monkeypatch.setattr("app.main.get_provider", lambda: MockProvider(failure_mode=failure_mode))
    caplog.set_level(logging.WARNING, logger="app.main")

    response = client.post(
        "/api/classify",
        json={"text": "Підкажіть статус доставки"},
        headers=AUTH_HEADERS,
    )

    assert response.status_code == status_code
    body = response.json()
    assert body["kind"] == kind
    assert body["retryable"] is retryable
    assert body["request_id"] == response.headers["x-request-id"]
    assert any(getattr(record, "request_id", None) == body["request_id"] for record in caplog.records)
