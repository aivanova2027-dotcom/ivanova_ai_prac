"""Заготовка з ПР10. Замініть цей файл своїм `pr10/app/jobs.py` і
допишіть те, що перелічено нижче.

Що додати в ПР11:

* ідентифікатор запиту: фонова робота виконується в іншому потоці, і
  контекстна змінна `telemetry.request_id_var` там порожня. Передайте
  ідентифікатор явно (у `Draft`, у `Request.metadata`, в `extra`
  кожного запису) або запустіть роботу в копії контексту
  (`contextvars.copy_context().run`). Усі записи чернетки мають містити
  `draft_id` і `request_id`;
* журнал: `draft.created` (звернення, клієнт, fresh) і `draft.done` /
  `draft.failed` / `draft.cancelled` (спроб, провайдер, кеш, вартість,
  тривалість). Текст чернетки — ні;
* прапорець `fresh` з `POST /api/drafts`: `start(sample, client,
  fresh=False)` → `Request.metadata` → шлюз оминає кеш. Сигнатуру
  заготовки нижче вже змінено — змініть і свою;
* у `Draft`, знімку й події `done` — `cached`, `cost`, `cost_estimated`:
  сторінка показує їх, якщо вони є;
* відмова через бюджет: шлюз підіймає `ProviderError(kind="budget")` —
  це подія `error` з `retryable=False` і часом відновлення в
  повідомленні. Чи перевіряти бюджет ще й до запуску роботи, щоб
  оператор дізнався одразу, — див. `main.py`.

Нижче — заготовка ПР10 без змін.

Фонові задачі: чернетка генерується не в HTTP-запиті, а окремо.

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

import contextvars
import datetime
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Iterator

from . import drafting, gateway, telemetry
from .providers.base import ProviderError

log = logging.getLogger("app.jobs")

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
    sample_id: str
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
    cached: bool = False
    cost: float | None = None
    cost_estimated: bool = False
    fresh: bool = False
    created_at: str = ""
    updated_at: str = ""
    events: list[dict] = field(default_factory=list)


_drafts: dict[str, Draft] = {}
_order: list[str] = []
_lock = threading.RLock()
_changed = threading.Condition(_lock)


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def new_draft(request_id: str, sample_id: str, client: str) -> Draft:
    """Створити чернетку зі статусом `queued` і зареєструвати її.
    Роботу не запускає — це справа `start`."""
    draft = Draft(draft_id=uuid.uuid4().hex[:8], request_id=request_id, sample_id=sample_id, client=client,
                  created_at=_now(), updated_at=_now())
    with _lock:
        _drafts[draft.draft_id] = draft
        _order.insert(0, draft.draft_id)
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


def start(sample: dict, client: str, fresh: bool = False) -> Draft:
    request_id = telemetry.request_id_var.get() or telemetry.new_request_id()
    draft = new_draft(request_id, str(sample.get("id", "")), client)
    draft.fresh = fresh
    cancelled = threading.Event()
    draft.metadata = {"cancel_event": cancelled}
    log.info("draft.created", extra={"request_id": request_id, "draft_id": draft.draft_id,
        "client": client, "sample_id": sample.get("id"), "fresh": fresh,
        "prompt_version": drafting.PROMPT_VERSION})

    def work() -> None:
        started = time.perf_counter()

        def delta(text: str) -> None:
            with _changed:
                if draft.status != "cancelled":
                    draft.text += text
                    emit(draft, "delta", {"text": text})

        def status(data: dict) -> None:
            with _changed:
                if draft.status != "cancelled":
                    draft.attempts = max(draft.attempts, int(data.get("attempt", draft.attempts)))
                    draft.provider = data.get("provider", draft.provider)
                    draft.fallback = bool(data.get("fallback", draft.fallback))
                    emit(draft, "status", {"status": "running", **data})

        try:
            req = drafting.build_request(sample)
            req.metadata.update({"draft_id": draft.draft_id, "http_request_id": request_id,
                                 "client": client, "fresh": fresh})
            with _changed:
                if draft.status == "cancelled":
                    return
                draft.status = "running"
                emit(draft, "status", {"status": "running"})
            result = gateway.generate(req, delta, status, cancelled.is_set)
            with _changed:
                if draft.status == "cancelled":
                    return
                draft.status = "done"
                draft.text = result.text
                draft.provider = result.provider
                draft.model = result.model
                draft.usage = result.usage
                draft.cached = result.cached
                draft.cost = result.cost or 0.0
                draft.cost_estimated = result.cost_estimated
                draft.fallback = draft.fallback or result.provider != gateway.PROVIDER
                draft.attempts = result.attempts or draft.attempts
                draft.elapsed = {"first_token": (result.first_token_ms or 0) / 1000 if not result.cached else 0.0,
                                 "total": round(time.perf_counter() - started, 3)}
                draft.warnings = drafting.check(draft.text, sample)
                emit(draft, "done", {"text": draft.text, "provider": draft.provider, "model": draft.model,
                    "usage": draft.usage, "elapsed": draft.elapsed, "attempts": draft.attempts,
                    "fallback": draft.fallback, "warnings": draft.warnings, "cached": draft.cached,
                    "cost": draft.cost, "cost_estimated": draft.cost_estimated})
            log.info("draft.done", extra={"request_id": request_id, "draft_id": draft.draft_id,
                "client": client, "attempts": draft.attempts, "provider": draft.provider, "model": draft.model,
                "cached": draft.cached, "cost": draft.cost, "cost_estimated": draft.cost_estimated,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1), "status": "done"})
        except ProviderError as exc:
            with _changed:
                if draft.status == "cancelled":
                    return
                draft.status = "failed"
                draft.error = {"kind": exc.kind, "message": exc.message, "retryable": exc.retryable,
                               "retry_after": exc.retry_after, "request_id": request_id}
                draft.cost = round(float(getattr(exc, "cost", draft.cost or 0.0)), 8)
                emit(draft, "error", draft.error)
            log.error("draft.failed", extra={"request_id": request_id, "draft_id": draft.draft_id,
                "client": client, "attempts": draft.attempts, "kind": exc.kind, "status": "failed",
                "cost": draft.cost, "duration_ms": round((time.perf_counter() - started) * 1000, 1)})
        except Exception as exc:
            with _changed:
                if draft.status == "cancelled":
                    return
                draft.status = "failed"
                draft.error = {"kind": "internal", "message": "Внутрішня помилка під час створення чернетки.",
                               "retryable": False, "request_id": request_id}
                emit(draft, "error", draft.error)
            log.error("draft.internal_error", extra={"request_id": request_id, "draft_id": draft.draft_id,
                                                       "client": client, "kind": "internal", "status": "failed",
                                                       "error_type": type(exc).__name__})

    context = contextvars.copy_context()
    threading.Thread(target=context.run, args=(work,), name=f"draft-{draft.draft_id}", daemon=True).start()
    return draft


def cancel(draft_id: str) -> Draft:
    with _changed:
        draft = _drafts.get(draft_id)
        if draft is None:
            raise KeyError(draft_id)
        if draft.status in TERMINAL:
            raise ValueError("Чернетка вже завершена.")
        draft.metadata["cancel_event"].set()
        draft.status = "cancelled"
        emit(draft, "cancelled", {})
        log.info("draft.cancelled", extra={"request_id": draft.request_id, "draft_id": draft_id,
                                           "client": draft.client, "status": "cancelled"})
        return draft

