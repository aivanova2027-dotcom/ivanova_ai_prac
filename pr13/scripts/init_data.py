#!/usr/bin/env python3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings
from app.init_data import initialize_demo_data
from app.storage import JsonFileStorage


def main() -> None:
    storage = JsonFileStorage(settings.data_dir)
    initialize_demo_data(storage)
    print(f"Demo data initialized in {settings.data_dir}")


if __name__ == "__main__":
    main()
