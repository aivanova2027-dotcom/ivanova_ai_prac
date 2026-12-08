# Архітектура прототипу ПР14

Статус: **є** — реалізовано в поточному каркасі; **пізніше** — заплановано, зараз не підключено.

## Рівень 1 — контекст системи

```mermaid
flowchart LR
	Operator["Оператор підтримки<br/>людина: перевіряє та вирішує"] -->|HTTPS: HTML / JSON API| App["FAQ Assistant<br/>код + правила"]
	App -->|HTTPS JSON, timeout| LLM["OpenAI або Gemini<br/>зовнішня модель"]
	App -->|локальний JSON I/O| Store["DATA_DIR<br/>budget.json + demo.json"]
	LLM -->|структурований JSON| App
	App -->|чернетка, не відправляється автоматично| Operator
	FAQ[("Вбудовані затверджені FAQ-фрагменти<br/>є; зовнішня база пізніше")] -. "пошук релевантного фрагмента" .-> App
```

- **Код** контролює конфігурацію, вхідну/вихідну схему, автентифікацію, ліміти, формат помилок і сховище.
- **Модель** у real-режимі пропонує категорію, тональність і чернетку; їй не надаються інструменти чи право на зовнішню дію.
- **Людина** перевіряє факти й вирішує, чи використовувати/редагувати/відхилити чернетку. Відправлення, зміна статусу та повернення коштів не виконуються застосунком.

## Рівень 2 — контейнери / компоненти

```mermaid
flowchart TB
	Browser["Браузер: static/index.html<br/>Є"] -->|HTTPS, X-Demo-Token, JSON| API["FastAPI: routes + request_id + error envelope<br/>Є"]
	API --> Security["security.py: token, AI_ENABLED, limits<br/>Є"]
	API --> Service["ClassificationService: provider port<br/>Є"]
	Service --> Mock["MockProvider: deterministic + fault injection<br/>Є"]
	Service --> Real["RealLLMProvider: OpenAI/Gemini<br/>Є"]
	Service --> Recorded["RecordedProvider: replay / record / passthrough<br/>Є"]
	Real -->|HTTPS JSON, заданий timeout| Model["Зовнішній model API<br/>Є"]
	Security --> Storage["Storage protocol / JsonFileStorage<br/>Є"]
	Storage --> Disk["DATA_DIR: JSON budget/demo<br/>Є, один процес"]
	Service --> Retrieval["Context builder + approved FAQ snippets<br/>Є"]
	Retrieval -.-> FAQ["Зовнішній versioned FAQ store<br/>Пізніше"]
	Browser -->|операторська перевірка| Human["Людина: фінальна відповідь і дія<br/>Є як процес, не автоматизується"]
```

## Протоколи та межі

| Зв'язок | Протокол / межа | Стан |
|---|---|---|
| Браузер → API | HTTPS; JSON; `X-Demo-Token`; `X-Request-ID` повертається сервером | Є |
| API → provider port | Типізовані `ProviderRequest` / `ProviderResult`; один request-response; помилки `ProviderFailure` | Є |
| Real provider → model | HTTPS JSON через HTTPX async client, явний timeout; API key тільки в заголовку | Є |
| API → storage port | Локальний JSON I/O; атомарна заміна budget-файлу; один процес/репліка | Є; замінний in-memory fake для тестів |
| Сервіс → FAQ context | Невеликі вбудовані затверджені фрагменти, relevance by keyword, обмеження бюджету | Є; окреме версіоноване сховище пізніше |
| Оператор → клієнтська система | Людина вручну переносить/редагує чернетку | Є лише як ручний крок; інтеграції немає |

## Послідовність класифікації

1. Middleware створює `request_id`; він повертається в заголовку та є в логах.
2. FastAPI перевіряє JSON-схему, токен, `AI_ENABLED`, per-IP rate limit і денний ліміт.
3. `ClassificationService` будує `ProviderRequest` і викликає вибраний provider в межах того самого HTTP-запиту. Фонової черги немає.
4. Provider повертає структурований результат; спершу перевіряється Pydantic-схема, далі domain/content rules. Невалідний output отримує один retry, потім — `invalid_output`; лише перевірений результат додає provider/model і доходить до UI.
5. Керована помилка повертається єдиним контрактом із `kind`, `message`, `retryable`, `request_id`; сирий output моделі не показується й не зберігається.
6. Оператор переглядає відповідь; жодна відповідь не надсилається автоматично.

Health лише перевіряє storage readiness і наявність локальної версії промпту; платну модель не викликає. Додатковий компонент у health позначає готовність вбудованих FAQ-фрагментів.
