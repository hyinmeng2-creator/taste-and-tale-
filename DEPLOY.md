# Deploy guide — Taste & Tale

This project is a FastAPI + SQLite web app. The built-in Doubao publish channel only hosts
static pages and cannot run a backend, so a real online version with working accounts, menus
and photos must go to an external host. The recommended free host is **Render** (free web
service, no credit card).

## What is already prepared in this repo

- `render.yaml` — Render Blueprint: Python web service, build `pip install -r requirements.txt`,
  start `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT`, health check `/health`.
- `Procfile` — equivalent start command for other Heroku-style hosts.
- `backend/main.py` exposes `GET /health`; startup creates the uploads folder and seeds the corpus.
- Port and host are read from the environment (`$PORT`), so no code change is needed in the cloud.
- `PUBLIC_BASE_URL` env var overrides the QR-code base link (set it to the online URL after deploy).

## Option A — Render (real backend, recommended)

### What I need from you

1. A **GitHub** account. I will prepare and push the repository; you authorize the GitHub login
   in the browser once when I ask.
2. A **Render** account: sign up at https://render.com using "Sign in with GitHub" (free tier,
   no credit card required).

### Steps (I do the code/repo side; you click through the dashboard)

#### Step 1 — Put the code on GitHub

You can do this either way.

**Way 1 — Web upload (no Git install needed)**
1. Create a free account at https://github.com , then click **New repository**:
   - Name: `taste-and-tale`
   - Public
   - Do **not** tick "Add a README", `.gitignore` or license (the package already has them).
   - Click **Create repository**.
2. Download `TasteAndTale_app.zip` and unzip it locally.
3. On the new repo page, click **Add file → Upload files**.
4. Drag the **unzipped contents** (`backend/`, `frontend/`, `data/`, `screenshots/`,
   `requirements.txt`, `render.yaml`, `Procfile`, `run.sh`, `README.md`, `DEPLOY.md`,
   `.gitignore`) into the upload area. Folders keep their structure.
5. Commit message: `Initial commit`, click **Commit changes**.

**Way 2 — I push it for you (faster, one authorization)**
- Authorize the GitHub CLI once (browser device login or a `repo`-scope personal access
  token); I create the repo and push all commits.

#### Step 2 — Connect the repo in Render
1. Go to https://render.com , **Get Started** / **Sign in with GitHub** (free, no credit card).
2. **New → Web Service**, and connect/authorize the `taste-and-tale` repo.
3. Render reads `render.yaml`. Confirm the settings:
   - Runtime: Python
   - Build Command: `pip install -r requirements.txt`
   - Start Command: `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT`
   - Plan: **Free**
   - Health Check Path: `/health`
4. Click **Create Web Service**. The first build takes a few minutes; watch the log until it says live.
5. After the first deploy opens, copy the public URL (e.g. `https://taste-and-tale.onrender.com`),
   set env var `PUBLIC_BASE_URL` to that URL (**Environment** tab), and trigger one manual
   redeploy so QR codes point online.
6. Share the URL. Testers open it, register a shop name + password, add dishes, pick a style, and
   open the guest menu / dish ID cards.

### Free-tier limitations (state them in the report)

- The free instance sleeps after about 15 minutes of inactivity; the first visit after sleep takes
  roughly 30–60 seconds to wake up.
- SQLite lives on an ephemeral disk: data is cleared on redeploy or restart. This is acceptable for
  a class prototype. Long-term persistence would require a managed database (e.g. Render Postgres,
  free trial limits apply) and a small persistence layer change.
- The optional LLM draft needs `TASTE_LLM_KEY`; leave it unset to run corpus-only with zero cost.

## Option A2 — Railway (no credit card; fallback when Render forces a card)

Render may force an Add Card modal on some accounts/regions even on the Free plan. If that happens,
use Railway instead: its Free plan and 30-day trial do **not** require a card. The trial grants $5 of
credit for the first 30 days, then $1/month; the service sleeps after a few idle minutes and wakes on
the next request. Enough for a class prototype tested before the deadline.

The repo already ships `railway.json` with the Nixpacks builder and start command:

```
cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT
```

Steps:
1. Sign up at https://railway.com with **Login with GitHub**; no card is asked on the Free plan.
2. **New Project → Deploy from GitHub repo**, authorize Railway and select `taste-and-tale-`.
3. Railway detects Python from `requirements.txt`; `railway.json` supplies the start command and
   `/health` check. If the dashboard still asks for a start command, paste:
   `cd backend && uvicorn main:app --host 0.0.0.0 --port $PORT`
4. Wait for the build/deploy to go green.
5. Open the service → **Settings → Networking → Generate Domain** to get a public
   `https://<name>.up.railway.app` URL.
6. Add env var `PUBLIC_BASE_URL` = that URL (Variables tab), then redeploy so QR codes point online.
7. Verify: `/health` returns `{"ok":true,...}`, the owner workspace opens, register a shop, add a
   dish, pick a free style, open the guest menu and dish ID card.

Same free-tier caveats as Render apply: idle sleep, ephemeral SQLite (re-seeded on restart), and the
optional LLM draft needs `TASTE_LLM_KEY` (leave unset for corpus-only mode).

## Option B — Static client-side demo (no external account)

If you cannot use an external host, the menu studio can be rebuilt as a browser-only SPA that saves
menus in the visitor's own `localStorage` and publishes through the internal static channel.
Trade-off: no shared online accounts or database; data stays on the device that created it; online
LLM draft and photo matching are not available.

## Option C — Source package + local run (fallback accepted by the rubric)

`TasteAndTale_app.zip` contains the full source. On any machine with Python 3.10+:

```bash
pip install -r requirements.txt
./run.sh            # http://localhost:8000
```

## Local smoke check before deploy

```bash
curl -s localhost:8000/health          # {"ok":true,...}
curl -s localhost:8000/api/stats       # corpus size
```
