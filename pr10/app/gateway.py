"""Шлюз до моделі: єдиний шлях, яким застосунок звертається до
провайдера.

Решта застосунку не викликає провайдерів напряму. Вона каже шлюзу
«згенеруй» — і отримує або результат, або контрольовану помилку. Між
цими двома подіями шлюз робить те, що не повинен робити ані провайдер,
ані веб-рівень, ані фонова задача:

* обирає провайдера за конфігурацією (`LLM_PROVIDER`) і запасний
  варіант (`LLM_FALLBACK`);
* тримає таймаути: на спробу, на бездіяльність у streaming, на весь
  запит разом зі спробами;
* повторює спроби — лише ті збої, які має сенс повторювати, з
  наростаючою паузою й випадковою часткою, не більше `MAX_ATTEMPTS`
  і не довше за `TOTAL_TIMEOUT`;
* обмежує кількість одночасних звертань до провайдера на весь
  застосунок (`MAX_CONCURRENT`);
* перериває роботу, коли той, хто просив, передумав;
* повідомляє, що відбувається: яка спроба, який провайдер, чи це
  запасний варіант — щоб сторінка могла це показати.

Шлюз не знає, що саме генерується (чернетка відповіді чи щось інше) і
звідки прийшов запит (сторінка, тест, скрипт). Він знає лише
`providers.base`.

Функції нижче — заготовки. Рішення з розділу 2 практичної роботи:

* три таймаути — на спробу, на бездіяльність, на весь запит. Який
  ловить що, і що стається, коли спливає кожен із них посеред
  streaming, коли частину тексту вже віддано;
* які `kind` повторювати, а які ні; що робити з `retry_after` від
  провайдера, якщо він більший за ваш бюджет часу;
* чи повторювати спробу після того, як перший фрагмент уже віддано
  споживачеві. Якщо так — як сказати йому «починаємо спочатку»;
* коли вмикати запасний варіант: після всіх спроб, після першої, одразу
  на певних видах збою? Що з результату має сказати, що він запасний;
* що означає `MAX_CONCURRENT`, коли місця немає: чекати (скільки?) чи
  відмовляти одразу — і як це відрізняється від обмеження частоти для
  клієнтів у `app/limits.py`;
* як передавати фрагменти й стан назовні: зворотний виклик, генератор,
  черга? Як дізнаватися про скасування між фрагментами й між спробами;
* що потрапляє в підсумок для журналу: спроби, провайдер, модель, час
  до першого фрагмента, загальний час, токени.
"""

import os
import random
from dataclasses import replace
import threading
import time
from queue import Empty, Queue
from typing import Callable

from dotenv import load_dotenv

from .providers.base import Provider, ProviderError, Request, Result

load_dotenv()

PROVIDER = os.getenv("LLM_PROVIDER", "mock" if not os.getenv("LLM_API_KEY") else "openai")
FALLBACK = os.getenv("LLM_FALLBACK", "none")

TIMEOUT = float(os.getenv("LLM_TIMEOUT", "20"))
IDLE_TIMEOUT = float(os.getenv("LLM_IDLE_TIMEOUT", "8"))
TOTAL_TIMEOUT = float(os.getenv("LLM_TOTAL_TIMEOUT", "45"))
MAX_ATTEMPTS = int(os.getenv("LLM_MAX_ATTEMPTS", "3"))
BACKOFF_BASE = float(os.getenv("LLM_BACKOFF_BASE", "0.5"))
BACKOFF_MAX = float(os.getenv("LLM_BACKOFF_MAX", "8"))
MAX_CONCURRENT = max(1, int(os.getenv("LLM_MAX_CONCURRENT", "2")))
_PROVIDER_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)

# Параметри генерації — спільні для всіх провайдерів.
MODEL = os.getenv("LLM_MODEL")
TEMPERATURE = float(os.getenv("LLM_TEMPERATURE", "0.3"))
MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "600"))


def settings() -> dict:
    """Чинні налаштування шлюзу — для сторінки й журналу. Ключа тут
    немає і бути не може."""
    return {
        "provider": PROVIDER,
        "fallback": FALLBACK,
        "model": MODEL,
        "timeout": TIMEOUT,
        "idle_timeout": IDLE_TIMEOUT,
        "total_timeout": TOTAL_TIMEOUT,
        "max_attempts": MAX_ATTEMPTS,
        "max_concurrent": MAX_CONCURRENT,
    }


def make_provider(name: str) -> Provider:
    if name == "mock":
        from .providers.mock import MockProvider
        return MockProvider()
    from .providers.openai_compat import OpenAICompatProvider
    api_key = os.getenv("LLM_API_KEY", "")
    if not api_key:
        raise ProviderError("auth", "Справжній провайдер не налаштовано: відсутній ключ доступу.")
    model = os.getenv("LLM_MODEL", "gpt-4o-mini") if name == "openai" else name
    return OpenAICompatProvider(os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"),
                                api_key, model, TIMEOUT)


def generate(request: Request, on_delta: Callable[[str], None],
             on_status: Callable[[dict], None], is_cancelled: Callable[[], bool]) -> Result:
    started = time.monotonic()
    providers = [(PROVIDER, False)]
    if FALLBACK != "none" and FALLBACK != PROVIDER:
        providers.append((FALLBACK, True))
    attempts = 0
    emitted = False
    last_error = ProviderError("unavailable", "Сервіс генерації тимчасово недоступний.", retryable=True)

    def check_cancelled() -> None:
        if is_cancelled():
            raise ProviderError("cancelled", "Генерацію скасовано.")

    def run_attempt(provider: Provider, provider_request: Request, duration: float) -> tuple[list, Exception | None]:
        messages: Queue = Queue()
        stop = threading.Event()
        def produce() -> None:
            try:
                for chunk in provider.stream(provider_request):
                    if stop.is_set():
                        break
                    messages.put(("chunk", chunk))
                messages.put(("end", None))
            except Exception as exc:
                messages.put(("error", exc))
            finally:
                _PROVIDER_SLOTS.release()
        threading.Thread(target=produce, name="provider-stream", daemon=True).start()
        chunks = []
        deadline = min(started + TOTAL_TIMEOUT, time.monotonic() + duration)
        last_activity = time.monotonic()
        while True:
            if is_cancelled():
                stop.set()
                check_cancelled()
            now = time.monotonic()
            attempt_left = deadline - now
            idle_left = IDLE_TIMEOUT - (now - last_activity)
            remaining = min(attempt_left, idle_left)
            if remaining <= 0:
                stop.set()
                detail = "Час очікування спроби вичерпано." if attempt_left <= idle_left else "Час очікування фрагмента вичерпано."
                return chunks, ProviderError("timeout", detail, retryable=True)
            try:
                kind, value = messages.get(timeout=min(0.25, remaining))
            except Empty:
                continue
            if kind == "end":
                return chunks, None
            if kind == "error":
                return chunks, value
            chunks.append(value)
            if value.text:
                last_activity = time.monotonic()
                nonlocal emitted
                emitted = True
                on_delta(value.text)

    for provider_name, fallback in providers:
        maximum = 1 if fallback else max(1, MAX_ATTEMPTS)
        try:
            provider = make_provider(provider_name)
        except ProviderError as exc:
            last_error = exc
            if fallback:
                break
            continue
        for attempt in range(1, maximum + 1):
            check_cancelled()
            remaining_total = TOTAL_TIMEOUT - (time.monotonic() - started)
            if remaining_total <= 0:
                last_error = ProviderError("timeout", "Перевищено загальний час генерації.", retryable=True)
                break
            if not _PROVIDER_SLOTS.acquire(timeout=min(1.0, remaining_total)):
                last_error = ProviderError("unavailable", "Усі канали генерації зайняті; спробуйте пізніше.", retryable=True)
                break
            attempts += 1
            on_status({"status": "running", "attempt": attempts, "provider": provider.name,
                       "fallback": fallback})
            provider_request = replace(request, model=getattr(provider, "model", request.model)) if fallback else request
            chunks, error = run_attempt(provider, provider_request, min(TIMEOUT, remaining_total))
            if error is None:
                text = "".join(chunk.text for chunk in chunks)
                usage = next((chunk.usage for chunk in reversed(chunks) if chunk.usage), None)
                reason = next((chunk.finish_reason for chunk in reversed(chunks) if chunk.finish_reason), None)
                actual_model = next((chunk.model for chunk in reversed(chunks) if chunk.model),
                                    getattr(provider, "model", request.model or "default"))
                return Result(text, provider.name, actual_model, usage, reason, time.monotonic() - started)
            last_error = error if isinstance(error, ProviderError) else ProviderError(
                "unknown", "Не вдалося згенерувати чернетку.", detail=f"{type(error).__name__}: {error}")
            check_cancelled()
            if emitted or not last_error.retryable or attempt == maximum:
                break
            backoff = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** (attempt - 1))) * random.uniform(0.5, 1.5)
            delay = last_error.retry_after if last_error.retry_after is not None else backoff
            remaining_total = TOTAL_TIMEOUT - (time.monotonic() - started)
            if delay >= remaining_total:
                break
            on_status({"status": "running", "attempt": attempts + 1, "provider": provider.name,
                       "fallback": fallback, "detail": f"повтор через {delay:.1f} с"})
            wake_at = time.monotonic() + delay
            while time.monotonic() < wake_at:
                check_cancelled()
                time.sleep(min(0.1, wake_at - time.monotonic()))
        if fallback or emitted:
            break
    raise last_error
