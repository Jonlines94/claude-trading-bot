# Live-eligibility criteria for Meridian HQ strategies

Committed **before** the second-pass strategy research was run, so the bar cannot move to fit results.

## Method (fixed)

* Universe: point-in-time S&P 500 members incl. delisted names (no survivorship bias).
* Signals at the close, orders at the next open, stop-first when stop and target share a bar.
* Costs: $0.005/share commission and 5 bps slippage on every fill (stress: ×2 and ×3).
* Sizing: the live risk limits (risk per trade, 10% position cap, max positions, 30% sector cap).
* In-sample (IS): 2005-01-01 → 2018-12-31. Out-of-sample (OOS): 2019-01-01 → latest data.
* **Selection uses IS results only.** Among the tested variants, the one with the best IS Sharpe is
  chosen; its OOS result is then judged once against the criteria below. OOS numbers of the other variants
  are reported for transparency but are not used to choose.
* The reporting method (metrics, costs, periods) is the same as in PR #1's first report.

## Criteria (all must pass, measured OOS unless stated)

1. Sharpe ratio ≥ 0.70.
2. Maximum drawdown ≤ 25%.
3. CAGR ≥ 6%.
4. CAGR ÷ max drawdown ≥ SPY buy-and-hold's over the same OOS period.
5. At least 150 closed trades.
6. Positive return in ≥ 60% of calendar years across 2005 → latest (walk-forward).
7. Expectancy in R > 0 both IS and OOS.
8. Cost stress: with costs ×2, OOS CAGR > 0 and Sharpe ≥ 0.50.
9. Parameter neighbourhood: moving the main exit parameter one step either way changes OOS CAGR by less
   than half (relative), i.e. the result is not a knife-edge.

A strategy that fails any criterion stays **paper-only**: the live order path refuses it (see
`engine/desk/strategies.py: live_eligible`). Approving a strategy for live trading additionally requires
an admin, a passing criteria record, and the paper results described in `docs/PLATFORM.md`.
