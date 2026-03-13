#!/bin/zsh
set -euo pipefail

BASE="/Users/mini/crypto_algo_autoresearch_agent"
STATE="$BASE/state_live"
DATA_JSON="$STATE/binance_unrestricted_365d.json"
MEMO="$STATE/unrestricted_latest_action_memo.txt"
LONG_SLEEVE_JSON="$STATE/long_sleeve_top100_latest.json"
LONG_MEMO="$STATE/long_sleeve_latest_action_memo.txt"
LONG_MEMO_STATE="$STATE/long_sleeve_live_state.json"
LONG_TRACKER_STATE="$STATE/long_sleeve_top100_shadow_pnl_state.json"
LONG_TRACKER_CSV="$STATE/long_sleeve_top100_shadow_pnl_daily.csv"
SHORT_NAV_USD="${SHORT_NAV_USD:-20000}"
LONG_NAV_USD="${LONG_NAV_USD:-6000}"
KELLY_FRACTION="${KELLY_FRACTION:-0.25}"
KELLY_MAX_SCALE="${KELLY_MAX_SCALE:-1.50}"
TOP_K_SYMBOLS="${TOP_K_SYMBOLS:-250}"
AUTORESEARCH_NUM_CANDIDATES="${AUTORESEARCH_NUM_CANDIDATES:-10}"
AUTORESEARCH_MIN_IMPROVEMENT="${AUTORESEARCH_MIN_IMPROVEMENT:-0.01}"

mkdir -p "$STATE" "$STATE/logs"

if [[ -f "$HOME/.env.crypto_algo_telegram" ]]; then
  set -a
  source "$HOME/.env.crypto_algo_telegram"
  set +a
fi

cd "$BASE"

# 1) Build universe: top-K liquid + held symbols from live/tracker state
SYMBOL_LIST="$(python3 - <<'PY'
import json
import sys
import urllib.request
from pathlib import Path

def get_json(url: str):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read())

state = Path('/Users/mini/crypto_algo_autoresearch_agent/state_live')
held = set()
for fn in [
    state / 'unrestricted_live_state.json',
    state / 'unrestricted_shadow_pnl_state.json',
    state / 'long_sleeve_live_state.json',
    state / 'long_sleeve_top100_shadow_pnl_state.json',
]:
    if not fn.exists():
        continue
    obj = json.loads(fn.read_text())
    held |= set((obj.get('weights') or {}).keys())
    held |= set((obj.get('last_weights') or {}).keys())

import os
k = int(os.getenv('TOP_K_SYMBOLS', '250'))
ex = get_json('https://fapi.binance.com/fapi/v1/exchangeInfo')
tickers = get_json('https://fapi.binance.com/fapi/v1/ticker/24hr')
qv = {t.get('symbol'): float(t.get('quoteVolume', 0.0)) for t in tickers}

rows = []
for s in ex.get('symbols', []):
    sym = s.get('symbol', '')
    if s.get('status') != 'TRADING':
        continue
    if s.get('contractType') != 'PERPETUAL':
        continue
    if s.get('quoteAsset') != 'USDT':
        continue
    if not sym.endswith('USDT'):
        continue
    base = s.get('baseAsset', '')
    if not base:
        continue
    rows.append((base, qv.get(sym, 0.0)))

rows.sort(key=lambda x: x[1], reverse=True)
top = [b for b, _ in rows[:max(k, 1)]]
final = top + sorted(held - set(top))
print(json.dumps({'top_k': k, 'top_count': len(top), 'held_count': len(held), 'final_count': len(final)}, sort_keys=True), file=sys.stderr)
print(','.join(final))
PY
)"

# 1b) Refresh data for selected universe
python3 -m crypto_algo.binance_data_extender \
  --symbols "$SYMBOL_LIST" \
  --days 365 \
  --interval 1d \
  --output "$DATA_JSON"
# 1b) Validate held symbols exist in refreshed data (fail fast)
python3 - <<'PY'
import json
from pathlib import Path

state = Path('/Users/mini/crypto_algo_autoresearch_agent/state_live')
data = json.loads((state / 'binance_unrestricted_365d.json').read_text())
available = set((data.get('price_data') or {}).keys())

checks = []
for name, fn in [
    ('unrestricted_live_state', state / 'unrestricted_live_state.json'),
    ('unrestricted_shadow_pnl_state', state / 'unrestricted_shadow_pnl_state.json'),
    ('long_sleeve_live_state', state / 'long_sleeve_live_state.json'),
    ('long_sleeve_top100_shadow_pnl_state', state / 'long_sleeve_top100_shadow_pnl_state.json'),
]:
    if not fn.exists():
        continue
    obj = json.loads(fn.read_text())
    held = set((obj.get('weights') or {}).keys())
    if name.endswith('shadow_pnl_state'):
        held |= set((obj.get('last_weights') or {}).keys())
    missing = sorted(held - available)
    if missing:
        checks.append({'state': name, 'missing_symbols': missing})

if checks:
    print(json.dumps({'error': 'held_symbols_missing_from_data', 'details': checks}, indent=2))
    raise SystemExit(2)

print(json.dumps({'ok': True, 'validation': 'held_symbols_present_in_data'}, indent=2))
PY

# 2) Autoresearch loop: run 10 candidates and promote champion params
python3 -m crypto_algo.autoresearch_unrestricted \
  --data-json "$DATA_JSON" \
  --state-dir "$STATE" \
  --num-candidates "$AUTORESEARCH_NUM_CANDIDATES" \
  --min-improvement "$AUTORESEARCH_MIN_IMPROVEMENT"

# 2b) Load promoted short params
read -r SHORT_N_MIN SHORT_N_MAX SHORT_MIN_HISTORY SHORT_MIN_DVOL SHORT_SCORE_TH SHORT_SPREAD_TH SHORT_KF SHORT_KM <<EOF
$(python3 - <<'PY'
import json
from pathlib import Path

p = Path('/Users/mini/crypto_algo_autoresearch_agent/state_live/unrestricted_autoresearch_best_params.json')
obj = json.loads(p.read_text()) if p.exists() else {}
cfg = (obj.get('champion_params') or {})
print(
    f"{int(cfg.get('n_shorts_min', 4))} "
    f"{int(cfg.get('n_shorts_max', 10))} "
    f"{int(cfg.get('min_history_bars', 120))} "
    f"{float(cfg.get('min_dollar_volume', 1000000.0)):.2f} "
    f"{float(cfg.get('score_threshold', 0.15)):.4f} "
    f"{float(cfg.get('spread_threshold', 0.25)):.4f} "
    f"{float(cfg.get('kelly_fraction', 0.25)):.4f} "
    f"{float(cfg.get('kelly_max_scale', 1.50)):.4f}"
)
PY
)
EOF

# 3) Generate today's short action memo
python3 -m crypto_algo.bear_unrestricted_live \
  --data-json "$DATA_JSON" \
  --memo-path "$MEMO" \
  --state-json "$STATE/unrestricted_live_state.json" \
  --n-shorts-min "$SHORT_N_MIN" \
  --n-shorts-max "$SHORT_N_MAX" \
  --min-history-bars "$SHORT_MIN_HISTORY" \
  --min-dollar-volume "$SHORT_MIN_DVOL" \
  --score-threshold "$SHORT_SCORE_TH" \
  --spread-threshold "$SHORT_SPREAD_TH" \
  --kelly-fraction "$SHORT_KF" \
  --kelly-max-scale "$SHORT_KM" \
  --nav-usd "$SHORT_NAV_USD" \
  --shadow-csv "$STATE/unrestricted_shadow_pnl_daily.csv" \
  --shadow-state-json "$STATE/unrestricted_shadow_pnl_state.json"

# 4) Record long-sleeve scenarios (top50/top100/top200)
python3 -m crypto_algo.long_sleeve_record_scenarios \
  --data-json "$DATA_JSON" \
  --state-dir "$STATE" \
  --n-longs 5 \
  --gross-long 0.90 \
  --min-history-bars 120 \
  --min-dollar-volume 5000000 \
  --score-threshold 0.15 \
  --kelly-fraction "$KELLY_FRACTION" \
  --kelly-max-scale "$KELLY_MAX_SCALE"

# 5) Generate today's long action memo (from top100 sleeve)
python3 -m crypto_algo.long_sleeve_live \
  --long-sleeve-json "$LONG_SLEEVE_JSON" \
  --memo-path "$LONG_MEMO" \
  --state-json "$LONG_MEMO_STATE" \
  --data-json "$DATA_JSON" \
  --nav-usd "$LONG_NAV_USD" \
  --shadow-csv "$LONG_TRACKER_CSV" \
  --shadow-state-json "$LONG_TRACKER_STATE"

# 6) Track short shadow PnL
python3 -m crypto_algo.shadow_pnl_daily \
  --data-json "$DATA_JSON" \
  --live-state-json "$STATE/unrestricted_live_state.json" \
  --tracker-state-json "$STATE/unrestricted_shadow_pnl_state.json" \
  --csv-path "$STATE/unrestricted_shadow_pnl_daily.csv"

# 7) Track long-sleeve shadow PnL (top100)
python3 -m crypto_algo.long_shadow_pnl_daily \
  --data-json "$DATA_JSON" \
  --long-sleeve-json "$LONG_SLEEVE_JSON" \
  --tracker-state-json "$LONG_TRACKER_STATE" \
  --csv-path "$LONG_TRACKER_CSV"

# 8) Send short action memo
TG_SHORT_ARGS=(
  --memo-path "$MEMO"
  --openclaw-config "$HOME/.openclaw/openclaw.json"
  --account "${OPENCLAW_TELEGRAM_ACCOUNT:-rabbit}"
  --discover-chat-id
)
if [[ -n "${TELEGRAM_CHAT_ID:-}" ]]; then
  TG_SHORT_ARGS+=(--chat-id "$TELEGRAM_CHAT_ID")
fi
if [[ -n "${TELEGRAM_TOPIC_ID:-}" ]]; then
  TG_SHORT_ARGS+=(--topic-id "$TELEGRAM_TOPIC_ID")
fi
python3 -m crypto_algo.telegram_notify "${TG_SHORT_ARGS[@]}"

# 9) Send long action memo
TG_LONG_ARGS=(
  --memo-path "$LONG_MEMO"
  --openclaw-config "$HOME/.openclaw/openclaw.json"
  --account "${OPENCLAW_TELEGRAM_ACCOUNT:-rabbit}"
  --discover-chat-id
)
if [[ -n "${TELEGRAM_CHAT_ID:-}" ]]; then
  TG_LONG_ARGS+=(--chat-id "$TELEGRAM_CHAT_ID")
fi
if [[ -n "${TELEGRAM_TOPIC_ID:-}" ]]; then
  TG_LONG_ARGS+=(--topic-id "$TELEGRAM_TOPIC_ID")
fi
python3 -m crypto_algo.telegram_notify "${TG_LONG_ARGS[@]}"

# 10) Send combined short+long shadow PnL summary
python3 -m crypto_algo.shadow_pnl_combined_summary \
  --short-csv "$STATE/unrestricted_shadow_pnl_daily.csv" \
  --short-state-json "$STATE/unrestricted_shadow_pnl_state.json" \
  --long-csv "$LONG_TRACKER_CSV" \
  --long-state-json "$LONG_TRACKER_STATE" \
  --out-path "$STATE/unrestricted_shadow_pnl_latest.txt"

TG_PNL_ARGS=(
  --memo-path "$STATE/unrestricted_shadow_pnl_latest.txt"
  --openclaw-config "$HOME/.openclaw/openclaw.json"
  --account "${OPENCLAW_TELEGRAM_ACCOUNT:-rabbit}"
  --discover-chat-id
)
if [[ -n "${TELEGRAM_CHAT_ID:-}" ]]; then
  TG_PNL_ARGS+=(--chat-id "$TELEGRAM_CHAT_ID")
fi
if [[ -n "${TELEGRAM_TOPIC_ID:-}" ]]; then
  TG_PNL_ARGS+=(--topic-id "$TELEGRAM_TOPIC_ID")
fi
python3 -m crypto_algo.telegram_notify "${TG_PNL_ARGS[@]}"
