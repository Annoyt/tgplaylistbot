FROM python:3.12.8-slim-bookworm

# System deps: ffmpeg for audio processing
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# yt-dlp lives in venvs under /opt/ytdlp owned by the app user, so the bot can
# upgrade it at runtime — YouTube breaks old versions within weeks. Upgrades
# build a fresh venv and atomically repoint /opt/ytdlp/current at it
# (services/youtube.py:update_ytdlp). Only the yt-dlp entrypoint is linked
# onto PATH; a venv's python/pip must not shadow the system ones that hold the
# app's dependencies.
ENV YTDLP_DIR=/opt/ytdlp
RUN python -m venv /opt/ytdlp/base \
    && /opt/ytdlp/base/bin/pip install --no-cache-dir -U "yt-dlp[default]" \
    && ln -s base /opt/ytdlp/current \
    && ln -s /opt/ytdlp/current/bin/yt-dlp /usr/local/bin/yt-dlp

WORKDIR /app

# Python deps
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App code
COPY . .

# Our yt-dlp plugins (fixes for VK videos), where every yt-dlp run finds them,
# whatever version it has updated itself to. Fail the build if it doesn't.
RUN mkdir -p /etc/yt-dlp && ln -s /app/ytdlp_plugins /etc/yt-dlp/plugins \
    && yt-dlp -v 2>&1 | grep -q "Extractor Plugins: musicbot (VKIE)"

# Create dirs
RUN mkdir -p /tmp/musicbot data

# Run as non-root
RUN addgroup --system app && adduser --system --ingroup app app
RUN chown -R app:app /app /tmp/musicbot /opt/ytdlp
USER app

EXPOSE 8000

CMD ["python", "run.py"]
