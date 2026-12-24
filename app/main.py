"""MediaHub — the MCP server for a home media stack, plus a read-only status page.

    python -m uvicorn app.main:app --port 8000

- POST /mcp     the agent interface (bearer token; see mcp_server.py)
- GET  /        read-only status page (no actions)
- GET  /api/*   the JSON the page reads, /api/checks for verify-stack.ps1, and /api/health for daily probes

The page has no login and no buttons: every action goes through the MCP,
where the trust rules live. Published on 127.0.0.1 only.
"""

from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse

from . import checks, config, downloads, healthcheck, mcp_server, playback_cache, services, stack, watch as watch_mod

STATIC = Path(__file__).parent / "static"

_mcp_app = mcp_server.http_app()


@asynccontextmanager
async def lifespan(app: FastAPI):
    stop = asyncio.Event()
    tasks = [asyncio.create_task(watch_mod.run(stop))]
    if playback_cache.enabled():
        tasks.append(asyncio.create_task(playback_cache.run(stop)))
    try:
        async with mcp_server.mcp.session_manager.run():
            yield
    finally:
        stop.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="MediaHub", docs_url=None, redoc_url=None, lifespan=lifespan)

# MCP: /mcp, bearer token required. The route comes from the MCP SDK's
# Starlette app; adding it directly (rather than mounting) keeps the exact
# path /mcp with no redirect, which some clients will not follow on POST.
app.router.routes.extend(_mcp_app.routes)


@app.middleware("http")
async def security_and_auth(request: Request, call_next):
    settings = mcp_server.transport_security()
    host = request.headers.get("host", "")
    if not _host_allowed(host, settings.allowed_hosts):
        return JSONResponse({"error": "Invalid Host header"}, status_code=421)

    origin = request.headers.get("origin")
    if origin and not _origin_allowed(origin, settings.allowed_origins):
        return JSONResponse({"error": "Invalid Origin header"}, status_code=403)

    is_mcp = request.url.path.rstrip("/") == "/mcp"
    if is_mcp or not _is_loopback_host(host):
        if not config.MCP_TOKEN:
            return JSONResponse({"error": "MCP disabled: no MCP_TOKEN"}, status_code=503)
        sent = request.headers.get("authorization", "")
        if not hmac.compare_digest(sent.encode(), f"Bearer {config.MCP_TOKEN}".encode()):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
    return await call_next(request)


def _match_host_pattern(value: str, pattern: str) -> bool:
    v = value.strip().lower()
    p = pattern.strip().lower()
    if not v or not p:
        return False
    if p.endswith(":*"):
        base = p[:-2]
        if v.startswith(base + ":"):
            return v[len(base) + 1:].isdigit()
        return False
    return v == p


def _is_loopback_host(host: str) -> bool:
    return any(_match_host_pattern(host, p) for p in ("127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"))


def _host_allowed(host: str, allowed_hosts: list[str]) -> bool:
    if not host:
        return False
    return _is_loopback_host(host) or any(_match_host_pattern(host, p) for p in allowed_hosts)


def _origin_allowed(origin: str, allowed_origins: list[str]) -> bool:
    loopback_origins = (
        "http://127.0.0.1", "http://127.0.0.1:*",
        "http://localhost", "http://localhost:*",
        "http://[::1]", "http://[::1]:*",
    )
    return any(_match_host_pattern(origin, p) for p in (*loopback_origins, *allowed_origins))


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/status")
async def status() -> dict[str, Any]:
    """Everything the page renders, in one call."""
    watch = await watch_mod.snapshot()
    snap, view = await asyncio.gather(services.gather_status(), downloads.view(watch))
    data = dict(snap)          # the snapshot is cached and shared: copy before changing it
    data["watch"] = watch
    try:
        data["disk_free_gb"] = await stack.disk_free_gb()
    except Exception:
        data["disk_free_gb"] = None
    data["disk_guard_gb"] = config.DISK_GUARD_GB
    data["problems"] = services.sort_problems(
        list(data.get("problems") or []) + view.problems + list(watch.get("problems") or []))
    # Each queue row gets its download's verdict (the same one status() and library() show).
    verdicts = {d.key: d.verdict for d in view.downloads}
    data["queue"] = [{**q, "verdict": verdicts.get(_download_key(q))} for q in data.get("queue") or []]
    return data


def _download_key(row: dict[str, Any]) -> str:
    """The downloads.Download key of one status-snapshot queue row."""
    dl = row.get("download_id") or f"rec{row.get('id')}"
    return f"{(row.get('service') or '').lower()}:{dl.lower()}"


@app.get("/api/checks")
async def deep_checks() -> dict[str, Any]:
    """Deep health checks (verify-stack.ps1 calls this). No secrets in the output."""
    return await checks.run_all()


@app.get("/api/health")
async def health_report() -> dict[str, Any]:
    """Read-only daily health check (same checks as the health() MCP tool, never sends test alerts).
    No secrets in the output; healthcheck rows fence stranger/arr titles and reasons under
    `untrusted` (deep check rows from checks.run_all() carry connection error text in `detail`)."""
    return await healthcheck.run(test_alert=False)


@app.get("/api/watch")
async def watch_status() -> dict[str, Any]:
    """The watch loop's last pass: counts, action log, escalations."""
    return await watch_mod.snapshot()


@app.get("/api/config")
async def client_config() -> dict[str, Any]:
    """Non-secret settings the page needs. Never returns keys."""
    return {
        "links": {
            "Sonarr": config.SONARR_URL,
            "Radarr": config.RADARR_URL,
            "Prowlarr": config.PROWLARR_URL,
            "Plex": config.PLEX_URL,
            "qBittorrent": config.QBIT_URL,
            "Bazarr": config.BAZARR_URL,
        },
    }
