"""Transport for the stack's HTTP APIs: base URLs, API keys, queue paging and the qBittorrent login.

One module, so stack.py (targeted reads and writes), services.py (the status snapshot) and
checks.py (deep checks) reach Sonarr, Radarr, Prowlarr and qBittorrent the same way. It decides
nothing and keeps no state; each caller keeps its own error handling on top. setup.py keeps its
own sync client and shares only ``qbit_login_ok``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Awaitable, Callable

import httpx

from . import config

# --------------------------------------------------------------------------
# Sonarr / Radarr / Prowlarr
# --------------------------------------------------------------------------

_API_VERSION = {"sonarr": "v3", "radarr": "v3", "prowlarr": "v1"}

QUEUE_PAGE_SIZE = 100
QUEUE_MAX_PAGES = 20


def arr_creds(app: str) -> tuple[str, str]:
    """(base URL, API key) for sonarr, radarr or prowlarr. The key may be empty."""
    if app == "sonarr":
        return config.SONARR_URL, config.SONARR_API_KEY
    if app == "radarr":
        return config.RADARR_URL, config.RADARR_API_KEY
    if app == "prowlarr":
        return config.PROWLARR_URL, config.PROWLARR_API_KEY
    raise ValueError(f"unknown app {app}")


def arr_url(app: str, path: str) -> str:
    """Full API URL: Sonarr and Radarr speak v3, Prowlarr v1."""
    base, _ = arr_creds(app)
    return f"{base}/api/{_API_VERSION[app]}/{path}"


def arr_headers(app: str) -> dict[str, str]:
    return {"X-Api-Key": arr_creds(app)[1]}


async def queue_pages(fetch: Callable[[dict[str, Any]], Awaitable[Any]]) -> list[dict[str, Any]]:
    """Every *arr queue record, not just the first page: a full-series grab overflows one page.

    ``fetch(params)`` reads one page of ``queue``; the caller adds its own params (includeSeries...)
    and its own error handling. At most QUEUE_MAX_PAGES pages.
    """
    records: list[dict[str, Any]] = []
    for page in range(1, QUEUE_MAX_PAGES + 1):
        data = await fetch({"page": page, "pageSize": QUEUE_PAGE_SIZE,
                            "includeUnknownSeriesItems": True, "includeUnknownMovieItems": True})
        if not isinstance(data, dict):
            data = {}
        batch = data.get("records") or []
        records.extend(batch)
        total = data.get("totalRecords")
        if not batch or (total is not None and len(records) >= total):
            break
    return records


# --------------------------------------------------------------------------
# qBittorrent  (cookie auth: log in, then the client carries the session cookie)
# --------------------------------------------------------------------------

class QbitLoginError(Exception):
    """qBittorrent refused the login (QBIT_USER / QBIT_PASS)."""


def qbit_url(path: str) -> str:
    return f"{config.QBIT_URL}/api/v2/{path}"


def qbit_referer() -> dict[str, str]:
    """qBittorrent rejects state-changing POSTs without a Referer from its own origin."""
    return {"Referer": config.QBIT_URL}


def qbit_login_ok(r: httpx.Response) -> bool:
    """Success is 204 (qBittorrent 5.2+) or 200 with body "Ok." (older). Anything else failed:
    401/403, or 200 "Fails."."""
    return r.status_code == 204 or (r.status_code == 200 and r.text.strip() == "Ok.")


async def qbit_login(client: httpx.AsyncClient) -> None:
    """Log in on ``client``. Without QBIT_USER this does nothing: qBittorrent may skip auth for
    localhost. Raises QbitLoginError when the login is refused."""
    if not config.QBIT_USER:
        return
    r = await client.post(qbit_url("auth/login"),
                          data={"username": config.QBIT_USER, "password": config.QBIT_PASS},
                          headers=qbit_referer())
    if not qbit_login_ok(r):
        raise QbitLoginError(f"qBittorrent login refused (HTTP {r.status_code}): "
                             "check QBIT_USER / QBIT_PASS")


@asynccontextmanager
async def qbit_session(timeout: float) -> AsyncIterator[httpx.AsyncClient]:
    """A fresh client, logged in (see qbit_login)."""
    async with httpx.AsyncClient(timeout=timeout) as client:
        await qbit_login(client)
        yield client


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

def friendly_error(exc: BaseException) -> str:
    """Turn an httpx exception into something a non-developer can act on."""
    if isinstance(exc, httpx.ConnectError):
        return "Can't connect — is the service running?"
    if isinstance(exc, httpx.TimeoutException):
        return f"No response within {config.TIMEOUT:.0f}s"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return "Rejected the API key — check .env"
        return f"Returned HTTP {code}"
    return str(exc) or exc.__class__.__name__
