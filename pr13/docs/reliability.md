# Надійність, кешування та спостережуваність (ПР18)

## Межі залежностей і поведінка при збоях

| Залежність | Як виявляємо | Поведінка сервісу | Що бачить користувач / kind | Відтворення |
|---|---|---|---|---|
| LLM: мережа/таймаут | HTTPX connect/read/write timeout або загальний дедлайн | До двох спроб у межах спільного дедлайну; потім контрольована відмова | `504 provider_timeout` або `504 request_timeout`, можна повторити пізніше | `MOCK_FAILURE_MODE=timeout` для контракту; таймаут HTTPX тестується фейковим transport |
| LLM: HTTP 429 | Статус upstream і `Retry-After` | Короткий обмежений повтор лише якщо пауза вкладається в дедлайн; upstream 429 відрізняється від ліміту застосунку | `503 provider_rate_limit`, Retry-After, повторювано | `MOCK_FAILURE_MODE=rate_limit` або фейкова відповідь 429 |
| LLM: HTTP 5xx/мережа | HTTPX transport error або upstream 5xx | Експоненційна затримка з jitter; circuit breaker рахує лише transient доступність | `503 provider_unavailable` | `MOCK_FAILURE_MODE=unavailable` |
| LLM: auth/відхилений запит | Upstream 401/403 або інший 4xx | Без повторів; ці помилки не відкривають circuit breaker | `502 provider_auth` / `502 provider_rejected` | Фейкова upstream-відповідь 401/400 |
| LLM: невалідний output | Pydantic/правила предметної області | Одне виправне повторне формування; сирий текст не кешується | `502 invalid_output` після повтору | `MOCK_FAILURE_MODE=invalid_json`; unit-тест валідатора |
| FAQ-контекст/шаблон | Відсутній prompt або збій рендерингу | Readiness повертає 503; запит не викликає платний provider | Керована `internal_error`, без шляхів/stack trace | Невідомий `PROMPT_VERSION` у readiness-тесті |
| DATA_DIR / JSON-стан | Помилка читання/запису, перевірка readiness | Fail closed: не приймати запит, якщо budget state недоступний | `503 storage_unavailable` або `internal_error` | Невалідний/незаписуваний тимчасовий каталог |

Класифікація не змінює зовнішній стан і не надсилає відповідь клієнту. Відповідно, операцій з побічними ефектами та повторів таких операцій у потоці немає; фактичні provider-call спроби окремо обліковуються.

## Часові межі й повтори

- `LLM_TIMEOUT_SECONDS` — максимальний час однієї спроби (за замовчуванням 15 с).
- `LLM_READ_TIMEOUT_SECONDS` — межа бездіяльності під час читання відповіді (5 с); застосовується HTTPX як read timeout.
- `LLM_REQUEST_TIMEOUT_SECONDS` — повний дедлайн класифікації (35 с): очікування семафора, обидва етапи валідації, усі спроби й backoff. Залишок передається провайдеру; нова спроба/затримка не починається, якщо не вкладається в нього.
- `RETRY_MAX_ATTEMPTS=2` означає не більше двох спроб на один generation pass (один мережевий повтор), лише для timeout, provider rate limit і provider unavailable. Окремий corrective retry після невалідації output може дати ще один pass; загальна кількість усе одно обмежена спільним дедлайном і `DAILY_PROVIDER_CALLS`. Затримка: `min(RETRY_MAX_DELAY_SECONDS, base * 2^n + jitter)`; при `Retry-After` поважаємо принаймні вказану паузу, а якщо вона не вкладається в дедлайн — повертаємо вихідну помилку без повтору. HTTPX/SDK прихованих повторів не налаштовано.
- Значення є початковими запобіжниками, а не виміряним p95 реальної моделі. Останні локальні offline-вимірювання записані в [measurements.md](measurements.md), але ~1 ms mock/replay latency не прогнозує мережевий LLM. Перед production-зміною timeout/backoff слід зібрати latency/error percentiles і перевірити їх на окремому синтетичному наборі; зовнішній платний прогін тут не виконувався.

## Ліміти та circuit breaker

- `429 rate_limited` — ліміт клієнта/IP, `Retry-After: 60`.
- `503 provider_rate_limit` — окремий upstream rate limit; `Retry-After` переноситься з provider.
- `DAILY_BUDGET_REQUESTS` обмежує вхідні HTTP-запити; `DAILY_PROVIDER_CALLS` окремо обмежує фактичні мережеві спроби, включно з повторами. Обидва лічильники зберігаються у `DATA_DIR/budget.json` разом із датою.
- `MAX_CONCURRENT_PROVIDER_CALLS` задає process-local semaphore (за замовчуванням 4). Для узгодженої поведінки запускати один worker; кілька реплік мають незалежні semaphore, кеш і breaker.
- Circuit breaker: `closed` → `open` після трьох transient availability failures → `half_open` після 30 с і дозволяє одну probe-спробу. Успіх закриває breaker. Auth/rejected, schema/content errors і бюджетні відмови не рахуються як недоступність. `GET /health` повертає стан у `provider_circuit` без виклику моделі; readiness лишається доступним і в `open`, оператор бачить стан у health та warning logs.
- `AI_ENABLED=false` — ручний вимикач класифікації без зупинки health/version/UI.

## Погіршення сервісу

1. Точний cache hit для того самого власника й незмінної конфігурації повертає перевірений результат без LLM.
2. Для нового/простроченого результату сервіс робить обмежені тимчасові повтори.
3. Якщо provider circuit відкритий, бюджет вичерпаний або provider не відновився — чесна контрольована відмова з `request_id`; невідповідна стара відповідь і «запасна» модель автоматично не підставляються. Так уникаємо непомітної зміни якості/походження та додаткових неконтрольованих витрат.
4. Mock/replay залишаються режимами локальної розробки й оцінювання, не fallback-відповіддю для реального користувацького запиту.

## Кеш

Кеш у пам'яті процесу має TTL 300 с і межу 1000 записів; TTL та розмір задаються `CACHE_TTL_SECONDS` і `CACHE_MAX_ENTRIES`. Ключ — SHA-256 від канонічного набору: хеш власника, хеш точного тексту, provider/model, версія prompt/schema, fingerprint затверджених FAQ-фрагментів і параметри temperature/max tokens. Сирий текст не входить ні в ключ, ні в логи.
Власник ізольований за клієнтською IP; однаковий текст різних власників не ділить відповідь. Зміна моделі, промпту, схеми чи параметрів породжує інший ключ; FAQ поки є versioned локальним контекстом без зовнішнього динамічного каталогу.

Кешуються лише успішні результати після валідації. Помилки не кешуються. Структурований результат (але не сирий текст звернення) залишається в пам'яті процесу до TTL/eviction; якщо це неприйнятно для даних, встановіть `CACHE_TTL_SECONDS=0`. Cache hit позначається `provider="cache"` та HTTP `X-Cache: HIT`; miss має `X-Cache: MISS`.
Для явного обходу читання й запису надсилайте `X-Cache-Bypass: true` (`X-Cache: BYPASS`). Endpoint request budget витрачається й на cache hit, але provider-call budget — ні. Кеш process-local, тому інвалідовується перезапуском/TTL; для інвалідації без рестарту треба змінити версію prompt/schema/model або вимкнути TTL.

Offline cache comparison та її зведення: `python eval/analyze.py --run-id pr18-cache-comparison`; скрипт виконує однакові eval cases спершу з обходом кешу, потім двічі з кешем і записує `eval/runs/pr18-cache-comparison.json`. За замовчуванням використовуйте mock; зовнішні провайдери вимагають `RUN_REAL_LLM=1`.

Початковий прогін 2026-12-08: усі 8/8 кейсів дали cache hit; локальна середня latency uncached була 0.97 ms, cache-hit — 0.51 ms. Категорії/тональність не поліпшилися від кешу (це повтор того самого результату): mock має 6/8 та 5/8 точних збігів відповідно. Вимірювання зроблено в одному локальному середовищі на mock і не прогнозує production чи зовнішню модель; сирі звернення у звіт не записуються. Деталі: [pr18 cache comparison](../eval/runs/pr18-cache-comparison.json).

## Каталог помилок

API помилки мають поля `kind`, `message`, `retryable`, `request_id`; 422 додатково може мати `field_errors`. Невідомі винятки — лише `internal_error` із загальним повідомленням; stack trace, шляхи, provider body, ключі й текст звернення не повертаються клієнту.

| kind | Значення |
|---|---|
| `validation_error` | Вхід не відповідає схемі (422) |
| `unauthorized` | Відсутній/неправильний demo token (401) |
| `rate_limited` | Ліміт клієнта (429 + Retry-After) |
| `budget_exhausted` | Денний бюджет запитів/provider calls (429; повтор не пропонується UI) |
| `ai_disabled` | AI вимкнено адміністратором (503) |
| `provider_timeout`, `request_timeout` | Timeout спроби / повного дедлайну (504) |
| `provider_rate_limit` | Upstream rate limit (503, можливий Retry-After) |
| `provider_unavailable` | Тимчасова недоступність upstream (503) |
| `provider_auth`, `provider_rejected` | Постійна upstream auth/input відмова (502, без retry) |
| `provider_invalid_json`, `provider_mid_stream` | Невалідна/обірвана відповідь provider (502) |
| `invalid_output` | Структурований результат не пройшов перевірки після одного corrective retry (502) |
| `circuit_open` | Запобіжник блокує недоступний provider (503 + Retry-After) |
| `storage_unavailable` | Не вдалося прочитати/записати бюджетний стан (503) |
| `not_found` | Маршрут/ресурс відсутній (404) |
| `internal_error` | Непередбачений внутрішній збій (500, без витоку деталей) |

## Request ID та логи

`X-Request-ID` від клієнта приймається лише як валідний UUID і канонізується; довільне значення замінюється серверним UUID, щоб користувацький текст не потрапив у поле логу. Значення повертається в заголовку та в тілі помилки і передається через контекст, provider, retry, cache та підсумковий log event.
Кожний JSON line має timestamp/level/event і тільки allowlist операційних полів (request ID, provider/model, error kind, category/sentiment, лічильники контексту, retry/cache/breaker status). Сирі звернення, email/телефони/ПД, API keys, stack traces і локальні шляхи в логах не зберігаються.

JSON-lines надсилаються в stdout і в ротований `LOG_FILE` (за замовчуванням OS temp directory поза repository; заданий вручну шлях у repository відхиляється); `LOG_MAX_BYTES` та `LOG_BACKUP_COUNT` задають ротацію.
Автоматичний тест перевіряє allowlist formatter і відсутність контрольного секрету/тексту.
