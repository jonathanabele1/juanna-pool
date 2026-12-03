import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from backend import db, espn

TEAM = lambda abbr, record=None: {"abbr": abbr, "location": abbr, "name": abbr, "logo": None, "color": "112233",
                                  "alternateColor": "ffffff", "record": record}


def event(eid, kickoff, state="pre", detail=""):
    return {"id": eid, "kickoff": kickoff, "state": state, "detail": detail, "live": None,
            "home": TEAM("H" + eid, "5-6"), "away": TEAM("A" + eid, "4-7"), "scores": {"home": 21, "away": 17}, "line": None}


def espn_event(eid, state):
    """A game in ESPN's own scoreboard shape (enough of it for espn._event)."""
    team = lambda side, score: {"homeAway": side, "score": str(score), "records": [{"type": "total", "summary": "6-6"}],
                                "team": {"id": side, "abbreviation": side[0].upper() + eid, "location": side,
                                         "name": side, "logo": None, "color": None, "alternateColor": None}}
    return {"id": eid, "date": "2026-12-01T01:15Z",
            "status": {"type": {"state": state, "name": "STATUS_FINAL", "shortDetail": "Final/OT"}},
            "competitions": [{"competitors": [team("home", 38), team("away", 20)]}]}


def down(*a, **k):
    raise httpx.ConnectError("no route")


def up(events, week=12):
    calls = []

    def get(url, params=None, timeout=None):
        calls.append(params)
        return httpx.Response(200, json={"week": {"number": week}, "events": events}, request=httpx.Request("GET", url))
    return get, calls


class Offline(unittest.TestCase):
    """ESPN unreachable: weeks come from the saved copy, and the current week from the saved schedule."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "pool.db"),
                        mock.patch.object(espn.httpx, "get", down),
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "last_error", None)]
        for p in self.patches:
            p.start()
        db.init()
        espn._cache.clear()
        # week 12 ends Monday night with a game saved mid-game; week 13 starts Thursday night
        db.save_results(12, [event("1", "2026-11-29T18:00Z", "post", "Final"), event("2", "2026-12-01T01:15Z", "in")])
        db.save_results(13, [event("3", "2026-12-04T01:15Z"), event("4", "2026-12-06T18:00Z")])

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def at(self, iso):
        t = time.mktime(time.strptime(iso, "%Y-%m-%dT%H:%MZ")) - time.timezone
        return mock.patch.object(espn.time, "time", lambda: t)

    def test_thursday_afternoon_is_the_new_week(self):
        with self.at("2026-12-03T22:40Z"):
            data = espn.fetch_week()
        self.assertEqual((data["week"], data["offline"]), (13, True))
        self.assertEqual([e["id"] for e in data["events"]], ["3", "4"])
        self.assertEqual(data["error"]["error"], "ConnectError: no route")

    def test_monday_night_stays_its_week(self):
        with self.at("2026-12-01T03:00Z"):  # Monday 10 PM ET, the late game still on
            self.assertEqual(espn.fetch_week()["week"], 12)

    def test_after_the_last_game_falls_back_to_the_last_week(self):
        with self.at("2027-01-20T00:00Z"):
            self.assertEqual(espn.fetch_week()["week"], 13)

    def test_saved_copy_keeps_detail_records_and_colors(self):
        e = espn.fetch_week(12)["events"][0]
        self.assertEqual((e["detail"], e["home"]["record"], e["away"]["record"]), ("Final", "5-6", "4-7"))
        self.assertEqual(e["home"]["alternateColor"], "ffffff")

    def test_waits_before_trying_espn_again(self):
        get, calls = up([])
        espn.fetch_week(12)                      # fails, falls back
        with mock.patch.object(espn.httpx, "get", get):
            self.assertTrue(espn.fetch_week(12)["offline"])  # within a minute: saved copy, no request
            self.assertEqual(calls, [])

    def test_repull_fixes_a_game_stuck_live(self):
        get, _ = up([espn_event("1", "post"), espn_event("2", "post")])
        with mock.patch.object(espn.httpx, "get", get):
            espn.download(12)
        self.assertEqual(db.get_results()["2"]["state"], "post")
        self.assertIsNone(espn.last_error)


class FinishedWeeks(unittest.TestCase):
    """A week whose games are all saved as final is read from the database, without asking ESPN."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "pool.db"),
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "last_error", None)]
        for p in self.patches:
            p.start()
        db.init()
        espn._cache.clear()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_final_week_skips_espn(self):
        db.save_results(12, [event("1", "2026-11-29T18:00Z", "post", "Final"), event("2", "2026-12-01T01:15Z", "post", "Final/OT")])
        get, calls = up([])
        with mock.patch.object(espn.httpx, "get", get):
            data = espn.fetch_week(12)
        self.assertEqual(calls, [])
        self.assertNotIn("offline", data)
        self.assertEqual([e["detail"] for e in data["events"]], ["Final", "Final/OT"])

    def test_week_saved_before_details_were_kept_is_fetched_once_more(self):
        db.save_results(12, [event("1", "2026-11-29T18:00Z", "post", "")])  # an older row: no detail
        get, calls = up([espn_event("1", "post")])
        with mock.patch.object(espn.httpx, "get", get):
            espn.fetch_week(12)
            espn._cache.clear()
            espn.fetch_week(12)
        self.assertEqual(len(calls), 1)

    def test_unfinished_week_still_fetches(self):
        db.save_results(12, [event("1", "2026-11-29T18:00Z", "post", "Final"), event("2", "2026-12-01T01:15Z", "in")])
        get, calls = up([espn_event("1", "post"), espn_event("2", "post")])
        with mock.patch.object(espn.httpx, "get", get):
            espn.fetch_week(12)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
