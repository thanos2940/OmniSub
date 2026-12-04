# Omnisub — https://github.com/thanos2940/OmniSub
# docker compose up -d with the docker-compose.yml next to this file, or: docker build -t omnisub .

# The web interface: built once, on the build machine's own architecture (it is plain HTML/JS).
FROM --platform=$BUILDPLATFORM node:26-alpine AS web
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# The server.
FROM python:3.11-slim

# ffmpeg reads and extracts the subtitle tracks inside videos; gosu drops root to PUID:PGID; tini is PID 1.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg gosu tini \
    && rm -rf /var/lib/apt/lists/*

# alass-cli (re-times an external subtitle to the video) on amd64: there is no official arm64 build. Pinned to its
# SHA-256: a download that does not match fails the build; no network just leaves it out (the feature reports itself
# unavailable).
ARG ALASS_URL=https://github.com/kaegi/alass/releases/download/v2.0.0/alass-linux64
ARG ALASS_SHA256=7bd0b9ae7e035d3ba940eacffb21243614df36231d47f21f0b4ce42001ab7fcd
RUN if [ "$(uname -m)" = "x86_64" ]; then \
        if python3 -c "import urllib.request,sys; urllib.request.urlretrieve(sys.argv[1], '/tmp/alass')" "$ALASS_URL"; then \
            echo "$ALASS_SHA256  /tmp/alass" | sha256sum -c - \
            && install -m 0755 /tmp/alass /usr/local/bin/alass-cli && rm -f /tmp/alass; \
        else echo "alass-cli could not be downloaded; timing sync stays unavailable"; fi; \
    fi

WORKDIR /app

# The versions the app is tested with (requirements.lock.txt, as CI and the Windows installer use).
RUN pip install --no-cache-dir --upgrade pip
COPY backend/requirements.lock.txt backend/requirements.lock.txt
RUN pip install --no-cache-dir -r backend/requirements.lock.txt

COPY backend/ backend/
COPY scripts/ scripts/
COPY --from=web /src/frontend/dist backend/static
COPY docker/entrypoint.sh /usr/local/bin/omnisub-entrypoint

# Set by the image workflow: the commit, and the tag that follows this build's channel (latest = releases,
# main = every change). The updater compares them with GitHub and says when a newer image is out.
ARG OMNISUB_COMMIT=""
ARG OMNISUB_IMAGE_TAG="local"

ENV OMNISUB_DATA_DIR=/config \
    OMNISUB_DOCKER=1 \
    OMNISUB_SUPERVISOR=docker \
    OMNISUB_COMMIT=${OMNISUB_COMMIT} \
    OMNISUB_IMAGE_TAG=${OMNISUB_IMAGE_TAG} \
    PORT=2945 \
    PUID=1000 \
    PGID=1000 \
    UMASK=002 \
    HOME=/config/home \
    XDG_CACHE_HOME=/config/cache \
    HF_HOME=/config/cache/huggingface \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

LABEL org.opencontainers.image.title="Omnisub" \
      org.opencontainers.image.description="Context-aware AI translation of English subtitles for Sonarr, Radarr and Plex libraries" \
      org.opencontainers.image.source="https://github.com/thanos2940/OmniSub" \
      org.opencontainers.image.licenses="MIT"

# Settings, databases, projects, translation memory and logs: mount a volume here so they outlive the container.
VOLUME /config
EXPOSE 2945

HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/api/health' % os.environ.get('PORT', '2945'), timeout=4)" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/omnisub-entrypoint"]
