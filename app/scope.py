"""Scope: how much of a title a request or a delete is about.

    Whole       a movie, or a show entirely
    Seasons     the named seasons of a show
    Episodes    some episodes of one season of a show

A Scope is parsed once from a tool's `seasons` / `episodes` arguments (`Scope.parse`), read back
from a requests.json or deletions.json row (`Scope.from_row`) or from a cleanup candidate id
(`Scope.from_target`), and then asked questions (`covers`, `describe`, `key`) instead of each
caller re-reading the raw lists. It is written back to rows under the same keys it was read from
(`to_row`), so nothing on disk changes shape.

This module is pure: no I/O, no imports from the rest of the app. Its errors are `ScopeError`
(a ValueError); tools.py turns them into the ToolError the agent reads.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any


class ScopeError(ValueError):
    """Arguments that do not make a scope. The text is written for the agent."""


def _join(numbers: Iterable[int], sep: str = ", ") -> str:
    return sep.join(map(str, numbers))


class Scope:
    """Base of Whole | Seasons | Episodes. Every scope answers `seasons` and `episodes`
    (empty tuples where they do not apply)."""

    seasons: tuple[int, ...]
    episodes: tuple[int, ...]

    # -- building ----------------------------------------------------------------

    @staticmethod
    def parse(seasons: Iterable[int] | None, episodes: Iterable[int] | None) -> Scope:
        """A scope from a tool's arguments. Episodes need exactly one season; season and
        episode numbers are de-duplicated and sorted. No seasons and no episodes is Whole."""
        if episodes:
            wanted = tuple(sorted({int(n) for n in episodes}))
            if wanted[0] < 1:
                raise ScopeError("episode numbers start at 1")
            distinct = {int(s) for s in seasons or []}
            if len(distinct) != 1:
                raise ScopeError("episodes need exactly one season, e.g. seasons=[7], episodes=[9, 10, 11]")
            return Episodes(distinct.pop(), wanted)
        if seasons:
            return Seasons(tuple(sorted({int(s) for s in seasons})))
        return WHOLE

    @staticmethod
    def from_row(row: Mapping[str, Any], *, recorded: bool = False) -> Scope:
        """The scope a stored request or delete row was made with (`seasons`, `episodes`), in
        the order it was stored.

        recorded=True: a row without `seasons` falls back to `season_numbers`, the legacy key
        that records which seasons the deleted files were in. That is what undo puts back after
        a whole-show delete; everything that describes the delete itself leaves it False."""
        seasons = list(row.get("seasons") or [])
        if not seasons and recorded:
            seasons = list(row.get("season_numbers") or [])
        episodes = list(row.get("episodes") or [])
        if not seasons:
            return WHOLE
        if episodes and len(seasons) == 1:
            return Episodes(int(seasons[0]), tuple(int(n) for n in episodes))
        return Seasons(tuple(int(s) for s in seasons))

    @staticmethod
    def from_target(target: Any) -> Scope:
        """A cleanup candidate's scope from its decoded id (app.ids.Target): `w:sonarr:<id>:<n,m>`
        is Seasons (in the id's order), anything else (`t:...`) is Whole."""
        if target.kind == "w":
            return Seasons(tuple(target.seasons))
        return WHOLE

    # -- reading -----------------------------------------------------------------

    def covers(self, season: int | None, episode: int | None = None) -> bool:
        """Is this season (or this episode of it) inside the scope? Asked about a season alone,
        Episodes answers for the one season it touches."""
        raise NotImplementedError

    def describe(self) -> str:
        """Short text for alerts: 'whole title', 'seasons 1, 2', 'season 7 episodes 9, 10'."""
        raise NotImplementedError

    def key(self, item_id: str) -> str:
        """What a delete_any confirmation code is bound to: the item and exactly this scope.
        Same strings as before Scope existed, so a code issued before a deploy still matches:
        '<item>|', '<item>|1,2', '<item>|7|e9,10'."""
        return f"{item_id}|{_join(self.seasons, ',')}" + (f"|e{_join(self.episodes, ',')}" if self.episodes else "")

    def to_row(self) -> dict[str, Any]:
        """The keys a requests.json / deletions.json row stores: `seasons` (None for Whole) and,
        for Episodes only, `episodes`."""
        out: dict[str, Any] = {"seasons": list(self.seasons) or None}
        if self.episodes:
            out["episodes"] = list(self.episodes)
        return out


@dataclass(frozen=True)
class Whole(Scope):
    """A movie, or a show entirely."""

    @property
    def seasons(self) -> tuple[int, ...]:  # type: ignore[override]
        return ()

    @property
    def episodes(self) -> tuple[int, ...]:  # type: ignore[override]
        return ()

    def covers(self, season: int | None, episode: int | None = None) -> bool:
        return True

    def describe(self) -> str:
        return "whole title"


@dataclass(frozen=True)
class Seasons(Scope):
    """The named seasons of a show."""

    seasons: tuple[int, ...]

    @property
    def episodes(self) -> tuple[int, ...]:  # type: ignore[override]
        return ()

    def covers(self, season: int | None, episode: int | None = None) -> bool:
        return season in self.seasons

    def describe(self) -> str:
        return f"seasons {_join(self.seasons)}"


@dataclass(frozen=True)
class Episodes(Scope):
    """Some episodes of one season of a show."""

    season: int
    episodes: tuple[int, ...]

    @property
    def seasons(self) -> tuple[int, ...]:  # type: ignore[override]
        return (self.season,)

    def covers(self, season: int | None, episode: int | None = None) -> bool:
        return season == self.season and (episode is None or episode in self.episodes)

    def describe(self) -> str:
        return f"season {self.season} episodes {_join(self.episodes)}"


WHOLE = Whole()
