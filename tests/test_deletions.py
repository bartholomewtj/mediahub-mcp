"""app/deletions.py (plan, execute, undo, history, the code gate) and app/confirm.py (the confirm-form
decision, bounded caps, and the delete / delete_any / remove_blocklist entry points), against the
in-memory stack (tests/fake_stack.py). Tests check the state left behind: the fake's titles, files and
torrents, and data/deletions.json."""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from app import config, confirm, deletions, stack, tools
from app.scope import Scope
from fake_stack import GB, FakeStack, ep_id


def run(coro):
    return asyncio.run(coro)


REASON = "the owner said it is boring"


class Clock:
    """A settable clock for the code gate."""

    def __init__(self):
        self.now = datetime.now(timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now += timedelta(**kw)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clock = Clock()
        for p in (patch.object(config, "REQUESTS_PATH", self.dir / "requests.json"),
                  patch.object(config, "TASTE_PATH", self.dir / "taste.md"),
                  patch.object(deletions, "codes", deletions.CodeGate(clock=self.clock))):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def log(self, name="deletions.json"):
        return json.loads((self.dir / name).read_text(encoding="utf-8"))


def seed_copper_valley(fake):
    """Series 5: season 1 (one 10 GB file), season 2 (one 20 GB file), season 3 (no files, unmonitored)."""
    fake.seed_show(5, "Copper Valley", tmdb_id=910001, tvdb_id=1, seasons={1: 1, 2: 1, 3: 1},
                   season_monitored={3: False})
    fake.seed_file(5, 1, [1], size=10 * GB)
    fake.seed_file(5, 2, [1], size=20 * GB)


# ------------------------------------------------------------------ delete_any and the code gate

class DeleteAny(Base):
    def setUp(self):
        super().setUp()
        # Most of these tests cover the code gate: code required, with a (webhook) channel configured.
        # send_code itself is mocked in go().
        for p in (patch.object(config, "DELETE_ANY_REQUIRE_CODE", True),
                  patch.object(config, "WEBHOOK_URL", "http://relay.invalid/hook"),
                  patch.object(config, "WEBHOOK_KEY", "k")):
            p.start()
            self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack(free_gb=120.0)))
        seed_copper_valley(self.fake)
        self.fake.seed_movie(17, "Glass Orchard", tmdb_id=910002, year=2017, size=8 * GB)

    def go(self, fn, sent=True):
        """Run fn() against the fake stack; returns (result, send_code mock, send mock)."""
        async def inner():
            with patch.object(deletions.notify, "send_code", AsyncMock(return_value=sent)) as code_mock, \
                 patch.object(deletions.notify, "send", AsyncMock(return_value=True)) as send_mock:
                return await fn(), code_mock, send_mock
        return run(inner())

    def get_code(self, item="t:sonarr:5", seasons=None, reason="the owner said he never liked it"):
        out, code_mock, _ = self.go(lambda: confirm.delete_any(item, reason, seasons))
        self.assertEqual(out["status"], "code_sent")
        return code_mock.await_args.args[2]   # (label, what, code, minutes)

    def deletes(self, kind="delete_series"):
        return [e for e in self.fake.log if e[0] == kind]

    def test_default_is_one_call_no_code(self):
        with patch.object(config, "DELETE_ANY_REQUIRE_CODE", False):
            out, code_mock, send = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertEqual((out["status"], out["mode"]), ("done", "delete_any"))
        code_mock.assert_not_called()
        self.assertIsNone(self.fake.show(5))
        self.assertEqual(len(self.fake.recycled), 2)
        self.assertNotIn("code", str(send.await_args))
        self.assertEqual(self.log()[0]["reason"], REASON)

    def test_no_code_mode_keeps_reason_and_playing_guards_with_no_daily_cap(self):
        with patch.object(config, "DELETE_ANY_REQUIRE_CODE", False):
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any("t:sonarr:5", "no"))
            self.fake.sessions = [{"grandparentTitle": "Copper Valley"}]
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
            self.assertIsNotNone(self.fake.show(5))
            self.fake.sessions = []
            for i in range(5):
                if i:
                    seed_copper_valley(self.fake)     # the owner asked again for another one
                self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
                self.assertIsNone(self.fake.show(5))
        self.assertEqual(len(self.deletes()), 5)

    def test_needs_a_reason(self):
        for bad in ("", "no", "too short"):
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any("t:sonarr:5", bad))
        self.assertEqual(self.fake.log, [])

    def test_first_call_sends_code_and_deletes_nothing(self):
        out, code_mock, _ = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertEqual(out["status"], "code_sent")
        code = code_mock.await_args.args[2]
        self.assertRegex(code, r"^\d{6}$")
        self.assertNotIn(code, json.dumps(out))            # the agent never sees it
        self.assertEqual(self.fake.log, [])
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(deletions.deletion_log.rows(), [])

    def test_not_a_cleanup_candidate_is_fine_with_the_right_code(self):
        code = self.get_code()
        out, _, send = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        self.assertEqual((out["status"], out["mode"]), ("done", "delete_any"))
        self.assertIsNone(self.fake.show(5))
        row = self.log()[0]
        self.assertEqual((row["mode"], row["action"], row["reason"]), ("delete_any", "delete_any", REASON))
        self.assertEqual(row["tmdb_id"], 910001)
        send.assert_awaited_once()
        self.assertNotIn(code, str(send.await_args))
        self.assertTrue(any("recycle" in s.lower() for s in out["undo_steps"]))

    def test_code_is_single_use(self):
        code = self.get_code()
        self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        seed_copper_valley(self.fake)                       # back on the stack: only the code is in the way
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        self.assertIn("no live code", str(cm.exception))
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(len(self.deletes()), 1)

    def test_code_with_spaces_and_dashes_still_matches(self):
        code = self.get_code()
        spaced = f"{code[:3]} - {code[3:]}"
        out, _, _ = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, spaced))
        self.assertEqual(out["status"], "done")
        self.assertIsNone(self.fake.show(5))

    def test_wrong_code_three_times_burns_it_and_locks(self):
        code = self.get_code()
        wrong = "000000" if code != "000000" else "111111"
        for left in (2, 1):
            with self.assertRaises(tools.ToolError) as cm:
                self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, wrong))
            self.assertIn(f"{left} tries left", str(cm.exception))
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, wrong))
        self.assertIn("cancelled", str(cm.exception))
        # the right code no longer works, and a new one cannot be requested for 10 minutes
        with self.assertRaises(tools.ToolError):
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertIn("blocked", str(cm.exception))
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(self.fake.log, [])
        self.clock.advance(minutes=10)                      # the lockout lifts after 10 minutes
        self.assertRegex(self.get_code(), r"^\d{6}$")

    def test_code_is_bound_to_its_target(self):
        code = self.get_code(seasons=[1])
        # other seasons, or another title, with the right code: refused, and the code survives
        for item, seasons in (("t:sonarr:5", [2]), ("t:sonarr:5", None), ("t:radarr:17", None)):
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any(item, REASON, seasons, code))
        self.assertEqual(self.fake.log, [])
        out, _, _ = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, [1], code))
        self.assertEqual(out["status"], "done")
        self.assertEqual(self.fake.on_disk(5, 1), [])
        self.assertEqual(self.fake.on_disk(5, 2), [1])
        self.assertIsNotNone(self.fake.movie(17))

    def test_expired_code(self):
        code = self.get_code()
        self.clock.advance(minutes=10)
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        self.assertIn("no live code", str(cm.exception))
        self.assertIsNotNone(self.fake.show(5))

    def test_code_without_asking_first_is_refused(self):
        with self.assertRaises(tools.ToolError):
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, "123456"))
        self.assertIsNotNone(self.fake.show(5))

    def test_failed_send_means_no_code_and_nothing_pending(self):
        with self.assertRaises(tools.ToolError):
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON), sent=False)
        with self.assertRaises(tools.ToolError) as cm:      # nothing is pending, whatever code is tried
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, "123456"))
        self.assertIn("no live code", str(cm.exception))
        self.assertIsNotNone(self.fake.show(5))

    def test_three_codes_per_ten_minutes(self):
        for _ in range(3):
            self.get_code()
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertIn("3 codes were already sent", str(cm.exception))
        self.clock.advance(minutes=10)
        self.get_code()

    def test_reset_forgets_the_live_code(self):
        code = self.get_code()
        deletions.codes.reset()
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
        self.assertIn("no live code", str(cm.exception))

    def test_multiple_deletes_with_code_have_no_daily_cap(self):
        for i in range(5):
            if i:
                seed_copper_valley(self.fake)
            self.clock.advance(minutes=10)                  # past the 3-codes-per-10-minutes window
            code = self.get_code()
            out, _, _ = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, None, code))
            self.assertEqual(out["status"], "done")
            self.assertNotIn("delete_any_left_today", out)
        self.assertEqual(len(self.deletes()), 5)
        self.assertEqual(len(self.log()), 5)

    def test_playing_now_is_refused(self):
        self.fake.sessions = [{"grandparentTitle": "Copper Valley", "title": "Ep 2"}]
        with self.assertRaises(tools.ToolError) as cm:
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertIn("playing", str(cm.exception))

    def test_plex_unreadable_means_no_delete(self):
        self.fake.plex_sessions = AsyncMock(side_effect=RuntimeError("down"))
        with self.assertRaises(tools.ToolError):
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertIsNotNone(self.fake.show(5))

    def test_seasons_only(self):
        code = self.get_code(seasons=[2, 1])
        out, _, _ = self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, [2, 1], code))
        self.assertEqual(out["status"], "done")
        show = self.fake.show(5)
        self.assertIsNotNone(show)                          # the show stays
        self.assertEqual(self.fake.on_disk(5), [])
        self.assertEqual([s["monitored"] for s in show["seasons"]], [False, False, False])
        self.assertEqual(self.fake.monitored(5), [])        # the season flags cascaded onto the episodes
        row = self.log()[0]
        self.assertEqual(row["seasons"], [1, 2])
        self.assertIn("season(s) 1, 2", row["summary"])

    def test_bad_seasons_and_movies(self):
        for item, seasons in (("t:sonarr:5", [9]), ("t:sonarr:5", [3]), ("t:radarr:17", [1])):
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any(item, REASON, seasons))
        self.assertEqual(self.fake.log, [])

    def test_movie(self):
        code = self.get_code(item="t:radarr:17")
        out, _, _ = self.go(lambda: confirm.delete_any("t:radarr:17", REASON, None, code))
        self.assertEqual(out["status"], "done")
        self.assertIsNone(self.fake.movie(17))
        self.assertIsNotNone(self.fake.show(5))

    def test_whole_show_frees_its_seeding_torrents(self):
        self.fake.seed_download("s1hash", series_id=5, season=1, episodes=[1])
        self.fake.seed_download("otherhash", movie_id=17)
        with patch.object(config, "DELETE_ANY_REQUIRE_CODE", False):
            self.go(lambda: confirm.delete_any("t:sonarr:5", REASON))
        self.assertEqual(self.fake.torrent_hashes(), {"otherhash"})

    def test_only_t_ids(self):
        for bad in ("q:sonarr:abc", "w:sonarr:5:1", "garbage"):
            with self.assertRaises(tools.ToolError):
                self.go(lambda: confirm.delete_any(bad, REASON))

    def test_records_files_and_undo_id(self):
        code = self.get_code(item="t:radarr:17")
        out, _, _ = self.go(lambda: confirm.delete_any("t:radarr:17", REASON, None, code))
        self.assertIn("undo_delete", out["undo_steps"][0])
        row = self.log()[0]
        self.assertTrue(row["id"].startswith("d_"))
        self.assertEqual(row["files"], [{"path": "/media/Movies/Glass Orchard (2017)/Glass Orchard.mkv", "size": 8 * GB}])
        self.assertEqual(row["folder"], "/media/Movies/Glass Orchard (2017)")

    def test_seasons_record_only_those_files(self):
        code = self.get_code(seasons=[2])
        self.go(lambda: confirm.delete_any("t:sonarr:5", REASON, [2], code))
        row = self.log()[0]
        self.assertEqual([f["path"] for f in row["files"]],
                         ["/media/TV/Copper Valley/Season 02/Copper Valley - S02E01.mkv"])
        self.assertEqual(row["season_numbers"], [2])
        self.assertEqual(row["folder"], "/media/TV/Copper Valley")

    def test_history_shows_every_kind_with_undo_steps(self):
        now = datetime.now(timezone.utc)
        rows = [
            {"at": (now - timedelta(days=9)).isoformat(), "kind": "delete", "mode": "bounded",
             "title": "Delete Old", "summary": "Delete Old entirely (2.0 GB)"},
            {"at": (now - timedelta(days=1)).isoformat(), "kind": "delete", "mode": "approved",
             "title": "Delete Show", "summary": "Delete Show entirely (5.0 GB)", "title_name": "Show",
             "app": "sonarr", "tmdb_id": 11, "size_gb": 5.0},
            {"at": now.isoformat(), "kind": "delete", "mode": "delete_any", "reason": "the owner said no",
             "title": "Delete Copper Valley season(s) 2", "summary": "Delete Copper Valley season(s) 2 (20.0 GB)",
             "title_name": "Copper Valley", "app": "sonarr", "tmdb_id": 910001, "seasons": [2], "size_gb": 20.0},
            {"at": now.isoformat(), "kind": "remove_blocklist", "mode": "bounded", "title": "x"},
        ]
        (self.dir / "deletions.json").write_text(json.dumps(rows), encoding="utf-8")
        out = run(deletions.history())
        self.assertEqual(out["count"], 3)                      # the blocklist is not a delete
        newest, mid, oldest = out["deletes"]
        self.assertEqual((newest["mode"], newest["reason"], newest["undoable"]), ("delete_any", "the owner said no", True))
        text = " ".join(newest["undo_steps"])
        self.assertIn("Season", text)
        self.assertIn("tmdb:910001", text)
        self.assertIn("seasons [2]", text)
        self.assertTrue(mid["undoable"])
        self.assertFalse(oldest["undoable"])
        self.assertIn("window closed", oldest["undo_steps"][0])
        self.assertNotIn("limits_today", out)


# ------------------------------------------------------------------ delete (confirm form / bounded) and remove_blocklist

class FormConfirmed(Base):
    """confirm.delete and confirm.remove_blocklist: the confirm-form / bounded paths."""

    def setUp(self):
        super().setUp()
        self.sent = AsyncMock(return_value=True)
        p = patch.object(deletions.notify, "send", self.sent)
        p.start()
        self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack(free_gb=100.0)))

    def on_sonarr(self, sid=5, title="Show X", seasons=None):
        self.fake.seed_show(sid, title, tmdb_id=sid * 1000, tvdb_id=sid * 1000 + 1,
                            seasons=seasons or {1: 1}, on_disk={n: range(1, c + 1) for n, c in (seasons or {1: 1}).items()})

    def watched_show(self, sid=5, title="Show X"):
        """On Sonarr (season 1: one 1 GB file) and fully watched in Plex long ago: a cleanup candidate."""
        self.on_sonarr(sid, title)
        self.fake.seed_plex_show(sid * 10, title, tvdb_id=sid * 1000 + 1, seasons={1: 1}, watched={1: 1})

    def downloads(self, *hashes, title="9-1-1"):
        self.fake.seed_show(9, title, tmdb_id=9000, seasons={1: 2})
        for h in hashes:
            self.fake.seed_download(h, series_id=9, season=1, episodes=[1], imported=False, queued=True)

    def test_decision_mapping(self):
        from app import mcp_server as ms
        from mcp.server.mcpserver import AcceptedElicitation, CancelledElicitation, DeclinedElicitation
        self.assertEqual(confirm.decision(AcceptedElicitation(data=ms.Approve(confirm=True))), "approved")
        self.assertEqual(confirm.decision(AcceptedElicitation(data=ms.Approve(confirm=False))), "declined")
        self.assertEqual(confirm.decision(DeclinedElicitation()), "declined")
        self.assertEqual(confirm.decision(CancelledElicitation()), "bounded")
        self.assertEqual(confirm.decision(AcceptedElicitation(data=confirm.NoForm(reason="x"))), "bounded")

    def test_destructive_tools_receive_the_full_elicitation_outcome(self):
        """The framework must pass AcceptedElicitation/DeclinedElicitation/CancelledElicitation to
        confirm.decision, not the bare form data (which aborts on cancel and loses an unticked box)."""
        from app import mcp_server as ms
        from mcp.server.mcpserver.resolve import find_resolved_parameters
        for fn in (ms.delete, ms.remove_blocklist):
            (_, wants_union), = find_resolved_parameters(fn).values()
            self.assertTrue(wants_union, fn.__name__)

    def test_remove_blocklist_decisions(self):
        """declined: nothing happens. approved: done, no alert. bounded: done, alert, logged."""
        self.downloads("abc", "def")
        out = run(confirm.remove_blocklist("q:sonarr:abc", "declined"))
        self.assertEqual(out["status"], "declined")
        self.assertEqual(self.fake.log, [])
        out = run(confirm.remove_blocklist("q:sonarr:abc", "approved"))
        self.assertEqual((out["status"], out["mode"]), ("done", "approved"))
        self.assertEqual(self.fake.log[-1][0], "queue_remove_bulk")
        self.assertEqual(self.fake.log[-1][3:], (True, True))              # blocklist, search again
        self.assertEqual(self.fake.blocklist, {"ABC"})
        self.assertEqual(self.fake.torrent_hashes(), {"def"})
        self.sent.assert_not_called()
        out = run(confirm.remove_blocklist("q:sonarr:def", "bounded"))
        self.assertEqual((out["status"], out["mode"]), ("done", "bounded"))
        self.assertEqual(self.fake.queue_ids("sonarr"), [])
        self.sent.assert_awaited_once()
        self.assertIn("9-1-1", self.sent.await_args.args[0][0].title)
        self.assertEqual([r["mode"] for r in deletions.deletion_log.rows()], ["approved", "bounded"])

    def test_declined_delete_changes_nothing(self):
        self.watched_show()
        out = run(confirm.delete("t:sonarr:5", "declined"))
        self.assertEqual(out["status"], "declined")
        self.assertIn("Delete Show X entirely", out["summary"])
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(self.fake.log, [])
        self.assertEqual(deletions.deletion_log.rows(), [])

    def test_bounded_delete_has_no_daily_cap_while_remove_blocklist_keeps_cap(self):
        self.watched_show()
        for i in range(5):
            if i:
                self.on_sonarr()                    # the same candidate, back on Sonarr
            out = run(confirm.delete("t:sonarr:5", "bounded"))
            self.assertEqual(out["status"], "done")
            self.assertIsNone(self.fake.show(5))
        log = run(deletions.history())
        self.assertEqual(len(log["deletes"]), 5)
        self.assertTrue(all(d["undoable"] for d in log["deletes"]))
        self.assertIn("recyclebin", log["undo"])
        cap = confirm.BOUNDED_CAPS["remove_blocklist"]
        hashes = [f"h{i}" for i in range(cap + 1)]
        self.downloads(*hashes)
        for h in hashes[:cap]:
            run(confirm.remove_blocklist(f"q:sonarr:{h}", "bounded"))
        with self.assertRaises(tools.ToolError) as cm:
            run(confirm.remove_blocklist(f"q:sonarr:{hashes[-1]}", "bounded"))
        self.assertIn("Limit reached", str(cm.exception))
        self.assertEqual(self.fake.torrent_hashes(), {hashes[-1]})        # the last one is still queued

    def test_delete_title_frees_seeding_torrents(self):
        """Torrents that imported the title go too (hardlinks), except ones still in a queue."""
        self.watched_show()
        self.fake.seed_download("aaa", series_id=5, season=1, episodes=[1])
        self.fake.seed_download("bbb", series_id=5, season=1, episodes=[1], queued=True)
        self.fake.seed_download("ccc", series_id=5, season=1, episodes=[1], torrent=False)
        self.fake.seed_download("zzz", movie_id=3)                      # someone else's torrent
        out = run(confirm.delete("t:sonarr:5", "approved"))
        self.assertEqual(out["status"], "done")
        self.assertIsNone(self.fake.show(5))
        self.assertEqual(self.fake.torrent_hashes(), {"bbb", "zzz"})    # bbb queued, ccc already gone
        self.sent.assert_not_called()

    def test_watched_seasons_delete_keeps_the_rest_of_the_show(self):
        self.on_sonarr(seasons={1: 2, 2: 2})
        self.fake.seed_plex_show(50, "Show X", tvdb_id=5001, seasons={1: 2, 2: 2}, watched={1: 2, 2: 1})
        cands = run(tools.cleanup_candidates())["candidates"]
        self.assertEqual([c["candidate_id"] for c in cands], ["w:sonarr:5:1"])
        out = run(confirm.delete("w:sonarr:5:1", "bounded"))
        self.assertEqual(out["status"], "done")
        show = self.fake.show(5)
        self.assertEqual([(s["seasonNumber"], s["monitored"]) for s in show["seasons"]], [(1, False), (2, True)])
        self.assertEqual((self.fake.on_disk(5, 1), self.fake.on_disk(5, 2)), ([], [1, 2]))
        self.assertEqual(deletions.deletion_log.rows()[0]["seasons"], [1])
        self.sent.assert_awaited_once()

    def test_delete_only_candidates_even_bounded(self):
        self.on_sonarr(title="Unwatched")
        self.fake.seed_plex_show(50, "Unwatched", tvdb_id=5001, seasons={1: 1})
        with self.assertRaises(tools.ToolError) as cm:
            run(confirm.delete("t:sonarr:5", "bounded"))
        self.assertIn("no longer a cleanup candidate", str(cm.exception))
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(self.fake.log, [])

    def test_delete_rejects_wrong_kind(self):
        for bad in ("q:sonarr:abc", "garbage"):
            with self.assertRaises(tools.ToolError):
                run(confirm.delete(bad, "approved"))

    def test_confirm_form_question_uses_the_public_plan(self):
        """mcp_server builds the form text from deletions.plan / tools.plan_remove_blocklist; a refusal
        is the answer before any form, and a client without forms gets bounded mode."""
        from mcp.server.mcpserver.exceptions import ToolError as McpToolError
        from app import mcp_server as ms
        self.watched_show()
        self.downloads("abc")
        ctx = SimpleNamespace()                              # no client name, no elicitation
        self.assertIsInstance(run(ms._ask_delete("t:sonarr:5", ctx)), confirm.NoForm)
        self.assertIsInstance(run(ms._ask_remove("q:sonarr:abc", ctx)), confirm.NoForm)
        with self.assertRaises(McpToolError) as cm:
            run(ms._ask_delete("garbage", ctx))
        self.assertIn("unknown target_id", str(cm.exception))
        self.assertEqual(self.fake.log, [])


# ------------------------------------------------------------------ the plan: read once

class PlanReadsOnce(Base):
    """One delete reads get_series / get_movie / episodes / episode_files at most once each, in plan();
    execute() works from the plan."""

    def setUp(self):
        super().setUp()
        for p in (patch.object(deletions.notify, "send", AsyncMock(return_value=True)),
                  patch.object(config, "DELETE_ANY_REQUIRE_CODE", False)):
            p.start()
            self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack()))
        self.fake.seed_show(5, "Show X", tmdb_id=5000, tvdb_id=5001, seasons={1: 2, 2: 2},
                            on_disk={1: [1, 2], 2: [1, 2]})
        self.fake.seed_plex_show(50, "Show X", tvdb_id=5001, seasons={1: 2, 2: 2}, watched={1: 2, 2: 1})
        self.fake.seed_movie(17, "Glass Orchard", tmdb_id=910002, year=2017)
        self.fake.seed_plex_movie(170, "Glass Orchard", tmdb_id=910002, viewed=True)

    def reads(self):
        return {k: v for k, v in self.fake.reads.items() if v}

    def test_watched_seasons_candidate(self):
        run(confirm.delete("w:sonarr:5:1", "bounded"))
        self.assertEqual(self.reads(), {"get_series": 1, "episode_files": 1})
        self.assertEqual((self.fake.on_disk(5, 1), self.fake.on_disk(5, 2)), ([], [1, 2]))

    def test_delete_any_seasons_episodes_and_movie(self):
        run(confirm.delete_any("t:sonarr:5", REASON, [2]))
        self.assertEqual(self.reads(), {"get_series": 1, "episode_files": 1})
        self.fake.reads.clear()
        run(confirm.delete_any("t:sonarr:5", REASON, [1], None, [1]))
        self.assertEqual(self.reads(), {"get_series": 1, "episodes": 1, "episode_files": 1})
        self.fake.reads.clear()
        run(confirm.delete_any("t:radarr:17", REASON))
        self.assertEqual(self.reads(), {"get_movie": 1})
        self.assertEqual((self.fake.on_disk(5), self.fake.movie(17)), ([2], None))

    def test_execute_reads_nothing_the_plan_has(self):
        plan = run(deletions.plan("t:sonarr:5", Scope.parse([1], None)))
        self.assertEqual((plan.summary, plan.size_gb), ("Delete Show X season(s) 1 (2.0 GB)", 2.0))
        self.assertEqual([f["path"] for f in plan.files], ["/media/TV/Show X/Season 01/Show X - S01E01.mkv",
                                                            "/media/TV/Show X/Season 01/Show X - S01E02.mkv"])
        self.fake.reads.clear()
        out = run(deletions.execute(plan, "approved"))
        self.assertEqual(out["status"], "done")
        self.assertEqual(self.reads(), {})
        self.assertEqual(self.fake.on_disk(5, 1), [])

    def test_unreadable_files_still_delete_and_log_no_files(self):
        """Recording the files is best effort: when the plan cannot read them, the seasons are still
        deleted (execute reads them then) and the log has no files, so undo falls back to manual steps."""
        real = self.fake.episode_files
        calls = []

        async def flaky(series_id):
            calls.append(series_id)
            if len(calls) == 1:
                raise stack.StackError("sonarr GET episodefile -> HTTP 500")
            return await real(series_id)
        self.fake.episode_files = flaky
        run(confirm.delete_any("t:sonarr:5", REASON, [1]))
        self.assertEqual((self.fake.on_disk(5, 1), self.fake.on_disk(5, 2)), ([], [1, 2]))
        row = self.log()[0]
        self.assertEqual((row["files"], row["folder"], row["season_numbers"]), ([], None, None))
        self.assertIsNone(run(deletions.history())["deletes"][0]["undo_id"])


# ------------------------------------------------------------------ the delete tool and its form, end to end

class ThroughTheForm(Base):
    """What an interactive client does: call the delete tool, get the confirm form, answer it."""

    def setUp(self):
        super().setUp()
        p = patch.object(deletions.notify, "send", AsyncMock(return_value=True))
        p.start()
        self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack(free_gb=100.0)))
        self.fake.seed_show(5, "Show X", tmdb_id=5000, tvdb_id=5001, seasons={1: 1}, on_disk={1: [1]})
        self.fake.seed_plex_show(50, "Show X", tvdb_id=5001, seasons={1: 1}, watched={1: 1})

    def delete(self, **answer):
        """Call `delete` as Claude Code and answer its form; returns (what the tool said, forms shown)."""
        from mcp import types
        from mcp.client.client import Client

        from app import mcp_server
        shown = []

        async def form(ctx, params):
            shown.append(params.message)
            return types.ElicitResult(**answer)

        async def go():
            me = types.Implementation(name="claude-code", version="1")
            async with Client(mcp_server.mcp, client_info=me, elicitation_callback=form) as client:
                return await client.call_tool("delete", {"candidate_id": "t:sonarr:5"})
        return run(go()).content[0].text, shown

    def test_ticked_deletes(self):
        said, shown = self.delete(action="accept", content={"confirm": True})
        self.assertEqual(json.loads(said)["mode"], "approved")
        self.assertEqual(len(shown), 1)
        self.assertIsNone(self.fake.show(5))

    def test_sent_with_the_box_unticked_deletes_nothing(self):
        said, shown = self.delete(action="accept", content={"confirm": False})
        self.assertEqual(json.loads(said)["status"], "declined")
        self.assertEqual(len(shown), 1)
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(self.fake.log, [])

    def test_no_recycle_bin_is_refused_before_the_form(self):
        self.fake.bin_path = None
        said, shown = self.delete(action="accept", content={"confirm": True})
        self.assertIn("Sonarr has no recycle bin", said)
        self.assertEqual(shown, [])
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(self.fake.log, [])


# ------------------------------------------------------------------ no recycle bin: nothing is deleted

class NoRecycleBin(Base):
    """Sonarr and Radarr ship without a recycle bin folder, and then delete files for good."""

    def setUp(self):
        super().setUp()
        self.sent, self.code = AsyncMock(return_value=True), AsyncMock(return_value=True)
        for p in (patch.object(deletions.notify, "send", self.sent),
                  patch.object(deletions.notify, "send_code", self.code),
                  patch.object(config, "WEBHOOK_URL", "http://relay.invalid/hook"),
                  patch.object(config, "WEBHOOK_KEY", "k")):
            p.start()
            self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack(free_gb=100.0)))
        self.fake.seed_show(5, "Show X", tmdb_id=5000, tvdb_id=5001, seasons={1: 2}, on_disk={1: [1, 2]})
        self.fake.seed_plex_show(50, "Show X", tvdb_id=5001, seasons={1: 2}, watched={1: 2})
        self.fake.seed_movie(17, "Glass Orchard", tmdb_id=910002, year=2017, size=8 * GB)

    def bins(self, **folders):
        """What each app says its recycle bin is; an exception is raised instead."""
        async def recycle_bin(app):
            if isinstance(folders[app], Exception):
                raise folders[app]
            return folders[app]
        self.fake.recycle_bin = recycle_bin

    def refused(self, call, words):
        with self.assertRaises(tools.ToolError) as cm:
            run(call)
        self.assertIn(words, str(cm.exception))
        self.assertEqual((self.fake.log, self.fake.recycled, deletions.deletion_log.rows()), ([], [], []))
        self.sent.assert_not_called()
        self.code.assert_not_called()           # no code for a delete that would be refused anyway

    def test_every_kind_of_delete_is_refused(self):
        self.bins(sonarr=None, radarr="/media/.recyclebin")
        for no_code in (True, False):
            with patch.object(config, "DELETE_ANY_REQUIRE_CODE", not no_code):
                self.refused(confirm.delete("t:sonarr:5", "approved"), "Sonarr has no recycle bin")
                self.refused(confirm.delete("t:sonarr:5", "bounded"), "Sonarr has no recycle bin")
                self.refused(confirm.delete_any("t:sonarr:5", REASON), "Sonarr has no recycle bin")
                self.refused(confirm.delete_any("t:sonarr:5", REASON, [1]), "Sonarr has no recycle bin")
                self.refused(confirm.delete_any("t:sonarr:5", REASON, [1], None, [1]), "Sonarr has no recycle bin")

    def test_an_empty_folder_setting_counts_as_none(self):
        self.bins(sonarr="", radarr="")
        with patch.object(config, "DELETE_ANY_REQUIRE_CODE", False):
            self.refused(confirm.delete_any("t:radarr:17", REASON), "Radarr has no recycle bin")

    def test_the_app_that_has_one_still_deletes(self):
        self.bins(sonarr=None, radarr="/media/.recyclebin")
        with patch.object(config, "DELETE_ANY_REQUIRE_CODE", False):
            out = run(confirm.delete_any("t:radarr:17", REASON))
        self.assertEqual(out["status"], "done")
        self.assertIsNone(self.fake.movie(17))

    def test_not_deleting_when_the_setting_cannot_be_read(self):
        self.bins(sonarr=stack.StackError("sonarr GET config/mediamanagement -> HTTP 500"), radarr=None)
        self.refused(confirm.delete("t:sonarr:5", "approved"), "could not check whether Sonarr has a recycle bin")

    def old_row(self, app):
        """A delete as 0.3.2 logged it, made while the app had no recycle bin."""
        row = {"id": f"d_{app}", "at": datetime.now(timezone.utc).isoformat(), "kind": "delete", "mode": "approved",
               "title": "Delete It", "summary": "Delete It entirely (1.0 GB)", "title_name": "It", "app": app,
               "tmdb_id": 1, "folder": "/media/TV/It", "files": [{"path": "/media/TV/It/a.mkv", "size": 1}]}
        rows = deletions.deletion_log.rows() + [row]
        (self.dir / "deletions.json").write_text(json.dumps(rows), encoding="utf-8")

    def test_deleted_does_not_promise_an_undo_that_cannot_work(self):
        self.old_row("sonarr")
        self.old_row("radarr")
        self.bins(sonarr=None, radarr="/media/.recyclebin")
        got = {d["undo_id"]: d for d in run(deletions.history())["deletes"]}
        self.assertFalse(got["d_sonarr"]["undoable"])
        self.assertIn("Sonarr has no recycle bin", got["d_sonarr"]["undo_steps"][0])
        self.assertNotIn("undo_delete", " ".join(got["d_sonarr"]["undo_steps"]))
        self.assertTrue(got["d_radarr"]["undoable"])
        with self.assertRaises(tools.ToolError) as cm:
            run(deletions.undo("d_sonarr"))
        self.assertIn("Sonarr has no recycle bin", str(cm.exception))

    def test_deleted_still_answers_while_an_app_is_down(self):
        self.old_row("sonarr")
        self.bins(sonarr=stack.StackError("sonarr is down"), radarr=None)
        self.assertTrue(run(deletions.history())["deletes"][0]["undoable"])


# ------------------------------------------------------------------ a delete that fails part-way

class FailsPartWay(Base):
    """Whichever way a delete was confirmed (approved, bounded, delete_any), a failure part-way logs a
    [FAILED part-way] row with the recorded files (so deleted() offers undo), invalidates the status
    cache, and raises."""

    def setUp(self):
        super().setUp()
        for p in (patch.object(deletions.notify, "send", AsyncMock(return_value=True)),
                  patch.object(config, "DELETE_ANY_REQUIRE_CODE", False)):
            p.start()
            self.addCleanup(p.stop)
        self.fake = self.enterContext(stack.using(FakeStack()))
        self.fake.seed_show(5, "Show X", tmdb_id=5000, tvdb_id=5001, seasons={1: 1}, on_disk={1: [1]})
        self.fake.seed_plex_show(50, "Show X", tvdb_id=5001, seasons={1: 1}, watched={1: 1})
        self.fake.delete_series = AsyncMock(side_effect=RuntimeError("boom"))

    def check(self, call, mode, action):
        async def go():
            with patch.object(deletions.services, "invalidate_status_cache") as inval:
                with self.assertRaises(tools.ToolError) as cm:
                    await call()
                return cm.exception, inval, await deletions.history()
        err, inval, log = run(go())
        self.assertIn("failed part-way (boom)", str(err))
        self.assertIn("recycle bin", str(err))
        inval.assert_called()
        row = deletions.deletion_log.rows()[0]
        self.assertEqual((row["kind"], row["action"], row["mode"]), ("delete", action, mode))
        self.assertTrue(row["summary"].startswith("Delete Show X entirely (1.0 GB)"))
        self.assertTrue(row["summary"].endswith("[FAILED part-way]"))
        self.assertIsNotNone(self.fake.show(5))
        self.assertEqual(row["files"], [{"path": "/media/TV/Show X/Season 01/Show X - S01E01.mkv", "size": 1e9}])
        self.assertEqual((row["folder"], row["season_numbers"], row["title_name"]),
                         ("/media/TV/Show X", [1], "Show X"))
        self.assertEqual(log["count"], 1)
        self.assertEqual(log["deletes"][0]["undo_id"], row["id"])
        self.assertTrue(log["deletes"][0]["undoable"])
        return row

    def test_approved(self):
        row = self.check(lambda: confirm.delete("t:sonarr:5", "approved"), "approved", "delete_title")
        self.assertNotIn("reason", row)

    def test_bounded(self):
        row = self.check(lambda: confirm.delete("t:sonarr:5", "bounded"), "bounded", "delete_title")
        self.assertNotIn("reason", row)

    def test_delete_any(self):
        row = self.check(lambda: confirm.delete_any("t:sonarr:5", REASON), "delete_any", "delete_any")
        self.assertEqual(row["reason"], REASON)


# ------------------------------------------------------------------ undo

class Undo(Base):
    """deletions.undo against real temp folders standing in for /media, and the fake stack."""

    def setUp(self):
        super().setUp()
        self.media = self.dir / "media"
        self.bin = self.media / ".recyclebin"
        self.bin.mkdir(parents=True)
        self.fake = self.enterContext(stack.using(FakeStack()))
        self.fake.bin_path = str(self.bin)
        # Radarr and Sonarr can look both titles up again; neither is on the stack yet.
        self.fake.seed_movie(99, "Glass Orchard", tmdb_id=910002, year=2017, on_stack=False)
        p = patch.object(deletions.notify, "send", AsyncMock(return_value=True))
        p.start()
        self.addCleanup(p.stop)

    def row(self, **over):
        r = {"id": "d_abc123", "at": datetime.now(timezone.utc).isoformat(), "kind": "delete",
             "action": "delete_any", "mode": "delete_any", "title": "Delete Glass Orchard",
             "summary": "Delete Glass Orchard entirely (8.0 GB)", "title_name": "Glass Orchard", "app": "radarr",
             "tmdb_id": 910002, "seasons": None,
             "folder": str(self.media / "Movies" / "Glass Orchard (2017)"),
             "files": [{"path": str(self.media / "Movies" / "Glass Orchard (2017)" / "Glass.Orchard.mkv"), "size": 5}]}
        r.update(over)
        (self.dir / "deletions.json").write_text(json.dumps([r]), encoding="utf-8")
        return r

    def go(self, undo_id="d_abc123"):
        return run(deletions.undo(undo_id))

    def put_in_bin(self, name="Glass.Orchard.mkv", content=b"12345"):
        d = self.bin / "Glass Orchard (2017)"
        d.mkdir(exist_ok=True)
        (d / name).write_bytes(content)

    def test_movie_comes_back_and_is_added_to_radarr(self):
        self.row()
        self.put_in_bin()
        out = self.go()
        self.assertEqual((out["status"], out["restored_files"]), ("restored", 1))
        self.assertIn("added back", out["result"])
        self.assertTrue((self.media / "Movies" / "Glass Orchard (2017)" / "Glass.Orchard.mkv").is_file())
        self.assertFalse((self.bin / "Glass Orchard (2017)" / "Glass.Orchard.mkv").exists())
        movie = self.fake.find_movie(910002)
        self.assertEqual(movie["path"], str(self.media / "Movies" / "Glass Orchard (2017)"))
        self.assertFalse(movie["addOptions"]["searchForMovie"])      # the files are back; nothing to search
        self.assertEqual(self.fake.commands, [("radarr", "RescanMovie", {"movieIds": [movie["id"]]})])
        self.assertTrue(self.log()[0]["restored_at"])
        with self.assertRaises(tools.ToolError) as cm:      # only once
            self.go()
        self.assertIn("already", str(cm.exception))
        d = run(deletions.history())["deletes"][0]
        self.assertTrue(d["restored"])
        self.assertFalse(d["undoable"])

    def test_movie_still_in_radarr_is_only_rescanned(self):
        self.fake.seed_movie(5, "Glass Orchard", tmdb_id=910002, year=2017, size=None)
        self.row()
        self.put_in_bin()
        out = self.go()
        self.assertIn("still in Radarr", out["result"])
        self.assertNotIn("add_movie", self.fake.writes())
        self.assertEqual(self.fake.commands, [("radarr", "RescanMovie", {"movieIds": [5]})])

    def test_seasons_come_back_and_are_remonitored(self):
        self.row(app="sonarr", title_name="Copper Valley", tmdb_id=910001, seasons=[2],
                 folder=str(self.media / "Shows" / "Copper Valley"),
                 files=[{"path": str(self.media / "Shows" / "Copper Valley" / "Season 02" / "S02E01.mkv"), "size": 5}])
        d = self.bin / "Season 02"
        d.mkdir()
        (d / "S02E01.mkv").write_bytes(b"12345")
        # After the season delete: season 2 unmonitored; in season 1 the owner had skipped episode 2.
        self.fake.seed_show(7, "Copper Valley", tmdb_id=910001, seasons={1: 2, 2: 2},
                            season_monitored={2: False}, episodes_monitored={1: True, 2: False})
        run(stack.monitor_episodes([ep_id(7, 1, 2)], False))
        out = self.go()
        self.assertEqual(out["restored_files"], 1)
        self.assertTrue((self.media / "Shows" / "Copper Valley" / "Season 02" / "S02E01.mkv").is_file())
        self.assertEqual([s["monitored"] for s in self.fake.show(7)["seasons"]], [True, True])
        self.assertEqual(self.fake.monitored(7, 2), [1, 2])
        self.assertEqual(self.fake.monitored(7, 1), [1])     # season 1 untouched
        self.assertNotIn("add_series", self.fake.writes())
        self.assertEqual(self.fake.commands[-1], ("sonarr", "RescanSeries", {"seriesId": 7}))

    def test_whole_show_is_added_back_at_its_old_folder(self):
        folder = str(self.media / "Shows" / "Copper Valley")
        self.row(app="sonarr", title_name="Copper Valley", tmdb_id=910001, folder=folder, season_numbers=[2, 3],
                 files=[{"path": folder + "/Season 02/S02E01.mkv", "size": 5}])
        (self.bin / "S02E01.mkv").write_bytes(b"12345")
        self.fake.seed_show(7, "Copper Valley", tmdb_id=910001, seasons={1: 2, 2: 2, 3: 2}, on_stack=False)
        self.go()
        show = self.fake.show(7)
        self.assertEqual(show["path"], folder)
        self.assertEqual([(s["seasonNumber"], s["monitored"]) for s in show["seasons"]],
                         [(1, False), (2, True), (3, True)])
        self.assertEqual([self.fake.monitored(7, n) for n in (1, 2, 3)], [[], [1, 2], [1, 2]])
        self.assertEqual(self.fake.commands[-1], ("sonarr", "RescanSeries", {"seriesId": 7}))

    def test_nothing_overwritten_and_wrong_size_not_used(self):
        r = self.row()
        dest = self.media / "Movies" / "Glass Orchard (2017)"
        dest.mkdir(parents=True)
        (dest / "Glass.Orchard.mkv").write_bytes(b"new")
        self.put_in_bin()
        out = self.go()
        self.assertEqual((out["restored_files"], out["already_there"]), (0, 1))
        self.assertEqual((dest / "Glass.Orchard.mkv").read_bytes(), b"new")
        (dest / "Glass.Orchard.mkv").unlink()
        self.row()                                              # fresh, un-restored entry
        self.put_in_bin(content=b"different size")             # size 14, expected 5
        self.fake.log.clear()
        with self.assertRaises(tools.ToolError) as cm:
            self.go()
        self.assertIn("none of the", str(cm.exception))
        self.assertFalse((dest / "Glass.Orchard.mkv").exists())
        self.assertEqual(self.fake.log, [])                     # nothing changed on the stack either
        self.assertEqual(r["id"], "d_abc123")

    def test_never_writes_outside_the_media_root(self):
        outside = self.dir / "elsewhere" / "evil.mkv"
        self.row(files=[{"path": str(outside), "size": 5},
                        {"path": str(self.bin / "x.mkv"), "size": 5}])
        (self.bin / "evil.mkv").write_bytes(b"12345")
        (self.bin / "x.mkv").write_bytes(b"12345")
        with self.assertRaises(tools.ToolError):
            self.go()
        self.assertFalse(outside.exists())
        self.assertTrue((self.bin / "evil.mkv").exists())
        self.assertEqual(self.fake.log, [])

    def test_refusals(self):
        with self.assertRaises(tools.ToolError):
            self.go("d_nope")
        self.row(at=(datetime.now(timezone.utc) - timedelta(days=8)).isoformat())
        with self.assertRaises(tools.ToolError) as cm:
            self.go()
        self.assertIn("closed", str(cm.exception))
        self.row(files=[])
        with self.assertRaises(tools.ToolError) as cm:
            self.go()
        self.assertIn("did not record", str(cm.exception))
        self.row()
        self.fake.bin_path = str(self.dir / "nope")
        with self.assertRaises(tools.ToolError) as cm:
            self.go()
        self.assertIn("not reachable", str(cm.exception))
        self.assertEqual(self.fake.log, [])

    def test_history_points_at_undo(self):
        self.row()
        d = run(deletions.history())["deletes"][0]
        self.assertEqual(d["undo_id"], "d_abc123")
        self.assertIn("undo_delete", d["undo_steps"][0])
        self.assertIn("d_abc123", d["undo_steps"][0])


if __name__ == "__main__":
    unittest.main()
