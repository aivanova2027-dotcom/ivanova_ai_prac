"""Підставний провайдер: поводиться як справжній, але без мережі й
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

import json
import os
import random
import threading
import time
from pathlib import Path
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

    def _text(self, request: Request) -> str:
        request_id = request.metadata.get("request_id")
        data = json.loads((Path(__file__).parents[2] / "samples" / "requests.json").read_text(encoding="utf-8"))
        sample = next((item for item in data if item["id"] == request_id), None)
        if sample is None:
            raise ProviderError("bad_request", "Невідоме звернення.")
        return sample["reply_example"]

    @staticmethod
    def _pause(seconds: float, request: Request) -> None:
        cancel_event = request.metadata.get("_cancel_event")
        if isinstance(cancel_event, threading.Event):
            if cancel_event.wait(seconds):
                raise ProviderError("cancelled", "Генерацію скасовано.")
        else:
            time.sleep(seconds)

    @staticmethod
    def _fail(kind: str) -> None:
        messages = {"rate_limit": ("rate_limit", True, 2.0),
                    "timeout": ("timeout", True, None),
                    "unavailable": ("unavailable", True, None),
                    "auth": ("auth", False, None),
                    "mid_stream": ("unavailable", True, None)}
        if kind in messages:
            mapped, retryable, retry_after = messages[kind]
            raise ProviderError(mapped, "Тестовий збій провайдера.", retryable=retryable,
                                retry_after=retry_after, detail=f"mock failure: {kind}")

    def complete(self, request: Request) -> Result:
        self._pause(FIRST_DELAY_MS / 1000, request)
        if random.random() < FAILURE_RATE:
            self._fail(FAILURE_KIND)
        text = self._text(request)
        self._pause(max(0, len(text) * DELAY_MS / 1000), request)
        return Result(text, self.name, self.model, {"total_tokens": len(text.split())}, "stop")

    def stream(self, request: Request) -> Iterator[Chunk]:
        self._pause(FIRST_DELAY_MS / 1000, request)
        fails = random.random() < FAILURE_RATE
        if fails and FAILURE_KIND != "mid_stream":
            if FAILURE_KIND == "timeout":
                self._pause(max(0.1, float(os.getenv("LLM_TIMEOUT", "20")) + 0.1), request)
            self._fail(FAILURE_KIND)
        text = self._text(request)
        words = text.split(" ")
        for index, word in enumerate(words):
            if index:
                self._pause(DELAY_MS / 1000, request)
            if fails and FAILURE_KIND == "mid_stream" and index == max(1, len(words) // 3):
                raise ProviderError("unavailable", "Потік відповіді перервався.", retryable=True,
                                    detail="mock mid-stream interruption")
            yield Chunk(word if index == 0 else " " + word, model=self.model)
        yield Chunk("", {"total_tokens": len(words)}, "stop", self.model)
