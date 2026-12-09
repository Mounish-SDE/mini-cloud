import asyncio
import os
import secrets
import shutil
import stat
import subprocess
import time
from pathlib import Path

BACKUPS_DIR = Path(__file__).resolve().parent.parent / "backups"
BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
import docker

client = docker.from_env()
BUILDS_DIR = Path(__file__).resolve().parent.parent / "builds"
NETWORK_NAME = "paas_net"

# Stores recent build logs per app and active WebSocket subscribers
BUILD_LOG_HISTORY: dict[str, list[str]] = {}
BUILD_SUBSCRIBERS: dict[str, set] = {}


def _emit_build_log(app_name: str, message: str):
    """Appends a build log line to history and pushes it to any live WebSocket listeners."""
    line = message.rstrip("\r\n")
    if not line:
        return
    history = BUILD_LOG_HISTORY.setdefault(app_name, [])
    history.append(line)
    if len(history) > 500:
        del history[:-500]

    for ws, loop in list(BUILD_SUBSCRIBERS.get(app_name, set())):
        try:
            asyncio.run_coroutine_threadsafe(ws.send_text(line), loop)
        except Exception:
            pass


def _remove_readonly(func, path, _):
    """Helper for Windows: clears read-only flags on .git files before deleting."""
    os.chmod(path, stat.S_IWRITE)
    func(path)


def detect_and_prepare_dockerfile(repo_path: Path) -> int:
    """
    Detects runtime and creates a Dockerfile if missing.
    Returns the internal container port the app listens on.
    """
    dockerfile_path = repo_path / "Dockerfile"
    if dockerfile_path.exists():
        return 8000

    if (repo_path / "requirements.txt").exists():
        dockerfile_content = """FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "if [ -f main.py ]; then uvicorn main:app --host 0.0.0.0 --port 8000; else python app.py; fi"]
"""
        dockerfile_path.write_text(dockerfile_content, encoding="utf-8")
        return 8000

    if (repo_path / "package.json").exists():
        dockerfile_content = """FROM node:20-alpine
WORKDIR /app
COPY package*.json ./
RUN npm install --production
COPY . .
ENV PORT=3000
EXPOSE 3000
CMD ["npm", "start"]
"""
        dockerfile_path.write_text(dockerfile_content, encoding="utf-8")
        return 3000

    raise ValueError("Unsupported repository: no Dockerfile, requirements.txt, or package.json found.")


def _wait_for_container_health(container, timeout: int = 20) -> bool:
    """
    Waits until the new container stays in 'running' state for at least 3 consecutive seconds
    without exiting or crashing.
    """
    deadline = time.time() + timeout
    healthy_checks = 0
    while time.time() < deadline:
        container.reload()
        if container.status == "running":
            healthy_checks += 1
            if healthy_checks >= 3:
                return True
        elif container.status in ("exited", "dead"):
            return False
        time.sleep(1)
    return False


def _find_app_containers(app_name: str) -> list:
    """Finds all web app containers belonging to this app."""
    matches = []
    for c in client.containers.list(all=True):
        if c.name == f"paas_app_{app_name}" or c.name.startswith(f"paas_app_{app_name}_v"):
            matches.append(c)
    return matches


def _start_versioned_container(
    app_name: str,
    image_ref: str,
    version: int,
    target_port: int,
    env_vars: dict[str, str] | None = None,
    custom_domain: str | None = None,
):
    """
    Starts a new versioned container with auto-restart policy, verifies health,
    and swaps out old containers with zero downtime.
    """
    old_containers = _find_app_containers(app_name)
    new_container_name = f"paas_app_{app_name}_v{version}"

    try:
        stale = client.containers.get(new_container_name)
        stale.remove(force=True)
    except docker.errors.NotFound:
        pass

    runtime_env = {"PORT": str(target_port)}
    if env_vars:
        runtime_env.update(env_vars)

    labels = {
        "traefik.enable": "true",
        f"traefik.http.routers.{app_name}.rule": f"Host(`{app_name}.localhost`) || Host(`{custom_domain}`)" if custom_domain else f"Host(`{app_name}.localhost`)",
        f"traefik.http.routers.{app_name}.entrypoints": "web",
        f"traefik.http.services.{app_name}.loadbalancer.server.port": str(target_port),
    }

    _emit_build_log(app_name, f"[deploy] Starting container {new_container_name} on port {target_port}...")
    new_container = client.containers.run(
        image=image_ref,
        name=new_container_name,
        detach=True,
        network=NETWORK_NAME,
        labels=labels,
        environment=runtime_env,
        mem_limit="512m",
        nano_cpus=500_000_000,
        pids_limit=100,
        restart_policy={"Name": "unless-stopped"},
    )

    _emit_build_log(app_name, "[health] Running container health check...")
    if not _wait_for_container_health(new_container):
        logs = new_container.logs(tail=30).decode("utf-8", errors="replace")
        new_container.remove(force=True)
        _emit_build_log(app_name, "[error] Health check failed! Old version kept alive.")
        raise RuntimeError(f"New container failed health check (old version kept alive). Logs:\n{logs}")

    time.sleep(1.5)
    for old in old_containers:
        if old.id != new_container.id:
            try:
                old.remove(force=True)
            except docker.errors.NotFound:
                pass

    _emit_build_log(app_name, f"[success] Live at http://{app_name}.localhost (v{version})")
    return new_container


def deploy_repository(
    app_name: str,
    repo_url: str,
    version: int,
    port: int | None = None,
    env_vars: dict[str, str] | None = None,
    custom_domain: str | None = None,
) -> dict:
    app_name = app_name.lower().strip()
    BUILD_LOG_HISTORY[app_name] = []
    repo_path = BUILDS_DIR / app_name

    if repo_path.exists():
        shutil.rmtree(repo_path, onerror=_remove_readonly)

    _emit_build_log(app_name, f"[git] Cloning {repo_url}...")
    subprocess.run(
        ["git", "clone", "--depth", "1", repo_url, str(repo_path)],
        check=True,
        capture_output=True,
        text=True,
    )

    detected_port = detect_and_prepare_dockerfile(repo_path)
    target_port = port or detected_port
    image_tag = f"paas-{app_name}:v{version}"

    _emit_build_log(app_name, f"[build] Building image {image_tag} (port {target_port})...")
    build_stream = client.api.build(path=str(repo_path), tag=image_tag, rm=True, decode=True)
    for chunk in build_stream:
        if "stream" in chunk:
            _emit_build_log(app_name, chunk["stream"])
        elif "error" in chunk:
            _emit_build_log(app_name, f"[build-error] {chunk['error']}")
            raise RuntimeError(chunk["error"])

    image = client.images.get(image_tag)

    container = _start_versioned_container(
        app_name=app_name,
        image_ref=image.id,
        version=version,
        target_port=target_port,
        env_vars=env_vars,
        custom_domain=custom_domain,
    )

    return {
        "app_name": app_name,
        "version": version,
        "container_id": container.short_id,
        "image": image_tag,
        "port": target_port,
        "url": f"http://{app_name}.localhost",
    }


def rollback_to_version(
    app_name: str,
    image_tag: str,
    target_version: int,
    target_port: int,
    env_vars: dict[str, str] | None = None,
    custom_domain: str | None = None,
) -> dict:
    """1-click rollback using an existing versioned Docker image."""
    app_name = app_name.lower().strip()
    BUILD_LOG_HISTORY[app_name] = []
    _emit_build_log(app_name, f"[rollback] Rolling back to {image_tag}...")
    container = _start_versioned_container(
        app_name=app_name,
        image_ref=image_tag,
        version=target_version,
        target_port=target_port,
        env_vars=env_vars,
        custom_domain=custom_domain,
    )
    return {
        "app_name": app_name,
        "rolled_back_to_version": target_version,
        "container_id": container.short_id,
        "image": image_tag,
        "url": f"http://{app_name}.localhost",
    }


def control_app_container(app_name: str, action: str) -> str:
    """Handles start, stop, restart, and delete lifecycle actions."""
    app_name = app_name.lower().strip()
    containers = _find_app_containers(app_name)

    if action == "delete":
        for c in containers:
            c.remove(force=True)
        for img in client.images.list():
            if any(tag.startswith(f"paas-{app_name}:") for tag in img.tags):
                try:
                    client.images.remove(img.id, force=True)
                except docker.errors.APIError:
                    pass
        repo_path = BUILDS_DIR / app_name
        if repo_path.exists():
            shutil.rmtree(repo_path, onerror=_remove_readonly)
        BUILD_LOG_HISTORY.pop(app_name, None)
        return "deleted"

    if not containers:
        raise ValueError(f"No container found for app '{app_name}'.")

    target = containers[0]
    if action == "start":
        target.start()
        return "running"
    if action == "stop":
        target.stop(timeout=5)
        return "stopped"
    if action == "restart":
        target.restart(timeout=5)
        return "running"

    raise ValueError(f"Unsupported action: {action}")


def provision_managed_database(app_name: str, db_type: str) -> dict:
    """
    Provisions an isolated PostgreSQL or Redis container on paas_net with a persistent
    Docker volume and returns the env key + internal connection URL.
    """
    app_name = app_name.lower().strip()
    db_type = db_type.lower().strip()
    password = secrets.token_urlsafe(16)

    if db_type == "postgres":
        container_name = f"paas_db_{app_name}_postgres"
        volume_name = f"paas_vol_{app_name}_postgres"
        db_user = f"{app_name.replace('-', '_')}_user"
        db_name = f"{app_name.replace('-', '_')}_db"

        try:
            existing = client.containers.get(container_name)
            existing.remove(force=True)
        except docker.errors.NotFound:
            pass

        client.volumes.create(name=volume_name)
        container = client.containers.run(
            image="postgres:16-alpine",
            name=container_name,
            detach=True,
            network=NETWORK_NAME,
            environment={
                "POSTGRES_USER": db_user,
                "POSTGRES_PASSWORD": password,
                "POSTGRES_DB": db_name,
            },
            volumes={volume_name: {"bind": "/var/lib/postgresql/data", "mode": "rw"}},
            mem_limit="512m",
            restart_policy={"Name": "unless-stopped"},
        )
        conn_url = f"postgresql://{db_user}:{password}@{container_name}:5432/{db_name}"
        return {
            "db_type": "postgres",
            "container_name": container_name,
            "container_id": container.short_id,
            "env_key": "DATABASE_URL",
            "connection_url": conn_url,
        }

    if db_type == "redis":
        container_name = f"paas_db_{app_name}_redis"
        volume_name = f"paas_vol_{app_name}_redis"

        try:
            existing = client.containers.get(container_name)
            existing.remove(force=True)
        except docker.errors.NotFound:
            pass

        client.volumes.create(name=volume_name)
        container = client.containers.run(
            image="redis:7-alpine",
            name=container_name,
            command=["redis-server", "--appendonly", "yes", "--requirepass", password],
            detach=True,
            network=NETWORK_NAME,
            volumes={volume_name: {"bind": "/data", "mode": "rw"}},
            mem_limit="256m",
            restart_policy={"Name": "unless-stopped"},
        )
        conn_url = f"redis://:{password}@{container_name}:6379/0"
        return {
            "db_type": "redis",
            "container_name": container_name,
            "container_id": container.short_id,
            "env_key": "REDIS_URL",
            "connection_url": conn_url,
        }

    raise ValueError("db_type must be 'postgres' or 'redis'")


def list_managed_databases(app_name: str) -> list[dict]:
    """Lists active managed database containers attached to an app."""
    app_name = app_name.lower().strip()
    results = []
    for db_type in ("postgres", "redis"):
        container_name = f"paas_db_{app_name}_{db_type}"
        try:
            c = client.containers.get(container_name)
            c.reload()
            results.append({
                "db_type": db_type,
                "container_name": container_name,
                "container_id": c.short_id,
                "status": c.status,
                "env_key": "DATABASE_URL" if db_type == "postgres" else "REDIS_URL",
            })
        except docker.errors.NotFound:
            pass
    return results


def delete_managed_database(app_name: str, db_type: str) -> str:
    """Removes a managed database container and its persistent volume."""
    app_name = app_name.lower().strip()
    db_type = db_type.lower().strip()
    container_name = f"paas_db_{app_name}_{db_type}"
    volume_name = f"paas_vol_{app_name}_{db_type}"

    try:
        c = client.containers.get(container_name)
        c.remove(force=True)
    except docker.errors.NotFound:
        raise ValueError(f"No managed {db_type} database found for '{app_name}'.")

    try:
        v = client.volumes.get(volume_name)
        v.remove(force=True)
    except docker.errors.NotFound:
        pass

    return "deleted"


def backup_managed_database(app_name: str, db_type: str) -> dict:
    clean_app = app_name.lower().strip()
    clean_db = db_type.lower().strip()
    if clean_db != "postgres":
        raise ValueError("1-click SQL snapshots are supported for PostgreSQL databases.")

    container_name = f"paas_db_{clean_app}_postgres"
    try:
        container = client.containers.get(container_name)
    except docker.errors.NotFound:
        raise ValueError(f"Managed PostgreSQL container '{container_name}' not found.")

    if container.status != "running":
        raise ValueError("PostgreSQL container must be running to create a backup.")

    timestamp = time.strftime("%Y%m%d_%H%M%S")
    filename = f"{clean_app}_postgres_{timestamp}.sql"
    backup_path = BACKUPS_DIR / filename

    exec_result = container.exec_run(["sh", "-c", 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"'])
    if exec_result.exit_code != 0:
        raise RuntimeError(f"pg_dump failed: {exec_result.output.decode('utf-8', errors='replace')}")

    backup_path.write_bytes(exec_result.output)
    size_kb = round(backup_path.stat().st_size / 1024, 2)
    return {
        "filename": filename,
        "size_kb": size_kb,
        "created_at": timestamp,
    }


def list_database_backups(app_name: str) -> list[dict]:
    clean_app = app_name.lower().strip()
    results = []
    for file in sorted(BACKUPS_DIR.glob(f"{clean_app}_postgres_*.sql"), reverse=True):
        stat = file.stat()
        results.append({
            "filename": file.name,
            "size_kb": round(stat.st_size / 1024, 2),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
        })
    return results




