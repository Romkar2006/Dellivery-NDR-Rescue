FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/ backend/
COPY frontend/dist/ frontend/dist/
COPY ndr_events.jsonl .

ENV ENABLE_EVAL_HOOKS=false
ENV DATABASE_PATH=/app/data/ndr_rescue.db
RUN mkdir -p /app/data

EXPOSE 8000
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
