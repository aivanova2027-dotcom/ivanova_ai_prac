"""Заготовка з ПР10. Замініть цей файл своїм
`pr10/app/providers/openai_compat.py`.

Що перевірити в ПР11: `usage`. Для вартості потрібні токени на вході й
на виході, а в режимі streaming SDK віддає їх лише в останньому
фрагменті й лише з `stream_options={"include_usage": True}` — і не
кожен провайдер це підтримує (скрипт перевірки середовища покаже).
Якщо `usage` в потоці немає, `Chunk.usage` лишається `None`, і вартість
оцінює шлюз через `costs.estimate` за текстом. Кешовані провайдером
вхідні токени — у `usage.prompt_tokens_details.cached_tokens`, якщо є;
передайте їх далі як є. Журнал у провайдері не потрібен: його веде
шлюз.

Нижче — заготовка ПР10 без змін.

Справжній провайдер: OpenAI-сумісний API — той самий, що в ПР3–ПР9.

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

from typing import Iterator

from openai import (APIConnectionError, APITimeoutError, AuthenticationError,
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

    def _client(self) -> OpenAI:
        return OpenAI(base_url=self.base_url, api_key=self.api_key, timeout=self.timeout, max_retries=0)

    def _error(self, exc: Exception) -> ProviderError:
        if isinstance(exc, APITimeoutError):
            return ProviderError("timeout", "Час очікування відповіді минув.", retryable=True)
        if isinstance(exc, RateLimitError):
            header = getattr(exc, "response", None)
            retry = None
            if header is not None:
                try:
                    retry = float(header.headers.get("retry-after", ""))
                except (TypeError, ValueError):
                    pass
            return ProviderError("rate_limit", "Провайдер тимчасово обмежив запити.", retryable=True, retry_after=retry)
        if isinstance(exc, (APIConnectionError, InternalServerError)):
            return ProviderError("unavailable", "Провайдер тимчасово недоступний.", retryable=True, detail=type(exc).__name__)
        if isinstance(exc, AuthenticationError):
            return ProviderError("auth", "Провайдер відхилив облікові дані.", detail=type(exc).__name__)
        if isinstance(exc, BadRequestError):
            return ProviderError("bad_request", "Провайдер не прийняв запит.", detail=type(exc).__name__)
        return ProviderError("unknown", "Не вдалося отримати відповідь від провайдера.", retryable=False, detail=type(exc).__name__)

    def complete(self, request: Request) -> Result:
        try:
            with self._client() as client:
                response = client.chat.completions.create(model=request.model or self.model,
                    messages=request.messages, temperature=request.temperature, max_tokens=request.max_tokens)
            choice = response.choices[0]
            return Result(choice.message.content or "", self.name, response.model,
                          response.usage.model_dump() if response.usage else None, choice.finish_reason)
        except Exception as exc:
            raise self._error(exc) from exc

    def stream(self, request: Request) -> Iterator[Chunk]:
        client = self._client()
        stream = None
        try:
            stream = client.chat.completions.create(model=request.model or self.model,
                messages=request.messages, temperature=request.temperature, max_tokens=request.max_tokens,
                stream=True, stream_options={"include_usage": True})
            for event in stream:
                usage = event.usage.model_dump() if event.usage else None
                text = ""
                finish = None
                if event.choices:
                    choice = event.choices[0]
                    text = choice.delta.content or ""
                    finish = choice.finish_reason
                yield Chunk(text, usage, finish, event.model)
        except Exception as exc:
            raise self._error(exc) from exc
        finally:
            if stream is not None and hasattr(stream, "close"):
                stream.close()
            client.close()

