# MetaMate backend

MetaThon 1.0 prototype: "MetaMate, your demo's best teammate". MetaMate joins a live video call, shares a real
browser, logs in to the real product, walks the prospect through it by voice and brings the right person from the
team into the same call when a question needs human judgement.

This repo holds the token API and the voice agent. The web app is in the **agent-frontend** repo.

## Core journey coverage

| # | Requirement | Where |
|---|---|---|
| 1 | Start a live video call straight away | `POST /api/session` (`app/server.py`) creates a LiveKit room; the agent auto-joins (`app/agent.py`) |
| 2 | Share its screen and navigate live | `app/browser.py` (Playwright) → `app/screen.py` (screen-share track) |
| 3 | Real software, not slides | Real product at `DEMO_URL`, driven by tools in `app/agent.py` |
| 4 | Log in securely | `DemoBrowser.login()`: credentials from server `.env` only, never sent to the LLM, password fields masked |
| 5 | Calendar / third-party + assign owner | `app/escalation.py` + `app/gcal.py` (Google Calendar) + `app/notify.py` (Slack); teammate joins the same room |
| 6 | Interactive conversational demo | LiveKit Agents: Deepgram STT/TTS + Groq LLM chain (Gemini fallback) with browser tools |

## Architecture

```
Prospect browser (agent-frontend) ──WebRTC──► LiveKit Cloud room ◄──WebRTC── Teammate browser
        │ POST /api/session                        ▲
        ▼                                          │ voice + screen-share track + data events
FastAPI (app/server.py)                    MetaMate agent (app/agent.py)
  tokens for room join                       ├─ Deepgram STT / TTS, Silero VAD
                                             ├─ Groq LLM chain (Gemini fallback) + browser tools
                                             ├─ Playwright browser → screen track
                                             └─ escalation: team.json → Google Calendar → Slack
```

## Setup (Windows)

### Keys (all free / free tier)
- LiveKit Cloud: https://cloud.livekit.io → project → Settings → API Keys
- Deepgram: https://console.deepgram.com → API Keys
- Groq: https://console.groq.com → API Keys
- Gemini: https://aistudio.google.com/apikey
- Slack incoming webhook: https://api.slack.com/apps → Create New App → Incoming Webhooks
- Google Calendar (optional, for real booking): Google Cloud Console → enable Calendar API →
  OAuth client "Desktop app" → save as `google_credentials.json` in this folder

### Install
```
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python -m playwright install chromium
copy .env.example .env        # fill in the keys
python -m app.agent download-files
python -m app.google_auth     # one time, only if using Google Calendar
```
Add teammates and support persons from the admin portal; they are read from PostgreSQL. `team.json` holds sample
teammates used only when no database is configured, or seeded into the database when `SEED_TEAM_FROM_FILE=true`.

### Run (two terminals, venv activated in both)
```
uvicorn app.server:app --port 8000
python -m app.agent dev
```
Wait for `registered worker` and `process initialized` in the agent terminal, then start the frontend.

The API applies `migrations/001_admin_portal.sql` on startup. That adds support-person fields, product URL status, the `product_support_assignments` table, and `admin_audit_logs`. Existing rows are kept. Run the admin checks with:

```
.\.venv\Scripts\python.exe tests\test_admin_portal.py
.\.venv\Scripts\python.exe tests\test_support_workspace.py
```

### Admin portal
Administrators sign in at http://localhost:3000/admin/login. The account comes from `ADMIN_EMAIL` and `ADMIN_PASSWORD` in `.env`. There is no public admin registration.

From the portal an admin can onboard product URLs, onboard support persons (Sales, Account Manager, Business Analyst, Pre-sales, Product, or Technical Support), and assign several support persons to one URL. Support persons are `SUPPORT_PERSON` users. Their passwords are hashed. Removing an assignment, or deactivating a URL or a person, does not delete the account or the other assignments.

The demo handoff teammates stay on the existing `TEAMMATE` role. Prospects are still not user rows.

### Support workspace
Support persons sign in at http://localhost:3000/support/login. The workspace shows assigned products, availability (Available, Busy, Away, Offline), live handoff requests, and the saved transcript for meetings they joined. `HANDOFF_TIMEOUT_SECONDS` (default 60) is how long a request stays open before the next assigned person can be invited. The page refreshes while it is open. There is no Web Push when the browser is closed.

When a product has active support assignments, a live handoff goes to an Available support person on that product who is not already in a session. If assignments exist and nobody is free, the agent continues the demo instead of calling a specialist. Products with no support assignments go to any Available support person; teammates are never called, and if no support person is free the agent says nobody is available.

Set `TEAM_ALWAYS_AVAILABLE=true` in `.env` to test the "join live" path outside working hours.

## How the human handoff works
1. Prospect asks something that needs judgement (or clicks "Talk to a person").
2. MetaMate calls `bring_in_human(topic, reason)`. A product with support assignments uses an available assigned support person. Otherwise the owner is picked by topic from the Available support persons in PostgreSQL; teammates are not called (`team.json` is only a fallback when the database is off).
3. Free/busy check for the next 30 minutes:
   - free → Slack alert with a Join button → teammate joins the same call → MetaMate briefs them and goes on standby.
   - busy → Calendar event at the owner's next free slot, invites to owner + prospect, Slack alert.
4. Teammate can type instructions to MetaMate ("show the leave list") and click "Hand back to MetaMate".

## Guardrails
- No clicks on logout / delete / remove style elements; never types into password fields; never leaves the product domain.
- Demo account + fake data only (no production credentials, no confidential data). Secrets live only in `.env`, which is git-ignored.

## Disclosure: AI-generated components and external dependencies
- Code scaffolded with Claude Code (AI coding assistant) and reviewed by the team.
- Runtime AI services: Groq (openai/gpt-oss-120b, qwen/qwen3.8-27b, openai/gpt-oss-20b), Google Gemini (fallback),
  Deepgram (speech-to-text, text-to-speech), Silero VAD.
- Infrastructure / libraries: LiveKit Cloud + LiveKit Agents, Playwright, FastAPI, Google Calendar API, Slack incoming webhooks.
- Default demo product: OrangeHRM public demo (https://opensource-demo.orangehrmlive.com) with its published demo credentials.
