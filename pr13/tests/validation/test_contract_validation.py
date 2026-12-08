import os

os.environ.setdefault("DEMO_TOKEN", "test-demo-token")

from fastapi.testclient import TestClient

from app.main import app
from app.config import settings


def test_invalid_input_is_rejected_before_provider_call(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "rate_limit_per_min", 100)
    from app import security
    security.user_requests.clear()
    calls = 0

    def provider_must_not_be_created():
        nonlocal calls
        calls += 1
        raise AssertionError("Provider must not be constructed for invalid input")

    monkeypatch.setattr("app.main.get_provider", provider_must_not_be_created)
    headers = {"X-Demo-Token": settings.demo_token.get_secret_value()}
    with TestClient(app) as client:
        for text in ("", "ab", "x" * 2001):
            response = client.post("/api/classify", json={"text": text}, headers=headers)
            assert response.status_code == 422
    assert calls == 0
