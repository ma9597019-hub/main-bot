
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    TEMP_DIR=/tmp/telegram_bot_temp

WORKDIR /app

# ffmpeg: needed for adding/removing video covers (thumbnails).
# p7zip-full + unrar-free: fallback extraction engines.
# curl + xz-utils: only to fetch the official 7-Zip build below.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ffmpeg \
       p7zip-full \
       unrar-free \
       libffi8 \
       ca-certificates \
       curl \
       xz-utils \
    && rm -rf /var/lib/apt/lists/*

# Official 7-Zip (7zz): Debian's p7zip cannot extract RAR, while 7zz can
# (including RAR5 and password-protected archives).
RUN curl -fsSL https://www.7-zip.org/a/7z2301-linux-x64.tar.xz -o /tmp/7z.tar.xz \
    && tar -xf /tmp/7z.tar.xz -C /tmp 7zz \
    && install -m 755 /tmp/7zz /usr/local/bin/7zz \
    && rm -f /tmp/7z.tar.xz /tmp/7zz \
    && 7zz | head -n 2

COPY requirements.txt ./requirements.txt
RUN python -m pip install --upgrade pip \
    && python -m pip install -r requirements.txt

COPY . .
RUN mkdir -p /data/user_sessions /tmp/telegram_bot_temp

CMD ["python", "-u", "main.py"]
