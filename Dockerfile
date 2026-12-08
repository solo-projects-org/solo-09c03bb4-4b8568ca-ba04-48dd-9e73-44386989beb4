FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    VENUE_DB=/data/venue.db

WORKDIR /app

# 先装依赖（利用层缓存）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 应用代码与随附样例
COPY app ./app
COPY sample ./sample
COPY wsgi.py ./wsgi.py
COPY entrypoint.sh ./entrypoint.sh
RUN chmod +x ./entrypoint.sh && mkdir -p /data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=25s --retries=5 \
  CMD python -c "import urllib.request; s=urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4).status; raise SystemExit(0 if s==200 else 1)"

ENTRYPOINT ["./entrypoint.sh"]
