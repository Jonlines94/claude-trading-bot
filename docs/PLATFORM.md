# Meridian HQ — US equities platform

Private AI-assisted trading operation for NYSE/NASDAQ stocks, built on the existing Loop Engine
(the crypto and Trading 212 engines, the registry and Firm HQ are unchanged and still run).

## What runs where

| Part | Where | Notes |
|---|---|---|
| Engine, database, API, control centre, live 3D HQ | Private server (Mac mini / Docker / Render) | Login required for every route except `/healthz` |
| Public preview (`site/`) | GitHub Pages | Same 3D renderer, replaying **sample data** recorded from a simulated run. No private code, routes or data |

## Architecture

```
market/      calendar.py (NYSE sessions, holidays, early closes) · data.py (Alpaca + local EOD adapters, provenance, freshness)
signals/     indicators.py · setups.py (shared by scanner, calibration, backtester) · calibrate.py (measured confidence)
             scanner.py · entry.py (entry timer)
risk/        manager.py (deterministic veto + sizing) · capital.py (allocations, risk budget)
broker/      base.py (OrderIntent schema) · alpaca.py (paper/live) · sim.py (local simulated broker) · oms.py (order manager)
desk/        agents.py · pipeline.py (12-step workflow) · exits.py · performance.py · strategies.py · timemachine.py
             monitor.py · service.py (supervised background jobs)
intel/       news.py (Alpaca/Benzinga + SEC EDGAR) · congress.py (FMP + House Clerk) · earnings.py · alerts.py
core/        db.py (migrations) · events.py (event store + pub/sub) · agentstate.py · security.py · settings.py
api/         platform.py (REST + WebSocket)
static/      app.html (control centre) · hq.html + hq-scene.js + hq-live.js (3D HQ) · login.html · auth.js
```

Decision workflow (one correlation id per cycle, every step recorded as events and agent runs):
market data → scanner → technical → news → strategy (approved versions + measured history) → entry planner →
**risk manager (independent veto)** → capital manager → order manager → broker confirmation → performance → review.

Language models never decide, size or place orders. If configured they only write summaries of evidence.

## Setup

```bash
pip install -r requirements.txt
cp .env.example .env                   # set DASHBOARD_USERNAME / DASHBOARD_PASSWORD (12+ chars) at minimum
python tools/import_stocks.py          # S&P 500 daily history (research + calibration)
python cli.py hq migrate               # database schema (also runs automatically)
python cli.py hq calibrate             # measured signal confidence (≈1 min)
python cli.py dashboard                # http://localhost:8787 → sign in → control centre; /hq for the building
```

Docker: `docker compose up -d dashboard` (data in `./data`). Render: `render.yaml` (persistent disk at `/var/data`).

## Credentials (environment only, never committed, never returned by the API)

| Variable | For | Without it |
|---|---|---|
| `ALPACA_PAPER_KEY_ID` / `ALPACA_PAPER_SECRET_KEY` | Paper account + market data | Simulated broker; end-of-day research data → trading blocked as stale |
| `ALPACA_LIVE_KEY_ID` / `ALPACA_LIVE_SECRET_KEY` | Live account | Live cannot be armed |
| `ALPACA_DATA_KEY_ID` / `ALPACA_DATA_SECRET_KEY` | Optional separate data keys | Paper keys are used |
| `SEC_USER_AGENT` | SEC EDGAR filings ("Name email") | Filings unavailable |
| `FMP_API_KEY` | Congressional disclosures, earnings calendar | House Clerk filing index only; no earnings checks |
| `ALERT_WEBHOOK_URL`, `SMTP_*`, `ALERT_EMAIL_TO` | Alert delivery | In-app alerts only |
| `ANTHROPIC_API_KEY` or `OLLAMA_URL` | Optional summaries | Rule-based summaries |

Market data: Alpaca's free plan is real-time from **IEX only** (one venue) plus 15-minute-delayed
consolidated data; real-time consolidated (SIP) is a paid plan. The feed is stored on every data point
and shown in the UI. Daily-bar strategies need the last completed session's bar; intraday entry checks
need a trade price no older than 2 minutes during the session, otherwise orders are refused.

## Environments

| Mode | Account | Money | How to select |
|---|---|---|---|
| simulated | Local simulator (persisted) | None | default (`EXECUTION_MODE=simulated`) |
| paper | Alpaca paper | None | `EXECUTION_MODE=paper` or Settings → Switch account |
| live | Alpaca live | Real | Settings → Switch account → **Arm** (see below) |

Development/testing use temporary databases (`PLATFORM_DB`, `DATA_DIR`); tests never touch the network.

## Enabling live trading safely

1. Run in **paper** for several weeks; compare Performance (paper) with the backtest and calibration.
2. Set the live keys in the server environment (not in any file in the repo) and restart.
3. As admin, on the Risk page set **Live capital limit ($)**, daily loss limit, max position and max order value.
4. Settings → Switch account → `live`. The account starts **disarmed**; nothing is sent.
5. Settings → Reconcile now. Fix any differences (positions opened outside the platform count as differences).
6. Type `ARM LIVE` + the last 4 characters of the account shown in Settings and press **Arm live**.
   Arming lasts until the next market close, any restart, Disarm, or the kill switch.
7. Watch the first orders. The kill switch (Risk page) blocks new entries and cancels open entry orders at once.

Live execution never re-arms itself: after any restart or uncertain broker response the order manager is
'uncertain' and refuses orders until a clean reconciliation, and live is disarmed.

## Health, backup, recovery

* Health: `GET /healthz` (public, liveness) · `GET /api/health` (components) · `python cli.py hq health`.
* Backup: `python cli.py hq backup` (online SQLite backup of `platform.db`; also back up `data/registry.db`).
  Schedule it daily and copy the file off the machine.
* Restore: stop the server, replace `data/platform.db` with a backup, start. On start the order manager
  reconciles against the broker, which is the source of truth for orders and positions.
* Kill file: `data/KILL` — present = kill switch on (shared with the existing engines' convention).

## Public preview

`python cli.py hq build-site` rebuilds `site/` from the private HQ page, swapping in the demo adapter and
recording fresh sample events from a simulated run on generated prices. The Pages workflow publishes only
`site/`; tests fail if any private route, credential name or API call appears there.
