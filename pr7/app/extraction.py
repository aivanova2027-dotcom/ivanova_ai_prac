"""Конвеєр обробки документа: від байтів файлу до рішення, що з ним робити.

Єдине місце, яке знає всі кроки послідовно: підготувати зображення
(`images.prepare`), вилучити поля (`llm.extract`), перевірити їх
правилами (`rules.check`) і вирішити долю документа. Учасники одне про
одного не знають: модуль зображень — про модель, модель — про правила,
правила — про веб-рівень.

Рішення про документ — одне з трьох:

* `auto` — дані можна передати в реєстр платежів без людини;
* `review` — дані є, але їх має переглянути людина: причини перелічено;
* `reject` — це не рахунок на оплату або з документа нічого не взяти.

Рішення ухвалює код за результатами перевірок, а не модель. Функції
нижче — заготовки:

* які перевірки мають бути пройдені для `auto` і чи всі проблеми
  однаково важкі: неправильна одиниця виміру і неправильний IBAN
  коштують по-різному;
* що робити з полем, якого модель не прочитала, і з полем, яке вона
  прочитала, але про яке сама сказала, що не впевнена;
* що вимірювати окремо: підготовку, вилучення, перевірки.
"""

import time
from dataclasses import dataclass, field

from . import images, llm, rules
from .rules import Issue


@dataclass
class Result:
    """Результат конвеєра — те, з чим працює веб-рівень.

    `decision` — `auto`, `review` або `reject`; `reasons` — чому саме так,
    словами для людини. `document` — поля, які повернула модель і які
    пройшли схему (або `None`, якщо до цього не дійшло). `issues` —
    проблеми, знайдені правилами. `image` — розміри до й після підготовки.
    `elapsed` — час за етапами, наприклад `{"prepare": 0.05,
    "extraction": 6.8, "checks": 0.001}`. `usage` — токени, якщо модель
    викликалась.
    """

    decision: str
    reasons: list[str] = field(default_factory=list)
    document: dict | None = None
    issues: list[Issue] = field(default_factory=list)
    image: dict = field(default_factory=dict)
    model: str | None = None
    elapsed: dict = field(default_factory=dict)
    usage: dict | None = None
    raw_response: str | None = None


def decide(document: dict, issues: list[Issue]) -> tuple[str, list[str]]:
    """Вирішити долю документа за вилученими полями й знайденими
    проблемами. Повертає рішення і його причини."""
    if document.get("document_type") != "рахунок":
        return "reject", ["Документ не є рахунком на оплату"]

    required = (
        document.get("number"), document.get("date"),
        (document.get("supplier") or {}).get("name"),
        (document.get("supplier") or {}).get("code"),
        (document.get("supplier") or {}).get("iban"),
        (document.get("buyer") or {}).get("name"),
        (document.get("buyer") or {}).get("code"),
        document.get("total_without_vat"), document.get("vat"), document.get("total"),
    )
    missing = [value is None for value in required]
    if any(missing) or not document.get("items"):
        return "reject", ["З документа не вдалося надійно взяти обов'язкові поля"]

    if issues:
        reasons = [f"{issue.field}: {issue.message}" for issue in issues]
        return "review", reasons
    return "auto", ["Усі критичні поля на місці; усі програмні перевірки пройдено"]


def process(content: bytes) -> Result:
    """Обробити файл: підготувати → вилучити → перевірити → вирішити."""
    elapsed: dict[str, float] = {}

    started = time.perf_counter()
    prepared = images.prepare(content)
    elapsed["prepare"] = time.perf_counter() - started

    started = time.perf_counter()
    extracted = llm.extract(prepared)
    elapsed["extraction"] = extracted["elapsed"]

    started = time.perf_counter()
    document = extracted["document"]
    issues = rules.check(document)
    elapsed["checks"] = time.perf_counter() - started

    decision, reasons = decide(document, issues)
    return Result(
        decision=decision,
        reasons=reasons,
        document=document,
        issues=issues,
        image={"original": prepared.original, "sent": prepared.sent},
        model=extracted["model"],
        elapsed=elapsed,
        usage=extracted["usage"],
        raw_response=extracted["raw"],
    )
