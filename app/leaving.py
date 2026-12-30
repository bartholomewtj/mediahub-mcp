"""The "leaving soon" collection in Plex: the whole titles that cleanup_candidates suggests, where the
household can see them before the owner deletes anything.

LEAVING_SOON names the collection (blank: off). Once a day the watch loop makes it match the candidates, one
collection per library. It only shows them: nothing is ever deleted because a title is in it.

Taking a title out of the collection by hand means "keep it": it stops being a candidate (`kept`, read by
tools.cleanup_scan) until someone puts it back. Watched seasons of a show still in progress are not shown,
since a collection of shows can't say which seasons.

MediaHub changes only collections it made, which it remembers by their Plex key in data/leaving-soon.json. If a
library already has another collection of that name, it is left alone and nothing is shown for that library.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import config, jsonstore, stack

log = logging.getLogger("mediahub.leaving")

STATE_PATH = config.ROOT / "data" / "leaving-soon.json"
SUMMARY = ("Watched, and may be deleted when space is needed. Nothing goes without being asked about first. "
           "To keep a title, take it out of this collection.")
_ITEM_TYPE = {"movie": 1, "show": 2}

_lock = asyncio.Lock()


def _load() -> dict[str, Any]:
    state = jsonstore.load(STATE_PATH, {})
    state = state if isinstance(state, dict) else {}
    # sections: library key -> {collection, type, placed (the item keys MediaHub put in)}
    return {"name": state.get("name") or "", "sections": state.get("sections") or {},
            "kept": state.get("kept") or [], "clash": state.get("clash") or []}


def active() -> bool:
    """True when there is something to do: it is on, or it was and its collections are still there."""
    return bool(config.LEAVING_SOON or _load()["sections"])


def clashes() -> list[str]:
    """Libraries that already have a collection of this name which MediaHub did not make."""
    return _load()["clash"] if config.LEAVING_SOON else []


async def _read_changes(state: dict[str, Any]) -> None:
    """Notice what was taken out or put back by hand since MediaHub last looked."""
    kept = set(state["kept"])
    for section, row in list(state["sections"].items()):
        items = await stack.plex_collection_items(row["collection"])
        current = set(items or ())
        removed = set(row["placed"]) - current
        if removed:            # a title that left the library was not kept, it is gone
            library = {str(i["ratingKey"]) for i in await stack.plex_library(section, _ITEM_TYPE[row["type"]])}
            kept |= removed & library
        kept -= current
        row["placed"] = sorted(set(row["placed"]) & current)
        if items is None:
            del state["sections"][section]
    state["kept"] = sorted(kept)


async def kept() -> set[str]:
    """The Plex keys of the titles someone took out of the collection. Raises when Plex can't say, so that
    nothing is suggested for deletion on a guess."""
    if not config.LEAVING_SOON:
        return set()
    async with _lock:
        state = _load()
        before = repr(state)
        await _read_changes(state)
        if repr(state) != before:
            jsonstore.write_json(STATE_PATH, state)
        return set(state["kept"])


async def _remove_all(state: dict[str, Any]) -> None:
    for section, row in list(state["sections"].items()):
        if await stack.plex_collection_items(row["collection"]) is not None:
            await stack.plex_collection_delete(row["collection"])
        del state["sections"][section]
        jsonstore.write_json(STATE_PATH, state)


async def sync() -> dict[str, int]:
    """Make the collections match the candidates. Returns how many titles were added and taken out."""
    from . import tools   # tools reads kept()
    counts = {"added": 0, "removed": 0}
    name = config.LEAVING_SOON
    if not name:
        async with _lock:
            await _remove_all(_load())
        return counts
    candidates = (await tools.cleanup_scan())[0]     # reads the changes made by hand first, through kept()
    want: dict[str, list[str]] = {}
    for c in candidates:
        if c["scope"] == "delete_title":
            want.setdefault(c["plex"]["section"], []).append(c["plex"]["key"])
    async with _lock:
        state = _load()
        if state["name"] != name:
            await _remove_all(state)
            state["name"] = name
        state["clash"] = []
        for sec in await stack.plex_sections():
            if sec.get("type") in _ITEM_TYPE:
                await _sync_section(state, sec, want.get(str(sec["key"]), []), counts)
                jsonstore.write_json(STATE_PATH, state)
    return counts


async def _sync_section(state: dict[str, Any], sec: dict[str, Any], want: list[str], counts: dict[str, int]) -> None:
    section, name = str(sec["key"]), state["name"]
    row = state["sections"].get(section)
    if row is None:
        if not want:
            return
        if any(str(c.get("title") or "").casefold() == name.casefold() for c in await stack.plex_collections(section)):
            log.warning("library %s already has a collection with the LEAVING_SOON name, not made by MediaHub", section)
            state["clash"].append(str(sec.get("title") or section))
            return
        key = await stack.plex_collection_create(section, _ITEM_TYPE[sec["type"]], name, SUMMARY, want)
        state["sections"][section] = {"collection": key, "type": sec["type"], "placed": sorted(want)}
        counts["added"] += len(want)
        return
    current = set(await stack.plex_collection_items(row["collection"]) or ())
    add = [k for k in want if k not in current]
    drop = [k for k in row["placed"] if k in current and k not in want]
    counts["added"] += len(add)
    counts["removed"] += len(drop)
    if not add and current == set(drop):
        await stack.plex_collection_delete(row["collection"])
        del state["sections"][section]
        return
    if add:
        await stack.plex_collection_add(row["collection"], add)
    for key in drop:
        await stack.plex_collection_remove(row["collection"], key)
    row["placed"] = sorted((set(row["placed"]) - set(drop)) | set(add))
