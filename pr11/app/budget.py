"""Денний ліміт витрат: скільки застосунок може витратити за добу.

Обмеження частоти з ПР10 рахує запити за хвилину і не завадить
витратити місячний бюджет рівномірним потоком. Тут рахуються гроші за
день на весь застосунок. Ліній дві: мʼяка — попередження на частці
`WARN_AT` (оператор бачить, журнал отримує `WARNING`), жорстка —
відмова після вичерпання.

Модуль знає лише суму, ліміт і день. Шлюз (`app/gateway.py`) викликає
`check()` перед платним звертанням до провайдера і `record(cost)`
після нього; веб-рівень показує `status()` на сторінці.

Функції нижче — заготовки. Рішення з розділу 2 практичної роботи:

* де перевіряти: перед кожним платним викликом у шлюзі — обовʼязково
  (влучання в кеш безкоштовне й перевірки не потребує); чи ще й до
  запуску фонової роботи, щоб оператор дізнався одразу, а не подією
  через секунду;
* що з двома одночасними викликами на залишок бюджету: обидва пройдуть
  перевірку. Резервувати очікувану вартість наперед і уточнювати після
  — чи змиритися з невеликим перевищенням;
* стан на диску: лічильник у памʼяті обнулюється з перезапуском — і
  перезапуск «поповнює» бюджет. Файл у `state/` з датою і сумою,
  атомарний запис, як у ПР9;
* межа доби: за яким часом — локальним чи UTC; коли саме відновлюється
  ліміт і як це сказати операторові (`resets_at`);
* чернетка, яка вже генерується, коли бюджет вичерпався посеред неї:
  дати завершити чи перервати;
* вартість `None` (не визначено): рахувати як нуль, як оцінку, чи
  відмовляти, бо не знаємо, скільки витратили.
"""

import json
import os
import threading
from datetime import datetime, time as datetime_time, timedelta
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

DAILY_USD = float(os.getenv("BUDGET_DAILY_USD", "1.00"))
WARN_AT = float(os.getenv("BUDGET_WARN_AT", "0.8"))
BUDGET_FILE = os.getenv("BUDGET_FILE", "state/budget.json")


class BudgetExceeded(Exception):
    """Денний ліміт вичерпано. `spent`, `limit` — у доларах; `resets_at` —
    коли ліміт відновиться, у форматі ISO."""

    def __init__(self, spent: float, limit: float, resets_at: str) -> None:
        super().__init__(f"денний ліміт витрат {limit:.2f} $ вичерпано (витрачено {spent:.4f} $); "
                         f"відновиться {resets_at}")
        self.spent = spent
        self.limit = limit
        self.resets_at = resets_at


def settings() -> dict:
    """Чинні налаштування — для сторінки."""
    return {"daily_usd": DAILY_USD, "warn_at": WARN_AT, "file": BUDGET_FILE}


_lock = threading.RLock()
_reserved = 0.0
_reservations: dict[int, float] = {}


def _today() -> str:
    return datetime.now().astimezone().date().isoformat()


def _read() -> dict:
    path = Path(BUDGET_FILE) if BUDGET_FILE else None
    data = {}
    if path and path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Не вдалося прочитати стан денного бюджету {path}: {exc}") from exc
    if data.get("day") != _today():
        data = {"day": _today(), "spent": 0.0}
    return data


def _write(data: dict) -> None:
    if not BUDGET_FILE:
        return
    path = Path(BUDGET_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(temp, path)


def _resets_at() -> str:
    tomorrow = datetime.now().astimezone().date() + timedelta(days=1)
    return datetime.combine(tomorrow, datetime_time.min).astimezone().isoformat(timespec="seconds")


def check(expected_cost: float | None = None) -> None:
    global _reserved
    with _lock:
        data = _read()
        expected = max(0.0, expected_cost or 0.0)
        if data["spent"] + _reserved + expected > DAILY_USD + 1e-12:
            raise BudgetExceeded(data["spent"] + _reserved, DAILY_USD, _resets_at())
        _reserved += expected
        owner = threading.get_ident()
        _reservations[owner] = _reservations.get(owner, 0.0) + expected


def record(cost: float | None, context: dict | None = None) -> None:
    global _reserved
    with _lock:
        owner = threading.get_ident()
        reservation = _reservations.pop(owner, 0.0)
        _reserved = max(0.0, _reserved - reservation)
        data = _read()
        actual = max(0.0, float(cost or 0.0))
        old_spent = float(data.get("spent", 0.0))
        data["spent"] = round(old_spent + actual, 8)
        _write(data)
        if DAILY_USD > 0 and old_spent < DAILY_USD * WARN_AT <= data["spent"]:
            import logging
            logging.getLogger("app.budget").warning("budget.warning", extra={**(context or {}), "spent": data["spent"], "limit": DAILY_USD, "warn_at": WARN_AT})


def status() -> dict:
    with _lock:
        data = _read()
        spent = float(data.get("spent", 0.0))
        return {"day": data["day"], "spent": spent, "limit": DAILY_USD,
                "remaining": max(0.0, DAILY_USD - spent),
                "warning": DAILY_USD > 0 and spent >= DAILY_USD * WARN_AT,
                "exceeded": spent >= DAILY_USD, "resets_at": _resets_at()}

