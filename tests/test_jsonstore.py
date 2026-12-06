"""app/jsonstore.py: the one atomic writer behind the deletion and rating logs, requests.json, the
watch loop's state and first-run setup."""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from app import jsonstore, watch


def test_write_json_replaces_the_file_with_indented_json(tmp_path):
    p = tmp_path / "sub" / "rows.json"                 # the folder is created
    jsonstore.write_json(p, [{"a": 1}])
    jsonstore.write_json(p, [{"a": 1}, {"b": "é"}])
    assert p.read_bytes() == json.dumps([{"a": 1}, {"b": "é"}], indent=2).encode("utf-8")
    assert jsonstore.load(p, None) == [{"a": 1}, {"b": "é"}]
    assert [x.name for x in p.parent.iterdir()] == ["rows.json"]


def test_load_falls_back_on_missing_or_broken_files(tmp_path):
    assert jsonstore.load(tmp_path / "nope.json", []) == []
    (tmp_path / "bad.json").write_text("{not json", encoding="utf-8")
    assert jsonstore.load(tmp_path / "bad.json", {"x": 1}) == {"x": 1}


def test_a_failed_write_leaves_the_old_file_and_no_partial_one(tmp_path, monkeypatch):
    p = tmp_path / "deletions.json"
    jsonstore.write_json(p, [{"id": "d_1"}])
    before = p.read_bytes()

    def broken(fd):
        raise OSError("disk full")
    monkeypatch.setattr(jsonstore.os, "fsync", broken)
    with pytest.raises(OSError):
        jsonstore.write_json(p, [{"id": "d_1"}, {"id": "d_2"}])
    assert p.read_bytes() == before                    # readers still see the whole old file
    assert [x.name for x in tmp_path.iterdir()] == ["deletions.json"]   # the temporary file is gone


def test_temporary_names_are_unique(tmp_path, monkeypatch):
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append(os.path.basename(src))
        real(src, dst)
    monkeypatch.setattr(jsonstore.os, "replace", spy)
    for i in range(3):
        jsonstore.write_atomic(tmp_path / "f", str(i).encode())
    assert len(set(seen)) == 3 and all(s.startswith(".f.") and s.endswith(".tmp") for s in seen)
    assert (tmp_path / "f").read_bytes() == b"2"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_mode_is_kept_and_new_files_get_new_mode(tmp_path):
    p = tmp_path / "secrets.env"
    p.write_bytes(b"A=1\n")
    os.chmod(p, 0o640)
    jsonstore.write_atomic(p, b"A=2\n", new_mode=0o600)
    assert stat.S_IMODE(p.stat().st_mode) == 0o640       # an existing file keeps its mode
    fresh = tmp_path / "fresh.env"
    jsonstore.write_atomic(fresh, b"B=1\n", new_mode=0o600)
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600


def test_watch_state_round_trips_without_leftovers(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "STATE_PATH", tmp_path / "data" / "watch-state.json")
    watch.save_state({"items": {"sonarr:abc": {"swap_count": 1}}, "actions": []})
    assert watch.load_state()["items"] == {"sonarr:abc": {"swap_count": 1}}
    assert [x.name for x in (tmp_path / "data").iterdir()] == ["watch-state.json"]
