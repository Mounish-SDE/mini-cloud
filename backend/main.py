import asyncio
import hashlib
import hmac
import os
import re
import time
from pathlib import Path
from fastapi import FastAPI, HTTPException, Depends, Request, Header, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl
from sqlalchemy import text
from sqlalchemy.orm import Session

from database import engine, Base, get_db
from models import App, Deployment, EnvVar
from crypto import encrypt_value, decrypt_value
from deployer import (
    deploy_repository,
    rollback_to_version,
    control_app_container,
    provision_managed_database,
    list_managed_databases,
    delete_managed_database,
    backup_managed_database,
    list_database_backups,
    BACKUPS_DIR,
    BUILD_LOG_HISTORY,
    BUILD_SUBSCRIBERS,
)
from observability import get_container_metrics, get_recent_logs, stream_container_logs

Base.metadata.create_all(bind=engine)
with engine.begin() as conn:
    conn.execute(text("ALTER TABLE apps ADD COLUMN IF NOT EXISTS custom_domain VARCHAR UNIQUE;"))
    conn.execute(text("ALTER TABLE apps ALTER COLUMN created_at SET DEFAULT NOW();"))
    conn.execute(text("ALTER TABLE apps ALTER COLUMN updated_at SET DEFAULT NOW();"))

app = FastAPI(title="Mini-Render PaaS Control Plane", version="7.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "mini_paas_webhook_secret_123")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "admin123")
AUTH_SECRET = os.getenv("FERNET_KEY", "mini_paas_auth_secret_key").encode("utf-8")
FRONTEND_INDEX = Path(__file__).resolve().parent.parent / "frontend" / "index.html"


class LoginRequest(BaseModel):
    password: str


class DeployRequest(BaseModel):
    app_name: str
    repo_url: HttpUrl
    port: int | None = None


class EnvVarsRequest(BaseModel):
    variables: dict[str, str]


class DomainRequest(BaseModel):
    custom_domain: str | None = None


def _create_token(ttl_seconds: int = 86400) -> str:
    expires = str(int(time.time()) + ttl_seconds)
    sig = hmac.new(AUTH_SECRET, expires.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{expires}.{sig}"


def _is_valid_token(token: str | None) -> bool:
    if not token or "." not in token:
        return False
    expires_str, sig = token.split(".", 1)
    if not expires_str.isdigit() or int(expires_str) < int(time.time()):
        return False
    expected = hmac.new(AUTH_SECRET, expires_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sig)


def require_auth(authorization: str | None = Header(default=None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.split(" ", 1)[1].strip()
    if not _is_valid_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired session token")


def _get_decrypted_env(db: Session, app_id: int) -> dict[str, str]:
    rows = db.query(EnvVar).filter(EnvVar.app_id == app_id).all()
    return {row.key: decrypt_value(row.encrypted_value) for row in rows}


def _upsert_env_var(db: Session, app_id: int, key: str, raw_value: str):
    clean_key = key.strip()
    encrypted = encrypt_value(raw_value)
    existing = (
        db.query(EnvVar)
        .filter(EnvVar.app_id == app_id, EnvVar.key == clean_key)
        .first()
    )
    if existing:
        existing.encrypted_value = encrypted
    else:
        db.add(EnvVar(app_id=app_id, key=clean_key, encrypted_value=encrypted))


def _execute_deployment(db: Session, app_name: str, repo_url: str, port: int | None = None) -> dict:
    app_name = app_name.lower().strip()
    db_app = db.query(App).filter(App.name == app_name).first()

    if not db_app:
        db_app = App(name=app_name, repo_url=repo_url, port=port, current_version=0, status="building")
        db.add(db_app)
        db.commit()
        db.refresh(db_app)
    else:
        db_app.repo_url = repo_url
        if port is not None:
            db_app.port = port
        db.commit()

    next_version = db_app.current_version + 1
    env_dict = _get_decrypted_env(db, db_app.id)

    try:
        result = deploy_repository(
            app_name=app_name,
            repo_url=repo_url,
            version=next_version,
            port=db_app.port,
            env_vars=env_dict,
            custom_domain=db_app.custom_domain,
        )
    except Exception as exc:
        failed_dep = Deployment(
            app_id=db_app.id,
            version=next_version,
            image_tag=f"paas-{app_name}:v{next_version}",
            status="failed",
        )
        db.add(failed_dep)
        if db_app.current_version == 0:
            db_app.status = "failed"
        db.commit()
        raise HTTPException(status_code=400, detail=str(exc))

    db.query(Deployment).filter(
        Deployment.app_id == db_app.id, Deployment.status == "active"
    ).update({"status": "superseded"})

    new_dep = Deployment(
        app_id=db_app.id,
        version=next_version,
        image_tag=result["image"],
        container_id=result["container_id"],
        status="active",
    )
    db.add(new_dep)

    db_app.current_version = next_version
    db_app.port = result["port"]
    db_app.status = "running"
    db.commit()

    return result


@app.get("/")
def health():
    return {"status": "online", "phase": 7, "version": "7.0.0", "auth_enabled": True}


@app.get("/dashboard")
def serve_dashboard():
    return FileResponse(FRONTEND_INDEX)


@app.post("/auth/login")
def login(payload: LoginRequest):
    if not hmac.compare_digest(payload.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="Invalid admin password")
    return {"access_token": _create_token(), "token_type": "bearer"}


@app.post("/deploy", dependencies=[Depends(require_auth)])
def deploy_app(payload: DeployRequest, db: Session = Depends(get_db)):
    result = _execute_deployment(
        db=db,
        app_name=payload.app_name,
        repo_url=str(payload.repo_url),
        port=payload.port,
    )
    return {"status": "deployed", "details": result}


@app.get("/apps", dependencies=[Depends(require_auth)])
def list_apps(db: Session = Depends(get_db)):
    apps = db.query(App).order_by(App.id.asc()).all()
    return [
        {
            "id": a.id,
            "name": a.name,
            "repo_url": a.repo_url,
            "custom_domain": a.custom_domain,
            "current_version": a.current_version,
            "status": a.status,
            "url": f"http://{a.name}.localhost",
        }
        for a in apps
    ]


@app.get("/apps/{app_name}", dependencies=[Depends(require_auth)])
def get_app_details(app_name: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    deployments = (
        db.query(Deployment)
        .filter(Deployment.app_id == db_app.id)
        .order_by(Deployment.version.desc())
        .all()
    )
    return {
        "name": db_app.name,
        "repo_url": db_app.repo_url,
        "port": db_app.port,
        "custom_domain": db_app.custom_domain,
        "current_version": db_app.current_version,
        "status": db_app.status,
        "url": f"http://{db_app.name}.localhost",
        "deployments": [
            {
                "version": d.version,
                "image_tag": d.image_tag,
                "container_id": d.container_id,
                "status": d.status,
                "created_at": d.created_at,
            }
            for d in deployments
        ],
    }


@app.post("/apps/{app_name}/domain", dependencies=[Depends(require_auth)])
def update_custom_domain(app_name: str, payload: DomainRequest, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    raw_domain = (payload.custom_domain or "").strip().lower()
    if not raw_domain:
        db_app.custom_domain = None
        db.commit()
        return {"app_name": db_app.name, "custom_domain": None}

    if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", raw_domain):
        raise HTTPException(status_code=400, detail="Enter a valid hostname (e.g. api.myapp.local)")

    conflict = db.query(App).filter(App.custom_domain == raw_domain, App.id != db_app.id).first()
    if conflict:
        raise HTTPException(status_code=409, detail="Domain already assigned to another service")

    db_app.custom_domain = raw_domain
    db.commit()
    return {
        "app_name": db_app.name,
        "custom_domain": raw_domain,
        "note": "Redeploy or rollback to activate the Traefik Host() rule on the live container.",
    }


@app.post("/apps/{app_name}/env", dependencies=[Depends(require_auth)])
def set_env_vars(app_name: str, payload: EnvVarsRequest, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found. Deploy the app first.")

    for key, value in payload.variables.items():
        _upsert_env_var(db, db_app.id, key, value)

    db.commit()
    return {
        "app_name": db_app.name,
        "saved_keys": list(payload.variables.keys()),
        "note": "Redeploy or rollback to inject updated environment variables into the running container.",
    }


@app.get("/apps/{app_name}/env", dependencies=[Depends(require_auth)])
def list_env_vars(app_name: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    rows = db.query(EnvVar).filter(EnvVar.app_id == db_app.id).all()
    return {
        "app_name": db_app.name,
        "env_vars": [
            {"key": r.key, "encrypted_preview": r.encrypted_value[:16] + "..."}
            for r in rows
        ],
    }


@app.get("/apps/{app_name}/databases", dependencies=[Depends(require_auth)])
def get_app_databases(app_name: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")
    return {
        "app_name": db_app.name,
        "databases": list_managed_databases(db_app.name),
        "backups": list_database_backups(db_app.name),
    }


@app.post("/apps/{app_name}/databases/{db_type}", dependencies=[Depends(require_auth)])
def create_app_database(app_name: str, db_type: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    try:
        info = provision_managed_database(db_app.name, db_type)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _upsert_env_var(db, db_app.id, info["env_key"], info["connection_url"])
    db.commit()

    return {
        "status": "provisioned",
        "db_type": info["db_type"],
        "container_name": info["container_name"],
        "injected_env_key": info["env_key"],
    }


@app.post("/apps/{app_name}/databases/{db_type}/backup", dependencies=[Depends(require_auth)])
def create_database_backup(app_name: str, db_type: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")
    try:
        snapshot = backup_managed_database(db_app.name, db_type)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "backed_up", "backup": snapshot}


@app.get("/backups/{filename}")
def download_backup(filename: str, token: str | None = Query(default=None)):
    if not _is_valid_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired session token")
    safe_name = Path(filename).name
    target = BACKUPS_DIR / safe_name
    if not target.exists():
        raise HTTPException(status_code=404, detail="Backup file not found")
    return FileResponse(target, filename=safe_name, media_type="application/sql")


@app.delete("/apps/{app_name}/databases/{db_type}", dependencies=[Depends(require_auth)])
def remove_app_database(app_name: str, db_type: str, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    try:
        delete_managed_database(db_app.name, db_type)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    env_key = "DATABASE_URL" if db_type.lower().strip() == "postgres" else "REDIS_URL"
    db.query(EnvVar).filter(EnvVar.app_id == db_app.id, EnvVar.key == env_key).delete()
    db.commit()
    return {"status": "deleted", "db_type": db_type}


@app.post("/apps/{app_name}/rollback/{target_version}", dependencies=[Depends(require_auth)])
def rollback_app(app_name: str, target_version: int, db: Session = Depends(get_db)):
    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    target_dep = (
        db.query(Deployment)
        .filter(Deployment.app_id == db_app.id, Deployment.version == target_version)
        .first()
    )
    if not target_dep or target_dep.status == "failed":
        raise HTTPException(status_code=404, detail=f"Valid deployment v{target_version} not found")

    env_dict = _get_decrypted_env(db, db_app.id)

    try:
        result = rollback_to_version(
            app_name=db_app.name,
            image_tag=target_dep.image_tag,
            target_version=target_version,
            target_port=db_app.port or 8000,
            env_vars=env_dict,
            custom_domain=db_app.custom_domain,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    db.query(Deployment).filter(
        Deployment.app_id == db_app.id, Deployment.status == "active"
    ).update({"status": "rolled_back"})

    target_dep.status = "active"
    target_dep.container_id = result["container_id"]
    db_app.current_version = target_version
    db_app.status = "running"
    db.commit()

    return {"status": "rolled_back", "details": result}


@app.post("/apps/{app_name}/{action}", dependencies=[Depends(require_auth)])
def lifecycle_action(app_name: str, action: str, db: Session = Depends(get_db)):
    if action not in ("start", "stop", "restart", "delete"):
        raise HTTPException(status_code=400, detail="Action must be start, stop, restart, or delete")

    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    try:
        new_status = control_app_container(db_app.name, action)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if action == "delete":
        for db_type in ("postgres", "redis"):
            try:
                delete_managed_database(db_app.name, db_type)
            except Exception:
                pass
        db.delete(db_app)
        db.commit()
        return {"app_name": app_name, "status": "deleted"}

    db_app.status = new_status
    db.commit()
    return {"app_name": db_app.name, "status": new_status}


@app.get("/apps/{app_name}/metrics", dependencies=[Depends(require_auth)])
def app_metrics(app_name: str):
    try:
        return get_container_metrics(app_name)
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/apps/{app_name}/logs", dependencies=[Depends(require_auth)])
def app_logs(app_name: str, tail: int = 100):
    try:
        return {"app_name": app_name.lower().strip(), "logs": get_recent_logs(app_name, tail=tail)}
    except Exception as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/apps/{app_name}/build-logs", dependencies=[Depends(require_auth)])
def app_build_logs(app_name: str):
    clean_name = app_name.lower().strip()
    return {"app_name": clean_name, "logs": BUILD_LOG_HISTORY.get(clean_name, [])}


@app.websocket("/ws/logs/{app_name}")
async def websocket_app_logs(websocket: WebSocket, app_name: str, token: str | None = Query(default=None)):
    if not _is_valid_token(token):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    try:
        await stream_container_logs(app_name, websocket)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        await websocket.send_text(f"[error] {exc}")
        await websocket.close()


@app.websocket("/ws/builds/{app_name}")
async def websocket_build_logs(websocket: WebSocket, app_name: str, token: str | None = Query(default=None)):
    if not _is_valid_token(token):
        await websocket.close(code=1008)
        return
    clean_name = app_name.lower().strip()
    await websocket.accept()
    loop = asyncio.get_running_loop()

    for existing_line in BUILD_LOG_HISTORY.get(clean_name, []):
        await websocket.send_text(existing_line)

    subscriber = (websocket, loop)
    BUILD_SUBSCRIBERS.setdefault(clean_name, set()).add(subscriber)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        BUILD_SUBSCRIBERS.get(clean_name, set()).discard(subscriber)


@app.post("/webhooks/github/{app_name}")
async def github_webhook(
    app_name: str,
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    body = await request.body()

    if x_hub_signature_256:
        expected_sig = "sha256=" + hmac.new(
            WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, x_hub_signature_256):
            raise HTTPException(status_code=401, detail="Invalid webhook signature")

    db_app = db.query(App).filter(App.name == app_name.lower().strip()).first()
    if not db_app:
        raise HTTPException(status_code=404, detail="App not found")

    result = _execute_deployment(
        db=db,
        app_name=db_app.name,
        repo_url=db_app.repo_url,
        port=db_app.port,
    )
    return {"status": "auto_redeployed", "details": result}


