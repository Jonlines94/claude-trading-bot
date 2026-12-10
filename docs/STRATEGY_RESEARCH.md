# Strategy research — second pass

Generated 2026-12-10 03:48 by `tools/strategy_research.py` (raw results: `data/strategy_research.json`). Method and pass/fail criteria were fixed beforehand in `docs/STRATEGY_CRITERIA.md` (committed first). In-sample 2005-01-01 → 2018-12-31, out-of-sample 2019-01-01 → latest. Costs $0.005/share + 5 bps per fill unless stated.

## Verdict

**No strategy is eligible for live trading.** Selection on in-sample Sharpe chose **V4 trend exits, trail 2×ATR**; out of sample it fails 5 of 9 criteria. The platform enforces this: the live order path refuses any strategy without a passing eligibility record. Paper trading remains available for further evaluation.

| Criterion | Result | Value |
|---|---|---|
| OOS Sharpe ≥ 0.70 | FAIL | 0.422 |
| OOS max drawdown ≤ 25% | PASS | 21.58 |
| OOS CAGR ≥ 6% | FAIL | 4.14 |
| OOS CAGR/maxDD ≥ SPY's | FAIL | 0.192 |
| ≥150 OOS trades | PASS | 919 |
| ≥60% positive years | PASS | 16/22 |
| expectancy > 0 IS and OOS | PASS | [0.061, 0.054] |
| costs ×2: OOS CAGR > 0 and Sharpe ≥ 0.5 | FAIL | [2.52, 0.278] |
| neighbour parameters within ±50% | FAIL | 0.577 |

## Benchmarks

| | Full CAGR | Full max DD | IS CAGR | OOS CAGR | OOS max DD | OOS Sharpe |
|---|---|---|---|---|---|---|
| SPY buy-and-hold | 10.51% | 55.20% | 7.51% | 16.01% | 33.70% | 0.87 |
| Existing EMA stock strategy (ema_stocks_v1, T212 engine) | 8.51% | 32.08% | 9.07% | 11.88% | 27.45% | — |

The crypto engine (BTC+ETH, Binance) is a different asset class and market; its earlier validated results (about 22%/yr since 2021, with its own lockbox) are not comparable to US-equity results and are not used as a benchmark here.

## All variants (selection used the IS column only)

| Variant | IS Sharpe | IS CAGR | OOS CAGR | OOS max DD | OOS Sharpe | OOS trades | OOS exp. R |
|---|---|---|---|---|---|---|---|
| V0 baseline: fixed targets (PR #1) | 0.299 | 2.96% | 5.84% | 22.26% | 0.468 | 887 | 0.074 |
| V1 baseline, costs ×2 | 0.283 | 2.76% | 4.91% | 22.68% | 0.406 | 879 | 0.064 |
| V2 baseline, costs ×3 | 0.248 | 2.34% | 4.31% | 21.42% | 0.367 | 870 | 0.062 |
| V3 trend exits (signal / 3×ATR trail) | 0.193 | 1.60% | 6.53% | 23.83% | 0.527 | 836 | 0.109 |
| V4 trend exits, trail 2×ATR | 0.425 | 4.29% | 4.14% | 21.58% | 0.422 | 919 | 0.054 |
| V5 trend exits, trail 4×ATR | 0.233 | 2.00% | 7.12% | 16.87% | 0.616 | 512 | 0.201 |
| V6 trend exits, costs ×2 | 0.083 | 0.28% | 4.87% | 25.41% | 0.413 | 831 | 0.092 |
| V7 trend exits, EMA trend only | 0.272 | 2.17% | 6.15% | 17.71% | 0.579 | 180 | 0.274 |
| V8 trend exits, breakout only | 0.209 | 1.61% | 7.49% | 10.96% | 0.839 | 315 | 0.323 |
| V9 trend exits, pullback only | 0.319 | 2.79% | 0.88% | 24.76% | 0.134 | 2839 | 0.005 |
| V10 trend exits, 20 positions × 0.5% risk | 0.286 | 2.72% | 3.84% | 25.17% | 0.357 | 1416 | 0.049 |
| V11 trend exits, 5 positions × 2% risk | 0.198 | 1.67% | 2.86% | 22.14% | 0.282 | 382 | 0.117 |
| V4b trail 2×ATR, costs ×2 | 0.268 | 2.45% | 2.52% | 23.91% | 0.278 | 919 | 0.036 |
| V4c trail 1.5×ATR (neighbour) | 0.273 | 2.40% | 2.00% | 25.89% | 0.239 | 1153 | 0.012 |

## What the variants show

* **Costs matter**: doubling costs cuts the baseline's OOS CAGR by about a sixth and the trend-exit versions by more; every variant's edge is thin.
* **Exits**: letting trend trades run (trailing stops / signal exits) improved some OOS numbers but was unstable across neighbouring trail widths (2× vs 3× vs 4× ATR give very different results) — a sign of noise rather than a robust edge.
* **Setups**: the pullback (mean-reversion) setup is the weakest in every period once costs are included. The breakout-only and EMA-only variants look better out of sample than in sample; choosing them now would be selecting on the test period, so they are reported but not adopted. They are candidates for a fresh, separately pre-registered test on future data.
* **Sizing and concentration**: neither 20 smaller positions nor 5 larger ones helped.


## Regimes, volatility and sectors (whole period)

### Market regime at entry (SPY vs 200-day average)

| | Baseline trades | Baseline exp. R | Baseline win rate | Chosen trades | Chosen exp. R | Chosen win rate |
|---|---|---|---|---|---|---|
| bear | 79 | -0.163 | 35.4% | 86 | -0.187 | 38.4% |
| bull | 2175 | 0.082 | 43.9% | 2538 | 0.067 | 51.5% |

### Volatility at entry (SPY 20-day annualised > 20% = high)

| | Baseline trades | Baseline exp. R | Baseline win rate | Chosen trades | Chosen exp. R | Chosen win rate |
|---|---|---|---|---|---|---|
| high | 258 | 0.171 | 49.6% | 304 | 0.074 | 45.7% |
| low | 1996 | 0.061 | 42.8% | 2320 | 0.057 | 51.8% |

### Sector

| | Baseline trades | Baseline exp. R | Baseline win rate | Chosen trades | Chosen exp. R | Chosen win rate |
|---|---|---|---|---|---|---|
| Communication Services | 77 | -0.161 | 36.4% | 88 | 0.084 | 53.4% |
| Consumer Discretionary | 212 | 0.172 | 44.8% | 247 | 0.128 | 52.6% |
| Consumer Staples | 73 | 0.118 | 49.3% | 93 | 0.277 | 51.6% |
| Energy | 105 | 0.018 | 41.9% | 104 | 0.179 | 59.6% |
| Financials | 132 | 0.060 | 47.7% | 143 | 0.058 | 44.8% |
| Health Care | 239 | 0.020 | 41.8% | 258 | -0.050 | 48.4% |
| Industrials | 195 | 0.019 | 42.6% | 211 | 0.150 | 50.2% |
| Information Technology | 367 | 0.072 | 40.9% | 455 | 0.084 | 52.5% |
| Materials | 97 | 0.249 | 43.3% | 91 | 0.004 | 52.8% |
| Real Estate | 48 | 0.135 | 52.1% | 49 | 0.123 | 51.0% |
| Unknown | 644 | 0.045 | 43.2% | 817 | 0.005 | 50.5% |
| Utilities | 65 | 0.454 | 60.0% | 68 | -0.064 | 48.5% |

## Next steps that would be legitimate

1. Paper-trade the current setups to measure real fills and slippage (needs Alpaca paper keys).
2. Pre-register a new hypothesis (for example breakout-only with trailing exits) and judge it on data after its registration date, or on a held-out period not used here.
3. Keep the existing EMA stock strategy (Trading 212 engine) as the stock benchmark; it remains the better-tested stock strategy.
