"""Atomic writes for the small files MediaHub keeps: one implementation for every writer.

    write_atomic(path, data)   bytes, written next to the target and renamed over it
    write_json(path, obj)      the same for JSON (two-space indent, as every data file has always had)
    load(path, default)        parsed JSON, or default when the file is missing or unreadable

A reader never sees half a file: the data goes to a temporary file with a unique name in the same
folder, is fsync'd, gets the old file's mode, and then replaces the target in one rename. If anything
fails before the rename, the temporary file is removed and the target is untouched.

Used by the deletion and rating logs (app/deletions.py, app/tools.py), app/requests_store.py (under
its own asyncio lock), the watch loop's state (app/watch.py) and first-run setup (app/setup.py, which
gives new files mode 0600 because they hold secrets).
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import Any


def write_atomic(path: Path, data: bytes, *, new_mode: int | None = None) -> None:
    """Write `data` to `path` atomically. An existing file keeps its mode; a new one gets `new_mode`
    (None: whatever the process creates files with)."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        mode = path.stat().st_mode & 0o777 if path.exists() else new_mode
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass  # some bind mounts (Docker Desktop) ignore modes
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def write_json(path: Path, obj: Any) -> None:
    """`obj` as indented JSON, written atomically; the folder is created when missing."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(path, json.dumps(obj, indent=2).encode("utf-8"))


def load(path: Path, default: Any) -> Any:
    """The JSON in `path`, or `default` when it is missing, unreadable or not JSON."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default
