#!/usr/bin/env python3
"""Event-driven, cash-constrained V4 backtest using OOF V3 predictions.

This is a research simulator, not an exchange execution emulator. It uses
adjusted open/close for return accounting and raw close*raw_volume for a
lagged liquidity constraint. Position units are adjusted-equivalent units.
"""
import argparse
import gc
import json
import math
from collections import Counter, defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

HORIZONS = (20, 40, 60)
REQUIRED = {"date", "symbol", "insCode", "open", "close", "raw_close", "raw_volume"}


def as_num(s):
    return pd.to_numeric(s, errors="coerce").astype("float64")


def finite_positive(x):
    return x is not None and np.isfinite(x) and x > 0


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")


def load_panel(path, min_adv):
    df = pd.read_pickle(path)
    missing = sorted(REQUIRED - set(df.columns))
    if missing:
        raise ValueError(f"Dataset missing required columns: {missing}")
    if df[["date", "symbol", "insCode"]].isna().any().any():
        raise ValueError("Missing date/symbol/insCode")
    df = df[["date", "symbol", "insCode", "open", "close", "raw_close", "raw_volume"]].copy()
    df["date"] = pd.to_numeric(df["date"], errors="raise").astype("int64")
    df["insCode"] = df["insCode"].astype(str)
    for c in ("open", "close", "raw_close", "raw_volume"):
        df[c] = as_num(df[c])
    df.sort_values(["insCode", "date"], kind="mergesort", inplace=True)
    df.reset_index(drop=True, inplace=True)
    if df.duplicated(["insCode", "date"]).any():
        raise ValueError("Duplicate insCode-date rows")
    g = df.groupby("insCode", sort=False, observed=True)
    turnover = df["raw_close"] * df["raw_volume"]
    # Strictly lagged: signal-date liquidity uses only the prior 20 instrument rows.
    lagged_turnover = turnover.groupby(df["insCode"], sort=False).shift(1)
    df["adv20_rial"] = lagged_turnover.groupby(df["insCode"], sort=False).transform(
        lambda s: s.rolling(20, min_periods=10).median()
    )
    df["momentum20"] = df["close"] / g["close"].shift(20) - 1.0
    return df


def prepare_candidates(df, pred_path, h, top_fraction, min_adv):
    pred = pd.read_csv(pred_path)
    req = {"date", "insCode", "predicted_return", "actual_return"}
    if not req.issubset(pred.columns):
        raise ValueError(f"{pred_path} missing columns: {sorted(req-set(pred.columns))}")
    pred = pred.drop(columns=["symbol"], errors="ignore")
    pred["date"] = pd.to_numeric(pred["date"], errors="raise").astype("int64")
    pred["insCode"] = pred["insCode"].astype(str)
    pred["predicted_return"] = as_num(pred["predicted_return"])
    pred["actual_return"] = as_num(pred["actual_return"])
    if pred.duplicated(["date", "insCode"]).any():
        raise ValueError(f"Duplicate prediction date/insCode H{h}")

    g = df.groupby("insCode", sort=False, observed=True)
    panel = df[["date", "insCode", "symbol", "open", "close", "raw_close", "raw_volume", "adv20_rial", "momentum20"]].copy()
    panel["entry_date"] = g["date"].shift(-1).to_numpy()
    panel["entry_open"] = g["open"].shift(-1).to_numpy()
    panel["exit_date"] = g["date"].shift(-h).to_numpy()
    panel["exit_close"] = g["close"].shift(-h).to_numpy()
    panel["target_recalc"] = panel["exit_close"] / panel["entry_open"] - 1.0
    merged = pred.merge(panel, on=["date", "insCode"], how="left", validate="one_to_one")
    merged.replace([np.inf, -np.inf], np.nan, inplace=True)
    merged.dropna(subset=["predicted_return", "actual_return", "entry_date", "entry_open", "exit_date", "exit_close", "target_recalc", "adv20_rial"], inplace=True)
    merged["entry_date"] = merged["entry_date"].astype("int64")
    merged["exit_date"] = merged["exit_date"].astype("int64")
    if merged.empty:
        raise ValueError(f"No mapped predictions H{h}")
    max_err = float(np.max(np.abs(merged["target_recalc"].to_numpy() - merged["actual_return"].to_numpy())))
    if max_err > 1e-5:
        raise ValueError(f"H{h} prediction/data return mismatch: {max_err}")

    diagnostics = {
        "prediction_rows": int(len(pred)),
        "mapped_rows": int(len(merged)),
        "target_reconciliation_max_abs_error": max_err,
        "liquidity_min_adv20_rial": float(min_adv),
        "adv20_p10_rial": float(merged.adv20_rial.quantile(.10)),
        "adv20_median_rial": float(merged.adv20_rial.median()),
        "adv20_p90_rial": float(merged.adv20_rial.quantile(.90)),
        "eligible_after_liquidity": int((merged.adv20_rial >= min_adv).sum()),
        "excluded_below_min_adv20": int((merged.adv20_rial < min_adv).sum()),
    }
    merged = merged[(merged.adv20_rial >= min_adv) & (merged.entry_date > merged.date) &
                    (merged.exit_date >= merged.entry_date) & (merged.entry_open > 0) &
                    (merged.exit_close > 0)]
    if merged.empty:
        raise ValueError(f"No eligible rows after liquidity filter H{h}; lower --min-adv-rial only if justified")

    def select(score_col, strategy):
        x = merged.dropna(subset=[score_col]).copy()
        if x.empty:
            raise ValueError(f"No rows for {strategy} H{h}")
        x["score"] = x[score_col]
        x["rank"] = x.groupby("date", sort=False)["score"].rank(method="first", ascending=False)
        x["day_count"] = x.groupby("date", sort=False)["score"].transform("size")
        x = x[x["rank"] <= np.ceil(x["day_count"] * top_fraction)]
        x["strategy"] = strategy
        return x[["date", "insCode", "symbol", "score", "entry_date", "entry_open", "exit_date", "exit_close", "adv20_rial", "actual_return", "strategy"]].copy()

    model = select("predicted_return", "model")
    momentum = select("momentum20", "momentum20_baseline")
    diagnostics["model_selected_candidates"] = int(len(model))
    diagnostics["momentum_selected_candidates"] = int(len(momentum))
    return {"model": model, "momentum20_baseline": momentum}, diagnostics


def simulate(df, candidates, initial_capital, max_positions, max_position_weight,
             max_participation, cost_bps, strategy, h):
    """Cash-constrained daily event simulation; entries at open, exits at close."""
    pending = defaultdict(list)
    for r in candidates.itertuples(index=False):
        pending[int(r.entry_date)].append(r)
    dates = np.sort(df["date"].unique())
    start_date = min(pending) if pending else int(dates[-1])
    end_date = max(int(r.exit_date) for r in candidates.itertuples(index=False)) if len(candidates) else start_date
    dates = dates[(dates >= start_date) & (dates <= end_date)]
    cash = float(initial_capital)
    holdings = {}
    trades = []
    curve = []
    skipped = Counter()
    total_entries = 0

    for date, day in df[df.date.isin(dates)].groupby("date", sort=True):
        date = int(date)
        price_map = {}
        for ins, op, cl in zip(day.insCode.to_numpy(), day.open.to_numpy(), day.close.to_numpy()):
            price_map[ins] = (op, cl)

        # Open valuation of existing holdings; stale close is carried if no quote exists.
        open_values = {}
        for ins, pos in holdings.items():
            op, _ = price_map.get(ins, (np.nan, np.nan))
            open_values[ins] = pos["units"] * op if finite_positive(op) else pos["last_value"]
        nav_open = cash + sum(open_values.values())

        todays = pending.get(date, [])
        todays = sorted(todays, key=lambda r: (-float(r.score), str(r.insCode)))
        entered_today = 0
        for r in todays:
            ins = str(r.insCode)
            if ins in holdings:
                skipped["already_held"] += 1
                continue
            if len(holdings) >= max_positions:
                skipped["max_positions"] += 1
                continue
            op, _ = price_map.get(ins, (np.nan, np.nan))
            if not finite_positive(op):
                skipped["missing_entry_open"] += 1
                continue
            target_notional = nav_open * max_position_weight
            liquidity_cap = float(r.adv20_rial) * max_participation
            notional = min(target_notional, cash, liquidity_cap)
            if notional <= 0 or not np.isfinite(notional):
                skipped["no_cash_or_liquidity"] += 1
                continue
            units = notional / float(op)  # adjusted-equivalent units, not literal share count
            cash -= notional
            holdings[ins] = {
                "symbol": str(r.symbol), "units": units, "entry_date": date,
                "signal_date": int(r.date), "entry_price": float(op),
                "exit_date": int(r.exit_date), "entry_notional": notional,
                "last_value": notional, "score": float(r.score),
                "adv20_rial": float(r.adv20_rial),
            }
            entered_today += 1
            total_entries += 1

        # Close valuation and scheduled exits. Exit proceeds become cash after today's entries.
        exit_ins = []
        exits_today = 0
        for ins, pos in holdings.items():
            _, cl = price_map.get(ins, (np.nan, np.nan))
            if finite_positive(cl):
                pos["last_value"] = pos["units"] * float(cl)
            if pos["exit_date"] <= date and finite_positive(cl):
                gross_value = pos["last_value"]
                cost = pos["entry_notional"] * cost_bps / 10000.0
                net_proceeds = gross_value - cost
                cash += net_proceeds
                net_pnl = net_proceeds - pos["entry_notional"]
                trades.append({
                    "horizon": h, "strategy": strategy, "signal_date": pos["signal_date"],
                    "insCode": ins, "symbol": pos["symbol"], "entry_date": pos["entry_date"],
                    "exit_date_scheduled": pos["exit_date"], "exit_date_actual": date,
                    "entry_adjusted_open": pos["entry_price"], "exit_adjusted_close": float(cl),
                    "entry_notional_rial": pos["entry_notional"], "gross_exit_value_rial": gross_value,
                    "cost_rial": cost, "gross_pnl_rial": gross_value-pos["entry_notional"],
                    "net_pnl_rial": net_pnl, "net_return": net_pnl/pos["entry_notional"],
                    "predicted_or_momentum_score": pos["score"], "adv20_rial_at_signal": pos["adv20_rial"],
                    "participation_cap_rial": pos["adv20_rial"]*max_participation,
                    "exit_delayed": bool(date != pos["exit_date"]),
                })
                exit_ins.append(ins)
                exits_today += 1
        for ins in exit_ins:
            del holdings[ins]

        market_value = sum(pos["last_value"] for pos in holdings.values())
        equity = cash + market_value
        curve.append({"date": date, "cash_rial": cash, "market_value_rial": market_value,
                      "equity_rial": equity, "open_positions": len(holdings),
                      "entries": entered_today, "exits": exits_today})

    # Mark any residual holdings; do not silently invent a fill.
    residual_value = sum(p["last_value"] for p in holdings.values())
    cdf = pd.DataFrame(curve)
    tdf = pd.DataFrame(trades)
    if cdf.empty:
        raise ValueError(f"Empty equity curve {strategy} H{h}")
    equity = cdf.equity_rial.to_numpy(dtype=float)
    peaks = np.maximum.accumulate(np.r_[initial_capital, equity])[1:]
    drawdown = equity / peaks - 1.0
    sessions = max(1, len(cdf)-1)
    final_equity = float(equity[-1])
    cagr = (final_equity / initial_capital) ** (240.0 / sessions) - 1.0 if final_equity > 0 else -1.0
    annual = []
    cdf["year"] = cdf.date // 10000
    previous_year_end = float(initial_capital)
    for year, grp in cdf.groupby("year", sort=True):
        year_end = float(grp.equity_rial.iloc[-1])
        annual.append({"year": int(year), "start_equity_rial": previous_year_end,
                       "end_equity_rial": year_end,
                       "return": float(year_end/previous_year_end-1.0),
                       "sessions": int(len(grp))})
        previous_year_end = year_end
    summary = {
        "strategy": strategy, "horizon_sessions": h, "cost_round_trip_bps": float(cost_bps),
        "initial_capital_rial": float(initial_capital), "final_equity_marked_rial": final_equity,
        "total_return_marked": float(final_equity/initial_capital-1.0), "cagr_240_sessions": float(cagr),
        "max_drawdown_daily_marked": float(drawdown.min()), "daily_sessions": int(len(cdf)),
        "completed_trades": int(len(tdf)), "entries": int(total_entries),
        "open_positions_at_end": int(len(holdings)), "open_positions_marked_value_rial": float(residual_value),
        "win_rate_net_completed_trades": float((tdf.net_return > 0).mean()) if len(tdf) else None,
        "mean_net_trade_return": float(tdf.net_return.mean()) if len(tdf) else None,
        "total_cost_rial": float(tdf.cost_rial.sum()) if len(tdf) else 0.0,
        "gross_exposure_cap": "cash only; no leverage; maximum position count and per-position weight enforced",
        "skipped_orders": dict(skipped), "annual": annual,
    }
    return summary, cdf.drop(columns=["year"]), tdf


def buy_hold_reference(df, start_date, end_date, initial_capital):
    """Diagnostic equal-weight buy-and-hold of symbols; not an executable index."""
    sub = df[(df.date >= start_date) & (df.date <= end_date)].copy()
    rows = []
    for ins, g in sub.groupby("insCode", sort=False, observed=True):
        g = g.sort_values("date")
        valid_entry = g[np.isfinite(g.open) & (g.open > 0)]
        valid_exit = g[np.isfinite(g.close) & (g.close > 0)]
        if valid_entry.empty or valid_exit.empty:
            continue
        entry = float(valid_entry.iloc[0].open)
        exitp = float(valid_exit.iloc[-1].close)
        rows.append(exitp/entry-1.0)
    if not rows:
        return {"symbols": 0, "mean_return": None, "final_reference_rial": None}
    mean_ret = float(np.mean(rows))
    return {"symbols": len(rows), "mean_return": mean_ret,
            "final_reference_rial": float(initial_capital*(1.0+mean_ret)),
            "warning": "Diagnostic only: equal-weight static 506-symbol basket, no costs, no liquidity/cash constraints, and possible survivorship bias."}


def self_test():
    # A two-name toy portfolio verifies cash conservation, max-position cap, and exit accounting.
    dates = np.array([20200101,20200102,20200103,20200104], dtype=np.int64)
    df = pd.DataFrame({"date": np.repeat(dates,2), "insCode": ["A","B"]*4,
        "symbol": ["A","B"]*4, "open": [10,10,10,10,11,9,12,8],
        "close": [10,10,11,9,12,8,12,8]})
    cand = pd.DataFrame([
        {"date":20200101,"insCode":"A","symbol":"A","score":2.,"entry_date":20200102,"entry_open":10.,"exit_date":20200103,"exit_close":12.,"adv20_rial":1e9},
        {"date":20200101,"insCode":"B","symbol":"B","score":1.,"entry_date":20200102,"entry_open":10.,"exit_date":20200103,"exit_close":8.,"adv20_rial":1e9},
    ])
    s, c, t = simulate(df, cand, 1000., 1, .5, .05, 0., "selftest", 1)
    assert s["completed_trades"] == 1, s
    assert s["entries"] == 1, s
    assert s["final_equity_marked_rial"] <= 1100.000001, s
    assert s["open_positions_at_end"] == 0, s
    print("SELF_TEST_PASS")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset")
    ap.add_argument("--pred-dir")
    ap.add_argument("--out", default="backtest_506_v4_output")
    ap.add_argument("--initial-capital", type=float, default=1_000_000_000)
    ap.add_argument("--top-fraction", type=float, default=.10)
    ap.add_argument("--min-adv-rial", type=float, default=100_000_000)
    ap.add_argument("--max-positions", type=int, default=20)
    ap.add_argument("--max-position-weight", type=float, default=.05)
    ap.add_argument("--max-participation", type=float, default=.05)
    ap.add_argument("--cost-bps", type=float, nargs="+", default=[0,50,100,150])
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        self_test(); return
    if not a.dataset or not a.pred_dir:
        ap.error("--dataset and --pred-dir are required unless --self-test is used")
    if a.initial_capital <= 0 or a.max_positions <= 0 or not 0 < a.top_fraction <= 1:
        raise ValueError("Invalid capital, max positions, or top fraction")
    if not 0 < a.max_position_weight <= 1 or not 0 < a.max_participation <= 1:
        raise ValueError("Position weight and participation must be in (0,1]")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    print("[LOAD] dataset", flush=True)
    df = load_panel(a.dataset, a.min_adv_rial)
    print(f"[DATA] rows={len(df):,} symbols={df.symbol.nunique()} insCodes={df.insCode.nunique()}", flush=True)
    summary = {
        "method": "event-driven daily portfolio; entry at next instrument session adjusted open; exit at h-th instrument session adjusted close",
        "cash_rule": "cash-only; no leverage; entries at open, exits at close; exit cash cannot fund same-day open entries",
        "sizing": {"max_concurrent_positions": a.max_positions, "max_position_weight_of_opening_NAV": a.max_position_weight,
                   "max_participation_of_lagged_median_turnover": a.max_participation,
                   "min_lagged_median_turnover_rial": a.min_adv_rial},
        "liquidity": "raw_close * raw_volume; rolling 20 instrument sessions, shifted one row so signal-day volume is excluded",
        "cost_note": "round-trip cost sensitivity per completed trade; not claimed to be official exchange fees",
        "price_note": "adjusted open/close are used for economic return accounting; position units are adjusted-equivalent, not literal exchange share counts or verified fills",
        "benchmarks": {"momentum20": "same cash, position, liquidity and cost constraints; ranks trailing 20-session adjusted return",
                       "equal_weight_buy_hold": "diagnostic only; no costs/cash constraints and possible survivorship bias"},
        "horizons": {},
    }
    diagnostics = {}
    for h in HORIZONS:
        pred_path = Path(a.pred_dir) / f"walkforward_predictions_{h}d.csv.gz"
        candidates, diag = prepare_candidates(df, pred_path, h, a.top_fraction, a.min_adv_rial)
        diagnostics[str(h)] = diag
        hres = {"candidate_diagnostics": diag, "strategies": {}}
        for strategy, cand in candidates.items():
            hres["strategies"][strategy] = {}
            for bps in a.cost_bps:
                print(f"[SIM] H{h} {strategy} cost={bps}bps candidates={len(cand):,}", flush=True)
                s, curve, trades = simulate(df, cand, a.initial_capital, a.max_positions,
                    a.max_position_weight, a.max_participation, float(bps), strategy, h)
                key = str(float(bps)).rstrip("0").rstrip(".")
                hres["strategies"][strategy][key] = s
                curve.to_csv(out/f"equity_{h}d_{strategy}_{key}bps.csv", index=False)
                trades.to_csv(out/f"trades_{h}d_{strategy}_{key}bps.csv", index=False)
                print(f"[DONE] H{h} {strategy} {bps}bps final={s['final_equity_marked_rial']:.0f} DD={s['max_drawdown_daily_marked']:.4f} trades={s['completed_trades']}", flush=True)
        # Diagnostic buy-and-hold uses model strategy simulation date range.
        model_cand = candidates["model"]
        start = int(model_cand.entry_date.min()); end = int(model_cand.exit_date.max())
        hres["equal_weight_buy_hold_reference"] = buy_hold_reference(df, start, end, a.initial_capital)
        summary["horizons"][str(h)] = hres
        gc.collect()
    write_json(out/"v4_summary.json", summary)
    write_json(out/"liquidity_diagnostics.json", diagnostics)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("BACKTEST_V4_SUCCESS")

if __name__ == "__main__":
    main()
