# Mini-Render PaaS Control Plane (v5.0)

A self-hosted Platform-as-a-Service (PaaS) control plane built with **FastAPI**, **Docker**, **Traefik v3**, **PostgreSQL**, and **WebSockets**. Deploy public GitHub repositories with zero-downtime blue/green swaps, automatic subdomain routing, Fernet-encrypted secrets, real-time log streaming, live resource telemetry, and 1-click managed databases.

## Architecture

- **Edge & Dynamic Routing:** Traefik v3 discovers newly spawned containers over `paas_net` and routes `<app-name>.localhost` traffic automatically.
- **Build & Container Engine:** Clones GitHub repositories, auto-detects Node.js (`package.json`) and Python (`requirements.txt`) runtimes (or uses an existing `Dockerfile`), enforces container resource caps (`0.5 vCPU`, `512 MB RAM`, `100 PIDs`), and applies `unless-stopped` restart policies.
- **Zero-Downtime Deploys & Rollbacks:** Performs health-checked blue/green container swaps and stores versioned image history in PostgreSQL for 1-click rollbacks.
- **Secrets & Webhooks:** Encrypts environment variables at rest with Fernet symmetric encryption and supports HMAC-SHA256 verified GitHub push webhooks.
- **Observability:** Streams live container `stdout`/`stderr` and `docker build` output over WebSockets while polling live CPU, memory, and PID metrics.
- **Managed Databases:** Provisions isolated PostgreSQL 16 and Redis 7 containers with persistent Docker volumes and automatically injects encrypted `DATABASE_URL` / `REDIS_URL` secrets.

## Quick Start

1. **Start Infrastructure (Traefik + PostgreSQL):**
   `docker compose up -d`
2. **Run the Control Plane Backend:**
   `cd backend && uvicorn main:app --reload --port 9000`
3. **Open the Control Plane:**
   - Web Dashboard: `http://127.0.0.1:9000/dashboard`
   - API Docs (Swagger): `http://127.0.0.1:9000/docs`
   - Traefik Dashboard: `http://localhost:8080`

## Core API Endpoints

- `POST /deploy` — Clone, build, health-check, and deploy a GitHub repository
- `GET /apps` — List all deployed services and active versions
- `GET /apps/{app_name}` — Inspect deployment history and service metadata
- `POST /apps/{app_name}/rollback/{version}` — Zero-downtime rollback to a previous image version
- `POST /apps/{app_name}/{action}` — Lifecycle control (`start`, `stop`, `restart`, `delete`)
- `POST /apps/{app_name}/env` — Encrypt and store environment variables
- `POST /apps/{app_name}/databases/{db_type}` — Provision managed `postgres` or `redis` with auto-injected URL
- `GET /apps/{app_name}/metrics` — Real-time CPU %, memory MB, and PID telemetry
- `WS /ws/logs/{app_name}` — Live container log stream
- `WS /ws/builds/{app_name}` — Live build and deployment log stream
- `POST /webhooks/github/{app_name}` — HMAC-SHA256 verified auto-redeploy webhook
