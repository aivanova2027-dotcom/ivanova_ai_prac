"""Кеш відповідей: однакове питання — одна оплата.

Повтори беруться звідусіль: «Повторити» без правок, пʼять натискань
поспіль, двоє операторів над одним зверненням. Кеш повертає готовий
результат, не звертаючись до провайдера, — і це видно операторові,
журналу й бюджету.

Модуль знає `Request` і `Result` з контракту провайдера і більше
нічого: ані хто питає, ані навіщо. Шлюз (`app/gateway.py`) перед
першою спробою питає `get(make_key(...))`, після вдалої генерації
кладе `put`; прапорець `fresh` у `Request.metadata` каже кеш оминути.

Функції нижче — заготовки. Рішення з розділу 2 практичної роботи:

* що входить у ключ: усе, що впливає на відповідь (провайдер, модель,
  версія prompt, повідомлення, температура, `max_tokens`), і нічого з
  того, що не впливає (клієнт, номер чернетки, час). Канонічне подання
  — `json.dumps(..., sort_keys=True)` → `hashlib.sha256`;
* термін життя: факти звернення змінюються; що таке «застаріло» для
  чернетки — година, день? Коли видаляти прострочене — при читанні чи
  окремо;
* сховище: словник у памʼяті (зникає з перезапуском) чи файл JSON у
  `state/` (переживає, але потребує обмеження розміру й атомарного
  запису). Що робити, коли записів більше за `MAX_ENTRIES`;
* що кешувати: результат запасного варіанту? підставного провайдера?
  відповідь, у якій `finish_reason` не `stop`;
* `fresh` оминає читання — а запис? Нова чернетка після «Повторити»
  має замінити стару в кеші чи ні;
* пʼять однакових запитів одночасно промахнуться всі — чи має другий
  чекати на перший (обʼєднання запитів у польоті) і скільки;
* лічильники для `stats`: влучання, промахи, обходи, записів зараз;
  чи скидати їх із перезапуском.
"""

import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from pathlib import Path

from dotenv import load_dotenv

from .providers.base import Request, Result

load_dotenv()

ENABLED = os.getenv("CACHE_ENABLED", "1") == "1"
TTL_SECONDS = float(os.getenv("CACHE_TTL_SECONDS", "3600"))
MAX_ENTRIES = int(os.getenv("CACHE_MAX_ENTRIES", "500"))
# Порожнє значення — кеш лише в памʼяті процесу.
CACHE_FILE = os.getenv("CACHE_FILE", "state/cache.json")


def settings() -> dict:
    """Чинні налаштування — для сторінки й журналу."""
    return {
        "enabled": ENABLED,
        "ttl_seconds": TTL_SECONDS,
        "max_entries": MAX_ENTRIES,
        "file": CACHE_FILE or None,
    }


_lock = threading.RLock()
_entries: OrderedDict[str, dict] = OrderedDict()
_counts = {"hits": 0, "misses": 0, "bypassed": 0}


def _load() -> None:
    if not CACHE_FILE:
        return
    path = Path(CACHE_FILE)
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        for key, value in data.items():
            _entries[key] = value
    except (OSError, ValueError, TypeError):
        logging.getLogger("app.cache").exception("cache.load_failed", extra={"file": str(path)})
        _entries.clear()
    now = time.time()
    for key in list(_entries):
        if now - _entries[key].get("saved_at", 0) >= TTL_SECONDS:
            del _entries[key]
    while len(_entries) > max(0, MAX_ENTRIES):
        _entries.popitem(last=False)


def _save() -> None:
    if not CACHE_FILE:
        return
    path = Path(CACHE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    try:
        temp.write_text(json.dumps(_entries, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, path)
    except OSError:
        logging.getLogger("app.cache").exception("cache.write_failed", extra={"file": str(path)})


_load()


def make_key(request: Request, prompt_version: str, *, provider: str = "", model: str | None = None) -> str:
    payload = {"provider": provider, "model": model or request.model, "prompt_version": prompt_version,
               "messages": request.messages, "temperature": request.temperature, "max_tokens": request.max_tokens}
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def get(key: str) -> Result | None:
    if not ENABLED:
        return None
    with _lock:
        item = _entries.get(key)
        if not item:
            _counts["misses"] += 1
            return None
        if time.time() - item["saved_at"] >= TTL_SECONDS:
            del _entries[key]
            _save()
            _counts["misses"] += 1
            return None
        _entries.move_to_end(key)
        _counts["hits"] += 1
        return Result(**item["result"])


def put(key: str, result: Result) -> None:
    if not ENABLED:
        return
    with _lock:
        stored = {"text": result.text, "provider": result.provider, "model": result.model,
                  "usage": result.usage, "finish_reason": result.finish_reason, "elapsed": result.elapsed,
                  "cost": result.cost, "cost_estimated": result.cost_estimated, "cached": False}
        _entries[key] = {"saved_at": time.time(), "result": stored}
        _entries.move_to_end(key)
        while len(_entries) > max(0, MAX_ENTRIES):
            _entries.popitem(last=False)
        _save()


def note_bypass() -> None:
    with _lock:
        _counts["bypassed"] += 1


def stats() -> dict:
    with _lock:
        return {**_counts, "entries": len(_entries), "enabled": ENABLED}

