import json

from .config import settings
from .storage import JsonFileStorage


DEMO_DATA = {
    "categories": ["Доставка", "Оплата", "Техпідтримка", "Подяка", "Скарга"],
    "examples": {
        "complaint": "Моє замовлення затримується, і я досі його не отримав.",
        "gratitude": "Дякую за швидку доставку та чудове обслуговування!",
        "delivery": "Підкажіть, будь ласка, коли прибуде моя посилка?",
    },
}


def initialize_demo_data(storage: JsonFileStorage | None = None) -> dict:
    """Create budget and demo files once, preserving any existing state."""
    selected_storage = storage or JsonFileStorage(settings.data_dir)
    selected_storage.initialize()
    return json.loads(selected_storage.demo_path.read_text(encoding="utf-8"))
