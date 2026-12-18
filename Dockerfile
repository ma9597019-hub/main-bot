# syntax=docker/dockerfile:1
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    TEMP_DIR=/tmp/telegram_bot_temp

WORKDIR /app

# 7z tools are used for archive support. unrar-free provides a RAR extraction
# backend where supported; RAR creation is intentionally not configured.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       p7zip-full \
       unrar-free \
       libffi8 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY . .

# Railway: attach a persistent Volume at /data to preserve Pyrogram sessions.
RUN mkdir -p /data /tmp/telegram_bot_temp

CMD ["python", "-u", "main.py"]
