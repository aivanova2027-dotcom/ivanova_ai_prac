"""Сховище стану звернень: зберегти, прочитати, перелічити.

Стан живе поза памʼяттю процесу, бо звернення чекає на оператора
довше, ніж живе один процес застосунку. Модуль не знає ані про модель,
ані про магазин, ані про кроки workflow: він зберігає `Run` і
повертає його таким, яким зберіг.

Каталог — `RUNS_DIR` з `.env` (за замовчуванням `runs/` у папці
роботи). До репозиторію він не потрапляє: там тексти звернень клієнтів.

Сховище використовує атомарні JSON-записи. Важливі властивості:

* у чому зберігати: JSON-файл на звернення чи SQLite (`sqlite3` зі
  стандартної бібліотеки) — і що це змінює для переліку за статусом;
* як записувати, щоб збій посередині запису не лишив зіпсованого файлу;
* як перетворити `Run` на JSON і назад, разом зі списком `Step`;
* що робити, якщо два запити одночасно змінюють те саме звернення —
  наприклад, оператор двічі натиснув «підтвердити». Чи це справа
  сховища, чи workflow?
"""

import json
import os
import re
import tempfile
from dataclasses import asdict
from pathlib import Path

from dotenv import load_dotenv

from .state import Run, Step

load_dotenv()
RUNS_DIR = Path(os.getenv("RUNS_DIR", "runs"))


def save(run: Run) -> None:
    """Атомарно замінити запис звернення."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    target = RUNS_DIR / f"{run.run_id}.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{run.run_id}-", suffix=".tmp", dir=RUNS_DIR)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(asdict(run), stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load(run_id: str) -> Run | None:
    """Прочитати запис; повернути None, якщо його немає або ID некоректний."""
    if not re.fullmatch(r"[0-9a-f]{32}", run_id):
        return None
    path = RUNS_DIR / f"{run_id}.json"
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["steps"] = [Step(**item) for item in payload.get("steps", [])]
    return Run(**payload)


def list_runs(status: str | None = None) -> list[Run]:
    """Повернути записи за статусом, нові першими."""
    if not RUNS_DIR.exists():
        return []
    records = [run for path in RUNS_DIR.glob("*.json") if (run := load(path.stem)) is not None]
    if status:
        records = [run for run in records if run.status == status]
    return sorted(records, key=lambda run: run.updated_at or "", reverse=True)
