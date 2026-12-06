"""The release judge (app/jev.py): what it asks, what its answers may and may not change, and that every
failure leaves today's rules in charge. TypeSafe's API is a local transport behind the real SDK; nothing
here reaches the network (tests/conftest.py also blanks the key)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx2
import pytest
from typesafe_sdk import AsyncTypeSafeClient, RetryPolicy

from app import config, health, ids, jev, releases, tools, watch
from fake_stack import GB, ep_id

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)
KEY = "ts-key-that-must-not-leak"


def run(coro):
    return asyncio.run(coro)


class Api:
    """Answers each question with `say(release_name, question)`, default `default` (yes to everything)."""

    def __init__(self):
        self.requests: list[dict] = []
        self.answers: dict[str, dict[str, float]] = {}
        self.default = 0.97
        self.status = 200
        self.delay = 0.0

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers["authorization"] == f"Bearer {KEY}"
        body = json.loads(request.content)
        self.requests.append(body)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.status != 200:
            return httpx2.Response(self.status, json={"error": {"message": f"no: {body['state']['release_name']}"}})
        said = self.answers.get(body["state"]["release_name"], {})
        return httpx2.Response(200, json={"model": body["model"], "usage": {"input_tokens": 1, "output_tokens": 0},
                                          "answers": {q: {"type": "noul", "noul": said.get(q, self.default)}
                                                      for q in body["questions"]}})

    @property
    def names(self):
        return sorted(r["state"]["release_name"] for r in self.requests)


@pytest.fixture
def api(monkeypatch):
    a = Api()
    monkeypatch.setattr(config, "TYPESAFE_API_KEY", KEY)
    monkeypatch.setattr(jev, "_client", lambda: AsyncTypeSafeClient(
        api_key=config.TYPESAFE_API_KEY, model=jev.MODEL, retry=RetryPolicy(max_retries=0),
        transport=httpx2.MockTransport(a.handle)))
    tools._RELEASES.clear()
    return a


def titles(out):
    return [r["untrusted"]["release_title"] for r in out["releases"]]


def _episode(f, **releases_):
    """Copper Valley S02E03 is missing; releases_: name with _ for dots -> seeders."""
    f.seed_show(5, "Copper Valley", tmdb_id=500, year=2020, seasons={2: 8})
    for name, seeders in releases_.items():
        f.seed_release("sonarr", name.replace("_", "."), episode_id=ep_id(5, 2, 3), seeders=seeders)
    return f"e:sonarr:{ep_id(5, 2, 3)}"


# ------------------------------------------------------------------ what is sent

def test_only_the_name_and_what_is_wanted_are_sent(fake_stack, api):
    run(tools.releases(_episode(fake_stack, Copper_Valley_S02E03_1080p=20)))
    (body,) = api.requests
    assert body["model"] == jev.MODEL == "jev-1.14.0"      # pinned: the thresholds belong to it
    assert body["state"] == {"release_name": "Copper.Valley.S02E03.1080p", "wanted": {
        "title": "Copper Valley", "year": 2020, "season": 2, "episode": 3, "language": "English"}}
    assert set(body) == {"model", "state", "questions"} and set(body["questions"]) == {"title", "episode", "language"}
    assert "Copper" not in json.dumps(body["questions"])    # the stranger's text is data, never part of a question


def test_movies_and_seasons(fake_stack, api):
    f = fake_stack
    f.seed_movie(7, "Night Train", tmdb_id=700, size=None, year=2019)
    f.seed_release("radarr", "Night.Train.2019.1080p", movie_id=7)
    run(tools.releases("m:radarr:7"))
    assert api.requests[0]["state"]["wanted"] == {"title": "Night Train", "year": 2019, "language": "English"}
    assert set(api.requests[0]["questions"]) == {"title", "language"}
    f.seed_show(5, "Copper Valley", tmdb_id=500, seasons={2: 8})
    f.seed_release("sonarr", "Copper.Valley.S02.1080p", series_id=5, season=2, size=8 * GB, full_season=True)
    run(tools.releases("s:sonarr:5:2"))
    assert api.requests[1]["state"]["wanted"]["season"] == 2 and "episode" not in api.requests[1]["state"]["wanted"]
    assert "from season" in api.requests[1]["questions"]["episode"]["instructions"]["question"]


def test_a_title_not_made_in_english_wants_its_own_language_or_english(fake_stack):
    ctx = releases._wanted({"title": "Ember Coast", "originalLanguage": {"name": "Italian"}}, 1, 2)
    assert ctx.language == "Italian or English"
    assert releases._wanted({"title": "X", "originalLanguage": {"name": "English"}}).language == "English"
    assert releases._wanted({}, 1) is None and releases._wanted(None) is None


def test_only_releases_whose_fate_can_change_are_asked_about(fake_stack, api):
    target = _episode(fake_stack, Copper_Valley_S02E03_Good=20, Copper_Valley_S02E03_FRENCH=30,
                      Copper_Valley_S02E03_CAM=90, Copper_Valley_S02E03_Few=1, Copper_Valley_S02E03_exe=50)
    fake_stack.seed_release("sonarr", "Copper.Valley.S02E03.Refused", episode_id=ep_id(5, 2, 3),
                            rejections=["Unknown Series"])
    run(tools.releases(target))
    assert api.names == ["Copper.Valley.S02E03.FRENCH", "Copper.Valley.S02E03.Good"]


def test_at_most_thirty_per_search_best_first(fake_stack, api):
    target = _episode(fake_stack, **{f"Copper_Valley_S02E03_v{n}": 10 + n for n in range(40)})
    found = run(releases.find_releases(target))
    assert len(api.requests) == jev.MAX_ASKED and "Copper.Valley.S02E03.v39" in api.names
    assert len(found.ranked) == 40                           # the ones not asked about keep today's answer


@pytest.mark.parametrize("name, asked", [
    ("Show.S02E03.1080p", True), ("Show_S02_1080p", True), ("Show 2x03 HDTV", True), ("Show Season 2", True),
    ("[Grp] Show - 145 [720p]", False), ("Show 2011 04 18 Guest HDTV", False), ("show.203.hdtv", False),
    ("Show (1280x720 Hi10P)", False), ("Class 1984 1080p", False)])
def test_the_episode_is_compared_only_with_a_season_in_the_name(name, asked):
    assert ("episode" in jev.questions(name, jev.Wanted("Show", season=2, episode=3))) is asked


def test_alternative_titles_stand_in_for_the_main_one():
    known = ("La Casa de Papel", "Haus des Geldes")
    assert jev.title_for("La.Casa.De.Papel.S02.1080p", "Money Heist", known) == "La Casa de Papel"
    assert jev.title_for("Money.Heist.S02.1080p", "Money Heist", known) == "Money Heist"
    assert jev.title_for("Something.Else.S02", "Money Heist", known) == "Money Heist"
    assert jev.title_for("Amelie.2001", "Amélie", ()) == "Amélie"
    ctx = releases.Context("sonarr", {}, owner={"title": "Money Heist", "alternateTitles": [{"title": t} for t in known]},
                           wanted=jev.Wanted("Money Heist", season=2, episode=1))
    assert releases._wanted_for(ctx, {"title": "Haus.des.Geldes.S02E01"}).title == "Haus des Geldes"


def test_scene_numbering_that_sonarr_mapped_is_not_compared():
    ctx = releases.Context("sonarr", {}, owner={"title": "Show"}, wanted=jev.Wanted("Show", season=7, episode=6))
    same = {"title": "Show.S07E06", "seasonNumber": 7, "episodeNumbers": [6], "mappedSeasonNumber": 7, "mappedEpisodeNumbers": [6]}
    moved = {**same, "title": "Show.S08E06", "seasonNumber": 8}
    assert "episode" in jev.questions(same["title"], releases._wanted_for(ctx, same))
    assert "episode" not in jev.questions(moved["title"], releases._wanted_for(ctx, moved))


# ------------------------------------------------------------------ what the answers change

def test_a_sure_no_refuses_and_says_why(fake_stack, api):
    target = _episode(fake_stack, Copper_Valley_Origins_S02E03=90, Copper_Valley_S02E04=80, Copper_Valley_S02E03_VOICE=70,
                      Copper_Valley_S02E03_Good=20)
    api.answers = {"Copper.Valley.Origins.S02E03": {"title": 0.03}, "Copper.Valley.S02E04": {"episode": 0.02},
                   "Copper.Valley.S02E03.VOICE": {"language": 0.1}}
    out = run(tools.releases(target))
    assert titles(out) == ["Copper.Valley.S02E03.Good"]
    assert out["releases"][0]["jev"] == {"title": "yes", "episode": "yes", "language": "yes"}
    assert [r["why"] for r in out["rejected"]] == [["title: another title (Jev)"],
                                                   ["episode: another episode or season (Jev)"],
                                                   ["language: wrong language (Jev)"]]
    assert out["rejected_by"] == {"title": 1, "episode": 1, "language": 1}


def test_not_sure_changes_nothing(fake_stack, api):
    target = _episode(fake_stack, Copper_Valley_S02E03_A=20, Copper_Valley_S02E03_FRENCH=90)
    api.default = 0.5
    out = run(tools.releases(target))
    assert titles(out) == ["Copper.Valley.S02E03.A"] and out["releases"][0]["jev"] == {}
    assert out["rejected"][0]["why"] == ["language: foreign language"]


def test_a_sure_yes_lifts_only_the_language_tag_rule(fake_stack, api):
    f = fake_stack
    target = _episode(f, Copper_Valley_S02E03_MULTi_VO=90)
    assert titles(run(tools.releases(target))) == ["Copper.Valley.S02E03.MULTi.VO"]
    base = {"protocol": "torrent", "title": "Show.FRENCH.1080p"}

    def why(**kw):
        return health.reject_reason({**base, **kw}, runtime_minutes=50, language_sure=True)

    assert why() is None
    assert why(languages=[{"name": "French"}]) == "foreign language"        # Sonarr/Radarr read the languages
    assert why(title="Show.FRENCH.HC.1080p") == "hardcoded subtitles"
    assert why(title="Show.FRENCH.CAM") == "cam/telesync/screener"
    assert why(title="Show.FRENCH.rar") == "archive or executable"
    assert why(size=90 * GB) == "size implausible for runtime"
    assert why(protocol="usenet") == "not a torrent"


def test_yes_never_beats_the_other_rules():
    rows = [{"protocol": "torrent", "title": t, "seeders": s, "quality": {"quality": {"resolution": res}}, **extra}
            for t, s, res, extra in [("Few", 1, 1080, {}), ("Low", 50, 480, {}), ("Same", 50, 1080, {}),
                                     ("Refused", 50, 1080, {"rejected": True, "rejections": ["Unknown Series"]})]]
    sure = {id(r): {"title": True, "episode": True, "language": True} for r in rows}
    ranked, rejected = health.judge_releases(rows, history_counts={}, current_resolution=1080, current_seeders=0,
                                             current_dead=False, current_title="same", opinions=sure)
    assert ranked == [] and [r["why"][0][0] for r in rejected] == ["seeders", "quality", "same_title", "arr"]


def test_a_sure_no_also_holds_for_titles_not_made_in_english():
    assert health.reject_reason({"protocol": "torrent", "title": "Ember.Coast.S01E01.GERMAN"}, runtime_minutes=None,
                                allow_foreign=True, language_sure=False) == "wrong language (Jev)"


def test_search_uses_it_too(fake_stack, api):
    f = fake_stack
    f.seed_movie(7, "Night Train", tmdb_id=700, size=None)
    f.seed_prowlarr("Night.Train.2.2024.1080p", category=2000, seeders=90)
    f.seed_prowlarr("Night.Train.2020.1080p", category=2000, seeders=20)
    api.answers = {"Night.Train.2.2024.1080p": {"title": 0.02}}
    assert titles(run(tools.search("m:radarr:7", "night train"))) == ["Night.Train.2020.1080p"]


def test_the_watch_loops_swap_uses_it(fake_stack, api, monkeypatch, tmp_path):
    f = fake_stack
    monkeypatch.setattr(config, "REQUESTS_PATH", tmp_path / "requests.json")
    old = NOW - timedelta(hours=5)
    f.seed_show(5, "Copper Valley", tmdb_id=500, seasons={2: 8})
    f.seed_download("dead", series_id=5, season=2, episodes=[3], imported=False, queued=True, title="Copper.Valley.S02E03.OLD",
                    resolution=1080, torrent={"state": "stalledDL", "num_seeds": 0, "added_on": int(old.timestamp())})
    f.seed_release("sonarr", "Copper.Valley.Origins.S02E03", episode_id=ep_id(5, 2, 3), seeders=90)
    f.seed_release("sonarr", "Copper.Valley.S02E03.Good", episode_id=ep_id(5, 2, 3), seeders=9)
    api.answers = {"Copper.Valley.Origins.S02E03": {"title": 0.03}}
    state = {"items": {"sonarr:dead": {"first_seen": old.isoformat(), "last_bytes": 0, "swap_count": 0,
                                       "last_progress_at": old.isoformat(), "recheck_tried": False}}, "actions": []}
    run(watch._run_pass(state, NOW))
    assert f.grabbed == [("sonarr", "Copper.Valley.S02E03.Good")]


# ------------------------------------------------------------------ failures: today's rules

def _today(fake_stack):
    target = _episode(fake_stack, Copper_Valley_Origins_S02E03=90, Copper_Valley_S02E03_FRENCH=80)
    return run(tools.releases(target))


def _is_today(out):
    return (titles(out) == ["Copper.Valley.Origins.S02E03"] and "jev" not in out["releases"][0]
            and out["rejected_by"] == {"language": 1})


def test_no_key_asks_nothing(fake_stack, api, monkeypatch):
    monkeypatch.setattr(config, "TYPESAFE_API_KEY", "")
    assert _is_today(_today(fake_stack)) and api.requests == [] and not jev.PATH.exists()


@pytest.mark.parametrize("status", [401, 422, 429, 500])
def test_an_api_error_leaves_todays_rules(fake_stack, api, status, caplog):
    api.status = status
    with caplog.at_level(logging.DEBUG):
        assert _is_today(_today(fake_stack))
    assert not jev.PATH.exists()                             # a failure is not an answer: the next search asks again
    assert "Jev did not answer for 2 of 2" in caplog.text
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("mediahub"))
    assert KEY not in caplog.text and "Copper.Valley" not in ours


def test_a_slow_api_is_cut_off(fake_stack, api, monkeypatch):
    monkeypatch.setattr(jev, "BUDGET_S", 0.05)
    api.delay = 5
    assert _is_today(_today(fake_stack))


def test_nonsense_and_a_missing_sdk_leave_todays_rules(fake_stack, api, monkeypatch):
    api.default = 7.0
    assert _is_today(_today(fake_stack))

    def no_sdk():
        raise ImportError("typesafe_sdk")

    monkeypatch.setattr(jev, "_client", no_sdk)
    assert run(jev.judge([("A.S01E01", jev.Wanted("A", season=1, episode=1))])) == {}


def test_one_failure_does_not_spoil_the_others(api):
    real = jev.ask_one

    async def flaky(client, name, wanted):
        if name == "B":
            raise RuntimeError("boom")
        return await real(client, name, wanted)

    jev_ask, jev.ask_one = jev.ask_one, flaky
    try:
        got = run(jev.judge([(n, jev.Wanted("A")) for n in "ABC"]))
    finally:
        jev.ask_one = jev_ask
    assert set(got) == {0, 2}


# ------------------------------------------------------------------ the record, which is also the cache

def test_answers_are_kept_beside_todays_rule_and_not_asked_twice(fake_stack, api):
    target = _episode(fake_stack, Copper_Valley_Origins_S02E03=90, Copper_Valley_S02E03_FRENCH_VO=80)
    api.answers = {"Copper.Valley.Origins.S02E03": {"title": 0.03}}
    first = run(tools.releases(target))
    assert len(api.requests) == 2
    rows = {r["release"]: r for r in json.loads(jev.PATH.read_text(encoding="utf-8")).values()}
    wrong, lifted = rows["Copper.Valley.Origins.S02E03"], rows["Copper.Valley.S02E03.FRENCH.VO"]
    assert (wrong["old_rule"], wrong["with_jev"]) == ("pass", "title")
    assert wrong["p"] == {"title": 0.03, "episode": 0.97, "language": 0.97}
    assert wrong["sure"] == {"title": False, "episode": True, "language": True}
    assert (lifted["old_rule"], lifted["with_jev"]) == ("language", "pass")
    assert KEY not in jev.PATH.read_text(encoding="utf-8")
    api.answers, api.default = {}, 0.5                       # a second request would now say something else
    again = run(tools.releases(target))
    assert len(api.requests) == 2 and titles(again) == titles(first) == ["Copper.Valley.S02E03.FRENCH.VO"]


def test_the_same_name_for_another_target_is_asked_again(api):
    for wanted in (jev.Wanted("A", season=1, episode=1), jev.Wanted("A", season=1, episode=2)):
        got = run(jev.judge([("A.S01E01", wanted)]))
        run(jev.record([{"name": "A.S01E01", "wanted": wanted, "p": got[0], "old": "pass", "new": "pass"}]))
    assert len(api.requests) == 2


def test_the_record_is_capped_and_survives_a_broken_file(api, monkeypatch):
    monkeypatch.setattr(jev, "KEEP", 3)
    jev.PATH.write_text("[not a dict]", encoding="utf-8")
    w = jev.Wanted("A")
    for n in range(5):
        run(jev.record([{"name": f"A.{n}", "wanted": w, "p": {"title": 0.9, "language": 0.9}, "old": "pass", "new": "pass"}]))
    assert [r["release"] for r in json.loads(jev.PATH.read_text(encoding="utf-8")).values()] == ["A.2", "A.3", "A.4"]


def test_thresholds():
    assert jev.opinion({"title": 0.15, "episode": 0.16, "language": 0.85}) == {"title": False, "language": True}
    assert jev.opinion({"title": 0.5, "episode": 0.5, "language": 0.5}) == {}


def test_targets_know_what_is_wanted(fake_stack):
    f = fake_stack
    f.seed_show(5, "Copper Valley", tmdb_id=500, year=2020, seasons={2: 8})
    f.seed_download("one", series_id=5, season=2, episodes=[3], imported=False, queued=True)
    f.seed_download("pack", series_id=5, season=2, episodes=[1, 2, 3], imported=False, queued=True)
    one = run(releases.context(ids.decode("q:sonarr:one"))).wanted
    pack = run(releases.context(ids.decode("q:sonarr:pack"))).wanted
    assert (one.title, one.season, one.episode) == ("Copper Valley", 2, 3)
    assert (pack.season, pack.episode) == (2, None)
