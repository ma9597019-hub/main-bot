
# Python 3.11
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    TEMP_DIR=/tmp/telegram_bot_temp

WORKDIR /app

# Archive tools: ZIP, 7z and RAR extraction support
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       p7zip-full \
       unrar-free \
       libffi8 \
       ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt ./requirements.txt

RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

# Copy bot files
COPY . .

# Persistent sessions directory
RUN mkdir -p /data/user_sessions /tmp/telegram_bot_temp

# Start bot
CMD ["python", "-u", "main.py"]
