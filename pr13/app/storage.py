import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from .schemas import DemoExamples, StoredBudget


class Storage(Protocol):
    kind: str

    def initialize(self) -> None: ...

    def health_check(self) -> bool: ...

    def load_budget(self, day: str) -> StoredBudget: ...

    def save_budget(self, budget: StoredBudget) -> None: ...


class InMemoryStorage:
    kind = "memory-test"

    def __init__(self) -> None:
        self.budget = StoredBudget(
            date=datetime.now(timezone.utc).date().isoformat(),
            requests=0,
        )
        self.demo = {"categories": [], "examples": {}}

    def initialize(self) -> None:
        return None

    def health_check(self) -> bool:
        return True

    def load_budget(self, day: str) -> StoredBudget:
        if self.budget.date != day:
            self.budget = StoredBudget(date=day, requests=0)
        return self.budget

    def save_budget(self, budget: StoredBudget) -> None:
        self.budget = budget


class JsonFileStorage:
    kind = "json"

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.budget_path = data_dir / "budget.json"
        self.demo_path = data_dir / "demo.json"

    def initialize(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        today = datetime.now(timezone.utc).date().isoformat()
        if not self.budget_path.exists():
            self.save_budget(StoredBudget(date=today, requests=0))
        if not self.demo_path.exists():
            self._write_new_demo_file()
        demo = DemoExamples.model_validate_json(self.demo_path.read_text(encoding="utf-8"))
        if not demo.examples:
            raise ValueError("Demo examples are missing")

    def health_check(self) -> bool:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        probe = self.data_dir / ".health-check"
        try:
            probe.write_text("ok", encoding="utf-8")
            return probe.read_text(encoding="utf-8") == "ok"
        finally:
            probe.unlink(missing_ok=True)

    def load_budget(self, day: str) -> StoredBudget:
        if not self.budget_path.exists():
            budget = StoredBudget(date=day, requests=0)
            self.save_budget(budget)
            return budget

        try:
            budget = StoredBudget.model_validate_json(self.budget_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("Could not read the daily budget file") from exc

        if budget.date != day:
            budget = StoredBudget(date=day, requests=0)
            self.save_budget(budget)
        return budget

    def save_budget(self, budget: StoredBudget) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        temporary_path = self.budget_path.with_suffix(".json.tmp")
        temporary_path.write_text(budget.model_dump_json(), encoding="utf-8")
        temporary_path.replace(self.budget_path)

    def _write_new_demo_file(self) -> None:
        from .init_data import DEMO_DATA

        try:
            with self.demo_path.open("x", encoding="utf-8") as file:
                json.dump(DEMO_DATA, file, ensure_ascii=False, indent=2)
        except FileExistsError:
            pass
