from __future__ import annotations

import argparse
import csv
import json
import math
import random
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, pstdev

from .bear_unrestricted_backtest import _build_daily, _eligible, _regime, _target


@dataclass
class EvalMetrics:
    total_return: float
    sharpe: float
    max_drawdown: float
    avg_turnover: float
    regime_on_ratio: float


@dataclass
class CandidateResult:
    name: str
    params: dict
    by_window: dict[str, EvalMetrics]
    fitness: float


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Autoresearch loop for unrestricted short strategy")
    p.add_argument("--data-json", type=Path, required=True)
    p.add_argument("--state-dir", type=Path, default=Path("/Users/mini/crypto_algo_autoresearch_agent/state_live"))
    p.add_argument("--num-candidates", type=int, default=10)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--cost-bps", type=float, default=5.0)
    p.add_argument("--min-improvement", type=float, default=0.01)
    p.add_argument("--lookbacks", type=str, default="30,90,180")
    return p.parse_args()


def _max_dd(path: list[float]) -> float:
    peak = path[0]
    mdd = 0.0
    for x in path:
        if x > peak:
            peak = x
        dd = (x - peak) / peak
        if dd < mdd:
            mdd = dd
    return mdd


def _sharpe(step_rets: list[float], total_days: float) -> float:
    if len(step_rets) < 2:
        return 0.0
    avg = mean(step_rets)
    vol = pstdev(step_rets)
    if vol <= 1e-12:
        return 0.0
    steps_per_day = len(step_rets) / max(total_days, 1e-9)
    return (avg / vol) * math.sqrt(365.0 * steps_per_day)


def _turnover(prev: dict[str, float], new: dict[str, float]) -> float:
    keys = set(prev) | set(new)
    return 0.5 * sum(abs(new.get(k, 0.0) - prev.get(k, 0.0)) for k in keys)


def _run_backtest_window(
    days: list[int],
    px: dict[str, dict[int, dict]],
    funding: dict[str, dict[int, float]],
    lookback_days: int,
    cost_bps: float,
    params: dict,
) -> EvalMetrics:
    if len(days) < 200:
        return EvalMetrics(0.0, 0.0, 0.0, 0.0, 0.0)

    end_day = days[-1]
    cutoff = end_day - max(lookback_days, 1) * 86_400_000
    start_idx = 0
    while start_idx < len(days) - 1 and days[start_idx] < cutoff:
        start_idx += 1

    nav = 1.0
    nav_path = [1.0]
    rets: list[float] = []
    turns: list[float] = []
    active = {}
    prev_w: dict[str, float] = {}
    regime_on_days = 0

    for i in range(start_idx, len(days) - 1):
        day = days[i]
        nxt = days[i + 1]
        eligible = _eligible(
            i,
            days,
            px,
            int(params["min_history_bars"]),
            float(params["min_dollar_volume"]),
        )
        regime, on = _regime(i, days, eligible, px)
        if on:
            regime_on_days += 1

        do_rebal = i % max(int(params["rebalance_days"]), 1) == 0
        cost = 0.0
        if do_rebal:
            if on:
                tgt, _, _ = _target(
                    i,
                    days,
                    eligible,
                    px,
                    funding,
                    regime,
                    int(params["n_shorts_min"]),
                    int(params["n_shorts_max"]),
                    float(params["score_threshold"]),
                    float(params["spread_threshold"]),
                    float(params["kelly_fraction"]),
                    float(params["kelly_max_scale"]),
                )
            else:
                tgt = {}

            tw = {s: p.weight for s, p in tgt.items()}
            to = _turnover(prev_w, tw)
            turns.append(to)
            cost = to * (cost_bps / 10_000.0)
            active = tgt
            prev_w = tw

        step_price = 0.0
        step_fund = 0.0
        to_close: list[str] = []

        for s, pos in active.items():
            bt = px.get(s, {}).get(day)
            bn = px.get(s, {}).get(nxt)
            if not bt or not bn:
                continue
            c0 = float(bt["close"])
            c1 = float(bn["close"])
            hi = float(bn["high"])
            lo = float(bn["low"])
            if c0 <= 0:
                continue

            stop_p = pos.entry * (1 + pos.stop_pct)
            take_p = pos.entry * (1 - pos.take_pct)
            hit_stop = hi >= stop_p
            hit_take = lo <= take_p

            if hit_stop and hit_take:
                r = -pos.stop_pct
                to_close.append(s)
            elif hit_stop:
                r = -pos.stop_pct
                to_close.append(s)
            elif hit_take:
                r = pos.take_pct
                to_close.append(s)
            else:
                r = (c0 - c1) / c0

            step_price += abs(pos.weight) * r
            day_key = (day // 86_400_000) * 86_400_000
            f = funding.get(s, {}).get(day_key)
            if f is not None:
                step_fund += abs(pos.weight) * float(f) * 3.0

        for s in to_close:
            active.pop(s, None)
            prev_w.pop(s, None)

        ret = step_price + step_fund - cost
        nav *= 1.0 + ret
        nav_path.append(nav)
        rets.append(ret)

    total_days = (days[-1] - days[start_idx]) / 86_400_000
    return EvalMetrics(
        total_return=round(nav - 1.0, 6),
        sharpe=round(_sharpe(rets, total_days), 6),
        max_drawdown=round(_max_dd(nav_path), 6),
        avg_turnover=round(mean(turns), 6) if turns else 0.0,
        regime_on_ratio=round(regime_on_days / max(len(rets), 1), 6),
    )


def _clip(x: float, lo: float, hi: float) -> float:
    return max(lo, min(x, hi))


def _default_params() -> dict:
    return {
        "rebalance_days": 3,
        "n_shorts_min": 4,
        "n_shorts_max": 10,
        "min_history_bars": 120,
        "min_dollar_volume": 1_000_000.0,
        "score_threshold": 0.15,
        "spread_threshold": 0.25,
        "kelly_fraction": 0.25,
        "kelly_max_scale": 1.50,
    }


def _mutate(base: dict, rng: random.Random) -> dict:
    p = dict(base)

    p["rebalance_days"] = int(_clip(round(float(base["rebalance_days"]) + rng.choice([-1, 0, 1])), 1, 4))
    p["n_shorts_min"] = int(_clip(round(float(base["n_shorts_min"]) + rng.choice([-1, 0, 1])), 3, 8))
    p["n_shorts_max"] = int(_clip(round(float(base["n_shorts_max"]) + rng.choice([-2, -1, 0, 1, 2])), p["n_shorts_min"] + 1, 12))
    p["min_history_bars"] = int(_clip(round(float(base["min_history_bars"]) + rng.choice([-30, -15, 0, 15, 30])), 90, 220))

    dv_mul = 10 ** rng.uniform(-0.25, 0.25)
    p["min_dollar_volume"] = round(_clip(float(base["min_dollar_volume"]) * dv_mul, 500_000.0, 8_000_000.0), 2)

    p["score_threshold"] = round(_clip(float(base["score_threshold"]) + rng.uniform(-0.05, 0.05), 0.08, 0.30), 4)
    p["spread_threshold"] = round(_clip(float(base["spread_threshold"]) + rng.uniform(-0.08, 0.08), 0.12, 0.45), 4)
    p["kelly_fraction"] = round(_clip(float(base["kelly_fraction"]) + rng.uniform(-0.12, 0.12), 0.05, 0.75), 4)
    p["kelly_max_scale"] = round(_clip(float(base["kelly_max_scale"]) + rng.uniform(-0.35, 0.35), 0.40, 2.50), 4)
    return p


def _candidate_key(params: dict) -> str:
    ordered = {k: params[k] for k in sorted(params.keys())}
    return json.dumps(ordered, sort_keys=True)


def _fitness(by_window: dict[str, EvalMetrics]) -> float:
    w30 = by_window.get("30", EvalMetrics(0, 0, 0, 0, 0))
    w90 = by_window.get("90", EvalMetrics(0, 0, 0, 0, 0))
    w180 = by_window.get("180", EvalMetrics(0, 0, 0, 0, 0))

    # reward return/sharpe/regime selectivity; penalize drawdown and churn
    return (
        0.20 * w30.total_return
        + 0.40 * w90.total_return
        + 0.40 * w180.total_return
        + 0.05 * w90.sharpe
        + 0.05 * w180.sharpe
        + 0.03 * w90.regime_on_ratio
        - 0.25 * abs(min(w180.max_drawdown, 0.0))
        - 0.04 * w90.avg_turnover
    )


def _load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return default
    raw = path.read_text().strip()
    if not raw:
        return default
    return json.loads(raw)


def _write_tsv_row(path: Path, row: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_header = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.writer(f, delimiter="\t")
        if write_header:
            w.writerow(
                [
                    "run_utc",
                    "candidate",
                    "fitness",
                    "status",
                    "ret_30d",
                    "ret_90d",
                    "ret_180d",
                    "dd_180d",
                    "params_json",
                ]
            )
        w.writerow(row)


def main() -> int:
    args = parse_args()
    seed = args.seed if args.seed is not None else int(datetime.now(timezone.utc).timestamp())
    rng = random.Random(seed)

    payload = json.loads(args.data_json.read_text())
    days, px, funding = _build_daily(payload)
    if len(days) < 220:
        raise SystemExit("Not enough data for autoresearch loop (need >=220 bars)")

    lookbacks = [int(x.strip()) for x in args.lookbacks.split(",") if x.strip()]
    lookbacks = sorted(set(lb for lb in lookbacks if lb > 0))
    if not lookbacks:
        raise SystemExit("No valid lookbacks")

    args.state_dir.mkdir(parents=True, exist_ok=True)
    state_path = args.state_dir / "autoresearch_unrestricted_state.json"
    best_params_path = args.state_dir / "unrestricted_autoresearch_best_params.json"
    cycle_path = args.state_dir / "autoresearch_unrestricted_last_cycle.json"
    tsv_path = args.state_dir / "autoresearch_unrestricted_results.tsv"

    state = _load_json(
        state_path,
        {
            "run_count": 0,
            "champion_params": _default_params(),
            "champion_fitness": -1e18,
            "champion_since_utc": None,
            "history": [],
        },
    )

    champion = dict(state.get("champion_params") or _default_params())
    seen = {_candidate_key(champion)}
    candidates = [("champion", champion)]

    for i in range(max(args.num_candidates - 1, 0)):
        tries = 0
        cand = None
        while tries < 20:
            tries += 1
            base = champion if rng.random() < 0.7 else _default_params()
            maybe = _mutate(base, rng)
            key = _candidate_key(maybe)
            if key not in seen:
                seen.add(key)
                cand = maybe
                break
        if cand is None:
            cand = _mutate(champion, rng)
        candidates.append((f"mutant_{i + 1}", cand))

    results: list[CandidateResult] = []
    for name, params in candidates:
        by_window: dict[str, EvalMetrics] = {}
        for lb in lookbacks:
            by_window[str(lb)] = _run_backtest_window(days, px, funding, lb, args.cost_bps, params)
        fit = _fitness(by_window)
        results.append(CandidateResult(name=name, params=params, by_window=by_window, fitness=fit))

    results.sort(key=lambda r: r.fitness, reverse=True)
    best = results[0]

    prev_champion_fitness = float(state.get("champion_fitness", -1e18))
    improvement = best.fitness - prev_champion_fitness
    keep = improvement >= float(args.min_improvement)

    run_utc = datetime.now(timezone.utc).isoformat()
    status = "keep" if keep else "discard"

    if keep:
        state["champion_params"] = best.params
        state["champion_fitness"] = round(best.fitness, 8)
        state["champion_since_utc"] = run_utc

    state["run_count"] = int(state.get("run_count", 0)) + 1
    hist = list(state.get("history") or [])
    hist.append(
        {
            "run_utc": run_utc,
            "seed": seed,
            "best_candidate": best.name,
            "best_fitness": round(best.fitness, 8),
            "prev_champion_fitness": round(prev_champion_fitness, 8),
            "improvement": round(improvement, 8),
            "decision": status,
        }
    )
    state["history"] = hist[-200:]

    state_path.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")

    promoted = {
        "generated_utc": run_utc,
        "decision": status,
        "min_improvement": float(args.min_improvement),
        "seed": seed,
        "num_candidates": len(candidates),
        "champion_fitness": float(state["champion_fitness"]),
        "champion_params": state["champion_params"],
        "last_cycle_best": {
            "name": best.name,
            "fitness": round(best.fitness, 8),
            "params": best.params,
            "metrics": {
                k: {
                    "total_return": v.total_return,
                    "sharpe": v.sharpe,
                    "max_drawdown": v.max_drawdown,
                    "avg_turnover": v.avg_turnover,
                    "regime_on_ratio": v.regime_on_ratio,
                }
                for k, v in best.by_window.items()
            },
        },
    }
    best_params_path.write_text(json.dumps(promoted, indent=2, sort_keys=True) + "\n")

    cycle_payload = {
        "generated_utc": run_utc,
        "seed": seed,
        "lookbacks": lookbacks,
        "decision": status,
        "results": [
            {
                "name": r.name,
                "fitness": round(r.fitness, 8),
                "params": r.params,
                "metrics": {
                    k: {
                        "total_return": v.total_return,
                        "sharpe": v.sharpe,
                        "max_drawdown": v.max_drawdown,
                        "avg_turnover": v.avg_turnover,
                        "regime_on_ratio": v.regime_on_ratio,
                    }
                    for k, v in r.by_window.items()
                },
            }
            for r in results
        ],
    }
    cycle_path.write_text(json.dumps(cycle_payload, indent=2, sort_keys=True) + "\n")

    for r in results:
        m30 = r.by_window.get("30", EvalMetrics(0, 0, 0, 0, 0))
        m90 = r.by_window.get("90", EvalMetrics(0, 0, 0, 0, 0))
        m180 = r.by_window.get("180", EvalMetrics(0, 0, 0, 0, 0))
        row_status = status if r.name == best.name else "candidate"
        _write_tsv_row(
            tsv_path,
            [
                run_utc,
                r.name,
                f"{r.fitness:.8f}",
                row_status,
                f"{m30.total_return:.6f}",
                f"{m90.total_return:.6f}",
                f"{m180.total_return:.6f}",
                f"{m180.max_drawdown:.6f}",
                json.dumps(r.params, sort_keys=True),
            ],
        )

    print(
        json.dumps(
            {
                "run_utc": run_utc,
                "decision": status,
                "num_candidates": len(results),
                "best_candidate": best.name,
                "best_fitness": round(best.fitness, 8),
                "champion_fitness": round(float(state["champion_fitness"]), 8),
                "best_params_path": str(best_params_path),
                "cycle_path": str(cycle_path),
                "tsv_path": str(tsv_path),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
