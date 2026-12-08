# AI FAQ Assistant

Класифікатор звернень і помічник чернеток відповідей: FastAPI, легкий HTML-інтерфейс, mock, OpenAI або Gemini.

## Можливості

- класифікація звернення за категорією і тональністю та чернетка ввічливої відповіді;
- mock-провайдер без зовнішніх AI-викликів;
- OpenAI-сумісний API або Gemini через HTTP зі структурованою Pydantic JSON Schema;
- шаровий контекст із затвердженими FAQ-фрагментами, недовірене звернення в роздільниках та ліміт контексту;
- валідація структури/змісту з одним виправним повтором і контрольованим `invalid_output`;
- recorded provider з offline replay, record і passthrough режимами;
- Pydantic-валідація з HTTP 422;
- `DEMO_TOKEN`, ліміт запитів на IP та денний лічильник;
- відкриті readiness/version endpoints, smoke-перевірка та Dockerfile;
- дедлайни, обмежені retries, provider circuit breaker, одночасність, окремі бюджети provider calls, tenant-scoped TTL cache та JSONL telemetry.

## Вимоги

- Python 3.12.7 (версія зазначена в `runtime.txt`);
- Git;
- AI API-ключ потрібен лише для реального провайдера. Mock-режим не потребує ключа або мережевого доступу до LLM.

## Перевірка чистого клону (Windows PowerShell)

Це індивідуальний проєкт у папці `individual-project-ai-faq-assistant` репозиторію. Клонуйте репозиторій і перейдіть до папки проєкту:

```powershell
$repoUrl = "https://github.com/aivanova2027-dotcom/ivanova_ai_prac"
Set-Location ..
git clone $repoUrl clean-test
Set-Location .\clean-test\individual-project-ai-faq-assistant
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements-dev.txt
Copy-Item .env.example .env
python scripts/init_data.py
```

Перевірте, що в `.env` встановлено `AI_PROVIDER=mock` і `AI_ENABLED=true`. Замініть `DEMO_TOKEN` на власне локальне значення. Запустіть тести:

```powershell
pytest -q
```

У першому PowerShell-вікні запустіть сервер з одним worker:

```powershell
python scripts/run.py
```

У другому PowerShell-вікні встановіть те саме значення токена, що й у `.env`, та послідовно перевірте endpoints:

```powershell
$env:DEMO_TOKEN="your-local-demo-token"
python scripts/smoke.py http://127.0.0.1:8000
```

Smoke-тест перевіряє `/health`, `/version`, відмову без токена, валідний mock-запит, HTTP 422 для короткого тексту та HTML-сторінку `/`. Локальний offline eval із `k=3` запускається командою `python eval/run_suite.py --run-id local-mock-recheck --k 3` (кожен run-id може бути записаний лише один раз); порівняння кешу й uncached-запитів — `python eval/analyze.py --run-id pr18-cache-comparison`. Smoke для розгорнутого сервісу може опційно прогнати eval-набір (це викликає модель): `python scripts/smoke.py https://your-service.example --eval-cases eval/cases.json`; затримка за замовчуванням 15 секунд перед кожним викликом для ліміту 5 запитів/хвилину. Ініціалізація даних і запуск локального одного worker: `python scripts/run.py`. Окремо ідемпотентна ініціалізація: `python scripts/init_data.py`. Перевірені синтетичні fixtures доступні в режимі `AI_PROVIDER=recorded`, `RECORDED_MODE=replay`. Після успіху зупиніть сервер у першому вікні через Ctrl+C.

## Налаштування

Повний перелік змінних описаний у `.env.example`. Для локальної роботи без витрат використовуйте mock:

```text
APP_ENV=development
AI_PROVIDER=mock
AI_ENABLED=true
DEMO_TOKEN=your-local-demo-token
RATE_LIMIT_PER_MIN=5
DAILY_BUDGET_REQUESTS=50
DAILY_PROVIDER_CALLS=100
DATA_DIR=./data
```

Для реального провайдера задайте `AI_PROVIDER=openai` або `AI_PROVIDER=gemini`, `LLM_API_KEY`, `LLM_MODEL` та за потреби `LLM_BASE_URL`. Застосунок не запуститься, якщо вибрано реальний provider, а ключ відсутній. Не зберігайте ключ у Git, не вставляйте його у спільні логи та спершу налаштуйте жорсткий ліміт використання/витрат у кабінеті провайдера. Реальний smoke-запит викликає модель і може коштувати грошей.

Для тестів без мережі використовуйте `AI_PROVIDER=recorded` і `RECORDED_MODE=replay`; у `recordings/` зберігаються тільки структуровані відповіді та версія промпту, ім'я файла — SHA-256 від версії промпту й нормалізованого звернення, сам текст не записується. `record` дозволений лише на синтетичних кейсах і відхиляє очевидні email/телефон/довгі числові дані до виклику upstream; `passthrough` викликає вибраний `RECORDED_UPSTREAM`, але не записує результат. Справжній evaluation заблокований, якщо `RUN_REAL_LLM=1` явно не заданий.

`AI_ENABLED=false` вимикає класифікацію, не зупиняючи health/version endpoints. `CORS_ORIGINS` задає точні origin через кому. У `DATA_DIR` зберігаються демо-приклади та `budget.json`; на безкоштовному Render файловий стан тимчасовий і може зникнути після перезапуску.

## API та користувацький інтерфейс

Опис станів, доступності, retry-поведінки й скріншоти: [docs/ui-states.md](docs/ui-states.md). Поведінка timeout/retry, circuit breaker, кешу та логів: [docs/reliability.md](docs/reliability.md).

- `GET /`, `GET /health`, `GET /api/health`, `GET /version` — відкриті маршрути для інтерфейсу й перевірок.
- `POST /api/classify` — вимагає заголовок `X-Demo-Token`; текст має бути довжиною 5–2000 символів, інакше повертається 422.

```json
{"text":"Підкажіть, будь ласка, коли прибуде моя посилка?"}
```

## Розгортання на Render

Обрана платформа — Render Web Service із GitHub: безкоштовний варіант для легкого Python-сервісу без локальної моделі, з автозбіркою підключеної гілки. Безкоштовний сервіс може заснути після приблизно 15 хвилин простою, а його файловий диск тимчасовий. Деталі, актуальні числа тарифу й дата перевірки, таблиця компонентів, ліміти одного worker і інструкція відкату — у [docs/deployment.md](docs/deployment.md). Оцінювання й human rubric описані в [docs/evaluation.md](docs/evaluation.md); pinned dependencies, ліцензії та vulnerability-scan інструкція — у [docs/dependencies.md](docs/dependencies.md).

Основні команди Render:

- Build: `pip install -r requirements.txt`
- Start: `uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`
- Health Check Path: `/health`

Після деплою додайте `DEMO_TOKEN` у змінні середовища Render та перевірте сервіс:

```powershell
$env:DEMO_TOKEN="your-deployed-demo-token"
python scripts/smoke.py https://your-service.onrender.com
```

Для переходу з mock на реальний AI встановіть жорсткий доступний ліміт витрат у провайдера, створіть окремий ключ для deployment, додайте його тільки у Render Secrets, задайте provider/model та redeploy. Перевірте health і повторіть smoke-тест після redeploy або перезапуску. Реальний валідний smoke-запит надсилається до платної моделі.

## Відкат

Позначайте перевірений реліз тегом Git `v1.0`. Якщо наступний Render deploy не пройшов перевірки, використайте **Rollback** у панелі Render для повернення до попереднього успішного deploy. Відкат коду не відновлює дані тимчасового диска; надійний захист від витрат — ліміти в кабінеті провайдера.
