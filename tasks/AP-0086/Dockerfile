FROM python:3.11-slim

ARG INSTALL_PADDLE_CPU=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    PIP_NO_CACHE_DIR=1

RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libgomp1 \
    libglib2.0-0 \
    postgresql-client \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --upgrade pip \
    && pip install -r /app/requirements.txt \
    && if [ "$INSTALL_PADDLE_CPU" = "true" ]; then \
        pip install paddlepaddle==2.6.2 paddleocr==2.8.1; \
    fi

COPY pyproject.toml alembic.ini /app/
COPY alembic /app/alembic
COPY app /app/app
COPY scripts /app/scripts

RUN groupadd --system appuser \
    && useradd --system --gid appuser --home /app appuser \
    && mkdir -p /tmp/ap0086_uploads /tmp/ap0086_storage \
    && chown -R appuser:appuser /app /tmp/ap0086_uploads /tmp/ap0086_storage

USER appuser

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
