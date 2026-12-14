FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_HEADLESS=true \
    MULTI_USER_REQUIRED=true

WORKDIR /app

COPY pyproject.toml README.md config.yaml ./
COPY src ./src

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e . \
    && playwright install --with-deps chromium

RUN mkdir -p /app/data /app/runs

EXPOSE 8765

CMD ["desktop-agent", "ui", "--host", "0.0.0.0", "--port", "8765"]
