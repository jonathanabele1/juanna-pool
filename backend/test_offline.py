import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from fastapi import HTTPException

from backend import admin, db, espn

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


# Monday 10 PM ET of week 12, the late game on: the week isn't closed yet (that's Tuesday noon ET)
MONDAY_NIGHT = time.mktime(time.strptime("2026-12-01T03:00Z", "%Y-%m-%dT%H:%MZ")) - time.timezone
WEDNESDAY = MONDAY_NIGHT + 2 * 86400


def down(*a, **k):
    raise httpx.ConnectError("no route")


def up(events, week=12, delay=0):
    calls = []

    def get(url, params=None, **k):
        calls.append(params)
        time.sleep(delay)
        return httpx.Response(200, json={"week": {"number": week}, "events": events}, request=httpx.Request("GET", url))
    return get, calls


class Offline(unittest.TestCase):
    """ESPN unreachable: weeks come from the saved copy, and the current week from the saved schedule."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "pool.db"),
                        mock.patch.object(espn.httpx, "get", down),
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "_failures", 0), mock.patch.object(espn, "last_error", None),
                        mock.patch.object(espn, "_current", None),
                        mock.patch.object(espn.time, "time", lambda: MONDAY_NIGHT)]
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
        self.assertIn("site.api.espn.com: ConnectError: no route", data["error"]["error"])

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

    def test_falls_back_to_another_espn_host(self):
        ok, _ = up([espn_event("1", "post"), espn_event("2", "post")])
        hosts = []

        def get(url, params=None, **k):
            hosts.append(httpx.URL(url).host)
            if "site.api" in url:
                return httpx.Response(403, request=httpx.Request("GET", url))
            return ok(url, params)
        with mock.patch.object(espn.httpx, "get", get), mock.patch.object(espn, "_source", 0):
            self.assertEqual(len(espn.download(12)["events"]), 2)
            espn.download(12)
        self.assertEqual(hosts, ["site.api.espn.com", "site.web.api.espn.com", "site.web.api.espn.com"])

    def test_waits_before_trying_espn_again(self):
        get, calls = up([])
        espn.fetch_week(12)                      # fails, falls back
        with mock.patch.object(espn.httpx, "get", get):
            self.assertTrue(espn.fetch_week(12)["offline"])  # within a minute: saved copy, no request
            self.assertEqual(calls, [])

    def test_backs_off_longer_while_espn_keeps_failing(self):
        get, calls = up([])
        with mock.patch.object(espn.time, "time", lambda: MONDAY_NIGHT):
            espn.fetch_week(12)                  # 1st failure: wait 1 minute
        for wait, failures in ((61, 2), (121, 3), (241, 4), (301, 5), (301, 6)):  # 2, 4, then capped at 5 minutes
            with mock.patch.object(espn.time, "time", lambda: espn._retry_at - 1):
                espn.fetch_week(12)              # not yet: no request
            with mock.patch.object(espn.time, "time", lambda: espn._retry_at):
                before = espn._retry_at
                espn.fetch_week(12)
            self.assertEqual((espn._failures, round(espn._retry_at - before)), (failures, min(2 ** (failures - 1) * 60, 300)))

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
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "_failures", 0), mock.patch.object(espn, "last_error", None),
                        mock.patch.object(espn, "_current", None),
                        mock.patch.object(espn.time, "time", lambda: MONDAY_NIGHT)]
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



class Requests(unittest.TestCase):
    """However many people are on, ESPN sees about one request per week per 30s while games are on, fewer otherwise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "pool.db"),
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "_failures", 0), mock.patch.object(espn, "last_error", None),
                        mock.patch.object(espn, "_current", None)]
        for p in self.patches:
            p.start()
        db.init()
        espn._cache.clear()
        self.now = time.time()
        self.clock = mock.patch.object(espn.time, "time", lambda: self.now)
        self.clock.start()

    def tearDown(self):
        self.clock.stop()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def later(self, seconds):
        self.now += seconds

    def kickoff(self, minutes):
        return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(self.now + minutes * 60))

    def scoreboard(self, *states_kickoffs):
        return [{**espn_event(str(i), st), "date": k} for i, (st, k) in enumerate(states_kickoffs)]

    def test_people_loading_at_once_share_one_request(self):
        self.clock.stop()  # real time: the threads overlap while the first request is out
        get, calls = up(self.scoreboard(("in", "2026-12-06T18:00Z")), delay=.2)
        with mock.patch.object(espn.httpx, "get", get):
            threads = [threading.Thread(target=espn.fetch_week, args=(12,)) for _ in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.clock.start()
        self.assertEqual(len(calls), 1)

    def test_current_week_and_its_number_share_a_copy(self):
        get, calls = up(self.scoreboard(("pre", self.kickoff(600))), week=13)
        with mock.patch.object(espn.httpx, "get", get):
            self.assertEqual(espn.fetch_week()["week"], 13)
            espn.fetch_week(13)
            espn.fetch_week()
        self.assertEqual(len(calls), 1)

    def test_nothing_on_refreshes_every_five_minutes(self):
        get, calls = up(self.scoreboard(("pre", self.kickoff(600))))
        with mock.patch.object(espn.httpx, "get", get):
            espn.fetch_week(12)
            self.later(60)
            espn.fetch_week(12)
            self.assertEqual(len(calls), 1)
            self.later(5 * 60)
            espn.fetch_week(12)
        self.assertEqual(len(calls), 2)

    def test_live_sunday_with_many_people_on(self):
        """30 people polling every 30s for 10 minutes while a game is on: one ESPN request per 30s, not one each."""
        get, calls = up(self.scoreboard(("in", self.kickoff(-60))))
        with mock.patch.object(espn.httpx, "get", get):
            for tick in range(20 * 30):          # 30 people, each on their own 30s cycle, a second apart
                self.later(1)
                espn.fetch_week(12)
        self.assertEqual(len(calls), 20)

    def test_people_use_the_last_copy_while_espn_is_asked(self):
        self.clock.stop()
        espn._cache[12] = (time.time() - 600, {"week": 12, "fetchedAt": 1, "events": self.scoreboard()})  # expired
        get, calls = up(self.scoreboard(("in", "2026-12-06T18:00Z")), delay=.3)
        with mock.patch.object(espn.httpx, "get", get):
            first = threading.Thread(target=espn.fetch_week, args=(12,))
            first.start()
            time.sleep(.05)
            started = time.time()
            self.assertEqual(espn.fetch_week(12)["fetchedAt"], 1)  # the old copy, straight away
            self.assertLess(time.time() - started, .1)
            first.join()
        self.clock.start()
        self.assertEqual(len(calls), 1)

    def test_postponed_game_stops_the_30_second_refresh(self):
        get, calls = up(self.scoreboard(("post", self.kickoff(-300)), ("pre", self.kickoff(-4 * 60))))  # 4h late
        with mock.patch.object(espn.httpx, "get", get):
            espn.fetch_week(12)
            self.later(31)
            espn.fetch_week(12)
        self.assertEqual(len(calls), 1)

    def test_game_on_or_due_refreshes_every_30_seconds(self):
        get, calls = up(self.scoreboard(("pre", self.kickoff(-1)), ("pre", self.kickoff(600))))  # first one due now
        with mock.patch.object(espn.httpx, "get", get):
            espn.fetch_week(12)
            self.later(31)
            espn.fetch_week(12)
        self.assertEqual(len(calls), 2)


class ScoreFixes(unittest.TestCase):
    """An admin's fix wins over ESPN's state and score until it's cleared."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [mock.patch.object(db, "DB_PATH", Path(self.tmp.name) / "pool.db"),
                        mock.patch.object(espn.httpx, "get", down),
                        mock.patch.object(espn, "_retry_at", 0.0), mock.patch.object(espn, "_failures", 0), mock.patch.object(espn, "last_error", None),
                        mock.patch.object(espn, "_current", None),
                        mock.patch.object(espn.time, "time", lambda: MONDAY_NIGHT)]
        for p in self.patches:
            p.start()
        db.init()
        espn._cache.clear()
        db.save_results(12, [event("1", "2026-11-29T18:00Z", "post", "Final"), event("2", "2026-12-01T01:15Z", "in")])

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_fix_a_game_stuck_live(self):
        admin.fix_score("2", admin.ScoreFix(state="post", homeScore=20, awayScore=38))
        e = espn.fetch_week(12)["events"][1]
        self.assertEqual((e["state"], e["scores"], e["detail"], e["overridden"]), ("post", {"home": 20, "away": 38}, "Final", True))
        r = db.get_results()["2"]
        self.assertEqual((r["state"], r["home_score"], r["away_score"]), ("post", 20, 38))

    def test_fixed_week_counts_as_finished(self):
        admin.fix_score("2", admin.ScoreFix(state="post", homeScore=20, awayScore=38))
        get, calls = up([])
        with mock.patch.object(espn.httpx, "get", get):
            self.assertNotIn("offline", espn.fetch_week(12))
        self.assertEqual(calls, [])

    def test_espn_refresh_keeps_the_fix_until_cleared(self):
        admin.fix_score("2", admin.ScoreFix(state="post", homeScore=20, awayScore=38))
        get, _ = up([espn_event("1", "post"), {**espn_event("2", "in")}])  # ESPN still says live, 38-20 the other way
        with mock.patch.object(espn.httpx, "get", get):
            espn.download(12)
        self.assertEqual(db.get_results()["2"]["state"], "post")
        admin.clear_score("2")
        self.assertEqual(db.get_results()["2"]["state"], "in")

    def test_closed_week_skips_espn_and_keeps_the_stuck_game_for_a_fix(self):
        get, calls = up([])
        with mock.patch.object(espn.httpx, "get", get), mock.patch.object(espn.time, "time", lambda: WEDNESDAY):
            data = espn.fetch_week(12)
        self.assertEqual(calls, [])
        self.assertNotIn("offline", data)
        self.assertEqual(data["events"][1]["state"], "in")  # left as saved: an admin fixes it by hand

    def test_live_or_final_needs_both_scores(self):
        with self.assertRaises(HTTPException):
            admin.fix_score("2", admin.ScoreFix(state="post", homeScore=20))
        with self.assertRaises(HTTPException):
            admin.fix_score("nope", admin.ScoreFix(state="post", homeScore=1, awayScore=2))


if __name__ == "__main__":
    unittest.main()
