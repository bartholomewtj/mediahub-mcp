"""now_playing_ok in the status snapshot: an empty now_playing must not hide a failed sessions call.

Every HTTP call goes to an httpx.MockTransport; nothing reaches a real service.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app import config, services

PLEX = "http://plex.test:32400"
IDLE = {"MediaContainer": {"size": 0}}


def _snapshot(monkeypatch, sessions, *, root=None, token="ptoken"):
    monkeypatch.setattr(config, "PLEX_URL", PLEX)
    monkeypatch.setattr(config, "PLEX_TOKEN", token)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/status/sessions":
            return sessions(req)
        if root is not None:
            return root(req)
        return httpx.Response(200, json={"MediaContainer": {"version": "1.0"}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await services.plex_snapshot(client)

    return asyncio.run(run())


def _timeout(req):
    raise httpx.ReadTimeout("slow", request=req)


def test_idle_plex_is_ok_and_empty(monkeypatch):
    snap = _snapshot(monkeypatch, lambda r: httpx.Response(200, json=IDLE))
    assert snap["now_playing_ok"] is True
    assert snap["now_playing"] == []


def test_a_stream_is_ok_and_listed(monkeypatch):
    body = {"MediaContainer": {"Metadata": [{"title": "Film", "Player": {"state": "playing"}}]}}
    snap = _snapshot(monkeypatch, lambda r: httpx.Response(200, json=body))
    assert snap["now_playing_ok"] is True
    assert [p["title"] for p in snap["now_playing"]] == ["Film"]


@pytest.mark.parametrize("sessions", [
    _timeout,
    lambda r: httpx.Response(500),
    lambda r: httpx.Response(401),
    lambda r: httpx.Response(200, text="<html>busy</html>"),
    lambda r: httpx.Response(200, json={}),
    lambda r: httpx.Response(200, json={"MediaContainer": {"Metadata": ["odd"]}}),
], ids=["timeout", "http-500", "http-401", "not-json", "no-container", "odd-session"])
def test_unreadable_sessions_are_not_ok(monkeypatch, sessions):
    snap = _snapshot(monkeypatch, sessions)
    assert snap["now_playing_ok"] is False
    assert snap["now_playing"] == []
    assert snap["service"]["up"] is True


def test_plex_down_is_not_ok(monkeypatch):
    snap = _snapshot(monkeypatch, lambda r: httpx.Response(200, json=IDLE), root=_timeout)
    assert snap["now_playing_ok"] is False
    assert snap["service"]["up"] is False


def test_no_token_is_not_ok(monkeypatch):
    snap = _snapshot(monkeypatch, lambda r: httpx.Response(200, json=IDLE), token="")
    assert snap["now_playing_ok"] is False


@pytest.mark.parametrize("ok", [True, False])
def test_status_payload_carries_the_flag(monkeypatch, ok):
    def snapshot(result):
        async def fake(*args):
            return result
        return fake

    arr = {"service": {}, "problems": [], "queue": [], "disks": []}
    monkeypatch.setattr(services, "_arr_snapshot", snapshot(arr))
    monkeypatch.setattr(services, "prowlarr_snapshot", snapshot({"service": {}, "problems": []}))
    monkeypatch.setattr(services, "plex_snapshot",
                        snapshot({"service": {}, "now_playing": [], "now_playing_ok": ok}))
    monkeypatch.setattr(services, "qbit_snapshot",
                        snapshot({"service": None, "torrents": [], "transfer": {}}))
    monkeypatch.setattr(services, "bazarr_snapshot", snapshot({"service": None}))
    assert asyncio.run(services._gather_status())["now_playing_ok"] is ok
