# syntax=docker/dockerfile:1
# Drop & Download in one container: FastAPI backend + built React page + spotDL / scdl,
# with ffmpeg and Deno (yt-dlp needs a JavaScript runtime for YouTube) included.
#
#   docker compose up -d        then open http://127.0.0.1:8765

# --- 1. Build the React frontend -------------------------------------------------------------
FROM node:22-slim AS frontend
WORKDIR /src/frontend
COPY frontend/package*.json ./
RUN npm install --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# --- 2. Static binaries: ffmpeg (audio conversion) and Deno (yt-dlp's JavaScript runtime) ----
FROM mwader/static-ffmpeg:8.0 AS ffmpeg
FROM denoland/deno:bin-2.9.7 AS deno

# --- 3. The app ------------------------------------------------------------------------------
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # Tells the app it's in a container (no login window, no "Open folder", no login item)
    MUSICDL_DOCKER=1 \
    MUSICDL_HOST=0.0.0.0 \
    MUSICDL_PORT=8765 \
    MUSICDL_DATA=/data \
    MUSICDL_OUTPUT=/music \
    # spotDL / scdl / yt-dlp keep their settings and caches under HOME: keep them in the data volume
    HOME=/data/home

COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
COPY --from=deno /deno /usr/local/bin/deno

WORKDIR /app
COPY requirements.txt ./
# Playwright only powers the SoundCloud login *window*, which needs a desktop; in Docker you
# connect SoundCloud with a token instead, so it's left out (keeps the image much smaller).
RUN grep -viE '^\s*playwright' requirements.txt > /tmp/requirements.txt \
 && pip install -r /tmp/requirements.txt \
 && rm /tmp/requirements.txt

COPY *.py ./
COPY --from=frontend /src/frontend/dist ./frontend/dist
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint
# (strip Windows line endings in case the checkout converted them)
RUN sed -i 's/\r$//' /usr/local/bin/docker-entrypoint \
 && chmod +x /usr/local/bin/docker-entrypoint \
 && mkdir -p /data/home /music

VOLUME ["/data", "/music"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/state', timeout=4)" || exit 1

ENTRYPOINT ["docker-entrypoint"]
CMD ["python", "app.py"]
