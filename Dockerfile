# syntax=docker/dockerfile:1
FROM python:3.12-slim

# --- System dependencies -----------------------------------------------
# ffmpeg: used by ai_effects.py to re-mux audio after filters are applied,
#         and to extract video thumbnails.
# libgl1/libglib2.0-0/libsm6/libxext6/libxrender1/libgomp1: shared libraries
#         that opencv-python-headless and mediapipe dlopen at import time,
#         even though no GUI/display is ever used.
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg \
        libgl1 \
        libglib2.0-0 \
        libsm6 \
        libxext6 \
        libxrender1 \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first so this layer is cached across rebuilds
# that only change application code.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# App code
COPY . .

# Runtime-writable directories. In production these should be a mounted
# volume (see docker-compose.yml / k8s/pvc.yaml) so uploads, processed
# videos, and the SQLite database survive container restarts.
RUN mkdir -p uploads/videos uploads/thumbnails uploads/avatars processed data

ENV PYTHONUNBUFFERED=1 \
    STREAMHUB_DEBUG=0 \
    PORT=5000

EXPOSE 5000

# Run as a non-root user.
RUN useradd --create-home --uid 1000 streamhub \
    && chown -R streamhub:streamhub /app
USER streamhub

# gthread worker: verified to start and serve traffic reliably with this
# app's Flask-SocketIO threading async_mode (see app.py). A single worker
# process is used intentionally — the app keeps live-stream room state and
# upload-progress state in-process, and uses a single SQLite file, so it is
# not yet safe to run more than one process/replica. See README "Scaling
# this up" before changing -w or Kubernetes replica count.
CMD ["gunicorn", "--worker-class", "gthread", "--threads", "8", "-w", "1", \
     "--timeout", "120", "-b", "0.0.0.0:5000", "app:app"]
