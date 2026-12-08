# ADR 0003: provider abstraction і конфігурована модель

- Статус: прийнято
- Дата: 2026-12-08

## Контекст

Потрібно перемикати безкоштовний deterministic baseline і реальні зовнішні LLM без зміни API-контракту. Підтримуються OpenAI-compatible endpoint та Gemini.

## Рішення

Використовувати `ClassificationProvider` protocol із типізованими `ProviderRequest` / `ProviderResult`. `AI_PROVIDER` обирає mock/openai/gemini/recorded; для OpenAI-сумісного API задаються `LLM_BASE_URL`, `LLM_MODEL` і `PROMPT_VERSION`. API key — `SecretStr`, передається лише HTTP заголовком. Промпт і generation parameters версіонуються у `prompts/classify/`; одна Pydantic-модель утворює схему провайдера та валідує результат. Зовнішня модель викликається тільки на POST класифікації; health не викликає модель. Mock за замовчуванням детермінований; recorded replay забезпечує offline-тести.

## Наслідки

- Є: service не залежить від конкретного HTTP payload провайдера; помилки переводяться в єдиний API envelope.
- Є: mock дає повторювані API/service тести без зовнішнього виклику.
- Модель може помилятися або піддатися prompt injection; код перевіряє схему, а людина затверджує остаточну відповідь.
- Пізніше: оцінювати точність, latency та вартість кожної пари provider/model на анонімізованому eval-наборі перед заміною production-конфігурації.
