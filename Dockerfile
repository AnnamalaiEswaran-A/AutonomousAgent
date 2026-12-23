FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_HEADLESS=true \
    MULTI_USER_REQUIRED=true

WORKDIR /app

COPY pyproject.toml README.md ./
RUN mkdir -p src/desktop_agent && touch src/desktop_agent/__init__.py

RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 ca-certificates xvfb x11vnc openbox novnc xauth xdotool \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e . \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY config.yaml ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps -e .

RUN mkdir -p /app/data /app/runs

EXPOSE 8765

CMD ["desktop-agent", "ui", "--host", "0.0.0.0", "--port", "8765"]
