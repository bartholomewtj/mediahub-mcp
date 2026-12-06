"""Scope (app/scope.py): parse rules, row round trip, covers, describe and the code-gate key."""

from __future__ import annotations

import pytest

from app import ids
from app.scope import WHOLE, Episodes, Scope, ScopeError, Seasons, Whole


# --- parse ---------------------------------------------------------------------

def test_no_seasons_and_no_episodes_is_whole():
    assert Scope.parse(None, None) == WHOLE
    assert Scope.parse([], []) == WHOLE
    assert isinstance(Scope.parse(None, []), Whole)


def test_seasons_are_deduplicated_and_sorted():
    assert Scope.parse([3, 1, 3], None) == Seasons((1, 3))


def test_episodes_need_exactly_one_season():
    assert Scope.parse([7], [11, 9, 10, 9]) == Episodes(7, (9, 10, 11))
    assert Scope.parse([7, 7], [9]) == Episodes(7, (9,))           # the same season twice is one
    for seasons in (None, [], [6, 7]):
        with pytest.raises(ScopeError) as exc:
            Scope.parse(seasons, [9])
        assert str(exc.value) == "episodes need exactly one season, e.g. seasons=[7], episodes=[9, 10, 11]"


def test_episode_numbers_start_at_one():
    with pytest.raises(ScopeError) as exc:
        Scope.parse([7], [0, 1])
    assert str(exc.value) == "episode numbers start at 1"


def test_tools_turn_scope_refusals_into_tool_errors():
    from app import tools
    with pytest.raises(tools.ToolError, match="episodes need exactly one season"):
        tools.parse_scope(None, [1])


# --- rows ----------------------------------------------------------------------

@pytest.mark.parametrize("scope, row", [
    (WHOLE, {"seasons": None}),
    (Seasons((1, 2)), {"seasons": [1, 2]}),
    (Episodes(7, (9, 10)), {"seasons": [7], "episodes": [9, 10]}),
])
def test_to_row_writes_the_existing_keys_and_reads_back(scope, row):
    assert scope.to_row() == row
    assert Scope.from_row(row) == scope


def test_from_row_reads_rows_as_written_before_scope_existed():
    # deletions.json rows from delete_any carried "episodes": null; request rows for a movie only "seasons": null.
    assert Scope.from_row({"seasons": None, "episodes": None}) == WHOLE
    assert Scope.from_row({"type": "movie", "seasons": None}) == WHOLE
    assert Scope.from_row({}) == WHOLE
    assert Scope.from_row({"seasons": [], "episodes": []}) == WHOLE
    assert Scope.from_row({"seasons": [2, 1]}) == Seasons((2, 1))   # stored order is kept
    assert Scope.from_row({"seasons": [7], "episodes": []}) == Seasons((7,))


def test_legacy_season_numbers_only_when_asked_for():
    """season_numbers records which seasons a delete's files were in: undo puts those back after
    a whole-show delete; describing the delete itself ignores it."""
    whole_show = {"seasons": None, "season_numbers": [1, 2]}
    assert Scope.from_row(whole_show) == WHOLE
    assert Scope.from_row(whole_show, recorded=True) == Seasons((1, 2))
    named = {"seasons": [2], "episodes": [5], "season_numbers": [2]}
    assert Scope.from_row(named, recorded=True) == Episodes(2, (5,))
    assert Scope.from_row({"season_numbers": []}, recorded=True) == WHOLE


def test_from_target_reads_candidate_ids():
    assert Scope.from_target(ids.decode("w:sonarr:5:1,2")) == Seasons((1, 2))
    assert Scope.from_target(ids.decode("t:sonarr:5")) == WHOLE
    assert Scope.from_target(ids.decode("t:radarr:9")) == WHOLE


# --- questions -----------------------------------------------------------------

def test_covers():
    assert WHOLE.covers(3) and WHOLE.covers(None) and WHOLE.covers(3, 4)
    s = Seasons((1, 2))
    assert s.covers(1) and s.covers(2, 5) and not s.covers(3) and not s.covers(None)
    e = Episodes(7, (9, 10))
    assert e.covers(7) and e.covers(7, 9) and not e.covers(7, 8) and not e.covers(6, 9) and not e.covers(None)


def test_seasons_and_episodes_of_every_kind():
    assert (WHOLE.seasons, WHOLE.episodes) == ((), ())
    assert (Seasons((1, 2)).seasons, Seasons((1, 2)).episodes) == ((1, 2), ())
    assert (Episodes(7, (9,)).seasons, Episodes(7, (9,)).episodes) == ((7,), (9,))


def test_describe_is_the_alert_wording():
    assert WHOLE.describe() == "whole title"
    assert Seasons((1, 2)).describe() == "seasons 1, 2"
    assert Episodes(7, (9, 10)).describe() == "season 7 episodes 9, 10"


@pytest.mark.parametrize("seasons, episodes, key", [
    (None, None, "t:sonarr:5|"),
    ([2, 1], None, "t:sonarr:5|1,2"),
    ([7], [10, 9], "t:sonarr:5|7|e9,10"),
])
def test_key_matches_the_code_gate_keys_issued_before_scope(seasons, episodes, key):
    """A code issued by the old _phone_key (item|seasons[|eEpisodes]) still matches after a deploy."""
    assert Scope.parse(seasons, episodes).key("t:sonarr:5") == key


def test_scopes_are_values():
    assert Seasons((1, 2)) == Seasons((1, 2)) and Seasons((1, 2)) != Seasons((2,))
    assert Whole() == WHOLE and hash(Episodes(7, (9,))) == hash(Episodes(7, (9,)))
    with pytest.raises(AttributeError):
        Seasons((1,)).seasons = (2,)  # type: ignore[misc]
