"""Справжній провайдер: OpenAI-сумісний API — той самий, що в ПР3–ПР9.

Єдиний модуль застосунку, який імпортує SDK `openai`. Його справа —
перетворити наш `Request` на виклик API, а відповідь і збої API — на
`Result`, `Chunk` і `ProviderError` з `base.py`. Що робити зі збоєм —
повторити, зачекати, перейти на запасний варіант — тут не вирішується:
це справа шлюзу.

Клас нижче — заготовка. Рішення з розділу 2 практичної роботи:

* який виняток SDK у який `kind` перетворюється і який із них
  `retryable`: `APITimeoutError`, `RateLimitError` (429),
  `APIConnectionError`, `InternalServerError` (5xx),
  `AuthenticationError` (401), `BadRequestError` (400). Де взяти
  `Retry-After`, якщо провайдер його надіслав;
* таймаут: SDK приймає його при створенні клієнта і на окремий виклик
  (`with_options`). Що передавати — `LLM_TIMEOUT` на спробу чи щось
  інше — і хто рахує таймаут бездіяльності в streaming: SDK такого не
  вміє, це робиться у споживача фрагментів;
* `max_retries` SDK за замовчуванням не нульовий — SDK сам мовчки
  повторює деякі запити. Залишити це йому чи вимкнути й повторювати у
  шлюзі, де видно спроби, бюджет і запасний варіант;
* streaming: `stream=True` віддає обʼєкт, по якому йдуть фрагментами
  (`choices[0].delta.content`). Як закрити його, якщо споживач
  перестав читати (скасування, таймаут бездіяльності), і чи приходить
  `usage` в останньому фрагменті (`stream_options`), а якщо ні —
  що записати;
* що з відповіді потрапляє в `detail` для журналу, а що — у `message`
  для людини. Ключ і повний текст запиту — ні туди, ні туди.

Обробку збоїв із ПР3–ПР9 перенесіть сюди — але тепер вона не підіймає
власний `LLMError`, а зводить усе до `ProviderError`.
"""

import time
from email.utils import parsedate_to_datetime
from typing import Iterator

from openai import (APIConnectionError, APIStatusError, APITimeoutError, AuthenticationError,
                    BadRequestError, InternalServerError, OpenAI, RateLimitError)

from .base import Chunk, ProviderError, Request, Result


class OpenAICompatProvider:
    """Провайдер поверх OpenAI-сумісного API."""

    name = "openai"

    def __init__(self, base_url: str, api_key: str, model: str, timeout: float) -> None:
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        self.timeout = timeout
        self.client = OpenAI(base_url=base_url, api_key=api_key, timeout=timeout, max_retries=0)

    @staticmethod
    def _error(exc: Exception) -> ProviderError:
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", {}) or {}
        retry_after = None
        retry_header = headers.get("retry-after")
        if retry_header:
            try:
                retry_after = max(0.0, float(retry_header))
            except (TypeError, ValueError):
                try:
                    retry_after = max(0.0, parsedate_to_datetime(retry_header).timestamp() - time.time())
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
        if isinstance(exc, APITimeoutError):
            kind, retryable, message = "timeout", True, "Не вдалося вчасно отримати відповідь від моделі."
        elif isinstance(exc, RateLimitError):
            kind, retryable, message = "rate_limit", True, "Модель тимчасово обмежила кількість запитів."
        elif isinstance(exc, (APIConnectionError, InternalServerError)):
            kind, retryable, message = "unavailable", True, "Сервіс генерації тимчасово недоступний."
        elif isinstance(exc, AuthenticationError):
            kind, retryable, message = "auth", False, "Не вдалося авторизуватися в сервісі генерації."
        elif isinstance(exc, BadRequestError):
            kind, retryable, message = "bad_request", False, "Сервіс відхилив запит на генерацію."
        elif isinstance(exc, APIStatusError) and exc.status_code >= 500:
            kind, retryable, message = "unavailable", True, "Сервіс генерації тимчасово недоступний."
        elif isinstance(exc, APIStatusError) and exc.status_code == 429:
            kind, retryable, message = "rate_limit", True, "Модель тимчасово обмежила кількість запитів."
        else:
            kind, retryable, message = "unknown", False, "Не вдалося згенерувати чернетку."
        return ProviderError(kind, message, retryable=retryable, retry_after=retry_after,
                             detail=f"{type(exc).__name__}: {exc}")

    def _params(self, request: Request) -> dict:
        return {"model": request.model or self.model, "messages": request.messages,
                "max_tokens": request.max_tokens, "temperature": request.temperature}

    def complete(self, request: Request) -> Result:
        try:
            response = self.client.chat.completions.create(**self._params(request))
            choice = response.choices[0]
            return Result(choice.message.content or "", self.name, response.model,
                          response.usage.model_dump() if response.usage else None, choice.finish_reason)
        except Exception as exc:
            raise self._error(exc) from exc

    def stream(self, request: Request) -> Iterator[Chunk]:
        response = None
        model = request.model or self.model
        try:
            response = self.client.chat.completions.create(**self._params(request), stream=True,
                                                            stream_options={"include_usage": True})
            for item in response:
                if item.model:
                    model = item.model
                usage = item.usage.model_dump() if item.usage else None
                if not item.choices and usage:
                    yield Chunk("", usage, model=model)
                for choice in item.choices:
                    delta = choice.delta.content or ""
                    yield Chunk(delta, usage, choice.finish_reason, model)
        except Exception as exc:
            raise self._error(exc) from exc
        finally:
            if response is not None:
                response.close()
