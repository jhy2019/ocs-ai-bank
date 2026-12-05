# OCS AI 题库 · Docker 镜像
# 构建上下文是项目根目录：docker build -f deploy/docker/Dockerfile -t ocs-ai-bank .
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    OCS_BANK_ENV=/app/data/.env

WORKDIR /app

COPY ocs_ai_bank.py /app/ocs_ai_bank.py
COPY web /app/web

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir fastapi "uvicorn[standard]" httpx \
    && mkdir -p /app/data

VOLUME ["/app/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

CMD ["python", "ocs_ai_bank.py", "--host", "0.0.0.0", "--port", "8000", "--no-browser"]
