FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/opt/core_index/src \
    CORE_INDEX_DB=/opt/core_index/var/core_catalog.sqlite3 \
    CORE_INDEX_ARCHIVE_DIR=/opt/core_index/var/lineage_snapshots \
    CORE_INDEX_PORT=8000

WORKDIR /opt/core_index

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /opt/core_index/var/lineage_snapshots

EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "core_sample_index", "serve", "--bind", "0.0.0.0", "--port", "8000"]
