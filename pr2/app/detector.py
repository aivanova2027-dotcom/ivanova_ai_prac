"""Локальний inference для YOLO; веб-рівень не залежить від формату Ultralytics."""

import logging
import threading
import time
import warnings
from functools import lru_cache
from io import BytesIO

import numpy as np
from PIL import Image, UnidentifiedImageError

WEIGHTS = "yolov8n.pt"
DEFAULT_CONFIDENCE = 0.25
MAX_IMAGE_BYTES = 10 * 1024 * 1024

logger = logging.getLogger(__name__)
_model_lock = threading.Lock()


class InvalidImageError(ValueError):
    """Завантажені байти не є придатним зображенням."""


class DetectionError(RuntimeError):
    """Модель не вдалося завантажити або виконати inference."""


@lru_cache(maxsize=1)
def load_model():
    """Завантажити ваги один раз за час життя процесу."""
    try:
        from ultralytics import YOLO

        return YOLO(WEIGHTS)
    except Exception as exc:
        logger.exception("Не вдалося завантажити модель %s", WEIGHTS)
        raise DetectionError("Не вдалося завантажити модель детекції.") from exc


def _decode_image(image_bytes: bytes) -> tuple[np.ndarray, int, int]:
    if not image_bytes:
        raise InvalidImageError("Файл порожній.")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise InvalidImageError("Розмір зображення перевищує 10 МБ.")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(image_bytes)) as image:
                image.verify()
            with Image.open(BytesIO(image_bytes)) as image:
                image = image.convert("RGB")
                width, height = image.size
                pixels = np.asarray(image)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError,
            Image.DecompressionBombWarning) as exc:
        raise InvalidImageError("Файл не є коректним або підтримуваним зображенням.") from exc

    return pixels, width, height


def detect(image_bytes: bytes, confidence: float = DEFAULT_CONFIDENCE) -> dict:
    """Повернути детекції, координати xyxy у пікселях і час inference у мс."""
    if not 0 <= confidence <= 1:
        raise ValueError("Поріг confidence має бути в межах від 0 до 1.")

    pixels, width, height = _decode_image(image_bytes)
    model = load_model()
    try:
        with _model_lock:
            started = time.perf_counter()
            predictions = model.predict(
                source=pixels,
                conf=confidence,
                device="cpu",
                verbose=False,
            )
            inference_time_ms = (time.perf_counter() - started) * 1000
    except Exception as exc:
        logger.exception("Помилка під час виконання inference")
        raise DetectionError("Не вдалося обробити зображення моделлю.") from exc

    objects = []
    prediction = predictions[0]
    boxes = prediction.boxes
    if boxes is not None:
        class_ids = boxes.cls.tolist()
        coordinates = boxes.xyxy.tolist()
        confidences = boxes.conf.tolist()
        for class_id, box, score in zip(class_ids, coordinates, confidences):
            class_name = prediction.names[int(class_id)]
            objects.append({
                "class": class_name,
                "confidence": round(float(score), 4),
                "box": {
                    "x1": round(float(box[0]), 2),
                    "y1": round(float(box[1]), 2),
                    "x2": round(float(box[2]), 2),
                    "y2": round(float(box[3]), 2),
                },
            })

    return {
        "objects": objects,
        "count": len(objects),
        "inference_time_ms": round(inference_time_ms, 2),
        "image": {"width": width, "height": height},
        "confidence_threshold": confidence,
    }
