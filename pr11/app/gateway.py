"""Заготовка з ПР10. Замініть цей файл своїм `pr10/app/gateway.py` і
допишіть те, що перелічено нижче.

Що додати в ПР11:

* журнал: запис на кожну спробу — початок і кінець — та підсумок на
  запит. Поля: ідентифікатори запиту й чернетки (з `Request.metadata`),
  клієнт, спроба, провайдер, модель, яка відповіла, версія prompt, час
  очікування в черзі одночасності, час до першого фрагмента, тривалість,
  статус або вид збою, запасний варіант, токени, вартість, кеш. Рівень:
  `INFO` для штатного, `WARNING` для повтору й запасного варіанту,
  `ERROR` для остаточного збою. Без тексту повідомлень і без ключа;
* кеш: перед першою спробою — `cache.get(cache.make_key(...))`.
  Влучання — результат із `cached=True` без звертання до провайдера,
  але фрагменти споживачеві все одно віддаються (одним шматком чи
  кількома — ваше рішення). Промах — після вдалої генерації
  `cache.put`. Прапорець `fresh` у `metadata` оминає читання кешу
  (а запис?). Запасний варіант і підставний провайдер — кешувати чи ні;
* бюджет: `budget.check()` перед звертанням до провайдера — не перед
  кешем. Вичерпано — `ProviderError(kind="budget", retryable=False)` з
  повідомленням для людини й часом відновлення, без повторів.
  `budget.record(cost)` після кожного платного звертання — включно зі
  спробами, що завершилися збоєм після того, як токени вже витрачено;
* вартість: `costs.estimate(usage, ...)` після кожного звертання → у
  `Result.cost`, `Result.cost_estimated` і в журнал; `usage` зі
  streaming — див. провайдера.

Шлюз і далі не знає, як влаштовані журнал, кеш, бюджет і ціни: він
викликає `cache.get/put`, `budget.check/record`, `costs.estimate` і
`logging` — і все.

Нижче — заготовка ПР10 без змін.

Шлюз до моделі: єдиний шлях, яким застосунок звертається до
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

import logging
import os
import threading
import time
from typing import Callable

from dotenv import load_dotenv

from . import budget, cache, costs, telemetry
from .providers.base import Provider, ProviderError, Request, Result

log = logging.getLogger("app.gateway")
_slots = threading.BoundedSemaphore(max(1, int(os.getenv("LLM_MAX_CONCURRENT", "2"))))

load_dotenv()

PROVIDER = os.getenv("LLM_PROVIDER", "openai")
FALLBACK = os.getenv("LLM_FALLBACK", "none")

TIMEOUT = float(os.getenv("LLM_TIMEOUT", "20"))
IDLE_TIMEOUT = float(os.getenv("LLM_IDLE_TIMEOUT", "8"))
TOTAL_TIMEOUT = float(os.getenv("LLM_TOTAL_TIMEOUT", "45"))
MAX_ATTEMPTS = int(os.getenv("LLM_MAX_ATTEMPTS", "3"))
BACKOFF_BASE = float(os.getenv("LLM_BACKOFF_BASE", "0.5"))
BACKOFF_MAX = float(os.getenv("LLM_BACKOFF_MAX", "8"))
MAX_CONCURRENT = int(os.getenv("LLM_MAX_CONCURRENT", "2"))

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
    from dotenv import load_dotenv
    load_dotenv()
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1")
    api_key = os.getenv("LLM_API_KEY", "")
    if not api_key:
        raise ProviderError("auth", "Не налаштовано ключ доступу до провайдера.")
    model = MODEL if name == PROVIDER else name
    return OpenAICompatProvider(base_url, api_key, model or "", min(TIMEOUT, IDLE_TIMEOUT))



def generate(request: Request, on_delta: Callable[[str], None],
             on_status: Callable[[dict], None], is_cancelled: Callable[[], bool]) -> Result:
    """Згенерувати відповідь, дотримуючись таймаутів, спроб, обмеження
    одночасності й запасного варіанту.

    `on_delta` отримує кожен фрагмент тексту, `on_status` — зміни стану
    (наприклад, `{"attempt": 2, "provider": "openai"}` або
    `{"fallback": True}`), `is_cancelled` опитується між фрагментами й
    між спробами. Сигнатура — відправна точка: якщо вам зручніше
    генератор чи черга, змініть і її, і `app/jobs.py`.

    Повертає `Result` або підіймає `ProviderError` — уже остаточний,
    після всіх спроб і запасного варіанту. Інших винятків назовні не
    виходить.
    """
    started = time.perf_counter()
    metadata = request.metadata
    rid = metadata.get("http_request_id") or telemetry.request_id_var.get()
    fields = {"request_id": rid, "draft_id": metadata.get("draft_id"),
              "client": metadata.get("client"), "request_key": metadata.get("request_id"),
              "prompt_version": metadata.get("prompt_version"), "fallback": False}
    key = cache.make_key(request, str(metadata.get("prompt_version", "")), provider=PROVIDER,
                         model=request.model or MODEL)
    if metadata.get("fresh"):
        cache.note_bypass()
        log.info("cache.bypass", extra={**fields, "cache_key": key})
    else:
        cached = cache.get(key)
        if cached is not None:
            avoided_cost = cached.cost or 0.0
            avoided_tokens_in = (cached.usage or {}).get("prompt_tokens", 0)
            avoided_tokens_out = (cached.usage or {}).get("completion_tokens", 0)
            cached.cached = True
            cached.cost = 0.0
            cached.cost_estimated = False
            cached.usage = None
            on_delta(cached.text)
            log.info("llm.cache_hit", extra={**fields, "cache_key": key, "provider": cached.provider,
                                             "model": cached.model, "status": "cached", "kind": None,
                                             "tokens_in": 0, "tokens_out": 0, "cost": 0.0,
                                             "avoided_cost": avoided_cost, "avoided_tokens_in": avoided_tokens_in,
                                             "avoided_tokens_out": avoided_tokens_out, "cached": True,
                                             "duration_ms": 0.0})
            return cached
        log.info("cache.miss", extra={**fields, "cache_key": key, "status": "miss", "cached": False})

    prompt_text = "\n".join(str(m.get("content", "")) for m in request.messages)
    expected = round((len(prompt_text) * costs.PRICE_INPUT + MAX_TOKENS * costs.PRICE_OUTPUT) / 1_000_000, 8)
    last_error = ProviderError("unknown", "Не вдалося отримати відповідь від провайдера.")
    attempt_total = 0
    accumulated_cost = 0.0
    accumulated_estimated = False
    first_token_at = None
    response_started = False
    fallback_used = False
    provider_names = [PROVIDER]
    if FALLBACK != "none" and FALLBACK != PROVIDER:
        provider_names.append(FALLBACK)

    for provider_index, provider_name in enumerate(provider_names):
        if response_started:
            break
        try:
            provider = make_provider(provider_name)
        except ProviderError as exc:
            last_error = exc
            log.error("llm.provider.unavailable", extra={**fields, "provider": provider_name,
                "status": "failed", "kind": exc.kind, "fallback": provider_index > 0})
            continue
        model_name = getattr(provider, "model", request.model or MODEL or "unknown")
        fallback_used = provider_index > 0
        if fallback_used:
            on_status({"fallback": True, "provider": provider_name})
        count = MAX_ATTEMPTS if provider_index == 0 else 1
        for retry_index in range(count):
            attempt_total += 1
            attempt = attempt_total
            if is_cancelled():
                raise ProviderError("cancelled", "Генерацію скасовано.")
            elapsed_before = time.perf_counter() - started
            if elapsed_before >= TOTAL_TIMEOUT:
                last_error = ProviderError("timeout", "Перевищено загальний час очікування.", retryable=False)
                break
            queue_started = time.perf_counter()
            remaining = max(0.01, TOTAL_TIMEOUT - elapsed_before)
            if not _slots.acquire(timeout=remaining):
                queue_ms = (time.perf_counter() - queue_started) * 1000
                last_error = ProviderError("timeout", "Час очікування в черзі перевищено.", retryable=True)
                log.warning("llm.attempt.failed", extra={**fields, "attempt": attempt, "provider": provider_name,
                    "model": model_name, "queue_ms": round(queue_ms, 1), "duration_ms": 0.0,
                    "total_ms": round(queue_ms, 1), "first_token_ms": None, "status": "failed",
                    "kind": "timeout", "fallback": fallback_used, "tokens_in": 0, "tokens_out": 0,
                    "tokens_estimated": False, "cost": 0.0, "cost_estimated": False, "cached": False})
                continue
            queue_ms = (time.perf_counter() - queue_started) * 1000
            attempt_started = time.perf_counter()
            attempt_first_token_at = None
            got_delta = False
            text_parts = []
            usage = None
            finish_reason = None
            billable = provider_name != "mock" or costs.MOCK_BILLABLE
            reserved = False
            failure_cost = 0.0
            failure_estimated = False
            try:
                if billable:
                    try:
                        budget.check(expected)
                    except budget.BudgetExceeded as exc:
                        raise ProviderError("budget", str(exc), retryable=False) from exc
                    reserved = True
                on_status({"attempt": attempt, "provider": provider_name, "fallback": fallback_used})
                log.info("llm.attempt.start", extra={**fields, "attempt": attempt, "provider": provider_name,
                    "model": model_name, "queue_ms": round(queue_ms, 1), "prompt_version": metadata.get("prompt_version"),
                    "status": "started", "kind": None, "cached": False})
                call_request = Request(messages=request.messages, model=None if fallback_used else request.model,
                                       max_tokens=request.max_tokens, temperature=request.temperature,
                                       metadata=request.metadata)
                for chunk in provider.stream(call_request):
                    if is_cancelled():
                        raise ProviderError("cancelled", "Генерацію скасовано.")
                    if time.perf_counter() - attempt_started > TIMEOUT or time.perf_counter() - started > TOTAL_TIMEOUT:
                        raise ProviderError("timeout", "Час очікування відповіді минув.", retryable=True)
                    if chunk.usage:
                        usage = chunk.usage
                    if chunk.model:
                        model_name = chunk.model
                    if chunk.finish_reason:
                        finish_reason = chunk.finish_reason
                    if chunk.text:
                        if first_token_at is None:
                            first_token_at = time.perf_counter()
                        if attempt_first_token_at is None:
                            attempt_first_token_at = time.perf_counter()
                        text_parts.append(chunk.text)
                        got_delta = True
                        response_started = True
                        on_delta(chunk.text)
                text = "".join(text_parts)
                call_cost, estimated = costs.estimate(usage, provider=provider_name, model=model_name,
                                                       text=text, prompt_text=prompt_text)
                if billable and reserved:
                    budget.record(call_cost, {k: fields[k] for k in ("request_id", "draft_id", "client")})
                    reserved = False
                accumulated_cost += call_cost or 0.0
                accumulated_estimated = accumulated_estimated or estimated
                duration_ms = (time.perf_counter() - attempt_started) * 1000
                result = Result(text, provider_name, model_name, usage, finish_reason,
                                duration_ms / 1000, call_cost, estimated, False)
                log.info("llm.attempt.done", extra={**fields, "attempt": attempt, "provider": provider_name,
                    "model": model_name, "queue_ms": round(queue_ms, 1),
                    "first_token_ms": round((attempt_first_token_at - attempt_started) * 1000, 1) if attempt_first_token_at else None,
                    "duration_ms": round(duration_ms, 1), "total_ms": round(queue_ms + duration_ms, 1),
                    "first_token_total_ms": round(queue_ms + (attempt_first_token_at - attempt_started) * 1000, 1) if attempt_first_token_at else None,
                    "status": "ok", "kind": None,
                    "fallback": fallback_used,
                    "tokens_in": (usage or {}).get("prompt_tokens", round(len(prompt_text) / 2.5)),
                    "tokens_out": (usage or {}).get("completion_tokens", round(len(text) / 2.5)),
                    "cached_tokens": ((usage or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                    "tokens_estimated": estimated, "cost": call_cost, "cost_estimated": estimated,
                    "cached": False, "cache_key": key})
                result.cost = round(accumulated_cost, 8)
                result.cost_estimated = accumulated_estimated
                if not fallback_used:
                    cache.put(key, result)
                result.elapsed = time.perf_counter() - started
                result.first_token_ms = round((first_token_at - attempt_started) * 1000, 1) if first_token_at else None
                result.attempts = attempt_total
                return result
            except ProviderError as exc:
                last_error = exc
                duration_ms = (time.perf_counter() - attempt_started) * 1000
                # Conservative charge for a call that may have consumed tokens before failing.
                if billable and reserved:
                    partial_text = "".join(text_parts)
                    if usage:
                        failure_cost, failure_estimated = costs.estimate(usage, provider=provider_name,
                            model=model_name, text=partial_text, prompt_text=prompt_text)
                    elif exc.kind == "cancelled" and partial_text:
                        failure_cost, failure_estimated = costs.estimate(None, provider=provider_name,
                            model=model_name, text=partial_text, prompt_text=prompt_text)
                    elif exc.kind in {"timeout", "unavailable", "rate_limit"}:
                        failure_cost, failure_estimated = expected, True
                    else:
                        failure_cost, failure_estimated = 0.0, False
                    budget.record(failure_cost, {k: fields[k] for k in ("request_id", "draft_id", "client")})
                    accumulated_cost += failure_cost or 0.0
                    accumulated_estimated = accumulated_estimated or failure_estimated
                    reserved = False
                level = logging.WARNING if exc.retryable and retry_index + 1 < count else logging.ERROR
                log.log(level, "llm.attempt.failed", extra={**fields, "attempt": attempt, "provider": provider_name,
                    "model": model_name, "queue_ms": round(queue_ms, 1), "duration_ms": round(duration_ms, 1),
                    "total_ms": round(queue_ms + duration_ms, 1),
                    "first_token_ms": round((attempt_first_token_at - attempt_started) * 1000, 1) if attempt_first_token_at else None,
                    "first_token_total_ms": round(queue_ms + (attempt_first_token_at - attempt_started) * 1000, 1) if attempt_first_token_at else None,
                    "status": "failed", "kind": exc.kind, "fallback": fallback_used,
                    "tokens_in": (usage or {}).get("prompt_tokens", round(len(prompt_text) / 2.5)),
                    "tokens_out": (usage or {}).get("completion_tokens", round(len("".join(text_parts)) / 2.5)),
                    "tokens_estimated": True, "cost": failure_cost if billable else 0.0,
                    "cost_estimated": failure_estimated if billable else False,
                    "cached": False, "cache_key": key})
                if exc.kind == "budget" or exc.kind == "cancelled":
                    raise
                if got_delta or not exc.retryable or retry_index + 1 >= count:
                    break
                delay = min(BACKOFF_MAX, BACKOFF_BASE * (2 ** retry_index))
                if exc.retry_after is not None:
                    delay = max(delay, exc.retry_after)
                if time.perf_counter() - started + delay >= TOTAL_TIMEOUT:
                    break
                time.sleep(delay)
            except Exception as exc:
                if billable and reserved:
                    budget.record(expected, {k: fields[k] for k in ("request_id", "draft_id", "client")})
                    accumulated_cost += expected
                    accumulated_estimated = True
                    reserved = False
                log.error("llm.attempt.failed", extra={**fields, "attempt": attempt,
                    "provider": provider_name, "model": model_name, "queue_ms": round(queue_ms, 1),
                    "duration_ms": round((time.perf_counter() - attempt_started) * 1000, 1),
                    "status": "failed", "kind": "unknown", "tokens_in": round(len(prompt_text) / 2.5),
                    "tokens_out": round(len("".join(text_parts)) / 2.5), "tokens_estimated": True,
                    "cost": expected if billable else 0.0, "cost_estimated": billable,
                    "error_type": type(exc).__name__, "cached": False, "cache_key": key})
                failure = ProviderError("unknown", "Не вдалося отримати відповідь від провайдера.",
                                        retryable=False, detail=type(exc).__name__)
                failure.cost = round(accumulated_cost, 8)
                raise failure from exc
            finally:
                _slots.release()
        if is_cancelled():
            raise ProviderError("cancelled", "Генерацію скасовано.")

    final_error = ProviderError(last_error.kind, last_error.message, retryable=False,
                                retry_after=last_error.retry_after, detail=last_error.detail)
    final_error.cost = round(accumulated_cost, 8)
    raise final_error

