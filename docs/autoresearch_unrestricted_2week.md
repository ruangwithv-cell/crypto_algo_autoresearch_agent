# Autoresearch Loop for Unrestricted Strategy (10 algos / 4 hours)

This repo now applies an `autoresearch`-style keep/discard loop to the unrestricted short strategy.

## What runs every cycle

`run_unrestricted_daily_telegram.sh` now does this sequence:

1. Refresh Binance data (`binance_unrestricted_365d.json`).
2. Run `crypto_algo.autoresearch_unrestricted` with 10 candidates.
3. Promote champion params only if fitness improves by `--min-improvement`.
4. Run live short memo with promoted champion params.
5. Continue existing long sleeve + shadow tracking + Telegram notifications.

## Keep / discard logic

- Champion state file: `state_live/autoresearch_unrestricted_state.json`
- Promoted params file (consumed by live runner):
  `state_live/unrestricted_autoresearch_best_params.json`
- Full per-cycle candidate report:
  `state_live/autoresearch_unrestricted_last_cycle.json`
- Append-only tsv log:
  `state_live/autoresearch_unrestricted_results.tsv`

Fitness currently blends 30/90/180-day backtests and penalizes drawdown/turnover.

## 4-hour scheduling (macOS launchd)

Use template: `com.rv.cryptoalgo.unrestricted.4h.plist`

Install/update:

```bash
mkdir -p /Users/mini/crypto_algo_autoresearch_agent/state_live/logs
cp /Users/mini/crypto_algo_autoresearch_agent/com.rv.cryptoalgo.unrestricted.4h.plist ~/Library/LaunchAgents/
launchctl unload ~/Library/LaunchAgents/com.rv.cryptoalgo.unrestricted.4h.plist 2>/dev/null || true
launchctl load ~/Library/LaunchAgents/com.rv.cryptoalgo.unrestricted.4h.plist
```

## 2-week operation notes

- At 4-hour cadence, you get 6 cycles/day, ~84 cycles over 14 days.
- With 10 candidates/cycle, this evaluates ~840 candidate configs.
- Review `autoresearch_unrestricted_results.tsv` daily to ensure fitness stability.
- If champion churn is too high, increase `AUTORESEARCH_MIN_IMPROVEMENT` (e.g. `0.015` or `0.02`).

## Optional env overrides

In your shell or launchd environment:

- `AUTORESEARCH_NUM_CANDIDATES` (default `10`)
- `AUTORESEARCH_MIN_IMPROVEMENT` (default `0.01`)
- `TOP_K_SYMBOLS` (default `250`)
- `SHORT_NAV_USD`, `LONG_NAV_USD`

## Important limitation

Current strategy logic/backtests are based on daily bars (`--interval 1d`).
Running every 4 hours increases adaptation cadence and parameter search frequency,
but PnL/returns move mainly when a new daily bar/funding day is available.
