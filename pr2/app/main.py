"""Веб-рівень застосунку: сторінка із завантаженням файлу і JSON-ендпоінт.

Цей файл не має знати про `ultralytics`, ваги моделі й формат її «сирого»
виводу — усе це лишається в `app/detector.py`. Тут вирішується інше: що
застосунок віддає клієнтові та з яким HTTP-статусом.

Запуск із папки pr2:

    uvicorn app.main:app --reload

Далі відкрийте http://127.0.0.1:8000
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse

from . import detector

logger = logging.getLogger(__name__)
INDEX_PAGE = Path(__file__).parent / "templates" / "index.html"


@asynccontextmanager
async def lifespan(_: FastAPI):
    detector.load_model()
    yield


app = FastAPI(title="Детекція обʼєктів — ПР2", lifespan=lifespan)


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    """Віддати сторінку із завантаженням зображення."""
    return INDEX_PAGE.read_text(encoding="utf-8")


@app.post("/api/detect")
async def api_detect(
    image: UploadFile = File(...),
    confidence: float = Form(detector.DEFAULT_CONFIDENCE, ge=0, le=1),
):
    """Перевірити завантаження та делегувати inference модулю detector."""
    try:
        content = await image.read(detector.MAX_IMAGE_BYTES + 1)
        if len(content) > detector.MAX_IMAGE_BYTES:
            raise HTTPException(status_code=413, detail="Розмір файлу перевищує 10 МБ.")
        return await run_in_threadpool(detector.detect, content, confidence)
    except detector.InvalidImageError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except detector.DetectionError as exc:
        logger.error("Inference недоступний: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    finally:
        await image.close()
