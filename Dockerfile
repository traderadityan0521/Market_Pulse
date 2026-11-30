# Linux deployment. Build:  docker build -t equistar .
# Run with deploy/docker-compose.yml (restart policy + health check + data volume).
FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8000

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY backend ./backend
COPY static ./static

# data/ (SQLite cache, logs). To persist it on Railway, attach a Railway Volume mounted at /app/data.
RUN useradd --create-home --uid 10001 equistar && mkdir -p /app/data && chown -R equistar /app
USER equistar
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=8)" || exit 1

CMD ["python", "-B", "app.py"]
