FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

WORKDIR /app

# Only Flask (and its pinned transitive deps) are installed; the app itself has
# no other runtime dependencies.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py planner.py tracker.py ./
COPY templates ./templates
COPY static ./static
COPY samples ./samples

# SQLite 数据库目录：compose 在此挂载命名卷，重启后回执与补发单可续办。
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /data && chown appuser:appuser /data
USER appuser

ENV TRACKING_DB=/data/tracking.sqlite3

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).status == 200 else 1)"

CMD ["python", "app.py"]
