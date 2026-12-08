import json
import os
from pathlib import Path

os.environ.setdefault("DEMO_TOKEN", "test-demo-token")

from fastapi.testclient import TestClient

from app.main import app


def test_openapi_matches_committed_snapshot(tmp_path, monkeypatch) -> None:
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "rate_limit_per_min", 100)
    snapshot_path = Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
    with TestClient(app) as client:
        current = client.get("/openapi.json").json()
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert current == snapshot
