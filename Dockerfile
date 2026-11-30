FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HAYSTACK_DB_PATH=/data/pagination.sqlite3

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 haystack \
    && useradd --uid 10001 --gid 10001 --create-home haystack \
    && mkdir /data \
    && chown 10001:10001 /data
COPY python/ python/

USER haystack
STOPSIGNAL SIGINT
CMD ["python", "-m", "python.bot"]
