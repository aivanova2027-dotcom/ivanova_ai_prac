"""Фонові задачі: чернетка генерується не в HTTP-запиті, а окремо.

`POST /api/drafts` повертається одразу з номером чернетки, а робота
триває у фоні: сторінка дізнається про стан через потік подій
(`GET /api/drafts/{id}/events`) або знімок (`GET /api/drafts/{id}`) і
може скасувати її (`POST /api/drafts/{id}/cancel`). Так чернетка не
прив'язана до одного HTTP-зʼєднання: сторінку можна перезавантажити,
а потім відкрити ту саму чернетку й побачити все, що встигло статися.

Модуль не знає, як влаштований шлюз і що саме генерується; він знає
лише `Draft`, події і те, що робота виконується не в потоці запиту.

Що тут дано готовим — реєстр чернеток і події. `emit` додає подію до
журналу чернетки й будить тих, хто чекає; `subscribe` віддає події
від указаного номера і далі в міру надходження, доки чернетка не
дійде до кінцевого статусу. Веб-рівень перетворює це на
server-sent events; реалізація фонової роботи до цього не торкається.

Заготовки — `start` і `cancel`. Рішення з розділу 2 практичної роботи:

* у чому виконувати: потік на чернетку, пул потоків, asyncio-задача?
  Що обмежує кількість одночасних робіт — це чи шлюз;
* порядок дій у фоновій роботі: яку подію й який статус виставити
  спершу, що робити з фрагментами, що — з результатом і з помилкою.
  Жоден виняток не має лишити чернетку в стані `running`;
* скасування — спільне: фонова робота сама перевіряє прапорець між
  фрагментами й спробами. Хто його ставить, де він живе, що
  відбувається з текстом, який уже надіслано, і чи може скасована
  чернетка потім стати `done`, якщо потік завершився пізніше;
* `cancel` для чернетки, яка вже завершена чи не існує, — помилка якого
  роду і з яким HTTP-статусом;
* що буває зі старими чернетками: реєстр у памʼяті росте з кожною.
  Скільки тримати і коли прибирати.

Події, які розуміє сторінка (інші вона показує як є):

    status     {"status": "running", "attempt": 1, "provider": "openai",
                "fallback": false, "detail": "…"}
    delta      {"text": "…"}                      приріст тексту
    done       {"text": "…", "provider": "…", "model": "…",
                "usage": {...}, "elapsed": {...}, "attempts": 2,
                "fallback": false, "warnings": ["…"]}
    error      {"kind": "timeout", "message": "…", "retryable": true}
    cancelled  {}

Поля — відправна точка; змінюючи їх, змініть і сторінку.
"""

import datetime
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterator

from . import drafting, gateway
from .providers.base import ProviderError

logger = logging.getLogger(__name__)
_cancel_events: dict[str, threading.Event] = {}

# Статуси, після яких подій більше не буде.
TERMINAL = {"done", "failed", "cancelled"}


@dataclass
class Draft:
    """Стан однієї чернетки — те, що зберігається в реєстрі і йде на
    сторінку як знімок.

    `status` — `queued`, `running`, `done`, `failed`, `cancelled`.
    `text` — накопичений текст. `attempts`, `provider`, `model`,
    `fallback` — звідки взявся результат. `error` — остаточна помилка,
    якщо є: `kind`, `message`, `retryable`. `elapsed` — секунди, наприклад
    `{"first_token": 0.8, "total": 4.1}`. `warnings` — зауваження до
    чернетки з `drafting.check`. `events` — журнал подій для потоку;
    у знімок на сторінку не входить.
    """

    draft_id: str
    request_id: str
    client: str
    status: str = "queued"
    text: str = ""
    attempts: int = 0
    provider: str | None = None
    model: str | None = None
    fallback: bool = False
    error: dict | None = None
    usage: dict | None = None
    elapsed: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    events: list[dict] = field(default_factory=list)


_drafts: dict[str, Draft] = {}
_order: list[str] = []
_MAX_RETAINED_DRAFTS = 500
_lock = threading.RLock()
_changed = threading.Condition(_lock)


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def new_draft(request_id: str, client: str) -> Draft:
    """Створити чернетку й утримувати не більш як 500 записів, не
    видаляючи активні задачі."""
    draft = Draft(draft_id=uuid.uuid4().hex[:12], request_id=request_id, client=client,
                  created_at=_now(), updated_at=_now())
    with _lock:
        _drafts[draft.draft_id] = draft
        _order.insert(0, draft.draft_id)
        while len(_order) > _MAX_RETAINED_DRAFTS:
            oldest = next((draft_id for draft_id in reversed(_order)
                           if _drafts[draft_id].status in TERMINAL), None)
            if oldest is None:
                break
            _order.remove(oldest)
            del _drafts[oldest]
    return draft


def get(draft_id: str) -> Draft | None:
    with _lock:
        return _drafts.get(draft_id)


def list_drafts(limit: int = 50) -> list[Draft]:
    """Чернетки, нові першими."""
    with _lock:
        return [_drafts[i] for i in _order[:limit]]


def emit(draft: Draft, event: str, data: dict | None = None) -> None:
    """Додати подію до журналу чернетки й розбудити підписників.

    Статус і текст чернетки ця функція не змінює — це робить фонова
    робота разом із подією, під тим самим замком, якщо їй потрібна
    узгодженість між знімком і потоком.
    """
    with _changed:
        draft.events.append({"id": len(draft.events) + 1, "event": event, "data": data or {}})
        draft.updated_at = _now()
        _changed.notify_all()


def subscribe(draft_id: str, since: int = 0, heartbeat: float = 15.0) -> Iterator[dict | None]:
    """Віддавати події чернетки, починаючи з номера `since + 1`.

    Спершу — ті, що вже є, потім — нові в міру надходження. Завершується,
    коли чернетка в кінцевому статусі й усі події віддано, або коли
    чернетки немає. Якщо подій немає довше за `heartbeat` секунд, віддає
    `None`: веб-рівень надсилає порожній коментар, щоб зʼєднання не
    закрив проксі і щоб помітити, що клієнт відключився.
    """
    while True:
        with _changed:
            draft = _drafts.get(draft_id)
            if draft is None:
                return
            pending = draft.events[since:]
            if not pending:
                if draft.status in TERMINAL:
                    return
                _changed.wait(timeout=heartbeat)
                pending = draft.events[since:]
        if not pending:
            yield None
            continue
        for event in pending:
            yield event
        since += len(pending)


def start(sample: dict, client: str) -> Draft:
    draft = new_draft(sample["id"], client)
    cancel_event = threading.Event()
    _cancel_events[draft.draft_id] = cancel_event

    def update_status(data: dict) -> None:
        with _lock:
            if draft.status in TERMINAL or cancel_event.is_set():
                return
            draft.status = data.get("status", "running")
            draft.attempts = data.get("attempt", draft.attempts)
            draft.provider = data.get("provider", draft.provider)
            draft.fallback = data.get("fallback", draft.fallback)
            emit(draft, "status", data)

    first_delta_at: float | None = None

    def add_delta(text: str) -> None:
        nonlocal first_delta_at
        with _lock:
            if draft.status in TERMINAL or cancel_event.is_set():
                return
            if first_delta_at is None:
                first_delta_at = time.monotonic()
            draft.text += text
            emit(draft, "delta", {"text": text})

    def work() -> None:
        started = time.monotonic()
        try:
            with _lock:
                if draft.status == "cancelled":
                    return
                draft.status = "running"
                emit(draft, "status", {"status": "running", "provider": gateway.PROVIDER})
            model_request = drafting.build_request(sample)
            model_request.metadata["_cancel_event"] = cancel_event
            result = gateway.generate(model_request, add_delta, update_status, cancel_event.is_set)
            with _lock:
                if draft.status == "cancelled" or cancel_event.is_set():
                    return
                draft.status = "done"
                draft.provider, draft.model = result.provider, result.model
                draft.fallback = result.provider != gateway.PROVIDER or draft.fallback
                draft.usage = result.usage
                draft.elapsed = {"total": time.monotonic() - started}
                if first_delta_at is not None:
                    draft.elapsed["first_token"] = first_delta_at - started
                draft.warnings = drafting.check(draft.text, sample)
                emit(draft, "done", {"text": draft.text, "provider": draft.provider,
                                      "model": draft.model, "usage": draft.usage,
                                      "elapsed": draft.elapsed, "attempts": draft.attempts,
                                      "fallback": draft.fallback, "warnings": draft.warnings})
        except ProviderError as exc:
            with _lock:
                if draft.status in TERMINAL:
                    return
                if exc.kind == "cancelled" or cancel_event.is_set():
                    draft.status = "cancelled"
                    emit(draft, "cancelled", {})
                    return
                draft.status = "failed"
                draft.error = {"kind": exc.kind, "message": exc.message, "retryable": exc.retryable,
                               "request_id": draft.draft_id}
                draft.elapsed = {"total": time.monotonic() - started}
                logger.warning("draft=%s provider failure kind=%s detail=%s", draft.draft_id,
                               exc.kind, exc.detail)
                emit(draft, "error", draft.error)
        except Exception:
            logger.exception("draft=%s unexpected background failure", draft.draft_id)
            with _lock:
                if draft.status not in TERMINAL:
                    draft.status = "failed"
                    draft.error = {"kind": "unknown", "message": "Не вдалося згенерувати чернетку.",
                                   "retryable": False, "request_id": draft.draft_id}
                    emit(draft, "error", draft.error)
        finally:
            _cancel_events.pop(draft.draft_id, None)

    threading.Thread(target=work, name=f"draft-{draft.draft_id}", daemon=True).start()
    return draft


def cancel(draft_id: str) -> Draft:
    with _lock:
        draft = _drafts.get(draft_id)
        if draft is None:
            raise KeyError(draft_id)
        if draft.status in TERMINAL:
            raise ValueError("Чернетка вже завершена.")
        event = _cancel_events[draft_id]
        event.set()
        draft.status = "cancelled"
        emit(draft, "cancelled", {})
        return draft
