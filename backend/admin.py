"""Admin-only API: accounts, deadline overrides, per-player adjustments/unlocks, league email addresses,
announcement, backup/restore."""
import sqlite3
import tempfile
from datetime import date
from pathlib import Path

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import auth, db, espn
from .weeks import deadline_info, has_picks, merge, scored

router = APIRouter(prefix="/api/admin", dependencies=[Depends(auth.admin_user)])


class NewUser(BaseModel):
    username: str
    displayName: str = ""
    password: str
    isAdmin: bool = False


class UserPatch(BaseModel):
    displayName: str | None = None
    password: str | None = None
    isAdmin: bool | None = None
    active: bool | None = None
    hidden: bool | None = None  # left out of the league (standings, pool, player list)


class PickPatch(BaseModel):
    adjustment: int = 0
    adjNote: str = ""


class Overrides(BaseModel):
    overrides: dict[str, str | None]  # deadline group id (ET date) -> ISO time, or null to go back to automatic


class Announcement(BaseModel):
    text: str = ""


class LeagueEmails(BaseModel):
    emails: dict[int, str]  # week -> where that week's picks go; blank clears it


class ScoreFix(BaseModel):
    state: str  # pre | in | post
    homeScore: int | None = None
    awayScore: int | None = None


class Signup(BaseModel):
    open: bool = True
    code: str = ""


# ---------------- users ----------------

@router.get("/users")
def users():
    return db.list_users()


@router.post("/users")
def create_user(body: NewUser):
    username = auth.validate_username(body.username)
    auth.validate_password(body.password)
    try:
        return db.create_user(username, body.displayName.strip() or username, auth.hash_password(body.password),
                              body.isAdmin)
    except sqlite3.IntegrityError:
        raise HTTPException(400, f"“{username}” is already taken")


@router.patch("/users/{user_id}")
def update_user(user_id: int, body: UserPatch, me: dict = Depends(auth.current_user)):
    if not db.get_user(user_id):
        raise HTTPException(404, "No such user")
    if user_id == me["id"] and (body.isAdmin is False or body.active is False):
        raise HTTPException(400, "You can't remove your own admin access or deactivate yourself")
    pw = None
    if body.password is not None:
        auth.validate_password(body.password)
        pw = auth.hash_password(body.password)
    user = db.update_user(user_id, display_name=(body.displayName or "").strip() or None, password_hash=pw,
                          is_admin=body.isAdmin, active=body.active, hidden=body.hidden)
    if (pw or body.active is False) and user_id != me["id"]:
        db.delete_user_sessions(user_id)  # signs them out everywhere
    return user


@router.delete("/users/{user_id}")
def delete_user(user_id: int, me: dict = Depends(auth.current_user)):
    if user_id == me["id"]:
        raise HTTPException(400, "You can't delete your own account")
    if not db.get_user(user_id):
        raise HTTPException(404, "No such user")
    db.delete_user(user_id)
    return {"ok": True}


# ---------------- weeks ----------------

@router.get("/weeks/{n}")
def week_overview(n: int):
    """Every player's status for the week: saved?, points used, adjustment."""
    w = db.get_week(n)
    info = deadline_info(n, w)
    lines = w["games"] if w else []
    picks = db.week_picks(n)
    board = db.stored_events(n, espn.SINCE)
    players = []
    for u in db.list_users():
        p = picks.get(u["id"])
        row = {"user": u, "saved": has_picks(p), "adjustment": p["adjustment"] if p else 0,
               "adjNote": p["adjNote"] if p else "",
               "updatedAt": p["updatedAt"] if p else None, "total": None, "picked": 0, "score": None}
        if lines and has_picks(p):
            games = merge(lines, p, info, only_saved=True)
            chosen = [g for g in games if g.get("pick")]
            s = scored(n, games, p["adjustment"])
            row.update(total=sum(int(g["points"]) for g in chosen), picked=len(chosen),
                       score=s["score"] if s["wins"] + s["losses"] + s["pushes"] else None)
        if u["active"] or p:
            players.append(row)
    return {"week": n, "games": len(lines), "hasImage": bool(w and w["hasImage"]),
            "deadlines": info["groups"], "players": players, "espnError": espn.last_error,
            "done": espn.week_done(board),  # past Tuesday noon ET: scores come from the database, not ESPN
            "scoreboard": [{"id": e["id"], "kickoff": e["kickoff"], "state": e["state"], "scores": e["scores"],
                            "overridden": bool(e.get("overridden")),
                            "home": {k: e["home"][k] for k in ("abbr", "name")},
                            "away": {k: e["away"][k] for k in ("abbr", "name")}}
                           for e in board]}


@router.post("/weeks/{n}/scores")
def repull_scores(n: int):
    """Fetch the week from ESPN now, past the cache and the saved copy, and save it. A failure comes back as
    {ok: false, error} (not an error status, which Cloudflare would swap for its own page)."""
    try:
        events = espn.download(n)["events"]
    except httpx.HTTPError:
        return {"ok": False, "error": espn.last_error["error"]}
    states = [e["state"] for e in events]
    return {"ok": True, "games": len(events), "final": states.count("post"), "live": states.count("in")}


@router.put("/games/{event_id}/score")
def fix_score(event_id: str, body: ScoreFix):
    """Set a game's state and score by hand (kept over ESPN's until cleared)."""
    if body.state not in ("pre", "in", "post"):
        raise HTTPException(400, "State must be pre, in or post")
    if body.state == "pre":
        body.homeScore = body.awayScore = None
    elif body.homeScore is None or body.awayScore is None or min(body.homeScore, body.awayScore) < 0:
        raise HTTPException(400, "A live or final game needs both scores (0 or more)")
    if event_id not in db.get_results(real=True):
        raise HTTPException(404, "No such game")
    db.set_score_override(event_id, body.state, body.homeScore, body.awayScore)
    return {"ok": True}


@router.delete("/games/{event_id}/score")
def clear_score(event_id: str):
    """Back to ESPN's state and score for this game."""
    db.clear_score_override(event_id)
    return {"ok": True}


@router.put("/weeks/{n}/deadlines")
def set_deadlines(n: int, body: Overrides):
    w = db.get_week(n)
    current = dict((w or {}).get("deadlines") or {})
    for k, v in body.overrides.items():
        if v:
            current[k] = v
        else:
            current.pop(k, None)
    db.set_deadline_overrides(n, current)
    return deadline_info(n)["groups"]


@router.patch("/picks/{user_id}/{n}")
def set_pick(user_id: int, n: int, body: PickPatch):
    if not db.get_user(user_id):
        raise HTTPException(404, "No such user")
    db.set_pick_admin(user_id, n, body.adjustment, body.adjNote.strip())
    return {"ok": True}


@router.delete("/weeks/{n}/lines")
def delete_lines(n: int):
    db.delete_week(n)
    return {"ok": True}


# ---------------- site ----------------

@router.get("/league-emails")
def get_league_emails():
    return db.league_emails()


@router.put("/league-emails")
def set_league_emails(body: LeagueEmails):
    if any(not 1 <= n <= 22 for n in body.emails):
        raise HTTPException(400, "Weeks run 1–22")
    db.set_league_emails({n: auth.validate_email(e) for n, e in body.emails.items() if e.strip()})
    return db.league_emails()


@router.put("/announcement")
def set_announcement(body: Announcement):
    db.set_setting("announcement", body.text.strip())
    return {"text": body.text.strip()}


@router.get("/signup")
def get_signup():
    return auth.signup_settings()


@router.put("/signup")
def set_signup(body: Signup):
    db.set_setting("signup_open", "1" if body.open else "0")
    db.set_setting("signup_code", body.code.strip())
    return auth.signup_settings()


@router.get("/backup")
def backup(tasks: BackgroundTasks):
    tmp = Path(tempfile.mkstemp(suffix=".db")[1])
    db.backup_to(tmp)
    tasks.add_task(tmp.unlink, missing_ok=True)
    return FileResponse(tmp, media_type="application/octet-stream",
                        filename=f"pool-backup-{date.today().isoformat()}.db")


@router.post("/restore")
async def restore(request: Request):
    data = await request.body()
    if not data.startswith(b"SQLite format 3\x00"):
        raise HTTPException(400, "That file isn't a pool backup (.db)")
    tmp = db.DATA / "restore-upload.db"
    tmp.write_bytes(data)
    try:
        db.restore_from(tmp)
    except (ValueError, sqlite3.DatabaseError) as exc:
        tmp.unlink(missing_ok=True)
        raise HTTPException(400, str(exc))
    auth.bootstrap_admin()
    return {"ok": True}
