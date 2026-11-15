FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git bash libstdc++6 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY core ./core
COPY schema ./schema
COPY scripts ./scripts
COPY ui_backend ./ui_backend
COPY ui_frontend ./ui_frontend
COPY --from=node:24-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY tests ./tests
CMD ["python", "-m", "scripts.main"]
