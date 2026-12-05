#!/usr/bin/env python3
import argparse, json, math
from pathlib import Path
import numpy as np
import pandas as pd

HORIZONS = (20, 40, 60)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pred-dir", default="training_506_output")
    ap.add_argument("--out", default="backtest_506_output")
    ap.add_argument("--initial-capital", type=float, default=1_000_000_000)
    ap.add_argument("--top-fraction", type=float, default=0.10)
    ap.add_argument("--cost-bps", type=float, nargs="+", default=[0, 50, 100, 150],
                    help="Round-trip cost scenarios in basis points per position")
    a = ap.parse_args()
    pred_dir, out = Path(a.pred_dir), Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    summary = {
        "method": "non-overlapping sequential cross-sectional cohorts",
        "initial_capital_rial": a.initial_capital,
        "top_fraction": a.top_fraction,
        "selection": "top predicted_return per signal date; equal weight",
        "holding_period": "actual_return is open[t+1] to close[t+h] within each insCode",
        "rebalance": "one cohort every h distinct market dates; no overlapping cohorts",
        "cost_note": "cost-bps are assumed round-trip costs; scenarios are sensitivity analysis, not verified exchange fees",
        "horizons": {}
    }

    for h in HORIZONS:
        path = pred_dir / f"predictions_{h}d_test.csv.gz"
        if not path.is_file():
            raise FileNotFoundError(path)
        df = pd.read_csv(path)
        required = {"date","symbol","insCode","actual_return","predicted_return"}
        if not required.issubset(df.columns):
            raise ValueError(f"{path.name}: missing columns {sorted(required-set(df.columns))}")
        df = df.dropna(subset=["date","insCode","actual_return","predicted_return"]).copy()
        df["date"] = pd.to_numeric(df["date"], errors="raise").astype("int64")
        df = df.replace([np.inf, -np.inf], np.nan).dropna(subset=["actual_return","predicted_return"])
        dates = np.sort(df["date"].unique())
        if len(dates) <= h:
            raise ValueError(f"Not enough signal dates for horizon {h}")

        # Choose non-overlapping signal-date cohorts. Each symbol's actual_return
        # already uses its own next-session open and h-th-session close.
        chosen_dates = dates[::h]
        trade_rows = []
        for date in chosen_dates:
            day = df[df["date"] == date].sort_values(
                ["predicted_return","insCode"], ascending=[False, True], kind="mergesort"
            )
            n = max(1, int(math.ceil(len(day) * a.top_fraction)))
            picks = day.head(n).copy()
            gross = float(picks["actual_return"].mean())
            trade_rows.append({
                "signal_date": int(date), "selected_symbols": int(n),
                "available_symbols": int(len(day)),
                "gross_portfolio_return": gross,
                "mean_predicted_return": float(picks["predicted_return"].mean()),
                "selected_insCodes": ";".join(picks["insCode"].astype(str).tolist())
            })
        trades = pd.DataFrame(trade_rows)
        trades.to_csv(out / f"trades_{h}d.csv", index=False)
        horizon_result = {
            "signal_cohorts": int(len(trades)),
            "first_signal_date": int(trades.signal_date.min()),
            "last_signal_date": int(trades.signal_date.max()),
            "cost_scenarios": {}
        }
        for bps in a.cost_bps:
            cost = float(bps) / 10000.0
            net_returns = trades["gross_portfolio_return"].to_numpy(dtype=float) - cost
            equity = a.initial_capital * np.cumprod(1.0 + net_returns)
            peak = np.maximum.accumulate(np.r_[a.initial_capital, equity])[1:]
            drawdown = equity / peak - 1.0
            horizon_result["cost_scenarios"][str(bps)] = {
                "round_trip_cost_bps_per_position": float(bps),
                "mean_gross_return_per_cohort": float(trades.gross_portfolio_return.mean()),
                "mean_net_return_per_cohort": float(np.mean(net_returns)),
                "win_rate_net": float(np.mean(net_returns > 0)),
                "final_equity_rial": float(equity[-1]),
                "total_return": float(equity[-1] / a.initial_capital - 1.0),
                "max_drawdown_on_cohort_equity": float(np.min(drawdown)),
                "best_cohort_net_return": float(np.max(net_returns)),
                "worst_cohort_net_return": float(np.min(net_returns))
            }
        horizon_result["trades_file"] = f"trades_{h}d.csv"
        summary["horizons"][str(h)] = horizon_result

    (out / "backtest_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("BACKTEST_SUCCESS")

if __name__ == "__main__":
    main()
