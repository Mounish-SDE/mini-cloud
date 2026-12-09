import asyncio
import docker
from deployer import _find_app_containers

client = docker.from_env()


def get_active_container(app_name: str):
    """Returns the running container for an app, or raises ValueError."""
    containers = _find_app_containers(app_name.lower().strip())
    if not containers:
        raise ValueError(f"No container found for app '{app_name}'.")
    return containers[0]


def get_container_metrics(app_name: str) -> dict:
    """
    Reads a single snapshot from Docker's stats API and computes human-readable
    CPU %, Memory MB/%, and PID count.
    """
    container = get_active_container(app_name)
    container.reload()
    if container.status != "running":
        return {
            "app_name": app_name,
            "status": container.status,
            "cpu_percent": 0.0,
            "memory_mb": 0.0,
            "memory_limit_mb": 512.0,
            "memory_percent": 0.0,
            "pids": 0,
        }

    stats = container.stats(stream=False)

    # Calculate CPU percentage across allocated cores
    cpu_delta = (
        stats["cpu_stats"]["cpu_usage"]["total_usage"]
        - stats["precpu_stats"]["cpu_usage"]["total_usage"]
    )
    system_delta = (
        stats["cpu_stats"].get("system_cpu_usage", 0)
        - stats["precpu_stats"].get("system_cpu_usage", 0)
    )
    online_cpus = stats["cpu_stats"].get("online_cpus") or len(
        stats["cpu_stats"]["cpu_usage"].get("percpu_usage", [1])
    )
    cpu_percent = 0.0
    if system_delta > 0 and cpu_delta > 0:
        cpu_percent = round((cpu_delta / system_delta) * online_cpus * 100.0, 2)

    # Calculate Memory usage in MB
    mem_usage = stats["memory_stats"].get("usage", 0)
    mem_limit = stats["memory_stats"].get("limit", 536870912)
    memory_mb = round(mem_usage / (1024 * 1024), 2)
    memory_limit_mb = round(mem_limit / (1024 * 1024), 2)
    memory_percent = round((mem_usage / mem_limit) * 100.0, 2) if mem_limit > 0 else 0.0

    pids = stats.get("pids_stats", {}).get("current", 0)

    return {
        "app_name": app_name,
        "container_id": container.short_id,
        "status": container.status,
        "cpu_percent": cpu_percent,
        "memory_mb": memory_mb,
        "memory_limit_mb": memory_limit_mb,
        "memory_percent": memory_percent,
        "pids": pids,
    }


def get_recent_logs(app_name: str, tail: int = 100) -> str:
    """Fetches the last N lines of stdout/stderr from the app container."""
    container = get_active_container(app_name)
    raw_logs = container.logs(tail=tail, timestamps=True)
    return raw_logs.decode("utf-8", errors="replace")


async def stream_container_logs(app_name: str, websocket):
    """
    Streams live container logs over a FastAPI WebSocket without blocking the event loop.
    """
    container = get_active_container(app_name)
    log_stream = container.logs(stream=True, follow=True, tail=50, timestamps=True)

    loop = asyncio.get_running_loop()

    def _next_line():
        try:
            return next(log_stream)
        except StopIteration:
            return None

    try:
        while True:
            chunk = await loop.run_in_executor(None, _next_line)
            if chunk is None:
                break
            await websocket.send_text(chunk.decode("utf-8", errors="replace"))
    finally:
        log_stream.close()