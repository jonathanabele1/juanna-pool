"""ESPN public scoreboard (carries DraftKings spreads + final scores).

DraftKings' own site blocks automated requests, so we don't hit it directly.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone

import httpx
from fastapi import HTTPException

from . import db, demo
from .deadlines import done_at

ESPN = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard"
# The same scoreboard from other ESPN hosts, tried in turn when one refuses us (cdn wraps it in content.sbData).
# ESPN_RELAY (optional) is a relay on other IPs that forwards to ESPN (see docs/deploy.md); tried first when set.
SOURCES = [u for u in [os.environ.get("ESPN_RELAY"), ESPN,
                       "https://site.web.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
                       "https://cdn.espn.com/core/nfl/scoreboard"] if u]
# ESPN's edge turns away requests that don't look like a browser (httpx's default User-Agent), more so from cloud IPs
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.espn.com/",
}
SEASON = 2026
LIVE_TTL = 30  # seconds; a week with a game on (or past its kickoff) refreshes this often, however many people are on
IDLE_TTL = 5 * 60  # nothing on: lines barely move (matches the picks page's idle refresh)
CURRENT_TTL = 10 * 60  # how long the current week number is trusted before asking ESPN again
RETRY_AFTER = 60  # seconds; after a failed fetch, serve the saved copy this long before trying ESPN again
MAX_RETRY_AFTER = 5 * 60  # that wait doubles with each failure in a row, up to this, so a blocked server doesn't keep knocking
DUE_FOR = 3 * 3600  # a game still "pre" this long after kickoff (postponed, delayed) stops counting as on
TIMEOUT = httpx.Timeout(10, connect=5)  # per source: a hung ESPN host gives way to the next one quickly
SINCE = f"{SEASON}-09-01"  # saved games before this are last season's (week numbers repeat)

_cache: dict = {}  # week -> (fetched_at, data)
_current: tuple[float, int] | None = None  # (when, ESPN's current week): "the current week" shares that week's cache
_locks: dict[int | None, threading.Lock] = {}  # one ESPN request per week at a time; the rest use the last copy
_locks_guard = threading.Lock()
log = logging.getLogger("uvicorn.error")  # shows up in the Railway logs
_retry_at = 0.0
_failures = 0  # failed fetches in a row (for the backoff)
_source = 0  # index into SOURCES of the last one that answered: start there next time
last_error: dict | None = None  # {at (ms), week, error} from the last failed fetch, until one succeeds


def _team(c: dict) -> dict:
    t = c["team"]
    return {
        "abbr": t.get("abbreviation", ""),
        "location": t.get("location", ""),
        "name": t.get("name", ""),
        "logo": t.get("logo"),
        "color": t.get("color"),
        "alternateColor": t.get("alternateColor"),
    }


def _record(c: dict) -> str | None:
    for r in c.get("records") or []:
        if r.get("type") == "total":
            return r.get("summary")
    return None


def _pregame(rec: str | None, result: str) -> str | None:
    """ESPN reports the record *after* a finished game; step back one game to get the record going in."""
    if not rec:
        return rec
    try:
        w, l, *t = [int(x) for x in rec.split("-")]
        t = t[0] if t else 0
        w, l, t = (w - 1, l, t) if result == "w" else (w, l - 1, t) if result == "l" else (w, l, t - 1)
        return f"{w}-{l}" + (f"-{t}" if t else "")
    except ValueError:
        return rec


def _score(c: dict):
    try:
        return int(c.get("score"))
    except (TypeError, ValueError):
        return None


def _live(e: dict, home: dict, away: dict) -> dict | None:
    """Clock, quarter and down-and-distance for a game in progress (whatever ESPN has)."""
    st = e["status"]
    if st["type"]["state"] != "in":
        return None
    sit = e["competitions"][0].get("situation") or {}
    ids = {home["team"]["id"]: home["team"]["abbreviation"], away["team"]["id"]: away["team"]["abbreviation"]}
    period = st.get("period") or 0
    name = st["type"].get("name", "")
    return {
        "period": period,
        "quarter": "OT" if period > 4 else f"Q{period}" if period else "",
        "clock": st.get("displayClock"),
        "halftime": name == "STATUS_HALFTIME",
        "endOfPeriod": name == "STATUS_END_PERIOD",
        "possession": ids.get(sit.get("possession")),
        "down": sit.get("shortDownDistanceText"),
        "spot": sit.get("possessionText"),
        "redZone": bool(sit.get("isRedZone")) and bool(sit.get("possession")),
        "lastPlay": ((sit.get("lastPlay") or {}).get("text") or "").strip() or None,
    }


def _event(e: dict) -> dict:
    comp = e["competitions"][0]
    home = next(c for c in comp["competitors"] if c["homeAway"] == "home")
    away = next(c for c in comp["competitors"] if c["homeAway"] == "away")
    odds = (comp.get("odds") or [None])[0]
    line = None
    if odds:
        fav = None
        if odds.get("homeTeamOdds", {}).get("favorite"):
            fav = home["team"]["abbreviation"]
        elif odds.get("awayTeamOdds", {}).get("favorite"):
            fav = away["team"]["abbreviation"]
        line = {
            "provider": (odds.get("provider") or {}).get("name"),
            "favorite": fav,  # None for pick'em
            "spread": abs(float(odds.get("spread") or 0)),
        }
    st = e["status"]["type"]
    hs, as_ = _score(home), _score(away)
    hrec, arec = _record(home), _record(away)
    if st["state"] == "post" and hs is not None and as_ is not None:
        hres, ares = ("w", "l") if hs > as_ else ("l", "w") if hs < as_ else ("t", "t")
        hrec, arec = _pregame(hrec, hres), _pregame(arec, ares)
    return {
        "id": e["id"],
        "kickoff": e["date"],
        "state": st["state"],  # pre | in | post
        "detail": st.get("shortDetail", ""),
        "live": _live(e, home, away),
        "home": {**_team(home), "record": hrec},
        "away": {**_team(away), "record": arec},
        "scores": {"home": hs, "away": as_},
        "line": line,
    }


def fetch_week(week: int | None = None) -> dict:
    """Events for a week (None = ESPN's current week), with an admin's score fixes on top. Final results are persisted.
    In an admin's test live mode the current week (or a later one) comes back with fake scores (see demo.py)."""
    data = _fetch_week(week)
    data = {**data, "events": db.apply_overrides(data["events"])}
    if demo.active() and data["week"] and data["week"] >= _current_week():
        return demo.scoreboard(data)  # finished weeks stay real
    return data


def _current_week() -> int:
    try:
        return _fetch_week()["week"] or 1
    except HTTPException:
        return 1


def week_done(events: list[dict], now: float | None = None) -> bool:
    """Past Tuesday noon ET after the week's last game (see deadlines.done_at)."""
    at = done_at(e.get("kickoff") for e in events)
    return bool(at) and datetime.fromtimestamp(time.time() if now is None else now, timezone.utc) >= at


def _ttl(events: list[dict], now: float) -> int:
    """LIVE_TTL while a game is on or due to start (ESPN may not have flipped it to live yet), else IDLE_TTL."""
    t, late = (time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(x)) for x in (now, now - DUE_FOR))
    on = any(e["state"] == "in" or (e["state"] == "pre" and late < (e.get("kickoff") or "~") <= t) for e in events)
    return LIVE_TTL if on else IDLE_TTL


def _fresh(week: int | None, now: float) -> dict | None:
    if week is None:
        if _current and now - _current[0] < CURRENT_TTL:
            return _fresh(_current[1], now)
        return None
    hit = _cache.get(week)
    return hit[1] if hit and now - hit[0] < _ttl(hit[1]["events"], now) else None


def _lock(week: int | None) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(week, threading.Lock())


def _fetch_week(week: int | None = None) -> dict:
    now = time.time()
    if hit := _fresh(week, now):
        return hit
    if week is None and _current and now - _current[0] < CURRENT_TTL:
        week = _current[1]  # known current week, its copy expired: fetch it by number
    stored = db.stored_events(week, SINCE) if week else []
    if stored and (all(e["state"] == "post" and e["detail"] for e in stored) or week_done(stored, now)):
        return {"week": week, "fetchedAt": int(now * 1000), "events": stored}  # finished: nothing left to change
    lock = _lock(week)
    if not lock.acquire(blocking=False):  # someone is already asking ESPN: use the copy we have rather than queue
        if last := _cache.get(week or (_current and _current[1])):
            return last[1]
        lock.acquire()
    try:
        if hit := _fresh(week, time.time()):  # someone else fetched it while we waited
            return hit
        if time.time() >= _retry_at:
            try:
                return download(week)
            except httpx.HTTPError:
                pass
    finally:
        lock.release()
    # offline: the schedule and scores we saved last time
    if not week:  # the current week: guess it from the saved schedule
        week = db.stored_current_week(time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(now - 12 * 3600)), SINCE)
        stored = db.stored_events(week, SINCE) if week else []
    if stored:
        return {"week": week, "fetchedAt": int(now * 1000), "events": stored, "offline": True, "error": last_error}
    raise HTTPException(503, f"Could not reach ESPN: {last_error['error'] if last_error else 'unknown error'}")


def _get(params: dict) -> dict:
    """The scoreboard JSON from the first source that answers, starting with the last one that did. Raises
    httpx.HTTPError naming every source's failure when none do."""
    global _source
    errors = []
    for i in [*range(_source, len(SOURCES)), *range(_source)]:
        url = SOURCES[i]
        cdn = "cdn.espn.com" in url
        try:
            r = httpx.get(url, params={**params, "xhr": 1} if cdn else params, headers=HEADERS, timeout=TIMEOUT)
            r.raise_for_status()
            j = r.json()
            j = j["content"]["sbData"] if cdn else j
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            errors.append(f"{httpx.URL(url).host}: {type(exc).__name__}: {exc}")
            continue
        if i != _source:
            log.warning("ESPN: now using %s", httpx.URL(url).host)
        _source = i
        return j
    raise httpx.HTTPError(" | ".join(errors))


def download(week: int | None = None) -> dict:
    """A week straight from ESPN (None = the current week), saved and cached. Raises httpx.HTTPError when ESPN can't be
    reached on any source; until the backoff passes, other requests then use the saved copy instead of trying again."""
    global _retry_at, _failures, last_error, _current
    now = time.time()
    # with no week, ask for the current scoreboard: dates=SEASON alone returns ~100 games across the calendar year
    params = {"dates": SEASON, "seasontype": 2, "week": week} if week else {}
    try:
        j = _get(params)
    except httpx.HTTPError as exc:
        _failures += 1
        _retry_at = now + min(RETRY_AFTER * 2 ** (_failures - 1), MAX_RETRY_AFTER)
        last_error = {"at": int(now * 1000), "week": week, "error": str(exc)}
        log.warning("ESPN fetch failed (week %s): %s", week, last_error["error"])
        raise
    _retry_at, _failures, last_error = 0, 0, None
    number = (j.get("week") or {}).get("number") or week
    data = {
        "week": number,
        "fetchedAt": int(now * 1000),
        "events": [_event(e) for e in j.get("events", [])],
    }
    if number:
        _cache[number] = (now, data)
        if week is None:
            _current = (now, number)
        db.save_results(number, data["events"])
    return data
