"""Агент із ПР8: модель обирає інструменти, код перевіряє кожен виклик.

У ПР9 це **агентний підхід**, з яким порівнюється workflow: модель
сама обирає інструменти й порядок, код перевіряє кожен виклик і
обмежує кількість звертань. Змінювати його для порівняння не потрібно —
порівнюється саме те, що ви здали в ПР8. Звернення клієнта агент
отримує як питання.

Цикл помічника: від питання клієнта до відповіді, спертої на дані
магазину.

Єдине місце, яке знає послідовність: спитати модель з описами
інструментів (`llm.chat`), виконати виклики, які вона запропонувала
(`tools.call`), повернути їй результати і спитати ще раз — доки вона не
відповість текстом або доки не вичерпано обмеження. Учасники одне про
одного не знають: модель — про сервіс магазину, інструменти — про API
моделі, веб-рівень — ні про що з цього.

Функція `answer` обмежує цикл кількістю звертань; реалізація зберігає:

* скільки разів можна повернутися до моделі і що робити, коли ліміт
  вичерпано, а відповіді текстом так і немає;
* що робити, якщо модель запропонувала кілька викликів одразу: виконати
  всі, частину, жодного? Чи залежить це від того, що саме вони роблять?
* як звʼязати результат із викликом, до якого він належить;
* що потрапляє в журнал викликів (`ToolTrace`) і що з нього показувати
  на сторінці;
* що рахувати окремо: час моделі й час інструментів — це різні витрати.
"""

import json
import os
import time
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()

# Скільки разів можна звернутися до моделі за одне питання клієнта.
MAX_ROUNDS = int(os.getenv("TOOL_MAX_ROUNDS", "3"))


@dataclass
class ToolTrace:
    """Запис про один виклик інструмента — для сторінки й для перевірки.

    `round` — на якому звертанні до моделі його запропоновано (з 1).
    `name` і `arguments` — як їх повернула модель, до будь-яких
    перевірок. `status` і `reason` — що з викликом зробив ваш код.
    `result` — що повернулося моделі. `elapsed` — час виконання, секунди.
    """

    round: int
    name: str
    arguments: str
    status: str
    reason: str | None = None
    result: dict | list | str | None = None
    elapsed: float | None = None


@dataclass
class Answer:
    """Результат циклу — те, з чим працює веб-рівень.

    `text` — відповідь клієнтові. `calls` — журнал викликів інструментів
    у порядку виконання. `rounds` — скільки разів звертались до моделі.
    `stopped` — чому цикл завершився, наприклад `answer` (модель
    відповіла текстом) чи `limit` (вичерпано обмеження). `elapsed` — час
    за видами, наприклад `{"model": 3.4, "tools": 0.02}`. `usage` —
    токени запиту й відповіді, сумарно за всі звертання.
    """

    text: str
    calls: list[ToolTrace] = field(default_factory=list)
    rounds: int = 0
    stopped: str = "answer"
    model: str | None = None
    elapsed: dict = field(default_factory=dict)
    usage: dict | None = None


def answer(question: str, customer_id: str) -> Answer:
    """Виконати агентний цикл з обмеженням кількості звертань."""
    from . import llm, tools

    elapsed = {"model": 0.0, "tools": 0.0}
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    traces = []
    messages = llm.build_messages(question)
    last_model = None
    for round_number in range(1, MAX_ROUNDS + 1):
        try:
            response = llm.chat(messages, tools.specs())
        except llm.LLMError as exc:
            return Answer(f"Не вдалося обробити звернення через збій моделі: {exc}", traces, round_number - 1,
                          "model_error", last_model, elapsed, usage)
        elapsed["model"] += response["elapsed"]
        last_model = response["model"]
        for key in usage:
            usage[key] += response["usage"].get(key, 0)
        message = response["message"]
        if not message.tool_calls:
            return Answer(message.content or "Не вдалося сформувати відповідь.", traces, round_number,
                          "answer", last_model, elapsed, usage)
        messages.append(message.model_dump(exclude_none=True))
        for tool_call in message.tool_calls:
            name = tool_call.function.name
            raw = tool_call.function.arguments
            tool_started = time.perf_counter()
            result = tools.call(name, raw, tools.Context(customer_id))
            spent = time.perf_counter() - tool_started
            elapsed["tools"] += spent
            traces.append(ToolTrace(round_number, name, raw, result.status, result.reason,
                                    result.content, spent))
            content = result.content if result.content is not None else {"error": result.reason}
            messages.append({"role": "tool", "tool_call_id": tool_call.id,
                             "content": json.dumps(content, ensure_ascii=False)})
    return Answer("Досягнуто обмеження звертань до моделі; звернення передано оператору.", traces,
                  MAX_ROUNDS, "limit", last_model, elapsed, usage)
