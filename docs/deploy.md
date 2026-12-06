# Accounts & Deployment

## How accounts work
- Players create their own account from the login page ("Create an account"). In **Admin → Accounts** you can
  require a **join code** (send it along with the link so strangers can't sign up) or close sign-ups entirely.
  Admins can also add players by hand and reset passwords.
- Admins are listed in their own `admins` table (`user_id` → `users.id`); a user is an admin when they have a row
  there. Promote/demote from **Admin → Accounts**.
- Admins: post the week's lines (upload the sheet on the Picks tab; saving posts it for everyone), override deadlines,
  set per-player adjustments/penalties, set each week's league email address (for the Send picks button),
  manage accounts and sign-ups,
  post an announcement, and download/restore backups.
- Regular players: make and save their own picks, send their picks email, see their own stats.

## Deadlines
Worked out from ESPN kickoff times (ET): one hour before the first game of each day. Sunday + Monday games are due
together at noon Sunday, or earlier if a Sunday game (e.g. London) kicks off before 1 PM. They are reminders only:
the site is for tracking, so picks stay editable after they're due (games still unsent show "Past due"). Change any
day's time in **Admin → Week → Pick deadlines**.

## Admin mode
Admins get an **Admin mode** switch next to their name. Turn it off to see and use the site exactly as a regular
player does (no Admin tab, no sheet upload, no line editing).

## Running locally
```sh
npm install && pip install -r backend/requirements.txt
python3 -m backend.manage create-user <you> --admin   # first time only
npm start                                              # API on :8000, site on :5173
```
The first user created gets the picks from the pre-accounts database (it is migrated automatically on first start;
the original is kept as `backend/data/pool.pre-accounts.db`).

## Railway
1. Push this repo to GitHub (private is fine).
2. Railway → **New Project → Deploy from GitHub repo** → pick the repo. It builds from the `Dockerfile`.
3. In the service: **Settings → Volumes → Add volume**, mount path **`/data`** (the database lives there).
4. **Variables**: `ADMIN_USERNAME` and `ADMIN_PASSWORD`. Used only to create the first admin when the database
   has no users.
5. **Settings → Networking → Generate domain** to get a `*.up.railway.app` URL and check it works.
6. Bring your season over: run the app locally once, open **Admin → Backup → Download backup**, then on the live
   site **Admin → Backup → Restore** with that file. Log in again afterwards.

## Custom domain
1. Buy the domain (Cloudflare Registrar, Porkbun or Namecheap; roughly $10–15/year).
2. Railway → service → **Settings → Networking → Custom domain** → enter e.g. `picks.yourdomain.com`.
3. Add the DNS record Railway shows (a `CNAME`, plus a `TXT` verification record if asked) at your registrar.
   On Cloudflare, set the record to **DNS only** (grey cloud) until Railway shows the domain as verified.
4. Railway issues the HTTPS certificate automatically, usually within minutes.

## Backups
Admin → Backup → **Download backup** saves everything (accounts, lines, picks, images) as one `.db` file. Do it
every week or so. Railway volumes also have snapshot backups in the volume settings.

## When ESPN blocks the server
Scores and lines come from ESPN's public scoreboard. ESPN's edge sometimes refuses requests from cloud IPs like
Railway's (Admin → Week shows the error, e.g. `403 Forbidden`). The app already sends browser-like headers and falls
back across three ESPN hosts (`site.api`, `site.web.api`, `cdn.espn.com`), and the site keeps serving saved scores
meanwhile. If all three are refused, put a relay on Cloudflare's IPs in front of ESPN (free tier is plenty):
1. Cloudflare dashboard → **Workers & Pages → Create → Worker**, paste this, **Deploy**:
   ```js
   export default {
     async fetch(req) {
       const url = new URL(req.url);
       url.protocol = "https:";
       url.hostname = "site.api.espn.com";
       url.pathname = "/apis/site/v2/sports/football/nfl/scoreboard";
       return fetch(url, { headers: { "User-Agent": req.headers.get("User-Agent") || "Mozilla/5.0" } });
     },
   };
   ```
2. Railway → service → **Variables**: `ESPN_RELAY` = the worker's URL (e.g. `https://espn-relay.<you>.workers.dev`).
   It's tried before the ESPN hosts. **Admin → Week → Re-pull scores** confirms it works.
