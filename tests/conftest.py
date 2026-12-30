"""Tests never depend on the machine's alert settings or TypeSafe key (env vars or
~/.mediahub/secrets.env), nor on a downloads view cached by an earlier test."""

from __future__ import annotations

import pytest

from app import config, downloads, stack


@pytest.fixture(autouse=True)
def no_alert_channel(monkeypatch):
    for name in ("NOTIFIER", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "WEBHOOK_URL", "WEBHOOK_KEY"):
        monkeypatch.setattr(config, name, "")


@pytest.fixture(autouse=True)
def alert_record_in_tmp(monkeypatch, tmp_path):
    """The last-delivery record (app/notify.py) goes to a per-test folder, never the repo's data/."""
    from app import notify
    monkeypatch.setattr(notify, "LAST_PATH", tmp_path / "notify-last.json")


@pytest.fixture(autouse=True)
def no_jev(monkeypatch, tmp_path):
    """No test reaches TypeSafe, even where TYPESAFE_API_KEY is set, nor writes the repo's data/."""
    from app import jev
    monkeypatch.setattr(config, "TYPESAFE_API_KEY", "")
    monkeypatch.setattr(jev, "PATH", tmp_path / "jev-decisions.json")


@pytest.fixture(autouse=True)
def plex_audit_off_in_tmp(monkeypatch, tmp_path):
    """The weekly Plex audit (app/ghosts.py) stays off in tests unless one turns it on, and its state
    file goes to a per-test folder, never the repo's data/."""
    from app import ghosts
    monkeypatch.setattr(config, "PLEX_AUDIT", "off")
    monkeypatch.setattr(ghosts, "STATE_PATH", tmp_path / "plex-audit.json")
    monkeypatch.setattr(ghosts, "POLL_SECONDS", 0.0)
    monkeypatch.setattr(ghosts, "SCAN_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(ghosts, "WAIT_SECONDS", 0.5)


@pytest.fixture(autouse=True)
def no_trackers_no_collection(monkeypatch, tmp_path):
    """No test asks a real tracker, and the leaving-soon collection is off unless a test turns it on."""
    from app import leaving
    monkeypatch.setattr(config, "TRACKER_CHECK", False)
    monkeypatch.setattr(config, "LEAVING_SOON", "")
    monkeypatch.setattr(leaving, "STATE_PATH", tmp_path / "leaving-soon.json")


@pytest.fixture(autouse=True)
def no_cached_downloads(monkeypatch):
    """Every test starts without the downloads view's cached join (app/downloads.py)."""
    monkeypatch.setattr(downloads, "_cache", None)


@pytest.fixture
def fake_stack():
    """An in-memory stack (tests/fake_stack.py) in place of the HTTP adapter for one test."""
    from fake_stack import FakeStack
    with stack.using(FakeStack()) as fake:
        yield fake
