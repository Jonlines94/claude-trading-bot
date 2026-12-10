# Loop Engine — self-improving trading engine (Binance)

> **New: Meridian HQ — US equities platform.** Control centre, 3D headquarters, scanner with measured
> confidence, independent risk manager, Alpaca paper/live execution (live starts disarmed), backtesting,
> news/SEC/congressional intelligence and alerts. See **[docs/PLATFORM.md](docs/PLATFORM.md)**.
> Public preview (sample data only): GitHub Pages from `site/`.


A working build of the "6 layers, 1 loop" design: research, test, learn and upgrade,
with live trading kept behind a gate.

```
Market data ─► Strategy ─► Backtest ─► Evaluate ─► AI research agents ─► Validate ─► (gate) ─► Live
     ▲                                                                                        │
     └──────────────────────────── every trade becomes training data ◄────────────────────────┘
```

| Layer | File | What it does |
|---|---|---|
| 01 Data | `engine/data.py` | Binance OHLCV download → Parquet cache. Closed bars only. |
| 02 Strategy | `engine/strategy.py` | Strategies are JSON (`family + params + filters`). Two seed lines: opening-range breakout and EMA trend. |
| 03 Backtest | `engine/backtest.py` | Next-bar-open fills, fees + slippage both sides, stop-before-target. Full trade record with MAE/MFE in R, regime, session and entry reason. |
| 04 Evaluation | `engine/evaluate.py` | Performance, risk and robustness metrics, plus auto-diagnosis of the weakest slice (regime/session/weekday/exit type). |
| 05 Research agents | `engine/agents.py` | Diagnose → Hypothesize (Ollama / Claude / rules) → Code → Review. One bounded change per candidate. |
| 06 Validation | `engine/validate.py` | OOS · walk-forward · ±15% parameter jitter · costs ×2 · Monte Carlo DD · must beat parent. |
| Registry | `engine/registry.py` | SQLite: versions, reports, tickets, paper/live trades, events. |
| Live execution | `engine/execution.py` | Paper / Binance testnet / live. Risk manager, server-side OCO stops, kill switch, alerts. |
| Dashboard | `engine/dashboard.py` | `http://host:8787`: version tree, validation, fingerprint, walk-forward, Monte Carlo, tickets, monitor. |

## What's in the repo
* `data/registry.db` holds every strategy version, validation report and research ticket. The deployed
  BTC+ETH portfolio is `donchian_btc_v18` + `bollinger_btc_v17` + `trend_btc_v7`.
* `data/BTCUSDT_4h.parquet` and `data/universe/4h/{BTC,ETH}USDT.parquet` let it run out of the box.
* Not included (too big): the full coin universe (`python tools/import_universe.py binance`) and the
  S&P 500 dataset (`python tools/import_stocks.py`).
* `engine/stocks.py`, `engine/t212.py` and `engine/stock_live.py` are the Trading 212 stock bot (see below).

## Quick start (Mac mini / any machine with Python 3.11+)

```bash
pip install -r requirements.txt
python cli.py fetch          # downloads BTCUSDT 4h from 2021
python cli.py seed           # registers + validates the two starting strategies
python cli.py research       # one improvement loop (3 candidates per line)
python cli.py status
python cli.py dashboard      # → http://localhost:8787
```

Offline test without Binance: `python cli.py demo` (synthetic data) instead of `fetch`.

### Docker (fits next to Immich on the Mac mini)
```bash
cp .env.example .env
docker compose up -d                       # dashboard + nightly research at 02:30 UTC
docker compose --profile trading up -d     # + paper trader (once a version is deployed)
```

## The gates (why it won't just overfit itself into a loss)

1. **Agents only see in-sample data** (before `in_sample_end`). The search can move forward
   on in-sample gains (status `frontier`), but that's never enough to deploy.
2. **Deployment needs `APPROVED`**: every validation check must pass on data the
   candidate never saw.
3. **The lockbox** (`lockbox_start` → now) is excluded from research *and* validation.
   It's only opened once, by `promote --to live`.
4. **Live also needs ≥20 paper trades**, `exchange.testnet: false`, and
   `LIVE_TRADING=I_UNDERSTAND_THE_RISK` in `.env`.
5. **Agents can't write code that runs.** They can only change values inside
   `SEARCH_SPACE` / `FILTERS`. Review rejects anything out of bounds or more than one change.

## Going from paper to money

```bash
python cli.py promote orb_btc_v7 --to paper     # or the DEPLOY TO PAPER button
python cli.py run --mode paper                  # simulated fills on live prices
# Binance testnet keys from testnet.binance.vision → .env, exchange.testnet: true
python cli.py run --mode testnet                # real orders, fake money
# …only after weeks of paper/testnet results that match the backtest:
python cli.py promote orb_btc_v7 --to live      # runs the lockbox test
```

**API key:** enable Spot Trading only. Never enable withdrawals. Restrict it to your IP.

Risk limits (`config.yaml → risk`): 3% of each sleeve risked per trade, sleeves up to fully invested (never leveraged),
-3% daily loss stop per sleeve, pause on a losing streak 1.5× worse than the strategy's tested worst. Kill switch: `python cli.py kill`,
the dashboard button, or `touch data/KILL`.

Alerts: set `ALERT_WEBHOOK` to an n8n webhook (→ WhatsApp) or an ntfy topic.

## Adding things
* **New filter:** add it to `FILTERS` and `_apply_filters` in `strategy.py`. The agents pick it up automatically.
* **New strategy family:** add to `SEARCH_SPACE`, a signal function, and a seed in `SEED_STRATEGIES`.
* **Other coins:** change `market.symbol` (e.g. ETHUSDT). For several at once, run one copy per symbol with its own `data/`.
* **Trading 212:** its public API is much more limited, so it's better for monitoring than for
  this kind of automated execution. Write a broker class with the same methods as `BinanceBroker`.

## Backtest results (30 Nov 2026, $100 start, 4h BTC, fees 0.1%/side + slippage)

Data: Bitstamp BTC/USD 1-minute history (Oct 2020 → 30 Nov 2026), resampled to 4h (see
`tools/import_bitstamp.py`). Re-run on real Binance data: delete `data/BTCUSDT_4h.parquet`, then `python cli.py fetch`.

### Strategies imported from public bots
Each strategy's logic was re-implemented in `engine/strategy.py`. No code was copied.

| Family | Source | Result |
|---|---|---|
| `donchian` | jesse-ai/example-strategies: Donchian / TurtleRules (MIT) | **Winner.** All 9 checks, 6/6 walk-forward windows, positive in lockbox |
| `bollinger` | jesse-ai/example-strategies: SimpleBollinger (MIT) | Approved, positive in lockbox |
| `supertrend` | freqtrade/freqtrade-strategies: Supertrend (GPL-3, idea only) | Failed walk-forward; flat/negative in lockbox |
| `trend_rider` | freqtrade/freqtrade-strategies: TrendRiderStrategy (GPL-3, idea only) | Approved, then **lost money in lockbox**, so dropped |
| `rsi2` | jesse-ai/example-strategies: RSI2 (Connors) | Loses on BTC 4h, so rejected |

### Deployed to paper: a 3-strategy portfolio (each sleeve = ⅓ of the account)
| Sleeve | What it does | Came from |
|---|---|---|
| `donchian_btc_v18` | Buy a 55-bar breakout; sell on a 30-bar low. 2.55×ATR emergency stop, high-volatility filter | Jesse Donchian/Turtle → research agents → optimizer sweep |
| `bollinger_btc_v17` | Buy a close above the 40-bar/2σ upper band in an uptrend (above SMA300); sell below the mid-band | Jesse SimpleBollinger → research agents → optimizer sweep |
| `trend_btc_v7` | EMA 20/75 cross, 2×ATR stop, 3R target, 1.5R trail | Original engine strategy → research agents |

Sizing: **3% of each sleeve risked per trade; a sleeve may be fully invested.** That means at most 100% of
the account in BTC, with no leverage. The portfolio gate (`validation.portfolio_dd_p95_max_pct`) refused 5%, and 4% only scraped through.

| $100 start | Deployed portfolio | Earlier single Donchian (2%/50%) | BTC buy & hold |
|---|---|---|---|
| Out-of-sample 2024–25 | **$155.40**, 24.6%/yr, worst drop 5.4% | $118.73 | $206.68, worst drop 34.5% |
| Lockbox 2026 (BTC −31%) | **$106.39**, worst drop 6.6% | $105.12 | $68.65 |
| 2021 → now | **$219.23**, 14.2%/yr, worst drop 15.4% | $193.87 | $205.13, worst drop 77% |
| Monte Carlo, bad case (95th pct) drop | 24.7% | | |

**Parity check:** the paper-trading engine was replayed bar by bar over Dec 2025 → Nov 2026. It took
the same trades as the backtest (40 trades, total R within 0.2). This found and fixed two bugs: risk state
shared between sleeves, and a loss-streak pause that didn't fit low-win-rate strategies.

### $10,000 run with every profit reinvested (shared cash pool)
All three strategies trade from **one shared balance**. Every new trade is sized from the *current
total* account value × its weight (⅓), so gains from any strategy grow the size of all future trades.
Losses shrink them the same way. The live engine does exactly this (`Portfolio` with a shared broker),
and `engine/portfolio_backtest.py` simulates it. A bar-by-bar replay of the past year through the paper engine
matched the joint backtest to within $20 (40 trades each).

| $10,000 start | No reinvesting | Reinvest within each third | **Shared pool (deployed)** |
|---|---|---|---|
| 2021 → now | $18,880 | $21,911 | **$22,141** (14.4%/yr, worst drop 18.5%) |
| 2024–25 out-of-sample | $14,903 | $15,538 | **$15,822** (25.8%/yr, worst drop 11.8%) |
| 2026 lockbox (BTC −31%) | $10,634 | $10,638 | **$10,694** (worst drop 8.3%) |

Year by year (shared pool): 2021 +3.5% · 2022 −9.8% · 2023 +40.2% · 2024 +40.6% · 2025 +12.5% · 2026 +6.9%.
BTC buy & hold 2021→now: $10,000 → $20,513, with a 77% drop along the way.

## Multi-coin mode (`python cli.py run --multi`)
`engine/multi.py` (backtest) and `engine/multi_live.py` (paper/testnet/live) trade **any Binance USDT pair**
from one shared, compounding pool. Each 4h bar:
1. Scan every allowed pair.
2. Run every deployed strategy on each coin.
3. Rank the new signals and fill free slots.
4. Size each trade from total equity, with each position capped at equity ÷ slots.

Slippage scales with each coin's liquidity. Every entry gets its own server-side OCO on Binance.

Choose what it trades in `config.yaml → multi.symbols`:
* **`[BTCUSDT, ETHUSDT]` (default):** passed the multi-coin gate.
* **`all`:** scans the top 150 USDT pairs by volume (with the "everything" preset in the comments).
  It works, but **the gate rejects it**: +656% in-sample, then −17% on 2024–25, and only 1 of 10 random coin subsets was profitable.

| $10,000 start, 3 strategies | 2024–25 (unseen) | 2026 | 2021 → now |
|---|---|---|---|
| BTC only | $16,296 · worst drop 14% | $11,043 | $23,486 |
| **BTC + ETH (default)** | **$17,404** · worst drop 13.5% | $10,028 | **$27,891** |
| BTC+ETH+SOL | $16,038 | $10,207 | $61,754 (inflated: SOL picked with hindsight) |
| Every liquid alt (best setting) | $3,900–13,600 · drops 33–80% | | |

A replay of the past year through the live multi-coin engine matched the backtest to $0.02 (87 trades).

```bash
python tools/import_universe.py binance 150   # multi-coin history straight from Binance
python cli.py multi-validate                  # gate for the current multi settings
python cli.py multi-backtest
python cli.py run --multi --mode paper
```
**Survivorship bias:** the coin data only includes coins listed *today*. Delisted coins (LUNA, FTT …)
are missing, so every multi-coin backtest here is optimistic, and the more alts it trades, the more optimistic it is.

### Auto-sell levels (`multi.take_profit_pct` / `multi.stop_loss_pct`)
Every buy immediately gets a Binance OCO order: **take-profit at +30%** and **stop-loss at −3%**. Each
strategy can still sell earlier on its own signal (trend broken), and the trend strategy also trails its stop.
These levels were picked on 2021–23 only (40 combinations tested) and passed the multi-coin gate:

| $10,000, BTC+ETH | ATR stop only | **−3% stop / +30% take-profit (default)** |
|---|---|---|
| 2021–23 | 16.9%/yr · worst drop 29% | **20.9%/yr · worst drop 17.5%** |
| 2024–25 (unseen) | 31.9%/yr | **37.0%/yr · worst drop 11.3%** |
| 2026 (unseen) | $10,028 | $9,853 |
| 2021 → now | $27,891 (18.9%/yr) | **$32,596 (22.1%/yr)** |

Replay of the past year through the live engine: $9,509.96 against $9,509.97 in the backtest (93 trades each).

### Longest history test (current default settings)
Everything before 2021 was never used for tuning, so it's a clean test.

| $10,000 | Result | Per year | Worst drop |
|---|---|---|---|
| BTC+ETH, Binance data, Oct 2017 → Nov 2026 | **$112,805** | 30.2% | 20.6% |
| BTC only, Bitstamp→Binance data, Jan 2013 → Nov 2026 | $1,413,755 | 42.7% | 24.9% |

BTC+ETH by year: 2017 +13.6% · 2018 +0.4% (BTC −72%) · 2019 +60.7% · 2020 +82.7% · 2021 +59.8% ·
2022 −3.5% (BTC −65%) · 2023 +18.2% · 2024 +48.4% · 2025 +26.4% · 2026 −1.5% (BTC −32%).
Returns have shrunk as crypto has matured: 2022–26 averaged about 16%/yr. **Plan on 10–20%, not 30–40%.**

## Trading 212 — US stocks (Invest or Stocks ISA)
`engine/stock_live.py` + `engine/t212.py`: the same engine applied to the **S&P 500**, trading through
the Trading 212 Public API (beta). Use a Stocks ISA so gains are tax-free.

**Strategy `ema_stocks_v1`:**
* Buy when a stock's 20-day EMA crosses above its 100-day EMA.
* Only buy while SPY is above its 200-day average.
* Hold up to 10 stocks, ranked by 6-month momentum, each ≤10% of the account and sized from total value (compounding).
* Sell on a **15% stop** (a GTC stop order on Trading 212), or bank it at **50× the initial risk**.
* No short-term take-profit: on stocks, capping winners halved returns.

**Backtest**, survivorship-bias-free S&P 500 (point-in-time membership, delisted names included)
with T212 costs (0.15% FX fee each way + slippage) and the real one-day delay before a stop can be placed:

| $10,000 | Bot | Hold S&P 500 |
|---|---|---|
| 1998–2012 (tuning) | $49,532 · 11.3%/yr · worst drop 32% | 4.3%/yr · worst drop 55% |
| 2013–2022 (unseen) | $24,511 · 9.4%/yr · worst drop 29% | 12.2%/yr · worst drop 34% |
| 2023 → now (unseen) | $17,357 · 15.2%/yr · worst drop 23% | 19.1%/yr · worst drop 19% |
| **1998 → now** | **$154,967 · 9.9%/yr · worst drop 32%** | $120,418 · 9.0%/yr · worst drop 55% |

Gate: all 6 checks pass, including 10/10 random stock subsets and doubled costs. **The honest read:** over 28 years it
beat the index with far smaller crashes; since 2013 a plain S&P 500 fund has beaten it.

**Live-runner checks** (`tools/replay_stocks.py`, day-by-day through a simulated Trading 212):
2023→now $17,600 vs backtest $17,357; 2007–09 crash $8,190 vs $8,116 (S&P 500: $7,686).

**Daily cycle**, run Tue–Sat at 07:05 UTC after the US close data is published:
1. Reconcile overnight fills.
2. Place GTC stop-losses on new holdings.
3. Queue sells on exit signals.
4. Queue buys for the next US open.

Orders aren't idempotent in the T212 beta, so a failed order is checked against open orders before anything is resent.

```bash
python tools/import_stocks.py        # ~235 MB S&P 500 dataset (refreshed automatically each day when running)
python cli.py stocks-validate        # gate
python cli.py stocks-backtest
python tools/replay_stocks.py 2023-01-01
# .env: T212_API_KEY / T212_API_SECRET from the PRACTICE account first
python cli.py run --stocks --mode paper     # Trading 212 practice account
python cli.py run --stocks --mode live      # real money (needs LIVE_TRADING=I_UNDERSTAND_THE_RISK)
docker compose --profile stocks up -d
```
**Trading 212 notes:**
* UK accounts can't buy US-listed ETFs, so SPY is used only as the market signal.
* The account is in GBP, so values are converted at the daily ECB rate.
* Fractional shares are used (2 dp).
* Stops are stop-market orders, so a gap down fills below the stop.
* The API is beta and may change, so check `docs.trading212.com` if an order starts failing.
* Data: the free S&P dataset is missing a few failed companies (e.g. Lehman), so results are slightly optimistic.

### Stock improvements tested (30 Nov 2026) — none beat the current bot on unseen data
| Idea | 1998–2012 (tuning) | 2013–2022 (unseen) | 2023→now | Verdict |
|---|---|---|---|---|
| **Current bot** (EMA 20/100) | 11.2%/yr · DD 32% | 9.4%/yr · DD 29% | 15.2%/yr | kept |
| Park idle cash in an S&P fund while risk-on (`multi.idle_asset`) | 7.3%/yr · DD 41% | 9.9%/yr | 14.6%/yr | rejected: worse in bear markets |
| Monthly momentum rotation, top 10 by 6-month return (`tools/momentum_test.py`) | **22.0%/yr** · DD 31% | **2.1%/yr · DD 52%** | 7.7%/yr | rejected: classic overfit, momentum crashes |
| Momentum, other settings (top 10/20, 6/12 months) | 16.6–17.0%/yr | 0.9–2.8%/yr · DD 50–59% | 5–7%/yr | rejected |
| 50% bot / 50% S&P 500 fund, rebalanced yearly | — | 2013→now 12.4%/yr · DD 31% | 17.5%/yr | a middle option (1998→now 9.7%/yr · DD 41%) |

## The Firm — run like an AI investment company (`engine/firm/`)
Both books (crypto on Binance, stocks on Trading 212) run through the same departments:

| Department | Job | Who decides |
|---|---|---|
| **Board (you)** | Only sees escalations: circuit breaker, reconciliation breaks, strategy decay, promotions to live | you |
| Data ops | Price feeds, staleness and bad-tick checks | code |
| Research | Generates signals; the nightly research loop proposes better strategy versions | AI + code |
| Compliance | Approved strategies only, restricted list, no US ETFs (UK), minimums, duplicate-order guard, kill switch | code (hard rules) |
| Risk | Position caps, max stop distance, optional drawdown-based size cuts | code (shrink/reject only) |
| CIO / portfolio manager | Ranks survivors, caps new positions per day, final allocation | code |
| AI investment committee | Reviews the CIO's list | AI: **may only veto or shrink** |
| Buy desk / Sell desk | Execution (Binance OCO, Trading 212 queued orders + GTC stops); exits are never blocked | code |
| Operations | Daily reconciliation: our positions vs the broker's, every position has a live stop | code → escalates |
| Internal audit | Live results vs the backtest's expected edge (bootstrap test) → flags strategy decay | code → escalates |
| Reporting | Daily report from the memo trail | code (+ AI narrative optional) |

Every idea leaves a **memo trail** (table `memos`), for example:
`research:propose → compliance:pass → risk:pass → cio:approve → ai_committee:pass → buy_desk:FILLED → sell_desk:STOP`.

**Safety design.** AI departments are asymmetric: they can say no, never "more". A broken or offline AI changes
nothing, because the rules decision stands. Tested: an AI that tried to triple a position was capped at the proposed size;
its veto and halving were applied; an unapproved strategy was stopped by Compliance; a nonsense reply was ignored.

**No change to validated performance:** with the committee in rules mode, replays through the firm were identical to
before (crypto past year $9,509.96 / 93 trades; stocks 2023→now $17,600.38).

```bash
python cli.py firm             # org chart + each department's latest activity
python cli.py firm memos       # decision trail
python cli.py firm daily       # run operations, audit and reporting now
# config.yaml → firm.ai_provider: ollama | anthropic   (turn on the AI committee)
# config.yaml → firm.risk.<book>.drawdown_tiers: [[15, 0.5], [25, 0]]   (tighter risk dept, optional)
```
### The office floor (`/floor`)
A top-down office plan with one room per department, each staffed by named AI agents at their desks:
* **Research:** quant analyst, strategy researcher, data scientist
* **Risk:** chief risk officer, risk analyst
* **Buy desk:** two execution traders
* …and so on for every department.

Busy rooms show "working", with lit screens and typing. Couriers walk trade tickets along the corridor between rooms:
green if cleared, orange if stopped, blue for exits and back office.

**Tap a room to go inside:**
* the room's job and its jobs done
* a wall screen with its current job
* a card per agent showing what they're doing right now, their workload and their last four tasks

All of it is generated from the real memo trail, live or in time-lapse.

### Firm HQ — the interactive control room (`http://<mac-mini>:8787/firm`)
* **The route:** every trade ticket travels Research → Compliance → Risk → CIO → AI committee → Buy desk → Sell desk.
  Green tickets clear, orange ones drop off at the desk that stopped them, blue ones are exits. The back office
  (Data ops, Operations, Audit, Reporting, Board) runs on the line beneath.
* **Timeline:** scrub or press Play for a time-lapse of the firm's history (2 days, 1 week or 1 month per second).
* **Click a department** for its job, its authority, its recent decisions and its controls. These are written to the
  registry and obeyed on the next run:
  * AI committee provider (off / Ollama / Claude)
  * CIO's new-positions-per-run cap
  * Compliance restricted list
  * Risk drawdown size cuts
  * Board kill switch
* **Ticket inspector:** click any ticket or memo to see every department's stamp and reason.
* **Books:** crypto and stocks value charts, closed-trade stats and open positions with stops.
* **Memo trail:** filter by book, decisions, stopped ideas, exits, fills, audit, operations or board.

## Running unattended for years
* **Docker** `restart: unless-stopped` brings everything back after reboots and power cuts. Put the Mac mini on a UPS.
* **Daily status alert** (`ALERT_WEBHOOK`): one message a day. If it stops arriving, something is wrong.
* **Circuit breaker:** new trades halt automatically if the account falls 30% from its peak
  (`risk.account_drawdown_stop_pct`). Open positions keep their stops. Review, then `python cli.py resume`.
* **API key:** spot trading only, **withdrawals off**, and **IP-whitelisted**. Binance deletes
  non-whitelisted keys that sit inactive, so you need a static IP at home (ask your ISP).
* **Research loop** keeps proposing improvements nightly, but nothing new goes live without
  your `promote`. That's deliberate.
* **Once or twice a year:** check alerts and the dashboard, re-run `multi-validate` on fresh data,
  update the code if Binance changes its API, and export trades for tax.

### Winner spotter (tested, switched off)
`multi.select_top` re-picks the best coin+strategy pairs every 30 days from their trailing shadow
trades, using only closed trades (no look-ahead). 72 settings were tuned on 2021–23 and the best were checked on 2024–26:

| Setting | 2021–23 | 2024–25 unseen | 2026 |
|---|---|---|---|
| Top 3 pairs, all coins ≥$20M/day | +69.5%/yr | −1.0%/yr (35% drop) | +4.1% |
| Top 3, 8 slots | +33.6%/yr | +0.6%/yr | +2.1% |
| Top 12, coins ≥$100M/day + BTC switch | +35.9%/yr | −23.8%/yr | −0.8% |

Recent alt winners kept winning in the 2021 boom and stopped afterwards. The feature stays in for
re-testing as new data arrives.

### What didn't work
* 15m / 1h bars: fees eat everything. Daily bars: too few trades to validate. **4h is the sweet spot.**
* RSI2 dip-buying, Supertrend and TrendRider all failed validation or the lockbox.
* Single strategies at full size: 19–29% drawdowns for less out-of-sample return than the portfolio.

### Commands
```bash
python cli.py portfolio donchian_btc_v18 bollinger_btc_v17 trend_btc_v7   # runs the portfolio gate
python cli.py run --mode paper                                            # trades every deployed sleeve
python - <<'X'   # robust optimizer sweep for a line (in-sample only)
from engine import load_config, data; from engine.optimize import sweep; from engine import registry
cfg=load_config(); df=data.load(cfg); df=df[df.index<cfg["validation"]["in_sample_end"]]
sweep(df, registry.get_version("donchian_btc_v18")["spec"], cfg)
X
```
Queued (approved, not deployed): `donchian_btc_v21` (exit 30→34) and `bollinger_btc_v25` (stop 3.0→2.55).
Swap them in only after the current portfolio has a paper record.

## Honest notes
* The seed strategies are **starting points, not edges**. On 15m BTC, fees (0.1%/side) eat
  most tight-stop strategies. Expect most candidates to be rejected; that's the system working.
  Lower costs (BNB fee discount) or slower timeframes (1h/4h) make edges easier to find.
* Every validation run re-reads the same out-of-sample period, so it slowly gets "used up".
  That's why the lockbox exists. Every few months, move `in_sample_end`/`oos_start` forward.
* Exchange-filled OCO exits don't report their fee back, so live P&L is slightly flattering.
* Educational software. Not financial advice. Only trade money you can afford to lose.
* **The 2026 lockbox has now been looked at** while comparing strategies, so it's no longer fully
  untouched. The only truly clean test from here is the next few months of paper trading.
