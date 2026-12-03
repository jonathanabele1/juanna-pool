"""SQLite persistence. One file: $POOL_DATA_DIR/pool.db (default backend/data/pool.db).

weeks  = the week's lines (one copy, admin-owned) + the sheet image + deadline overrides
picks  = each user's pick/points per game, keyed by game (see game_key)
"""
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path

from . import demo

DATA = Path(os.environ.get("POOL_DATA_DIR") or Path(__file__).parent / "data")
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "pool.db"

USER_FIELDS = ("status", "pick", "points")  # "status" (email/sent/skip) is legacy: read, never written
PICK_FIELDS = ("pick", "points")
# computed per request, never stored with the lines
VOLATILE_FIELDS = (*USER_FIELDS, "deadline", "pastDue", "locked", "kept")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  display_name TEXT NOT NULL DEFAULT '',
  password_hash TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  hidden INTEGER NOT NULL DEFAULT 0,  -- left out of the league (standings, pool, player list): test accounts
  mail_app TEXT NOT NULL DEFAULT '',  -- how "Send picks" opens their email: gmail / outlook / default
  mail_from TEXT NOT NULL DEFAULT '', -- their Gmail address, so desktop Gmail opens the right account
  team_name TEXT NOT NULL DEFAULT '', -- their pool team name, for the picks email
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- a user is an admin when they have a row here
CREATE TABLE IF NOT EXISTS admins (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  added_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS weeks (
  week INTEGER PRIMARY KEY,
  games TEXT NOT NULL DEFAULT '[]',
  image BLOB,
  image_type TEXT,
  deadlines TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS picks (
  user_id INTEGER NOT NULL,
  week INTEGER NOT NULL,
  picks TEXT NOT NULL DEFAULT '{}',
  label TEXT NOT NULL DEFAULT '',
  adjustment INTEGER NOT NULL DEFAULT 0,
  adj_note TEXT NOT NULL DEFAULT '',
  unlocked INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL DEFAULT (datetime('now')),
  PRIMARY KEY (user_id, week)
);
CREATE TABLE IF NOT EXISTS settings (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
  abbr TEXT PRIMARY KEY,
  location TEXT, name TEXT, logo TEXT, color TEXT, alternate_color TEXT
);
CREATE TABLE IF NOT EXISTS results (
  event_id TEXT PRIMARY KEY,
  week INTEGER,
  state TEXT,
  home_abbr TEXT, away_abbr TEXT,
  home_score INTEGER, away_score INTEGER,
  kickoff TEXT,
  line TEXT,  -- JSON {favorite, spread}: the market line, last seen before kickoff (ESPN drops it once a game starts)
  live TEXT,  -- JSON clock / possession / field position while the game is on (espn._live), else NULL
  detail TEXT,  -- ESPN's short status ("Final", "Final/OT"); NULL on rows saved before it was kept
  home_record TEXT, away_record TEXT  -- each team's record going into the game
);
-- an admin's fix for a game ESPN has wrong or stuck (e.g. still live after it ended): wins over ESPN until cleared
CREATE TABLE IF NOT EXISTS score_overrides (
  event_id TEXT PRIMARY KEY,
  state TEXT NOT NULL,  -- pre | in | post
  home_score INTEGER, away_score INTEGER,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
-- DraftKings public betting splits, last seen before kickoff
CREATE TABLE IF NOT EXISTS splits (
  event_id TEXT PRIMARY KEY,
  data TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys = ON")
    return c


def _norm(s) -> str:
    return re.sub(r"[^a-z]", "", (s or "").lower())


def game_key(g: dict) -> str:
    """Stable id for a game on the sheet: the ESPN event when matched, else the sheet's team names."""
    return f"ev:{g['eventId']}" if g.get("eventId") else f"nm:{_norm(g.get('fav'))}|{_norm(g.get('dog'))}"


def _columns(c, table: str) -> set[str]:
    return {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}


def _migrate_single_user(c) -> None:
    """Pre-login databases kept lines and picks together in weeks.games. Split them; the picks go to user 1
    (the first admin, created by bootstrap_admin), and the sheet images move from files into the DB."""
    shutil.copy2(DB_PATH, DATA / "pool.pre-accounts.db")
    c.execute("ALTER TABLE weeks RENAME TO weeks_legacy")
    c.executescript(SCHEMA)
    for r in c.execute("SELECT * FROM weeks_legacy").fetchall():
        games = json.loads(r["games"])
        lines = [{k: v for k, v in g.items() if k not in VOLATILE_FIELDS} for g in games]
        picks = {game_key(g): {k: g[k] for k in USER_FIELDS if k in g} for g in games}
        img = next((DATA / "images").glob(f"week-{r['week']}.*"), None) if r["image_type"] else None
        c.execute("INSERT INTO weeks (week, games, image, image_type, updated_at) VALUES (?,?,?,?,?)",
                  (r["week"], json.dumps(lines), img.read_bytes() if img else None,
                   r["image_type"] if img else None, r["updated_at"]))
        if games:
            c.execute("INSERT INTO picks (user_id, week, picks, label, adjustment, adj_note, updated_at) "
                      "VALUES (1,?,?,?,?,?,?)",
                      (r["week"], json.dumps(picks), r["label"], r["adjustment"], r["adj_note"], r["updated_at"]))
    c.execute("DROP TABLE weeks_legacy")


def init() -> None:
    with conn() as c:
        if "adj_note" in _columns(c, "weeks"):
            _migrate_single_user(c)
        c.executescript(SCHEMA)
        if "is_admin" in _columns(c, "users"):  # admin flag moved to its own table
            c.execute("INSERT OR IGNORE INTO admins (user_id) SELECT id FROM users WHERE is_admin=1")
            c.execute("ALTER TABLE users DROP COLUMN is_admin")
        if "hidden" not in _columns(c, "users"):
            c.execute("ALTER TABLE users ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
        for col in ("mail_app", "mail_from", "team_name"):
            if col not in _columns(c, "users"):
                c.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        if "kickoff" not in _columns(c, "results"):
            c.execute("ALTER TABLE results ADD COLUMN kickoff TEXT")
        for col in ("line", "live", "detail", "home_record", "away_record"):
            if col not in _columns(c, "results"):
                c.execute(f"ALTER TABLE results ADD COLUMN {col} TEXT")
        if "alternate_color" not in _columns(c, "teams"):
            c.execute("ALTER TABLE teams ADD COLUMN alternate_color TEXT")


init()


# ---------------- users + sessions ----------------

USER_SQL = "SELECT u.*, EXISTS (SELECT 1 FROM admins a WHERE a.user_id = u.id) AS is_admin FROM users u"


def _user_row(r) -> dict | None:
    if not r:
        return None
    return {"id": r["id"], "username": r["username"], "displayName": r["display_name"] or r["username"],
            "isAdmin": bool(r["is_admin"]), "active": bool(r["active"]), "hidden": bool(r["hidden"]),
            "teamName": r["team_name"], "createdAt": r["created_at"]}


def count_users() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def create_user(username: str, display_name: str, password_hash: str, is_admin: bool = False) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO users (username, display_name, password_hash) VALUES (?,?,?)",
                        (username, display_name, password_hash))
        if is_admin:
            c.execute("INSERT INTO admins (user_id) VALUES (?)", (cur.lastrowid,))
        return _user_row(c.execute(f"{USER_SQL} WHERE u.id=?", (cur.lastrowid,)).fetchone())


def get_user(user_id: int) -> dict | None:
    with conn() as c:
        return _user_row(c.execute(f"{USER_SQL} WHERE u.id=?", (user_id,)).fetchone())


def get_login(username: str) -> tuple[dict, str] | None:
    """(user, password_hash) for a login attempt."""
    with conn() as c:
        r = c.execute(f"{USER_SQL} WHERE u.username=?", (username,)).fetchone()
    return (_user_row(r), r["password_hash"]) if r else None


def get_password_hash(user_id: int) -> str | None:
    with conn() as c:
        r = c.execute("SELECT password_hash FROM users WHERE id=?", (user_id,)).fetchone()
    return r["password_hash"] if r else None


def list_users() -> list[dict]:
    with conn() as c:
        return [_user_row(r) for r in c.execute(f"{USER_SQL} ORDER BY u.display_name COLLATE NOCASE, u.username")]


def update_user(user_id: int, is_admin: bool | None = None, **fields) -> dict | None:
    cols = ("display_name", "password_hash", "active", "hidden")
    sets = [(k, int(v) if isinstance(v, bool) else v) for k, v in fields.items() if k in cols and v is not None]
    with conn() as c:
        if sets:
            c.execute(f"UPDATE users SET {', '.join(f'{k}=?' for k, _ in sets)} WHERE id=?",
                      [v for _, v in sets] + [user_id])
        if is_admin is True:
            c.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
        elif is_admin is False:
            c.execute("DELETE FROM admins WHERE user_id=?", (user_id,))
        return _user_row(c.execute(f"{USER_SQL} WHERE u.id=?", (user_id,)).fetchone())


def get_mail_prefs(user_id: int) -> dict:
    """Kept out of _user_row: user rows go to other players, and these are only for the user themselves."""
    with conn() as c:
        r = c.execute("SELECT mail_app, mail_from, team_name FROM users WHERE id=?", (user_id,)).fetchone()
    return ({"app": r["mail_app"], "sender": r["mail_from"], "teamName": r["team_name"]} if r
            else {"app": "", "sender": "", "teamName": ""})


def set_mail_prefs(user_id: int, app: str, sender: str, team_name: str) -> None:
    with conn() as c:
        c.execute("UPDATE users SET mail_app=?, mail_from=?, team_name=? WHERE id=?", (app, sender, team_name, user_id))


def delete_user(user_id: int) -> None:
    """The account and everything of theirs: picks and sessions (their admin row goes with the user)."""
    with conn() as c:
        c.execute("DELETE FROM picks WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        c.execute("DELETE FROM users WHERE id=?", (user_id,))


def create_session(token_hash: str, user_id: int, expires_at: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < datetime('now')")
        c.execute("INSERT INTO sessions VALUES (?,?,?)", (token_hash, user_id, expires_at))


def session_user(token_hash: str) -> dict | None:
    with conn() as c:
        r = c.execute(f"""{USER_SQL} JOIN sessions s ON s.user_id = u.id
                          WHERE s.token_hash=? AND s.expires_at > datetime('now') AND u.active=1""",
                      (token_hash,)).fetchone()
    return _user_row(r)


def delete_session(token_hash: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))


def delete_user_sessions(user_id: int, keep: str | None = None) -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE user_id=? AND token_hash IS NOT ?", (user_id, keep))


# ---------------- weeks (lines) ----------------

def _week_row(r) -> dict:
    return {
        "week": r["week"],
        "games": json.loads(r["games"]),
        "hasImage": bool(r["image_type"]),
        "deadlines": json.loads(r["deadlines"] or "{}"),
        "updatedAt": r["updated_at"],
    }


def get_week(n: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT week, games, image_type, deadlines, updated_at FROM weeks WHERE week=?", (n,)).fetchone()
    return _week_row(r) if r else None


def list_weeks() -> list[dict]:
    with conn() as c:
        return [_week_row(r) for r in c.execute(
            "SELECT week, games, image_type, deadlines, updated_at FROM weeks ORDER BY week")]


def _remap(old: list[dict], new: list[dict]) -> dict[str, str]:
    """Old game key -> new key, so picks survive the admin fixing names or matching a game to ESPN."""
    out = {}
    for n in new:
        nk = game_key(n)
        for o in old:
            same_event = o.get("eventId") and o.get("eventId") == n.get("eventId")
            same_names = _norm(o.get("fav")) == _norm(n.get("fav")) and _norm(o.get("dog")) == _norm(n.get("dog"))
            if (same_event or same_names) and game_key(o) != nk:
                out[game_key(o)] = nk
    return out


def save_lines(n: int, games: list[dict]) -> None:
    lines = [{k: v for k, v in g.items() if k not in VOLATILE_FIELDS} for g in games]
    with conn() as c:
        r = c.execute("SELECT games FROM weeks WHERE week=?", (n,)).fetchone()
        moves = _remap(json.loads(r["games"]), lines) if r else {}
        c.execute("""INSERT INTO weeks (week, games, updated_at) VALUES (?,?, datetime('now'))
                     ON CONFLICT(week) DO UPDATE SET games=excluded.games, updated_at=datetime('now')""",
                  (n, json.dumps(lines)))
        if moves:
            for p in c.execute("SELECT user_id, picks FROM picks WHERE week=?", (n,)).fetchall():
                picks = json.loads(p["picks"])
                for old, new in moves.items():
                    if old in picks and new not in picks:
                        picks[new] = picks.pop(old)
                c.execute("UPDATE picks SET picks=? WHERE user_id=? AND week=?", (json.dumps(picks), p["user_id"], n))


def set_image(n: int, data: bytes, content_type: str) -> None:
    with conn() as c:
        c.execute("INSERT INTO weeks (week) VALUES (?) ON CONFLICT(week) DO NOTHING", (n,))
        c.execute("UPDATE weeks SET image=?, image_type=? WHERE week=?", (data, content_type, n))


def get_image(n: int) -> tuple[bytes, str] | None:
    with conn() as c:
        r = c.execute("SELECT image, image_type FROM weeks WHERE week=?", (n,)).fetchone()
    return (r["image"], r["image_type"]) if r and r["image"] else None


def set_deadline_overrides(n: int, overrides: dict) -> None:
    with conn() as c:
        c.execute("INSERT INTO weeks (week) VALUES (?) ON CONFLICT(week) DO NOTHING", (n,))
        c.execute("UPDATE weeks SET deadlines=? WHERE week=?", (json.dumps(overrides), n))


def delete_week(n: int) -> None:
    """Removes the lines and sheet for everyone (picks stay, in case the sheet is re-uploaded)."""
    with conn() as c:
        c.execute("UPDATE weeks SET games='[]', image=NULL, image_type=NULL WHERE week=?", (n,))


# ---------------- picks ----------------

def _picks_row(r) -> dict:
    return {
        "userId": r["user_id"],
        "week": r["week"],
        "picks": json.loads(r["picks"]),
        "label": r["label"],
        "adjustment": r["adjustment"],
        "adjNote": r["adj_note"],
        "unlocked": bool(r["unlocked"]),
        "updatedAt": r["updated_at"],
    }


def _shown(rows: list[dict]) -> list[dict]:
    """In an admin's test live mode, other players' picks on games that haven't really started are made up."""
    if demo.active():
        real = get_results(real=True)
        for r in rows:
            r["picks"] = demo.picks(r["userId"], r["picks"], real)
    return rows


def get_picks(user_id: int, n: int) -> dict | None:
    with conn() as c:
        r = c.execute("SELECT * FROM picks WHERE user_id=? AND week=?", (user_id, n)).fetchone()
    return _shown([_picks_row(r)])[0] if r else None


def user_picks(user_id: int) -> dict[int, dict]:
    with conn() as c:
        rows = [_picks_row(r) for r in c.execute("SELECT * FROM picks WHERE user_id=?", (user_id,))]
    return {r["week"]: r for r in _shown(rows)}


def week_picks(n: int) -> dict[int, dict]:
    with conn() as c:
        rows = [_picks_row(r) for r in c.execute("SELECT * FROM picks WHERE week=?", (n,))]
    return {r["userId"]: r for r in _shown(rows)}


def save_picks(user_id: int, n: int, picks: dict, label: str, adjustment: int | None = None,
               adj_note: str | None = None) -> None:
    with conn() as c:
        c.execute("""INSERT INTO picks (user_id, week, picks, label, updated_at) VALUES (?,?,?,?, datetime('now'))
                     ON CONFLICT(user_id, week) DO UPDATE SET picks=excluded.picks, label=excluded.label,
                       updated_at=datetime('now')""",
                  (user_id, n, json.dumps(picks), label))
        if adjustment is not None:
            c.execute("UPDATE picks SET adjustment=?, adj_note=? WHERE user_id=? AND week=?",
                      (adjustment, adj_note or "", user_id, n))


def set_pick_admin(user_id: int, n: int, adjustment: int, adj_note: str) -> None:
    with conn() as c:
        c.execute("INSERT INTO picks (user_id, week) VALUES (?,?) ON CONFLICT DO NOTHING", (user_id, n))
        c.execute("UPDATE picks SET adjustment=?, adj_note=? WHERE user_id=? AND week=?",
                  (adjustment, adj_note, user_id, n))


def delete_picks(user_id: int, n: int) -> None:
    with conn() as c:
        c.execute("DELETE FROM picks WHERE user_id=? AND week=?", (user_id, n))


# ---------------- settings ----------------

def get_setting(key: str, default: str = "") -> str:
    with conn() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key: str, value: str) -> None:
    with conn() as c:
        c.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def league_emails() -> dict[int, str]:
    """Where each week's picks email goes (the league's address changes week to week): week -> address."""
    return {int(k): v for k, v in json.loads(get_setting("league_emails", "{}")).items()}


def set_league_emails(by_week: dict[int, str]) -> None:
    set_setting("league_emails", json.dumps({str(k): v for k, v in sorted(by_week.items()) if v}))


# ---------------- ESPN cache ----------------

def save_results(week: int, events: list[dict]) -> None:
    rows = [
        (e["id"], week, e["state"], e["home"]["abbr"], e["away"]["abbr"],
         e["scores"]["home"], e["scores"]["away"], e.get("kickoff"),
         json.dumps(e["line"]) if e["state"] == "pre" and e.get("line") else None,
         json.dumps(e["live"]) if e.get("live") else None,
         e.get("detail") or "", e["home"].get("record"), e["away"].get("record"))
        for e in events
    ]
    teams = {t["abbr"]: (t["abbr"], t["location"], t["name"], t["logo"], t["color"], t.get("alternateColor"))
             for e in events for t in (e["home"], e["away"]) if t["abbr"]}
    with conn() as c:
        c.executemany("""INSERT INTO results
                         (event_id, week, state, home_abbr, away_abbr, home_score, away_score, kickoff, line, live,
                          detail, home_record, away_record)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                         ON CONFLICT(event_id) DO UPDATE SET
                           week=excluded.week, state=excluded.state, home_abbr=excluded.home_abbr,
                           away_abbr=excluded.away_abbr, home_score=excluded.home_score,
                           away_score=excluded.away_score, kickoff=excluded.kickoff,
                           line=COALESCE(excluded.line, results.line), live=excluded.live, detail=excluded.detail,
                           home_record=excluded.home_record, away_record=excluded.away_record""", rows)
        # drop the week label from games an older bug filed under this week (results stay, keyed by event)
        ids = [e["id"] for e in events]
        c.execute(f"UPDATE results SET week=NULL WHERE week=? AND event_id NOT IN ({','.join('?' * len(ids))})",
                  [week, *ids])
        c.executemany("INSERT OR REPLACE INTO teams (abbr, location, name, logo, color, alternate_color) VALUES (?,?,?,?,?,?)",
                      teams.values())


def get_results(real: bool = False) -> dict[str, dict]:
    """Every game's last-known state and score, with an admin's fixes on top (and an admin's fake scores in test live
    mode, unless `real`)."""
    with conn() as c:
        rows = {r["event_id"]: {**dict(r), "line": json.loads(r["line"] or "null"), "live": json.loads(r["live"] or "null")}
                for r in c.execute("SELECT * FROM results")}
        for o in c.execute("SELECT * FROM score_overrides"):
            if o["event_id"] in rows:
                rows[o["event_id"]].update(state=o["state"], home_score=o["home_score"], away_score=o["away_score"],
                                           live=None, overridden=True)
    return rows if real else demo.results(rows)


# ---------------- admin score fixes ----------------

def score_overrides() -> dict[str, dict]:
    with conn() as c:
        return {r["event_id"]: dict(r) for r in c.execute("SELECT * FROM score_overrides")}


def apply_overrides(events: list[dict]) -> list[dict]:
    """Events (fetch_week's shape) with an admin's fixed state and score in place of ESPN's."""
    fixes = score_overrides()
    if not fixes:
        return events
    out = []
    for e in events:
        o = fixes.get(e["id"])
        if o:
            detail = e["detail"] if o["state"] == e["state"] else "Final" if o["state"] == "post" else ""
            e = {**e, "state": o["state"], "detail": detail, "live": None, "overridden": True,
                 "scores": {"home": o["home_score"], "away": o["away_score"]}}
        out.append(e)
    return out


def set_score_override(event_id: str, state: str, home: int | None, away: int | None) -> None:
    with conn() as c:
        c.execute("""INSERT INTO score_overrides (event_id, state, home_score, away_score) VALUES (?,?,?,?)
                     ON CONFLICT(event_id) DO UPDATE SET state=excluded.state, home_score=excluded.home_score,
                       away_score=excluded.away_score, updated_at=datetime('now')""", (event_id, state, home, away))


def clear_score_override(event_id: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM score_overrides WHERE event_id=?", (event_id,))


def kickoffs(week: int) -> dict[str, str]:
    with conn() as c:
        return {r["event_id"]: r["kickoff"] for r in c.execute(
            "SELECT event_id, kickoff FROM results WHERE week=? AND kickoff IS NOT NULL", (week,))}


def stored_events(week: int, since: str) -> list[dict]:
    """A week's games as last fetched from ESPN (with an admin's fixes), in fetch_week's event shape. `detail` is "" on
    rows saved before it was kept (and on games not started), so a finished week only counts as complete once it's been
    saved again (or an admin marks the game final)."""
    with conn() as c:
        rows = c.execute("""SELECT r.*, h.location AS h_loc, h.name AS h_name, h.logo AS h_logo, h.color AS h_color,
                                   h.alternate_color AS h_alt, a.location AS a_loc, a.name AS a_name, a.logo AS a_logo,
                                   a.color AS a_color, a.alternate_color AS a_alt
                            FROM results r LEFT JOIN teams h ON h.abbr = r.home_abbr LEFT JOIN teams a ON a.abbr = r.away_abbr
                            WHERE r.week=? AND r.kickoff >= ? ORDER BY r.kickoff""", (week, since)).fetchall()
    team = lambda r, p: {"abbr": r[f"{'home' if p == 'h' else 'away'}_abbr"], "location": r[f"{p}_loc"] or "",
                         "name": r[f"{p}_name"] or r[f"{'home' if p == 'h' else 'away'}_abbr"], "logo": r[f"{p}_logo"],
                         "color": r[f"{p}_color"], "alternateColor": r[f"{p}_alt"],
                         "record": r[f"{'home' if p == 'h' else 'away'}_record"]}
    return apply_overrides([{"id": r["event_id"], "kickoff": r["kickoff"], "state": r["state"], "detail": r["detail"] or "",
                             "live": None, "home": team(r, "h"), "away": team(r, "a"),
                             "scores": {"home": r["home_score"], "away": r["away_score"]},
                             "line": json.loads(r["line"]) if r["line"] else None} for r in rows])


def stored_current_week(now: str, since: str) -> int | None:
    """The week of the first game kicking off at `now` or later (the caller sets it about half a day back, so a game
    night stays its own week), else the season's last saved week: ESPN's current week, as best the saved schedule
    can tell while ESPN is unreachable."""
    with conn() as c:
        r = c.execute("""SELECT week FROM results WHERE week IS NOT NULL AND kickoff >= ? AND kickoff >= ?
                         ORDER BY kickoff LIMIT 1""", (now, since)).fetchone()
        r = r or c.execute("SELECT MAX(week) AS week FROM results WHERE week IS NOT NULL AND kickoff >= ?",
                           (since,)).fetchone()
    return r["week"] if r else None


def save_splits(by_event: dict[str, dict]) -> None:
    with conn() as c:
        c.executemany("""INSERT INTO splits (event_id, data, updated_at) VALUES (?,?, datetime('now'))
                         ON CONFLICT(event_id) DO UPDATE SET data=excluded.data, updated_at=datetime('now')""",
                      [(eid, json.dumps(d)) for eid, d in by_event.items()])


def get_splits(event_ids: list[str] | None = None) -> dict[str, dict]:
    with conn() as c:
        if event_ids is None:
            rows = c.execute("SELECT * FROM splits").fetchall()
        else:
            rows = c.execute(f"SELECT * FROM splits WHERE event_id IN ({','.join('?' * len(event_ids))})",
                             event_ids).fetchall()
    return {r["event_id"]: {**json.loads(r["data"]), "updatedAt": r["updated_at"]} for r in rows}


def get_teams() -> dict[str, dict]:
    with conn() as c:
        return {r["abbr"]: dict(r) for r in c.execute("SELECT * FROM teams")}


# ---------------- backup / restore ----------------

def backup_to(path: Path) -> None:
    with conn() as src, sqlite3.connect(path) as dst:
        src.backup(dst)


def restore_from(path: Path) -> None:
    """Replace the live database with an uploaded backup (validated first)."""
    with sqlite3.connect(path) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "weeks" not in tables:
            raise ValueError("That file isn't a pool backup")
    shutil.copy2(DB_PATH, DATA / "pool.before-restore.db")
    os.replace(path, DB_PATH)
    init()
