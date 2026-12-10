# Implementation report — Meridian HQ (branch `platform-v2`)

Status legend: **Tested** = covered by automated tests or run end-to-end here · **Built, untested externally** =
complete code and mocked tests, but never run against the real service (no credentials or network access in the
build environment) · **Needs credentials** = runs only once the named key is configured.

## 1. Audit of the existing repository (before changes)

| Area | Finding | Action |
|---|---|---|
| Crypto engine (Binance), registry, validation gates, research loop | Working, validated | Retained untouched |
| Trading 212 stock engine (`stock_live.py`, `t212.py`) | Working (paper/live, daily) | Retained untouched |
| Firm HQ (departments, memo bus), telemetry | Working; telemetry could block trading on DB errors (fixed earlier on `review-fixes`) | Retained |
| Dashboard auth | Basic Auth with one shared password | Replaced by sessions, roles, CSRF, rate limits (interfaces kept) |
| US equities via a US broker, market sessions, news, congress, alerts, WebSocket, tests | Missing | Built |
| `site/` + Pages workflow | Workflow publishes `site/` only; `site/index.html` was a copy of a private page that called `/api/…`; root `index.html` redirect path broken | Public site rebuilt from a recorded simulated run; broken redirect removed |
| `render.yaml` | Ohio region (US). Fine for Alpaca; Binance blocks US IPs, so the crypto engine must not run there | Documented; env vars added |
| Tests | None | 39 tests added |

## 2. Architecture

See `docs/PLATFORM.md` for the module map, workflow and operations. Summary: one Python/FastAPI process,
SQLite (WAL, versioned migrations), an in-process event bus persisted to `events`, supervised background jobs,
REST + authenticated WebSocket, a vanilla-JS control centre and a three.js headquarters. No Redis/Postgres:
not needed for one private process; `core/db.py` is the single place to change if that ever changes.

## 3. Files

Created: `engine/core/{db,events,agentstate,security,settings}.py`, `engine/market/{calendar,data}.py`,
`engine/signals/{indicators,setups,calibrate,scanner,entry}.py`, `engine/risk/{manager,capital}.py`,
`engine/broker/{base,alpaca,sim,oms}.py`, `engine/desk/{agents,pipeline,exits,performance,strategies,timemachine,monitor,service}.py`,
`engine/intel/{news,congress,earnings,alerts}.py`, `engine/api/platform.py`,
`engine/static/{app.html,hq.html,hq-scene.js,hq-live.js,login.html,auth.js}`, `tools/build_site.py`,
`tests/*` (7 files), `docs/PLATFORM.md`, this report, `.github/workflows/tests.yml`, `requirements-dev.txt`,
`data/ref/sp500_constituents.csv` (public-domain S&P 500 names/sectors/CIKs), `data/calibration.json`.
Modified: `engine/dashboard.py` (session auth, root → control centre, `/office` keeps Firm HQ office),
`engine/static/{index,firm,office,floor}.html` (CSRF helper), `cli.py` (`hq …` commands), `.env.example`,
`requirements.txt` (+websockets, tzdata), `Dockerfile` (healthcheck), `render.yaml`, `README.md`, `site/*`.
Removed: root `index.html` (broken redirect, not deployed), `site/data.json` (old private demo data).

## 4. AI agents

| Agent | Responsibility | Tools | Decides? |
|---|---|---|---|
| MarketAnalysis | Regime: SPY vs 200-day, breadth, volatility | market data | rule-based |
| TechnicalAnalysis | Verifies a setup's chart evidence | opportunity record | rule-based |
| NewsResearch | Recent news/filings, serious-flag words | news store | can only add caution |
| StrategyEvaluation | Approved version, ≥200 samples, positive IS+OOS expectancy, earnings within 2 days, regime | strategies, calibration | rule-based |
| TradePlanning | Entry trigger, limit, stop, target, requested size | entry timer, quotes | rule-based |
| Risk (RiskManager) | Independent veto + sizing | broker state, account, positions | deterministic code |
| Execution (OrderManager) | Sends validated `OrderIntent`s, tracks state | broker adapter | n/a |
| PerformanceReview | Live vs tested expectancy (z-test), deterioration flags | trades, calibration | recommends only |

Every run records inputs, outputs, duration, status, confidence and evidence (`agent_runs`), has a timeout and
sets the agent's state only while it works. A test asserts agents have no access to the order manager or broker.
A language model (Anthropic/Ollama) is optional and can only write summaries.

## 5. Trading functionality

| Feature | Status |
|---|---|
| NYSE calendar (holidays, early closes, sessions, NY time) | **Tested** |
| Indicators: SMA/EMA, Wilder RSI, MACD, Bollinger, ATR, VWAP, ADX, volume z, relative strength, S/R, candlesticks | **Tested** (incl. no look-ahead) |
| Scanner with configurable criteria + custom screens; provenance and freshness per scan | **Tested** on real S&P 500 data and synthetic data |
| Measured confidence (156k historical signals, point-in-time members, IS 2005–18 / OOS 2019–26) | **Tested** |
| Entry timer (waiting / triggered / invalidated) | **Tested** |
| Risk manager (all listed limits, stale data, broker state, kill switch, live arming, short block) | **Tested** |
| Capital manager (allocations, risk budget, over-allocation) | **Tested** (rejection seen in sample run) |
| Order manager (idempotent ids, duplicate guard, state machine, partial fills, uncertain outcome, reconciliation after restart) | **Tested** with simulated broker |
| Alpaca adapter (paper/live, bracket/OTO, by-client-id recovery, errors) | **Built, untested externally** (mocked HTTP tests pass) |
| Exit planner (ATR trail, partial at 2R, thesis invalidation, time stop; all via risk checks) | Built; exercised in the sample run (no exits due on that data) |
| Time machine (portfolio backtest, costs, walk-forward, IS/OOS, comparison) | **Tested** on 2005–2026 data |
| Performance (realised/unrealised, daily/weekly/monthly, win/loss, PF, drawdown, Sharpe, slippage, per strategy, per agent) from fills only, per mode | **Tested** |
| News (Alpaca/Benzinga, SEC EDGAR) | **Needs credentials** (`ALPACA_*`, `SEC_USER_AGENT`) |
| Congressional disclosures (FMP; House Clerk index) | **Needs credentials** (`FMP_API_KEY`); House Clerk index **built, untested externally** |
| Earnings calendar | **Needs credentials** (`FMP_API_KEY`) |
| Alerts (price, %, volume, RSI, breakout, stop hit, news, congress; in-app/webhook/e-mail) | In-app **tested via events**; webhook/e-mail **need config** |

**Backtest result (honest):** all three setups combined, 2005-01 → 2026-12, costs included: total +136%, CAGR 4.0%,
max drawdown 32%, Sharpe 0.37, 2,254 trades; out-of-sample (2019+) CAGR 5.8%. That is below simply holding the S&P 500
and below the existing EMA stock bot (9.9%/yr). The infrastructure is sound; the setups are not yet an edge. Use the
Strategies page (propose → backtest → approve) to improve them before risking money.

## 6. 3D headquarters

Six-floor glass tower in an architectural cutaway (cutaway front/right glass, mullions, core, ceiling lights, video
walls, reception, meeting tables, plants, night city). One staffed desk per real agent; each person's screen, desk ring
and typing reflect the agent's reported state (IDLE/ANALYSING/RESEARCHING/TRADING/RISK_ALERT/ERROR/OFFLINE). Floor
health strips come from the monitor. Real events send light pulses between floors. Orbit/zoom/pan, floor selection
lifts the floors above, click a desk for the agent's task, smooth camera flights, reduced-motion support, WebGL
fallback, instanced mullions and city, shadow map sized for the device. If the engine is unreachable, every
department turns OFFLINE. **Tested** in headless Chrome at desktop and phone sizes (no errors).
Not done: imported photoreal assets (GLB people/furniture) and texture compression — everything is drawn in code.

## 7. Market data configuration

Provider `auto`: Alpaca when keys exist, otherwise the local end-of-day dataset (research only — trading blocked as
stale). Alpaca free plan = real-time **IEX only** + 15-min delayed SIP; paid plan = real-time SIP. Every frame records
provider, feed, timeframe, instrument, currency, as-of, fetch time and freshness.

## 8. Broker configuration

`ALPACA_PAPER_KEY_ID/SECRET` (paper-api.alpaca.markets) and `ALPACA_LIVE_KEY_ID/SECRET` (api.alpaca.markets),
separate accounts, never shared. Settings shows mode, endpoint, masked account, broker state, armed status.

## 9. Database

New `data/platform.db`, migrations 1–4: events, agent_state, agent_runs, audit, users, sessions, orders, fills,
positions, equity, trades, scans, opportunities, proposals, news, congress, alert_rules, alerts, strategies, backtests,
kv. `python cli.py hq migrate` (automatic on start) · `python cli.py hq backup`.

## 10. Security

scrypt password hashing; HttpOnly + SameSite=Strict (+Secure on HTTPS) session cookie storing only a hash server-side;
CSRF token on every write; viewer/trader/admin roles; login rate limit (10 per 5 min per IP) and API rate limit;
WebSocket requires the session and same origin; strict Pydantic order schema; secrets only from environment,
redacted from API output; audit log of logins, orders, settings, kill switch, arming; security headers.
**Tested**: login, rate limit, cookie flags, CSRF, roles, WebSocket auth/origin, secret redaction, live arming refusals.

## 11. Test results

`python -m pytest -q tests` → **39 passed** (core, execution, workflow, API/security, Alpaca mocks, public/private separation).
Includes the requested workflows: data → scanner → agents → risk → paper execution → portfolio → performance; stale data
blocked; risk breach blocked; broker unavailable suspends execution; duplicate prevented; restart reconciles positions.
A real server run with all background jobs showed no job errors.

## 12. Deployment

See `docs/PLATFORM.md` (setup, Docker, Render, health, backup/restore). Pages publishes `site/` only; CI runs the tests.

## 13. Remaining external dependencies

Alpaca paper/live keys (execution, real-time data, news) · SEC User-Agent (filings) · FMP key (congress, earnings) ·
webhook/SMTP (alert delivery) · optional LLM. Validation against the real Alpaca paper API has **not** been done yet:
do it in paper mode first (section 14, step 1).

## 14. Enabling live trading safely

See `docs/PLATFORM.md` → "Enabling live trading safely": paper first; live keys in the environment; set the live
capital limit and loss limits; switch to live (starts disarmed); reconcile clean; type `ARM LIVE ####`; arming expires
at the close, on restart, on disarm or kill switch.
