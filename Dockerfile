# RadioScrobbler: the daily scrape -> match -> playlist cycle in a container.
# Durable state lives on mounted volumes only (see docker-compose.yml):
#   /app/data   SQLite database
#   /app/state  Spotify token cache
#   /app/logs   run logs
FROM python:3.14-slim

# The code uses naive local time everywhere (dayparts, scrape dates), so the
# container must run on Dutch time, not UTC.
ENV TZ=Europe/Amsterdam \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DB_PATH=/app/data/radioscrobbler.db \
    SPOTIFY_CACHE_PATH=/app/state/spotify-token-cache

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py full_sync.sh scheduler.sh ./
RUN chmod +x full_sync.sh scheduler.sh && mkdir -p data state logs

CMD ["./scheduler.sh"]
