#!/usr/bin/env python3
import argparse, json, math
from pathlib import Path
import numpy as np
import pandas as pd

HORIZONS = (20, 40, 60)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--pred-dir", default="training_506_output")
    ap.add_argument("--out", default="backtest_506_v2_output")
    ap.add_argument("--initial-capital", type=float, default=1_000_000_000)
    ap.add_argument("--top-fraction", type=float, default=0.10)
    ap.add_argument("--cost-bps", type=float, nargs="+", default=[0, 50, 100, 150])
    ap.add_argument("--return-tolerance", type=float, default=1e-5)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    raw = pd.read_pickle(a.dataset)
    required = {"date", "insCode", "open", "close"}
    if not required.issubset(raw.columns):
        raise ValueError(f"Dataset missing columns: {sorted(required-set(raw.columns))}")
    raw = raw[["date", "insCode", "open", "close"]].copy()
    raw["insCode"] = raw["insCode"].astype(str)
    raw["date"] = pd.to_numeric(raw["date"], errors="raise").astype("int64")
    raw["open"] = pd.to_numeric(raw["open"], errors="coerce")
    raw["close"] = pd.to_numeric(raw["close"], errors="coerce")
    raw.sort_values(["insCode", "date"], kind="mergesort", inplace=True)
    if raw.duplicated(["insCode", "date"]).any():
        raise ValueError("Duplicate insCode-date rows in dataset")

    summary = {
        "method": "strictly sequential cohorts; instrument-specific entry and exit dates; no cohort overlap",
        "entry": "next available row's adjusted open within each insCode",
        "exit": "h-th subsequent available row's adjusted close within each insCode",
        "capital_rule": "equal-weight positions; next cohort starts only after latest exit in prior cohort",
        "top_fraction": a.top_fraction,
        "initial_capital_rial": a.initial_capital,
        "cost_note": "round-trip bps sensitivity only; not verified exchange fees",
        "horizons": {}
    }

    for h in HORIZONS:
        path = Path(a.pred_dir) / f"predictions_{h}d_test.csv.gz"
        pred = pd.read_csv(path)
        req = {"date", "insCode", "predicted_return", "actual_return"}
        if not req.issubset(pred.columns):
            raise ValueError(f"{path.name} missing {sorted(req-set(pred.columns))}")
        pred["insCode"] = pred["insCode"].astype(str)
        pred["date"] = pd.to_numeric(pred["date"], errors="raise").astype("int64")
        pred["predicted_return"] = pd.to_numeric(pred["predicted_return"], errors="coerce")
        pred["actual_return"] = pd.to_numeric(pred["actual_return"], errors="coerce")

        panel = raw.copy()
        g = panel.groupby("insCode", sort=False, observed=True)
        panel["entry_date"] = g["date"].shift(-1)
        panel["entry_open"] = g["open"].shift(-1)
        panel["exit_date"] = g["date"].shift(-h)
        panel["exit_close"] = g["close"].shift(-h)
        panel["dataset_return"] = panel["exit_close"] / panel["entry_open"] - 1.0
        panel = panel[["date", "insCode", "entry_date", "entry_open", "exit_date", "exit_close", "dataset_return"]]

        merged = pred.merge(panel, on=["date", "insCode"], how="left", validate="one_to_one")
        merged = merged.replace([np.inf, -np.inf], np.nan)
        merged.dropna(subset=["predicted_return", "actual_return", "entry_date", "entry_open", "exit_date", "exit_close", "dataset_return"], inplace=True)
        if merged.empty:
            raise ValueError(f"No valid matched rows for horizon {h}")
        merged["entry_date"] = merged["entry_date"].astype("int64")
        merged["exit_date"] = merged["exit_date"].astype("int64")
        err = np.abs(merged["dataset_return"].to_numpy() - merged["actual_return"].to_numpy())
        max_err = float(err.max())
        if max_err > a.return_tolerance:
            raise ValueError(f"H{h} return mismatch: max_abs_error={max_err:.8g}")

        signal_dates = np.sort(merged["date"].unique())
        rows, detail = [], []
        next_signal_after = -1
        for date_value in signal_dates:
            date = int(date_value)
            if date <= next_signal_after:
                continue
            day = merged[merged["date"] == date].sort_values(
                ["predicted_return", "insCode"], ascending=[False, True], kind="mergesort"
            )
            day = day[(day["entry_date"] > date) & (day["exit_date"] >= day["entry_date"])]
            if day.empty:
                continue
            n = max(1, int(math.ceil(len(day) * a.top_fraction)))
            picks = day.head(n).copy()
            latest_exit = int(picks["exit_date"].max())
            cohort_id = len(rows) + 1
            rows.append({
                "cohort": cohort_id, "signal_date": date,
                "first_entry_date": int(picks["entry_date"].min()),
                "last_exit_date": latest_exit,
                "positions": int(len(picks)), "eligible_symbols": int(len(day)),
                "gross_portfolio_return": float(picks["dataset_return"].mean()),
                "mean_predicted_return": float(picks["predicted_return"].mean()),
                "max_abs_target_reconciliation_error": max_err
            })
            for r in picks.itertuples(index=False):
                detail.append({
                    "cohort": cohort_id, "signal_date": date, "symbol_insCode": r.insCode,
                    "predicted_return": float(r.predicted_return),
                    "entry_date": int(r.entry_date), "entry_adjusted_open": float(r.entry_open),
                    "exit_date": int(r.exit_date), "exit_adjusted_close": float(r.exit_close),
                    "gross_return": float(r.dataset_return)
                })
            next_signal_after = latest_exit

        if not rows:
            raise ValueError(f"No executable cohorts for horizon {h}")
        cohorts = pd.DataFrame(rows)
        positions = pd.DataFrame(detail)
        cohorts.to_csv(out / f"cohorts_{h}d.csv", index=False)
        positions.to_csv(out / f"positions_{h}d.csv", index=False)
        hresult = {
            "cohorts": len(cohorts), "positions": len(positions),
            "first_signal_date": int(cohorts.signal_date.min()),
            "last_signal_date": int(cohorts.signal_date.max()),
            "last_exit_date": int(cohorts.last_exit_date.max()),
            "max_abs_target_reconciliation_error": max_err,
            "cost_scenarios": {}
        }
        for bps in a.cost_bps:
            net = cohorts["gross_portfolio_return"].to_numpy(dtype=float) - float(bps) / 10000.0
            equity = a.initial_capital * np.cumprod(1.0 + net)
            peaks = np.maximum.accumulate(np.r_[a.initial_capital, equity])[1:]
            dd = equity / peaks - 1.0
            hresult["cost_scenarios"][str(bps)] = {
                "round_trip_cost_bps_per_position": float(bps),
                "mean_gross_return_per_cohort": float(cohorts.gross_portfolio_return.mean()),
                "mean_net_return_per_cohort": float(net.mean()),
                "win_rate_net": float(np.mean(net > 0)),
                "final_equity_rial": float(equity[-1]),
                "total_return": float(equity[-1] / a.initial_capital - 1.0),
                "max_drawdown_on_sequential_cohort_equity": float(dd.min()),
                "best_cohort_net_return": float(net.max()),
                "worst_cohort_net_return": float(net.min())
            }
        hresult["cohorts_file"] = f"cohorts_{h}d.csv"
        hresult["positions_file"] = f"positions_{h}d.csv"
        summary["horizons"][str(h)] = hresult

    (out / "backtest_v2_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print("BACKTEST_V2_SUCCESS")

if __name__ == "__main__":
    main()
