import os

os.environ.setdefault("DEMO_TOKEN", "test-demo-token")

from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.providers import MockProvider


def test_end_to_end_mock_classification_is_offline(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "rate_limit_per_min", 100)
    from app import security
    security.user_requests.clear()
    monkeypatch.setattr("app.main.get_provider", MockProvider)
    headers = {"X-Demo-Token": settings.demo_token.get_secret_value()}
    with TestClient(app) as client:
        response = client.post(
            "/api/classify",
            json={"text": "Дякую за чудову підтримку!"},
            headers=headers,
        )
    assert response.status_code == 200
    result = response.json()
    assert result["category"] == "Подяка"
    assert result["provider"] == "mock"
    assert result["draft_reply"]
