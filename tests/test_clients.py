"""The shared transport (app/clients.py) and the stack/services/checks code on top of it.

Every HTTP call goes to an httpx.MockTransport; nothing reaches a real service.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app import checks, clients, config, services, stack

QBIT = "http://qbit.test:8090"


@pytest.fixture
def fake_http(monkeypatch):
    """Route every httpx.AsyncClient through handler(request); returns the list of requests seen."""
    seen: list[httpx.Request] = []
    state = {"handler": None}
    real = httpx.AsyncClient

    def transport(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return state["handler"](req)

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(transport)
        return real(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    monkeypatch.setattr(config, "QBIT_URL", QBIT)
    monkeypatch.setattr(config, "QBIT_USER", "admin")
    monkeypatch.setattr(config, "QBIT_PASS", "pw")
    monkeypatch.setattr(config, "SONARR_URL", "http://sonarr.test")
    monkeypatch.setattr(config, "SONARR_API_KEY", "skey")
    monkeypatch.setattr(config, "RADARR_URL", "http://radarr.test")
    monkeypatch.setattr(config, "RADARR_API_KEY", "rkey")
    monkeypatch.setattr(config, "PROWLARR_URL", "http://prowlarr.test")
    monkeypatch.setattr(config, "PROWLARR_API_KEY", "pkey")

    def use(handler):
        state["handler"] = handler
        return seen
    return use


# ------------------------------------------------------------------ *arr base URL and key

def test_arr_urls_and_keys(fake_http):
    assert clients.arr_url("sonarr", "queue") == "http://sonarr.test/api/v3/queue"
    assert clients.arr_url("radarr", "movie/1") == "http://radarr.test/api/v3/movie/1"
    assert clients.arr_url("prowlarr", "indexer") == "http://prowlarr.test/api/v1/indexer"
    assert clients.arr_headers("radarr") == {"X-Api-Key": "rkey"}
    with pytest.raises(ValueError):
        clients.arr_creds("plex")


def test_stack_arr_still_refuses_prowlarr(fake_http):
    with pytest.raises(stack.StackError, match="unknown app prowlarr"):
        asyncio.run(stack.arr("prowlarr", "GET", "indexer"))


# ------------------------------------------------------------------ queue paging

def _paged(total: int):
    def handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params["page"])
        size = int(req.url.params["pageSize"])
        ids = list(range((page - 1) * size, min(page * size, total)))
        return httpx.Response(200, json={"totalRecords": total, "records": [{"id": i} for i in ids]})
    return handler


def test_stack_queue_reads_every_page_with_includes(fake_http):
    seen = fake_http(_paged(150))
    recs = asyncio.run(stack.queue("sonarr"))
    assert [r["id"] for r in recs] == list(range(150))
    assert [r.url.params["page"] for r in seen] == ["1", "2"]
    p = seen[0].url.params
    assert (p["includeSeries"], p["includeEpisode"], p["includeUnknownSeriesItems"]) == ("true", "true", "true")
    assert seen[0].headers["X-Api-Key"] == "skey"

    seen.clear()
    asyncio.run(stack.queue("radarr"))
    assert seen[0].url.params["includeMovie"] == "true" and "includeSeries" not in seen[0].url.params
    assert seen[0].url.host == "radarr.test"


def test_snapshot_queue_reads_every_page_without_includes(fake_http):
    seen = fake_http(_paged(230))

    async def go():
        async with httpx.AsyncClient() as c:
            return await services._arr_queue(c, "radarr")
    recs = asyncio.run(go())
    assert len(recs) == 230 and len(seen) == 3
    assert "includeMovie" not in seen[0].url.params
    assert seen[0].url.params["includeUnknownMovieItems"] == "true"


def test_queue_stops_on_an_empty_page_and_at_the_page_cap():
    calls = []

    async def endless(params):
        calls.append(params["page"])
        return {"records": [{"id": params["page"]}]}          # no totalRecords
    assert len(asyncio.run(clients.queue_pages(endless))) == clients.QUEUE_MAX_PAGES

    async def empty(params):
        return None
    assert asyncio.run(clients.queue_pages(empty)) == []


# ------------------------------------------------------------------ qBittorrent login (setup's strict check)

def _qbit(login: httpx.Response):
    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/auth/login"):
            return login
        if path.endswith("/torrents/info"):
            return httpx.Response(200, json=[{"hash": "abc"}])
        if path.endswith("/app/preferences"):
            return httpx.Response(200, json={"save_path": "/media/Downloads"})
        return httpx.Response(200)
    return handler


@pytest.mark.parametrize("login, ok", [
    (httpx.Response(204), True),                         # 5.2+
    (httpx.Response(200, text="Ok."), True),             # older
    (httpx.Response(200, text="Fails."), False),         # older, wrong password: used to pass here
    (httpx.Response(401, text="Unauthorized"), False),   # 5.2+, wrong password
    (httpx.Response(403, text="Forbidden"), False),      # banned address
])
def test_every_qbit_call_uses_the_strict_login_check(fake_http, login, ok):
    fake_http(_qbit(login))
    calls = [lambda: stack.qbit_torrents(), lambda: stack.qbit_delete(["abc"], delete_files=True),
             lambda: stack.qbit_recheck("abc"), lambda: stack.qbit_resume("abc")]
    for call in calls:
        if ok:
            asyncio.run(call())
        else:
            with pytest.raises(clients.QbitLoginError, match="qBittorrent login refused"):
                asyncio.run(call())
    rows = asyncio.run(checks._qbit())
    if ok:
        assert rows[0]["check"] == "qbit save path" and rows[0]["ok"]
    else:
        assert rows == [{"ok": False, "check": "qbit",
                         "detail": f"qBittorrent login refused (HTTP {login.status_code}): check QBIT_USER / QBIT_PASS"}]


def test_no_qbit_user_skips_the_login(fake_http, monkeypatch):
    monkeypatch.setattr(config, "QBIT_USER", "")
    seen = fake_http(_qbit(httpx.Response(200, text="Fails.")))
    assert asyncio.run(stack.qbit_torrents()) == [{"hash": "abc"}]
    assert [r.url.path for r in seen] == ["/api/v2/torrents/info"]


def test_qbit_writes_send_hash_and_referer(fake_http):
    seen = fake_http(_qbit(httpx.Response(204)))
    assert asyncio.run(stack.qbit_recheck("abc")).startswith("Recheck started")
    login, action = seen
    assert login.url.path == "/api/v2/auth/login" and login.headers["Referer"] == QBIT
    assert action.url.path == "/api/v2/torrents/recheck"
    assert action.content == b"hashes=abc" and action.headers["Referer"] == QBIT


def test_qbit_resume_falls_back_to_the_legacy_endpoint(fake_http):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/torrents/start"):
            return httpx.Response(404)
        return httpx.Response(204 if req.url.path.endswith("/auth/login") else 200)
    seen = fake_http(handler)
    assert asyncio.run(stack.qbit_resume("abc")) == "Resume sent."
    assert [r.url.path.rsplit("/", 1)[-1] for r in seen] == ["login", "start", "login", "resume"]


# ------------------------------------------------------------------ writes moved from services to stack

def test_refresh_all_reports_the_app_that_failed(fake_http):
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401 if req.url.host == "radarr.test" else 201, json={})
    seen = fake_http(handler)
    msg = asyncio.run(stack.refresh_all())
    assert msg == "Refreshing. Couldn't reach Radarr (Rejected the API key — check .env)."
    sent = sorted((r.url.host, r.read().decode()) for r in seen)
    assert len(sent) == 4 and all(r.url.path == "/api/v3/command" for r in seen)
    assert ("sonarr.test", '{"name":"CheckHealth"}') in sent


def test_refresh_all_all_ok_and_all_down(fake_http):
    fake_http(lambda req: httpx.Response(201, json={}))
    assert asyncio.run(stack.refresh_all()).startswith("Refreshed.")
    fake_http(lambda req: httpx.Response(500))
    assert asyncio.run(stack.refresh_all()) == ("Couldn't reach either app: Sonarr (Returned HTTP 500), "
                                                "Radarr (Returned HTTP 500)")


def test_arr_queue_refresh(fake_http):
    seen = fake_http(lambda req: httpx.Response(201, json={}))
    assert asyncio.run(stack.arr_queue_refresh("radarr")).startswith("Re-checking downloads")
    assert seen[0].url == "http://radarr.test/api/v3/command"
    assert seen[0].read() == b'{"name":"RefreshMonitoredDownloads"}'


def test_prowlarr_test_indexers_names_the_failures(fake_http):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v1/indexer/testall":
            return httpx.Response(200, json=[{"id": 1, "isValid": True}, {"id": 9, "isValid": False}])
        if req.url.path == "/api/v1/indexer":
            return httpx.Response(200, json=[{"id": 1, "name": "One"}, {"id": 9, "name": "Nine"}])
        return httpx.Response(404)
    seen = fake_http(handler)
    assert asyncio.run(stack.prowlarr_test_indexers()) == "1 of 2 indexers failed: Nine."
    assert all(r.headers["X-Api-Key"] == "pkey" for r in seen)


def test_prowlarr_test_indexers_without_a_key(fake_http, monkeypatch):
    monkeypatch.setattr(config, "PROWLARR_API_KEY", "")
    assert asyncio.run(stack.prowlarr_test_indexers()) == "No Prowlarr API key set — edit secrets.env."
