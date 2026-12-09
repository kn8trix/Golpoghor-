# Deploying Golpoghor (container)

Golpoghor is a stateful realtime app: rooms live in process memory, accounts are
SQLite, media/HLS is local disk, and transcoding calls `ffmpeg`. It needs a host
that runs a normal container with WebSockets, FFmpeg and a persistent volume —
Railway, Render, Fly.io, or any VPS.

> **Not suitable for Vercel Functions.** Serverless instances are ephemeral and
> per-connection: rooms would not be shared between viewers, SQLite and uploads
> would not persist, FFmpeg is unavailable, and WebSocket connections are capped
> by the function duration limit.

## Requirements

- **Exactly one instance / replica / worker.** Rooms are in-memory and the
  account DB is a local SQLite file, so horizontal scaling breaks state sharing.
- **A persistent volume mounted at `/app/data`.** It holds:
  - `/app/data/users.db` — accounts
  - `/app/data/media/` — uploads, HLS playlists/segments, subtitles
- WebSocket upgrades must be allowed by the host/proxy.
- The container needs outbound network access for Giphy (optional).

The image installs `ffmpeg`/`ffprobe` and runs as a non-root user (`golpo`).

## Environment variables

| Variable | Required | Purpose |
| --- | --- | --- |
| `SESSION_SECRET` | **yes** | Session signing key. `openssl rand -hex 32` |
| `BASE_URL` | **yes** | Public URL, e.g. `https://party.example.com`. Setting `https://` enables secure cookies + HTTP→HTTPS redirects |
| `PORT` | host-provided | Listen port (default `8000`); the CMD honours it |
| `USERS_DB_PATH` | no | Defaults to `/app/data/users.db` in the image |
| `MEDIA_DIR` | no | Defaults to `/app/data/media` in the image |
| `GIPHY_API_KEY` | no | Enables GIF search in chat |
| `ROOM_EXPIRY_HOURS` | no | Room lifetime, default `24` |

Behind a load balancer the image runs uvicorn with `--proxy-headers
--forwarded-allow-ips='*'` so HTTPS detection and secure cookies work.

## Build and run locally

```bash
cp .env.example .env          # then set SESSION_SECRET and BASE_URL
docker compose up --build
# http://localhost:8000
```

Or without compose:

```bash
docker build -t golpoghor .
docker run -d --name golpoghor -p 8000:8000 \
  -e SESSION_SECRET="$(openssl rand -hex 32)" \
  -e BASE_URL="http://localhost:8000" \
  -v golpoghor-data:/app/data \
  golpoghor
```

The first start creates the SQLite schema automatically.

## Railway

1. New Project → **Deploy from GitHub repo** (the `Dockerfile` is detected).
2. Add a **Volume** and mount it at `/app/data`.
3. Set `SESSION_SECRET` and `BASE_URL` (use the generated `https://…` domain).
4. Keep **1 replica**; do not enable horizontal scaling.
5. Generate a domain and open it. Railway provides `PORT` automatically.

## Render

1. New → **Web Service** from the repo, Runtime **Docker**.
2. Add a **Disk** mounted at `/app/data` (persistent disks require a paid plan;
   without one, accounts/uploads reset whenever the service restarts).
3. Health check path: leave empty or use `/` (the container has its own TCP
   healthcheck).
4. Set `SESSION_SECRET`, `BASE_URL=https://<service>.onrender.com`.
5. Instance count **1**; disable autoscaling.

## Fly.io

```bash
fly launch --no-deploy            # generates fly.toml from the Dockerfile
fly volumes create golpoghor_data --size 10
# In fly.toml: mount the volume at /app/data and keep one machine:
#   [mounts]
#     source = "golpoghor_data"
#     destination = "/app/data"
#   [http_service]
#     internal_port = 8000
#     min_machines_running = 1
fly secrets set SESSION_SECRET="$(openssl rand -hex 32)" BASE_URL="https://<app>.fly.dev"
fly deploy
```

Do not let Fly scale to more than one machine for this app.

## VPS (Docker + reverse proxy)

```bash
git clone <repo> golpoghor && cd golpoghor
cp .env.example .env    # set SESSION_SECRET, BASE_URL=https://your-domain
docker compose up -d --build
```

Put nginx/Caddy in front with WebSocket upgrade headers and a large body limit:

```nginx
client_max_body_size 15G;
client_body_timeout 300s;

location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 86400;
    proxy_send_timeout 86400;
    proxy_request_buffering off;
    proxy_buffering off;
}
```

`ops/` contains the existing systemd + nginx setup for a non-Docker VPS install.

## Operational notes

- Keep uploads under the host's volume/disk quota; limits are enforced by
  `MAX_UPLOAD_SIZE` (15 GB) and the proxy body limit.
- Back up `/app/data` (it contains accounts and all media).
- HLS transcoding runs as a background task inside the single instance; very
  large uploads take CPU while encoding.
