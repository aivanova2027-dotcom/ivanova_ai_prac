#!/usr/bin/env python3
"""Initialize local data and start a single-worker development server."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.config import settings


def main() -> int:
    subprocess.run([sys.executable, str(ROOT / "scripts" / "init_data.py")], cwd=ROOT, check=True)
    return subprocess.call([
        sys.executable, "-m", "uvicorn", "app.main:app",
        "--host", "127.0.0.1", "--port", str(settings.port), "--workers", "1",
    ], cwd=ROOT)


if __name__ == "__main__":
    raise SystemExit(main())
