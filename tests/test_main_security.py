"""Universal Host/Origin DNS-rebinding guard and remote-host Bearer auth in app/main.py."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import config, main, services, stack, watch


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(config, "WATCH_ENABLED", False)
    monkeypatch.setattr(config, "MCP_TOKEN", "s3cr3t-token")
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", [])
    monkeypatch.setattr(services, "gather_status", AsyncMock(return_value={
        "services": [], "problems": [], "queue": [], "now_playing": [], "now_playing_ok": True, "disks": [],
    }))
    monkeypatch.setattr(watch, "snapshot", AsyncMock(return_value={"enabled": False, "actions": [], "problems": []}))
    monkeypatch.setattr(stack, "disk_free_gb", AsyncMock(return_value=120.0))
    monkeypatch.setattr(main.downloads, "view", AsyncMock(return_value=main.downloads.View(
        downloads=[], problems=[], queue_errors=[], torrents_readable=True,
    )))
    # Omit `with` so MCP's single-use StreamableHTTPSessionManager.run() stays fresh for other tests.
    return TestClient(main.app, base_url="http://127.0.0.1:8000")


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "127.0.0.1", "localhost", "[::1]:8000"])
def test_loopback_dashboard_and_config_work_without_token(client, host):
    r_index = client.get("/", headers={"Host": host})
    assert r_index.status_code == 200
    assert "MediaHub" in r_index.text
    assert "setup-card" in r_index.text and "cloud-banner" in r_index.text

    r_cfg = client.get("/api/config", headers={"Host": host})
    assert r_cfg.status_code == 200
    assert "links" in r_cfg.json()


@pytest.mark.parametrize("path", ["/", "/api/config", "/api/status", "/mcp"])
@pytest.mark.parametrize("bad_host", ["evil.example.org", "evil.example.org:8000", "127.0.0.1:8000.evil.org", "localhost.evil.org:8000"])
def test_unknown_host_returns_421_on_every_route(client, path, bad_host):
    method = client.post if path == "/mcp" else client.get
    r = method(path, headers={"Host": bad_host})
    assert r.status_code == 421


@pytest.mark.parametrize("path", ["/", "/api/config", "/api/status"])
def test_bad_origin_returns_403_even_on_localhost(client, path):
    r = client.get(path, headers={"Host": "127.0.0.1:8000", "Origin": "https://evil.example.org"})
    assert r.status_code == 403


def test_loopback_origin_allowed_on_localhost(client):
    r = client.get("/api/status", headers={"Host": "127.0.0.1:8000", "Origin": "http://127.0.0.1:8000"})
    assert r.status_code == 200


def test_allowed_remote_host_requires_bearer_token_on_root_and_api(client, monkeypatch):
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", ["hub.example.net"])
    for path in ("/", "/api/status", "/api/config"):
        # Missing token -> 401
        r_no_auth = client.get(path, headers={"Host": "hub.example.net"})
        assert r_no_auth.status_code == 401, path
        # Wrong token -> 401
        r_bad_auth = client.get(path, headers={"Host": "hub.example.net", "Authorization": "Bearer wrong"})
        assert r_bad_auth.status_code == 401, path
        # Valid token + valid Origin -> 200
        r_ok = client.get(
            path,
            headers={
                "Host": "hub.example.net",
                "Origin": "https://hub.example.net",
                "Authorization": "Bearer s3cr3t-token",
            },
        )
        assert r_ok.status_code == 200, path
        # Valid token + bad Origin -> 403
        r_bad_origin = client.get(
            path,
            headers={
                "Host": "hub.example.net",
                "Origin": "https://evil.example.org",
                "Authorization": "Bearer s3cr3t-token",
            },
        )
        assert r_bad_origin.status_code == 403, path


def test_allowed_remote_host_returns_503_when_token_unset(client, monkeypatch):
    monkeypatch.setattr(config, "MCP_ALLOWED_HOSTS", ["hub.example.net"])
    monkeypatch.setattr(config, "MCP_TOKEN", "")
    r = client.get("/api/status", headers={"Host": "hub.example.net"})
    assert r.status_code == 503


def test_mcp_still_requires_bearer_on_localhost(client, monkeypatch):
    r = client.post("/mcp", headers={"Host": "127.0.0.1:8000"})
    assert r.status_code == 401

    monkeypatch.setattr(config, "MCP_TOKEN", "")
    r503 = client.post("/mcp", headers={"Host": "127.0.0.1:8000"})
    assert r503.status_code == 503
