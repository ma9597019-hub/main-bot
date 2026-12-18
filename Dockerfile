FROM python:3.11.9-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    TEMP_DIR=/tmp/telegram_bot_temp \
    ALLOW_NEW_USER_LOGINS=0

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg p7zip-full unrar-free ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
COPY main.py ./main.py
CMD ["python", "-u", "main.py"]
