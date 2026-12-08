import json
import logging
from typing import Literal
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from .config import settings
from .context import build_context
from .errors import ErrorKind, ProviderFailure
from .prompting import load_prompt, provider_json_schema, render_provider_instruction
from .recorded import RecordedProvider
from .schemas import ProviderRequest, ProviderResult

MockFailureMode = Literal["timeout", "rate_limit", "unavailable", "invalid_json", "mid_stream"]


PROMPTS = {
    version: render_provider_instruction(load_prompt(version))
    for version in ("v1.0", "v1.1")
}
logger = logging.getLogger(__name__)


class MockProvider:
    name = "mock"
    model = "mock-rules-v1"
    networked = False

    def __init__(self, failure_mode: MockFailureMode | None = None) -> None:
        self.failure_mode = failure_mode

    async def classify(self, request: ProviderRequest) -> ProviderResult:
        self._raise_simulated_failure()
        normalized = request.text.casefold()

        payment_failure = any(word in normalized for word in ("не пройш", "не працює", "відхил", "помилк"))
        mentions_payment = any(word in normalized for word in ("оплат", "рахунок", "кошти", "платіж"))
        if mentions_payment and payment_failure:
            category = "Оплата"
            sentiment = "Негативна"
            reply = "Перепрошуємо за проблему з оплатою. Уточніть, будь ласка, спосіб оплати та номер замовлення; не надсилайте платіжні реквізити."
        elif any(word in normalized for word in ("не працює", "зламав", "помилк", "не можу увійти")):
            category = "Техпідтримка"
            sentiment = "Негативна"
            reply = "Перепрошуємо за незручності. Опишіть, будь ласка, що саме не працює та додайте повідомлення про помилку, якщо воно з'являється."
        elif any(word in normalized for word in ("повернення", "повернути", "поверніть", "скасувати замовлення")):
            category = "Доставка" if "достав" in normalized else "Оплата"
            sentiment = "Нейтральна"
            reply = "Допоможемо оформити повернення. Надішліть, будь ласка, номер замовлення та уточніть, який товар бажаєте повернути."
        elif any(word in normalized for word in ("скарга", "жахлив", "поган", "незадоволен", "затрим", "запізн", "не сподоб")):
            category = "Скарга"
            sentiment = "Негативна"
            reply = "Перепрошуємо за ситуацію. Ми перевіримо ваше звернення та допоможемо розв'язати питання. Будь ласка, надішліть номер замовлення."
        elif any(word in normalized for word in ("дякую", "спасибі", "чудово", "подобається")):
            category = "Подяка"
            sentiment = "Позитивна"
            reply = "Дякуємо за теплі слова! Раді, що вам усе сподобалося, і будемо раді допомогти знову."
        elif any(word in normalized for word in ("достав", "кур'єр", "посилк", "відправлен")):
            category = "Доставка"
            sentiment = "Нейтральна"
            reply = "Перевіримо інформацію щодо доставки. Надішліть, будь ласка, номер замовлення, щоб ми уточнили статус."
        elif mentions_payment:
            category = "Оплата"
            sentiment = "Нейтральна"
            reply = "Допоможемо з питанням оплати. Уточніть, будь ласка, номер замовлення та спосіб оплати."
        else:
            category = "Інше"
            sentiment = "Нейтральна"
            reply = "Дякуємо за звернення. Уточніть, будь ласка, яке саме питання потрібно вирішити."
            return ProviderResult(
                category=category,
                sentiment=sentiment,
                draft_reply=reply,
                insufficient_data=True,
            )

        return ProviderResult(
            category=category,
            sentiment=sentiment,
            draft_reply=reply,
            insufficient_data=False,
        )

    def _raise_simulated_failure(self) -> None:
        if self.failure_mode is None:
            return

        failures: dict[MockFailureMode, tuple[ErrorKind, str, bool]] = {
            "timeout": ("provider_timeout", "The model provider timed out", True),
            "rate_limit": ("provider_rate_limit", "The model provider rate limit was reached", True),
            "unavailable": ("provider_unavailable", "The model provider is unavailable", True),
            "invalid_json": ("provider_invalid_json", "The model provider returned invalid JSON", False),
            "mid_stream": ("provider_mid_stream", "The provider response ended unexpectedly", True),
        }
        kind, message, retryable = failures[self.failure_mode]
        raise ProviderFailure(kind, message, retryable)


class RealLLMProvider:
    networked = True

    def __init__(self, provider_name: str | None = None) -> None:
        self.name = provider_name or settings.ai_provider
        self.model = settings.llm_model

    async def classify(self, request: ProviderRequest) -> ProviderResult:
        if settings.llm_api_key is None:
            raise RuntimeError("LLM_API_KEY is required for the selected AI provider")
        try:
            prompt = load_prompt(request.prompt_version)
        except (OSError, ValueError, KeyError) as exc:
            raise RuntimeError(f"Unsupported PROMPT_VERSION: {request.prompt_version}") from exc

        context = build_context(request.text, request.retry_feedback)
        user_message = request.context_message or context.message
        logger.info(
            "LLM context assembled",
            extra={
                "event": "llm_context_assembled",
                "request_id": request.request_id,
                "provider": self.name,
                "model": self.model,
                "faq_count": request.faq_count or context.faq_count,
                "estimated_tokens": request.estimated_context_tokens or context.estimated_tokens,
                "user_text_truncated": context.user_text_truncated,
            },
        )
        api_key = settings.llm_api_key.get_secret_value()
        headers = {"Content-Type": "application/json"}
        system_prompt = render_provider_instruction(prompt)
        schema = provider_json_schema()

        if self.name == "gemini":
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{quote(self.model, safe='')}:generateContent"
            )
            headers["x-goog-api-key"] = api_key
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"parts": [{"text": user_message}]}],
                "generationConfig": {
                    "temperature": prompt.temperature,
                    "maxOutputTokens": prompt.max_tokens,
                    "responseMimeType": "application/json",
                    "responseSchema": schema,
                },
            }
        else:
            url = settings.llm_base_url
            headers["Authorization"] = f"Bearer {api_key}"
            payload = {
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_message},
                ],
                "temperature": prompt.temperature,
                "max_tokens": prompt.max_tokens,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "classification_output", "strict": True, "schema": schema},
                },
            }

        attempt_timeout = min(request.timeout_seconds or settings.llm_timeout_seconds, settings.llm_timeout_seconds)
        timeout = httpx.Timeout(
            timeout=attempt_timeout,
            connect=attempt_timeout,
            read=min(settings.llm_read_timeout_seconds, attempt_timeout),
            write=attempt_timeout,
            pool=attempt_timeout,
        )
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, headers=headers, json=payload)
        except httpx.TimeoutException as exc:
            raise ProviderFailure("provider_timeout", "The model provider timed out", True) from exc
        except httpx.HTTPError as exc:
            raise ProviderFailure("provider_unavailable", "Could not reach the model provider", True) from exc

        if response.status_code == 429:
            raise ProviderFailure(
                "provider_rate_limit",
                "The model provider rate limit was reached",
                True,
                response.headers.get("Retry-After"),
            )
        if response.status_code in (401, 403):
            raise ProviderFailure("provider_auth", "The model provider rejected authentication", False)
        if response.status_code >= 500:
            raise ProviderFailure("provider_unavailable", "The model provider is unavailable", True)
        if response.status_code >= 400:
            raise ProviderFailure("provider_rejected", "The model provider rejected the request", False)

        try:
            data = response.json()
            content = (
                data["candidates"][0]["content"]["parts"][0]["text"]
                if self.name == "gemini"
                else data["choices"][0]["message"]["content"]
            )
            return ProviderResult.model_validate_json(content)
        except (KeyError, IndexError, TypeError, ValueError, ValidationError) as exc:
            raise ProviderFailure("invalid_output", "The model returned output that failed schema validation", False) from exc


def _base_provider(provider_name: str) -> MockProvider | RealLLMProvider:
    if provider_name == "mock":
        return MockProvider(failure_mode=settings.mock_failure_mode)
    return RealLLMProvider(provider_name)


def get_provider() -> MockProvider | RealLLMProvider | RecordedProvider:
    if settings.ai_provider == "recorded":
        upstream = _base_provider(settings.recorded_upstream)
        delegate = None if settings.recorded_mode == "replay" else upstream
        return RecordedProvider(settings.recorded_mode, settings.recorded_dir, delegate)
    return _base_provider(settings.ai_provider)
