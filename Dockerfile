FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY wsgi.py entrypoint.sh ./
RUN chmod +x entrypoint.sh

# 持久化目录（源备份、交付文件、平台库、临时文件）
VOLUME ["/data"]

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
