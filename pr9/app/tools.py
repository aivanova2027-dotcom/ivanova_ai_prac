"""Дозволені інструменти магазину, їхні схеми, перевірки й виконання.

У ПР9 інструменти не змінюються: ті самі описи, та сама перевірка
(назва, JSON, схема, власник, дозволеність) і той самий відбір полів.
Змінюється лише те, хто їх викликає. Агент (`app/assistant.py`)
викликає їх, коли так вирішила модель; workflow (`app/workflow.py`) —
коли до цього дійшов його код. В обох випадках виклик іде через
`call` і повертає `ToolResult`, тож перевірка власника й відбір полів
працюють однаково для обох підходів.

Якщо workflow знадобиться операція, якої у вашому наборі інструментів
немає (наприклад, перелік уже створених заявок на повернення), додайте
її тут — з тією самою перевіркою, — а не викликайте сервіс напряму з
workflow.

Інструменти помічника: що модель може попросити виконати і як це
перевіряється.

Єдине місце застосунку, яке знає і про модель, і про сервіс магазину
(`shop/service.py`). Тут описано інструменти для моделі, тут перевіряють
аргументи, які вона повернула, і тут викликають сервіс. Модуль моделі
(`app/llm.py`) не знає, які інструменти існують, а сервіс не знає, що
його викликає модель.

Набір можливостей помічника задано (розділ 2 практичної роботи):

* перелік замовлень клієнта і стан конкретного замовлення;
* пошук товарів у каталозі й картка товару;
* наявність товару на складі;
* вартість і строк доставки;
* заявка на повернення товару.

Скасування замовлення — на ваш розсуд, з обґрунтуванням. Адміністративні
операції сервісу моделі недоступні за жодних умов.

Функції нижче — заготовки. Рішення з розділу 2 практичної роботи:

* скільки інструментів і які саме: одна функція сервісу — один
  інструмент, чи інакше; як їх назвати й описати, щоб модель обирала
  правильно — і коли не обирала жодного;
* які параметри має кожен інструмент і як їх обмежити схемою: типи,
  переліки допустимих значень, формати, межі;
* звідки береться, хто клієнт: з аргументів, які заповнила модель, чи з
  контексту сеансу, який модель не бачить і не може змінити;
* що перевірити після схеми: чи існує замовлення, чиє воно, чи
  дозволена операція;
* що повертати моделі з результату сервісу: запис цілком чи лише
  потрібні поля — і чому;
* як повідомляти моделі про відмову й помилку так, щоб вона могла
  пояснити їх клієнтові, не вигадуючи.
"""

import json
import logging
from dataclasses import dataclass
from datetime import date, timedelta

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from shop import service


@dataclass
class Context:
    """Те, що відомо про сеанс незалежно від моделі.

    `customer_id` — клієнт, який увійшов. У справжньому застосунку його
    бере веб-рівень із сесії після автентифікації; тут його обирають на
    сторінці. Модель цього поля не бачить і змінити не може.
    """

    customer_id: str


@dataclass
class ToolResult:
    """Підсумок одного виклику інструмента.

    `status` — що сталося, наприклад: `ok` — виконано; `rejected` —
    виклик не пройшов ваших перевірок, сервіс не викликався; `error` —
    сервіс відмовив або не відповів. `content` — те, що піде моделі як
    результат виклику. `reason` — пояснення для журналу й сторінки, якщо
    виклик відхилено або він завершився помилкою. `arguments` —
    аргументи після перевірки, якщо до неї дійшло. Склад полів — ваше
    рішення; `app/assistant.py` і сторінка працюють з тим, що тут буде.
    """

    status: str
    content: dict | list | str | None = None
    reason: str | None = None
    arguments: dict | None = None


_S = {"type": "object", "additionalProperties": False}
_SCHEMAS = {
    "list_orders": {**_S, "properties": {}, "required": []},
    "get_order": {**_S, "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
    "search_products": {**_S, "properties": {"query": {"type": "string"}}, "required": ["query"]},
    "get_product": {**_S, "properties": {"sku": {"type": "string"}}, "required": ["sku"]},
    "get_stock": {**_S, "properties": {"sku": {"type": "string"}}, "required": ["sku"]},
    "delivery_quote": {**_S, "properties": {"city": {"type": "string"}, "method": {"type": "string", "enum": ["branch", "courier", "pickup"]}, "items": {"type": "array", "items": {"type": "object", "properties": {"sku": {"type": "string"}, "quantity": {"type": "integer", "minimum": 1}}, "required": ["sku", "quantity"], "additionalProperties": False}}}, "required": ["city", "method", "items"]},
    "list_returns": {**_S, "properties": {"order_id": {"type": ["string", "null"]}}, "required": ["order_id"]},
    "check_return_eligibility": {**_S, "properties": {"order_id": {"type": "string"}, "sku": {"type": "string"}, "reason": {"type": "string", "enum": list(service.RETURN_REASONS)}, "quantity": {"type": "integer", "minimum": 1}}, "required": ["order_id", "sku", "reason", "quantity"]},
    "create_return": {**_S, "properties": {"order_id": {"type": "string"}, "sku": {"type": "string"}, "reason": {"type": "string", "enum": list(service.RETURN_REASONS)}, "quantity": {"type": "integer", "minimum": 1}, "comment": {"type": "string"}}, "required": ["order_id", "sku", "reason", "quantity", "comment"]},
    "cancel_order": {**_S, "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]},
}
_DESCRIPTIONS = {
    "list_orders": "Перелік лише замовлень клієнта з активного сеансу.",
    "get_order": "Перевірити замовлення клієнта; службові поля не повертаються.",
    "search_products": "Пошук у каталозі товарів.", "get_product": "Публічна картка товару.",
    "get_stock": "Наявність товару на складі.", "delivery_quote": "Розрахувати доставку.",
    "list_returns": "Перелік заявок на повернення.",
    "check_return_eligibility": "Перевірити актуальні правила повернення без створення заявки.",
    "create_return": "Створити заявку. Перед викликом обов'язково отримай підтвердження клієнта.",
    "cancel_order": "Скасувати замовлення, лише після явного підтвердження клієнта.",
}


def specs() -> list[dict]:
    """Повернути лише дозволені функції із JSON Schema аргументів."""
    return [{"type": "function", "function": {"name": name, "description": desc,
             "parameters": _SCHEMAS[name]}} for name, desc in _DESCRIPTIONS.items()]


def _public_order(order: dict) -> dict:
    return {key: order[key] for key in ("order_id", "created_at", "status", "status_label", "items", "total", "delivery") if key in order}


def _public_product(product: dict) -> dict:
    return {key: product[key] for key in ("sku", "name", "category", "price", "weight_kg", "warranty_months", "returnable", "bulky") if key in product}


def call(name: str, raw_arguments: str, ctx: Context) -> ToolResult:
    """Перевірити виклик, власника, а потім викликати дозволену операцію."""
    if name not in _SCHEMAS:
        return ToolResult("rejected", reason="Невідомий інструмент.")
    try:
        arguments = json.loads(raw_arguments or "{}")
        Draft202012Validator(_SCHEMAS[name]).validate(arguments)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return ToolResult("rejected", reason=f"Некоректні аргументи: {exc}")
    except ValidationError as exc:
        return ToolResult("rejected", reason=f"Аргументи не пройшли перевірку: {exc.message}")
    try:
        if name == "list_orders":
            value = service.list_orders(ctx.customer_id)
        elif name == "get_order":
            order = service.get_order(arguments["order_id"])
            if order.get("customer_id") != ctx.customer_id:
                return ToolResult("rejected", reason="Замовлення не знайдено для цього клієнта.", arguments=arguments)
            value = _public_order(order)
        elif name == "search_products":
            value = [{"sku": p["sku"], "name": p["name"], "category": p["category"], "price": p["price"]} for p in service.search_products(arguments["query"])]
        elif name == "get_product":
            value = _public_product(service.get_product(arguments["sku"]))
        elif name == "get_stock":
            value = service.get_stock(arguments["sku"])
        elif name == "delivery_quote":
            value = service.delivery_quote(arguments["city"], arguments["method"], arguments["items"])
        elif name == "list_returns":
            if arguments["order_id"]:
                order = service.get_order(arguments["order_id"])
                if order.get("customer_id") != ctx.customer_id:
                    return ToolResult("rejected", reason="Замовлення не знайдено для цього клієнта.", arguments=arguments)
            value = [{key: item[key] for key in ("return_id", "order_id", "sku", "quantity", "reason", "status")} for item in service.list_returns(arguments["order_id"])]
        elif name == "check_return_eligibility":
            order = service.get_order(arguments["order_id"])
            if order.get("customer_id") != ctx.customer_id:
                return ToolResult("rejected", reason="Замовлення не знайдено для цього клієнта.", arguments=arguments)
            item = next((line for line in order["items"] if line["sku"] == arguments["sku"]), None)
            if item is None or not 1 <= arguments["quantity"] <= item["quantity"]:
                return ToolResult("rejected", content={"eligible": False, "reason": "Товар або його кількість не відповідає замовленню."}, reason="Товар або його кількість не відповідає замовленню.", arguments=arguments)
            product = service.get_product(arguments["sku"])
            reason = None
            if order["status"] != "delivered":
                reason = "Повернення можливе лише після отримання замовлення."
            elif arguments["reason"] == "not_suitable":
                days = (service.today() - date.fromisoformat(order["delivery"]["delivered_at"])).days
                if not product["returnable"]:
                    reason = "Товар належної якості не підлягає поверненню."
                elif days > service.RETURN_WINDOW_DAYS:
                    reason = f"Строк повернення минув: {days} днів за дозволених {service.RETURN_WINDOW_DAYS}."
            elif arguments["reason"] == "defect":
                delivered = date.fromisoformat(order["delivery"]["delivered_at"])
                if service.today() > delivered + timedelta(days=30 * product["warranty_months"]):
                    reason = "Гарантійний строк минув."
            value = {"eligible": reason is None, "reason": reason, "order_status": order["status_label"], "returnable": product["returnable"], "warranty_months": product["warranty_months"]}
            if reason:
                return ToolResult("rejected", content=value, reason=reason, arguments=arguments)
        elif name in ("create_return", "cancel_order"):
            order = service.get_order(arguments["order_id"])
            if order.get("customer_id") != ctx.customer_id:
                return ToolResult("rejected", reason="Замовлення не знайдено для цього клієнта.", arguments=arguments)
            if name == "create_return":
                value = service.create_return(arguments["order_id"], arguments["sku"], arguments["reason"], arguments["quantity"], arguments["comment"])
                value = {key: value[key] for key in ("return_id", "order_id", "sku", "quantity", "reason", "status", "next_steps")}
            else:
                value = _public_order(service.cancel_order(arguments["order_id"]))
        else:
            return ToolResult("rejected", reason="Операція не дозволена.")
        return ToolResult("ok", content=value, arguments=arguments)
    except service.ShopError as exc:
        status = "error" if exc.code == "unavailable" else "rejected"
        reason = "Сервіс магазину тимчасово недоступний; спробуйте пізніше." if exc.code == "unavailable" else str(exc)
        return ToolResult(status, content={"error": reason}, reason=reason, arguments=arguments)
    except Exception:
        logging.exception("Unexpected store tool failure: %s", name)
        return ToolResult("error", content={"error": "Внутрішня помилка інструмента."}, reason="Внутрішня помилка інструмента.", arguments=arguments)
