# StreamHub

A working video streaming platform prototype — upload, watch, comment, like,
subscribe, go live, and apply real AI video effects (background blur/replace,
cinematic/cartoon/anime/vintage filters, beauty filter, HDR, denoise, upscale).
Built with **Flask + SQLite** on the backend and vanilla **HTML/CSS/JS +
Bootstrap 5** on the frontend, so it runs with almost nothing to install.

> This build swaps a couple of pieces of the spec's original "enterprise"
> stack (MySQL → SQLite, Redis → in-process caching) for simpler equivalents
> so it's easy to run with almost nothing to install, while still shipping
> real Docker/Kubernetes/Jenkins deployment configs (see **Deploying**
> below). Live streaming uses Flask-SocketIO for real WebRTC signaling — see
> below (live chat is still AJAX polling). See **"Scaling this up"** for how
> to swap the remaining pieces back in for a bigger production deployment.

## Quick start

```bash
cd streamhub
python3 -m venv venv && source venv/bin/activate   # optional but recommended
pip install -r requirements.txt

# ffmpeg must also be installed and on PATH (used for thumbnail extraction
# and audio muxing after AI effects are applied):
#   Ubuntu/Debian: sudo apt-get install ffmpeg
#   macOS:         brew install ffmpeg

python3 app.py
```

Open **http://localhost:5000**. A database (`streamhub.db`) and an admin
account are created automatically on first run — there's no hardcoded demo
password. A random one is generated, printed once to the console, and saved
to `ADMIN_CREDENTIALS.txt` next to the database:

```
============================================================
  StreamHub: first run — admin account created
    username: admin
    password: <randomly generated>
  (also saved to .../ADMIN_CREDENTIALS.txt)
============================================================
```

**Log in, change that password immediately under Account → Settings, then
delete `ADMIN_CREDENTIALS.txt`.** If you'd rather set your own admin
password up front (e.g. for a scripted deploy), set
`STREAMHUB_ADMIN_PASSWORD` before the first run and that's used instead of
generating one. Also set a real secret key:

```bash
export STREAMHUB_SECRET_KEY="something-long-and-random"
```

Debug mode (Werkzeug's interactive debugger) is **off by default** because it
allows remote code execution if ever exposed to a network. Only turn it on
for local development:

```bash
export STREAMHUB_DEBUG=1
```

## Deploying

### Docker (single container)

```bash
docker build -t streamhub .
docker run -p 5000:5000 \
  -e STREAMHUB_SECRET_KEY="something-long-and-random" \
  -v streamhub-data:/app/data \
  -v streamhub-uploads:/app/uploads \
  -v streamhub-processed:/app/processed \
  streamhub
```

### Docker Compose (recommended for a single host)

```bash
echo "STREAMHUB_SECRET_KEY=$(python3 -c 'import secrets; print(secrets.token_hex(32))')" > .env
docker compose up -d --build
```

This persists the database, uploads, and processed videos in named volumes
across restarts and rebuilds. `docker-compose.yml` also wires up a
healthcheck against `/login`.

### Kubernetes

Manifests are in `k8s/`, applied in order:

```bash
kubectl apply -f k8s/00-namespace.yaml
kubectl apply -f k8s/01-config.yaml   # edit the Secret's STREAMHUB_SECRET_KEY first!
kubectl apply -f k8s/02-storage.yaml
kubectl apply -f k8s/03-deployment.yaml
kubectl apply -f k8s/04-service.yaml
kubectl apply -f k8s/05-ingress.yaml  # optional — only if using an nginx ingress + real domain
kubectl apply -f k8s/06-hpa.yaml
```

The Deployment intentionally runs **1 replica**. This app keeps live-stream
room state and upload-progress state in process memory, and uses a single
SQLite file — running multiple replicas right now would split live-stream
signaling across pods and risk concurrent writes to the database. The HPA
manifest is included as scaffolding (capped at `maxReplicas: 1`) for when
you've done that migration — see the table below.

### Jenkins CI/CD

The included `Jenkinsfile` runs: install deps → syntax check → boot the app
and hit `/` as a smoke test → build a Docker image → push it to a registry →
`kubectl apply`/`kubectl set image` to roll it out. It expects two Jenkins
credentials (`dockerhub-creds`, `kubeconfig`) — see the comments at the top
of the file. Update `REGISTRY` in the `environment {}` block to your own
registry path before using it.

### Render (simplest, no infra to manage)

`render.yaml` is already set up as a Render Blueprint — connect the repo in
the Render dashboard and it reads the build/start commands and env vars from
that file automatically.

## What's implemented and actually works

- **Auth** — register / login / logout, session-based, hashed passwords.
  Password reset is a stubbed confirmation screen (see "AI & external
  services" below for how to wire up real email).
- **Home feed** — search, category filters, trending/recommended/shorts rows,
  live-now rail — all backed by real SQL queries.
- **Upload** — file + thumbnail upload, tags/category/playlist/visibility/
  schedule/comments-toggle/age-restriction, and a bank of AI effect checkboxes.
  Checked effects are genuinely applied frame-by-frame with **OpenCV +
  MediaPipe Selfie Segmentation** (background blur/replace, cartoon, anime,
  cinematic, vintage, B&W, HDR, low-light, beauty, denoise, upscale), then
  the original audio track is re-muxed in with ffmpeg. Processing runs in a
  background thread with a live progress bar.
- **Video player / watch page** — play, likes/dislikes, comments, save,
  subscribe, share, view counting, and simple heuristic "AI" summary/chapters.
- **My videos** — edit metadata, delete, per-video analytics (views over
  time, reactions).
- **Live streaming** — start/end a stream, in-browser AI background
  blur/replace on the broadcaster's feed (MediaPipe, no green screen needed),
  and that filtered feed is actually broadcast to other viewers' browsers
  over real WebRTC (Flask-SocketIO signaling + one RTCPeerConnection per
  viewer). Also: live chat (AJAX polling), live viewer count.
- **Account** — profile, avatar, dark/light mode, watch history, subscriptions.
- **Admin panel** — dashboard stats, user management, video moderation,
  reports queue, live-stream monitor, category analytics.

## AI & external services — what's real vs. a placeholder

- **Real, on-device:** all the video/image effects above run locally via
  OpenCV + MediaPipe — no API key needed, no data leaves your server.
- **Placeholder (heuristic, not an LLM call):** the "AI title/description/
  hashtag generator" on the upload page and the "AI video summary" on the
  watch page use simple rule-based text generation in `ai_effects.py`
  (`generate_ai_title`, `generate_ai_description`, `generate_ai_hashtags`) so
  the feature works out of the box with zero configuration. To use a real
  model, drop your Anthropic/OpenAI call into those functions — the call
  sites in `app.py` (`/api/generate-ai-metadata`) don't need to change.
- **Simulated:** password-reset emails, comment auto-moderation, and
  live-chat translation are stubbed with clear comments in `app.py` marking
  exactly where to plug in a real mail provider / moderation API / translation
  API.

## Scaling this up (matching the original spec's full architecture)

| Spec's choice | This build uses | Swap back in by |
|---|---|---|
| MySQL | SQLite (`schema.sql`) | Point `DB_PATH`/`sqlite3.connect` calls at a MySQL/Postgres driver, or migrate the schema with SQLAlchemy |
| Redis caching | none | Add `flask-caching` with a Redis backend around the home-feed queries |
| Flask-SocketIO / WebRTC media server | Flask-SocketIO (`threading` async mode) for signaling + mesh WebRTC (broadcaster ↔ each viewer directly) | For a large audience, swap the mesh for a real SFU (e.g. mediasoup, LiveKit, Janus) so the broadcaster uploads one stream and the SFU fans it out, instead of the broadcaster's browser uploading a copy per viewer. For multi-process/multi-pod Socket.IO, add a Redis `message_queue` |
| Nginx-RTMP | — | Needed only if you want traditional RTMP ingest instead of browser `getUserMedia` |
| Docker/Kubernetes | `Dockerfile`, `docker-compose.yml`, `k8s/*.yaml` (1 replica) | Migrate off SQLite + local disk (see rows above) before raising replica count / `k8s/06-hpa.yaml`'s `maxReplicas` |
| Jenkins CI/CD | `Jenkinsfile` (lint → smoke test → build → push → deploy) | Point `REGISTRY` at your own registry and fill in the `dockerhub-creds`/`kubeconfig` Jenkins credentials |
| Prometheus/Grafana | — | Add `prometheus-flask-exporter` |

## Project layout

```
app.py                Flask app — all routes
schema.sql             SQLite schema
ai_effects.py           OpenCV/MediaPipe video-effects engine + AI-text stubs
templates/              Jinja templates (admin/ subfolder for the admin panel)
static/                 CSS, JS (incl. client-side MediaPipe live filters)
uploads/                 User-uploaded originals (videos/thumbnails/avatars)
processed/               AI-effect-processed video output
Dockerfile               Container image build
docker-compose.yml       Single-host deployment with persistent volumes
.dockerignore
Procfile, render.yaml    Render deployment (Blueprint)
k8s/                     Kubernetes manifests (namespace, config, storage,
                         deployment, service, ingress, HPA) — apply in
                         numeric order, see "Deploying" above
Jenkinsfile              CI/CD pipeline: lint → smoke test → build → push → deploy
```

## Known limitations

- Live streaming works great for a broadcaster + a handful of viewers on the
  same server (mesh WebRTC via Flask-SocketIO signaling); it isn't a CDN and
  won't scale to a large audience without a real media server (see table
  above).
- No real email sending, payment/donations, or content-moderation ML model —
  those are explicitly stubbed, not silently faked.
- SQLite is fine for a demo/small deployment; move to MySQL/Postgres before
  serious concurrent write load.
