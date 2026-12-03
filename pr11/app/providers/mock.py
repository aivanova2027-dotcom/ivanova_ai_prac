"""Заготовка з ПР10. Замініть цей файл своїм `pr10/app/providers/mock.py`.

Що перевірити в ПР11: підставний провайдер має повертати правдоподібний
`usage` (наприклад, за кількістю слів у запиті й відповіді), інакше
вартість, бюджет і порівняння з кешем не перевірити без ключа. За
замовчуванням він рахується за цінами справжнього (`MOCK_BILLABLE=1`).

Нижче — заготовка ПР10 без змін.

Підставний провайдер: поводиться як справжній, але без мережі й
ключа — і збоїть тоді, коли ви просите.

Навіщо він потрібен:

* застосунок запускається й демонструється без ключа і без доступу до
  провайдера — у поїзді, на захисті, в автоматичних тестах;
* збої відтворюються на вимогу. Дочекатися справжнього 429 чи обриву
  посеред streaming можна довго; тут вони стаються за налаштуванням;
* безкоштовний ліміт ключа не витрачається на перевірку кнопок.

Поводитися він має так само, як справжній: ті самі `Result`, `Chunk`,
`ProviderError`; фрагменти — із затримкою, а не всі одразу, інакше
сторінка не покаже, як виглядає streaming. Текст відповіді не мусить
бути розумним — досить правдоподібного: у `samples/requests.json` для
кожного звернення є `reply_example`, а яке саме звернення зараз
обробляється, видно з `Request.metadata`.

Клас нижче — заготовка. Рішення з розділу 2 практичної роботи:

* звідки текст: `reply_example` за `metadata["request_id"]`, щось
  складене з останнього повідомлення користувача чи сталий рядок — і
  що робити, коли звернення невідоме;
* як відтворити кожен вид збою з `MOCK_FAILURE_KIND`: `timeout` —
  мовчати довше за таймаут чи одразу підняти `ProviderError("timeout")`?
  Перше чесніше, бо перевіряє ваш таймаут, а не лише обробку помилки;
  `rate_limit` — з яким `retry_after`; `mid_stream` — обрив після
  кількох фрагментів, коли частину тексту вже показано;
* випадковість: `MOCK_FAILURE_RATE=0.3` дає різні прогони — зручно для
  демонстрації, незручно для тестів. Чи потрібен спосіб зробити збій
  детермінованим (наприклад, через `metadata`);
* чи має підставний провайдер поважати скасування: якщо споживач
  перестав читати фрагменти, затримки мають припинитися.

Значення нижче читаються з `.env`; їхній зміст описано в
`.env.example`.
"""

import os
import random
import time
from typing import Iterator

from dotenv import load_dotenv

from .base import Chunk, ProviderError, Request, Result

load_dotenv()

FIRST_DELAY_MS = int(os.getenv("MOCK_FIRST_DELAY_MS", "600"))
DELAY_MS = int(os.getenv("MOCK_DELAY_MS", "40"))
FAILURE_RATE = float(os.getenv("MOCK_FAILURE_RATE", "0"))
FAILURE_KIND = os.getenv("MOCK_FAILURE_KIND", "unavailable")


class MockProvider:
    """Провайдер без моделі: канонічні тексти, затримки, збої на вимогу."""

    name = "mock"
    model = "mock-1"

    def _reply(self, request: Request) -> str:
        from .. import samples
        sample = samples.get(str(request.metadata.get("request_id", "")))
        return sample.get("reply_example", "Дякуємо за звернення. Оператор уточнить деталі та повернеться з відповіддю.") if sample else "Дякуємо за звернення. Оператор уточнить деталі та повернеться з відповіддю."

    @staticmethod
    def _usage(request: Request, text: str) -> dict:
        prompt_chars = sum(len(str(m.get("content", ""))) for m in request.messages)
        return {"prompt_tokens": max(1, round(prompt_chars / 2.5)),
                "completion_tokens": max(1, round(len(text) / 2.5)),
                "total_tokens": max(2, round((prompt_chars + len(text)) / 2.5))}

    def complete(self, request: Request) -> Result:
        parts = list(self.stream(request))
        text = "".join(chunk.text for chunk in parts)
        return Result(text=text, provider=self.name, model=self.model,
                      usage=next((c.usage for c in reversed(parts) if c.usage), None), finish_reason="stop")

    def stream(self, request: Request) -> Iterator[Chunk]:
        failure = FAILURE_KIND if random.random() < FAILURE_RATE else ""
        if failure == "auth":
            raise ProviderError("auth", "Провайдер відхилив облікові дані.", retryable=False)
        if failure == "rate_limit":
            raise ProviderError("rate_limit", "Провайдер тимчасово обмежив запити.", retryable=True, retry_after=1)
        if failure == "unavailable":
            raise ProviderError("unavailable", "Провайдер тимчасово недоступний.", retryable=True)
        if failure == "timeout":
            time.sleep(FIRST_DELAY_MS / 1000)
            raise ProviderError("timeout", "Час очікування відповіді минув.", retryable=True)
        time.sleep(FIRST_DELAY_MS / 1000)
        text = self._reply(request)
        chunks = [text[i:i + 24] for i in range(0, len(text), 24)] or [""]
        for index, piece in enumerate(chunks):
            if index:
                time.sleep(DELAY_MS / 1000)
            if failure == "mid_stream" and index >= max(1, len(chunks) // 2):
                raise ProviderError("unavailable", "Потік відповіді обірвався.", retryable=True)
            yield Chunk(piece, self._usage(request, text) if index == len(chunks) - 1 else None,
                        "stop" if index == len(chunks) - 1 else None)

