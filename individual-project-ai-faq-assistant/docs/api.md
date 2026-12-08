# API-контракт

Base path: `/`. JSON у UTF-8. Усі відповіді про помилки мають однакову форму незалежно від джерела помилки.

## Відкриті маршрути

| Метод | Шлях | Успіх |
|---|---|---|
| `GET` | `/` | HTML інтерфейсу |
| `GET` | `/health` | `200` і readiness-поля: status, version, provider, model, mode, storage, additional_component, provider_circuit (`closed`/`open`/`half_open`). Платний provider не викликається. |
| `GET` | `/api/health` | Alias для `/health`. |
| `GET` | `/version` | `200`: `commit`, `model`, `prompt_version`, `provider`. |

## Класифікація

`POST /api/classify` вимагає `X-Demo-Token` і приймає текст довжиною 5–2000 символів:

```json
{"text":"Підкажіть, будь ласка, коли прибуде моя посилка?"}
```

Успішна відповідь `200` містить явний `insufficient_data`; якщо немає надійної класифікації, категорія має бути `Інше`, а поле — `true`:

```json
{
  "category": "Доставка",
  "sentiment": "Нейтральна",
  "draft_reply": "Перевіримо інформацію щодо доставки. Надішліть, будь ласка, номер замовлення, щоб ми уточнили статус.",
  "insufficient_data": false,
  "provider": "mock",
  "model": "mock-rules-v1"
}
```

## Єдиний формат помилки

Кожна HTTP-помилка API (включно з 401/403, 422, 429, provider errors, 404 і неочікуваним 500) повертається так:

```json
{
  "kind": "validation_error",
  "message": "Request validation failed",
  "retryable": false,
  "request_id": "e61fd586-fccc-43d9-9543-989e816cfad8"
}
```

`X-Request-ID` у заголовку відповіді містить те саме значення, що й `request_id` у тілі помилки. Валідний вхідний UUID `X-Request-ID` канонізується й зберігається; інше значення замінюється серверним UUID.
У логи не пишуться вміст звернення, demo token чи API key. Успішний `POST /api/classify` додатково повертає `X-Cache: HIT|MISS|BYPASS`; `X-Cache-Bypass: true` обходить читання й запис кешу.

| HTTP | kind | retryable | Приклад |
|---:|---|---|---|
| 401/403 | `unauthorized` | false | Токен відсутній/неправильний |
| 422 | `validation_error` | false | Некоректний JSON або текст поза довжиною 5–2000 |
| 429 | `rate_limited` або `budget_exhausted` | залежить від kind | Ліміт клієнта/денний HTTP чи provider-call бюджет |
| 503 | `ai_disabled`, `provider_rate_limit`, `provider_unavailable`, `circuit_open`, `storage_unavailable` | залежить від kind | Вимикач, upstream, breaker або стан сховища |
| 502 | `provider_auth`, `provider_rejected`, `provider_invalid_json`, `provider_mid_stream`, `invalid_output` | залежить від kind | Upstream відхилив запит або output не пройшов перевірки |
| 504 | `provider_timeout`, `request_timeout` | true | Timeout спроби або повного request deadline |
| 500 | `internal_error` | false | Неочікувана серверна помилка |

## Нотатки для клієнта

- `retryable=true` не означає безумовно повторювати негайно; застосовуйте backoff і поважайте денний бюджет.
- Успішна відповідь повертає `X-Cache: HIT|MISS|BYPASS`; для явного обходу кешу передайте `X-Cache-Bypass: true`. Cache hit позначає `provider="cache"`; денний ліміт HTTP-запитів діє й на cache hit, а provider-call ліміт — лише на мережеві виклики.
- `request_id` слід прикладати до повідомлення про проблему, але не використовувати як секрет доступу.
- Результат проходить Pydantic-схему, domain rule (`insufficient_data` узгоджується з `Інше`) та content checks (українська кирилиця й відсутність чисел, яких не було у зверненні). Невалідний результат спричиняє один повтор із повідомленням про помилку; друга помилка має `kind=invalid_output`. Сирий output моделі не зберігається й не повертається.
- Mock failure injection (`MOCK_FAILURE_MODE`) призначена лише для тестів/демонстрації обробки збоїв; не вмикайте її на production.
- Повний каталог помилок, дедлайни, retry/backoff, circuit breaker, збереження бюджету й TTL кешу описані в [reliability.md](reliability.md).
