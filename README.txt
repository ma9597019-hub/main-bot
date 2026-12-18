Railway Telegram bot deployment files

Files:
- main.py: bot source code (renamed from the previously supplied bot-python3119.py)
- Dockerfile: installs requirements and runs only main.py
- requirements.txt: Python dependencies

Railway settings:
- Builder: Dockerfile
- Dockerfile Path: /Dockerfile
- Custom Start Command: leave empty
- Add a persistent Railway Volume mounted at /data if you configure the bot to store persistent data there.

Set secrets as Railway Variables (never commit .env):
BOT_TOKEN, API_ID, API_HASH, ADMIN_ID, DOWNLOAD_DIR

Important: this package preserves the source bot logic. The source currently creates its session/temp folders relative to /app (user_sessions and temp); DATA_DIR and TEMP_DIR are declared in the Dockerfile but are not yet used by those path definitions. A persistent volume at /data alone will therefore not persist those folders until the source paths are updated and verified.
