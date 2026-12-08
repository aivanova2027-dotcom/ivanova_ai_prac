FROM python:3.12.7-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DATA_DIR=/tmp/ai-faq-assistant LOG_FILE=/tmp/ai-faq-assistant/app.jsonl
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system appuser \
    && useradd --system --gid appuser --create-home appuser \
    && mkdir -p /tmp/ai-faq-assistant \
    && chown -R appuser:appuser /app /tmp/ai-faq-assistant

COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser prompts ./prompts
COPY --chown=appuser:appuser recordings ./recordings
COPY --chown=appuser:appuser static ./static
COPY --chown=appuser:appuser scripts ./scripts

USER appuser
EXPOSE 8000
CMD ["sh", "-c", "python scripts/init_data.py && exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
