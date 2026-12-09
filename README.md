# Mini-Render PaaS (Control Plane v7.0)

A self-hosted, open-source **Platform-as-a-Service (PaaS)** control plane that turns any workstation or Linux server into a private cloud platform—automating GitHub repository builds, zero-downtime blue/green deployments, Traefik v3 reverse-proxy routing, managed databases, and real-time container observability.

---

## Core Architecture & Features

- **Zero-Config GitHub Deployments:** Automatically detects Python (`requirements.txt`), Node.js (`package.json`), or custom `Dockerfile` repositories, builds versioned Docker images (`paas-<app>:v<N>`), and deploys isolated containers via `docker-py`.
- **Dynamic Reverse Proxy & Custom Domains (Traefik v3):** Routes traffic automatically to `<app>.localhost` (or wildcard subdomains in production) plus user-configured custom domains without manual proxy reloads.
- **Zero-Downtime Blue/Green Swaps & 1-Click Rollbacks:** Verifies container health before shifting live traffic to new versions, keeping old containers alive on failure and supporting instant rollbacks to prior image tags.
- **Strict Resource Governance (cgroups):** Enforces per-service container quotas (`0.5 vCPU`, `512 MB RAM`, `100 PIDs`) on an isolated `paas_net` bridge network to prevent noisy-neighbor host crashes.
- **1-Click Managed Databases & `pg_dump` Backups:** Provisions isolated PostgreSQL 16 and Redis 7 instances with persistent volumes, auto-injects connection strings, and generates downloadable `.sql` snapshots.
- **Fernet Secret Encryption & Auth:** Encrypts environment variables at rest using `cryptography.fernet` and secures dashboard/API routes with `HMAC-SHA256` Bearer tokens.
- **Real-Time Observability:** Streams live build and runtime container logs over authenticated WebSockets (`/ws/builds/{app}`, `/ws/logs/{app}`) alongside live CPU, memory, and PID telemetry.

---

## Tech Stack

- **Control Plane API:** Python, FastAPI, SQLAlchemy, WebSockets
- **Container & Routing Engine:** Docker Engine (`docker-py`), Traefik v3
- **Storage & Security:** PostgreSQL 16, Redis 7, Fernet Symmetric Encryption, HMAC-SHA256 Auth
- **Frontend Dashboard:** Vanilla JS, HTML5, CSS3 (Dark Control-Plane UI)

---

## Quick Start (Local Development)

### 1. Start Core Infrastructure (Traefik v3 + Control-Plane PostgreSQL)
```bash
docker compose up -d
```

### 2. Start the FastAPI Control Plane
```bash
python -m venv venv
# Windows PowerShell:
.\venv\Scripts\Activate.ps1
# Linux/macOS:
# source venv/bin/activate

pip install -r backend/requirements.txt
cd backend
uvicorn main:app --reload --port 9000
```

### 3. Open the Control Plane Dashboard
Navigate to **http://127.0.0.1:9000/dashboard**, unlock with the admin password (`admin123` by default), and deploy any public GitHub repository (e.g., `https://github.com/heroku/node-js-getting-started.git`).
