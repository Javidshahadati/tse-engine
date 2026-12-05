#!/usr/bin/env python3
"""Annual expanding-window walk-forward models and sequential portfolio simulation."""
import argparse, gc, json, math, time
from pathlib import Path
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

HORIZONS = (20, 40, 60)
ID_PRICE = {"date","symbol","insCode","open","high","low","close",
            "raw_open","raw_high","raw_low","raw_close","raw_volume"}
TARGETS = {f"target_{h}" for h in HORIZONS}
FLAGS = {f"target_valid_{h}" for h in HORIZONS}

def as_bool(s):
    if pd.api.types.is_bool_dtype(s):
        return s.fillna(False).to_numpy(dtype=bool)
    return s.astype(str).str.strip().str.lower().isin({"1","true","t","yes","y"}).to_numpy(dtype=bool)

def save_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--out", default="walkforward_506_v3_output")
    ap.add_argument("--initial-years", type=int, default=10)
    ap.add_argument("--max-iter", type=int, default=80)
    ap.add_argument("--top-fraction", type=float, default=.10)
    ap.add_argument("--initial-capital", type=float, default=1_000_000_000)
    ap.add_argument("--cost-bps", type=float, nargs="+", default=[0,50,100,150])
    ap.add_argument("--return-tolerance", type=float, default=1e-5)
    a = ap.parse_args()
    if a.initial_years < 5 or not 0 < a.top_fraction <= 1:
        raise ValueError("Invalid initial-years or top-fraction")
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    src = Path(a.dataset)
    if not src.is_file() or src.stat().st_size < 100_000_000:
        raise FileNotFoundError("Dataset missing or unexpectedly small")
    print(f"[LOAD] {src} bytes={src.stat().st_size:,}", flush=True)
    df = pd.read_pickle(src)
    missing = sorted((ID_PRICE | TARGETS | FLAGS) - set(df.columns))
    if missing: raise ValueError(f"Missing columns: {missing}")
    features = sorted(set(df.columns) - ID_PRICE - TARGETS - FLAGS)
    if len(features) != 89: raise ValueError(f"Expected 89 features, got {len(features)}")
    if df[["symbol","insCode","date"]].isna().any().any(): raise ValueError("Missing identifiers")
    if df.duplicated(["insCode","date"]).any(): raise ValueError("Duplicate insCode-date")
    df["insCode"] = df["insCode"].astype(str)
    df["date"] = pd.to_numeric(df["date"], errors="raise").astype("int64")
    for c in ("open","close"): df[c] = pd.to_numeric(df[c], errors="coerce")
    df.sort_values(["insCode","date"], kind="mergesort", inplace=True)
    df.reset_index(drop=True, inplace=True)
    X = df[features].to_numpy(dtype=np.float32)
    if np.isinf(X).any(): raise ValueError("Infinite feature values")
    dates = df.date.to_numpy(dtype=np.int64)
    years = dates // 10000
    symbols = df.symbol.astype(str).to_numpy()
    inscodes = df.insCode.to_numpy()
    groups = df.groupby("insCode", sort=False, observed=True)
    year_list = sorted(int(x) for x in np.unique(years))
    if len(year_list) <= a.initial_years:
        raise ValueError(f"Need >{a.initial_years} distinct years; found {len(year_list)}")
    test_years = year_list[a.initial_years:]
    print(f"[WF] annual expanding-window folds {test_years[0]}..{test_years[-1]} ({len(test_years)} folds)", flush=True)

    fold_metrics = {h: [] for h in HORIZONS}
    target_checks = {}
    panel = df[["date","insCode","open","close"]].copy()

    for h in HORIZONS:
        y = pd.to_numeric(df[f"target_{h}"], errors="coerce").to_numpy(dtype=np.float64)
        valid = as_bool(df[f"target_valid_{h}"])
        target_end = groups.date.shift(-h).to_numpy(dtype=np.float64)
        entry_open = groups.open.shift(-1).to_numpy(dtype=np.float64)
        future_close = groups.close.shift(-h).to_numpy(dtype=np.float64)
        calc = future_close / entry_open - 1.0
        expected = np.isfinite(calc)
        comparable = expected & np.isfinite(y)
        max_err = float(np.max(np.abs(calc[comparable]-y[comparable]))) if comparable.any() else None
        flag_mismatch = int(np.count_nonzero(expected != valid))
        missing_valid = int(np.count_nonzero(expected & ~np.isfinite(y)))
        invalid_finite = int(np.count_nonzero(~expected & np.isfinite(y)))
        if flag_mismatch or missing_valid or invalid_finite or (max_err is not None and max_err > a.return_tolerance):
            raise ValueError(f"H{h} target check failed: flags={flag_mismatch}, missing={missing_valid}, invalid={invalid_finite}, max_error={max_err}")
        target_checks[str(h)] = {"expected_valid":int(expected.sum()),"flag_mismatches":flag_mismatch,
            "missing_valid_values":missing_valid,"finite_invalid_values":invalid_finite,
            "max_abs_error":max_err,"pass":True}

        pred_parts = []
        for yr in test_years:
            cutoff = yr*10000 + 101
            train = valid & np.isfinite(y) & np.isfinite(target_end) & (dates < cutoff) & (target_end < cutoff)
            test = valid & np.isfinite(y) & (years == yr)
            tr = np.flatnonzero(train); te = np.flatnonzero(test)
            if len(tr) < 10000 or len(te) < 1000:
                print(f"[SKIP H{h} {yr}] train={len(tr)} test={len(te)}", flush=True); continue
            model = HistGradientBoostingRegressor(learning_rate=.06,max_iter=a.max_iter,
                max_leaf_nodes=15,max_bins=63,min_samples_leaf=100,l2_regularization=2.0,
                early_stopping=False,random_state=42)
            t0=time.time(); model.fit(X[tr],y[tr]); prediction=model.predict(X[te]); elapsed=time.time()-t0
            vals, counts = np.unique(np.sign(y[tr]).astype(np.int8), return_counts=True)
            majority = int(vals[np.argmax(counts)])
            actual = y[te]
            da = float(np.mean(np.sign(prediction)==np.sign(actual)))
            ba = float(np.mean(majority==np.sign(actual)))
            fold_metrics[h].append({
                "test_year":yr,"cutoff_date":cutoff,"train_rows":len(tr),"test_rows":len(te),
                "train_last_date":int(dates[tr].max()),"fit_seconds":round(elapsed,2),
                "mae":float(mean_absolute_error(actual,prediction)),
                "rmse":float(math.sqrt(mean_squared_error(actual,prediction))),
                "r2":float(r2_score(actual,prediction)),
                "directional_accuracy":da,"baseline_majority_direction":majority,
                "baseline_majority_directional_accuracy":ba,
                "directional_accuracy_delta_vs_majority":da-ba,
            })
            pred_parts.append(pd.DataFrame({"date":dates[te],"symbol":symbols[te],"insCode":inscodes[te],
                "actual_return":actual,"predicted_return":prediction,"test_year":yr,"train_cutoff_date":cutoff}))
            print(f"[FOLD H{h} {yr}] train={len(tr):,} test={len(te):,} direction={da:.4f} baseline={ba:.4f} fit={elapsed:.1f}s",flush=True)
            del model,prediction,tr,te
            gc.collect()
        if not pred_parts: raise ValueError(f"No walk-forward folds for H{h}")
        predictions=pd.concat(pred_parts,ignore_index=True).sort_values(["date","insCode"],kind="mergesort")
        predictions.to_csv(out/f"walkforward_predictions_{h}d.csv.gz",index=False,compression="gzip")

    save_json(out/"target_validation.json",{"rows":len(df),"symbols":int(df.symbol.nunique()),
        "insCodes":int(df.insCode.nunique()),"features":len(features),"duplicate_insCode_date":0,
        "feature_nan_count":int(df[features].isna().sum().sum()),"horizons":target_checks,"overall_pass":True})

    summary={"method":"annual expanding-window walk-forward; each test year is predicted only by models trained on earlier data",
        "initial_training_years":a.initial_years,"test_years":test_years,"retrain_frequency":"annually",
        "purge":"each training row's per-insCode target_end_date must be strictly before January 1 of test year",
        "target_definition":"adjusted_close[t+h] / adjusted_open[t+1] - 1",
        "portfolio":{"selection":f"top {a.top_fraction:.1%} predicted return per signal date",
            "entry":"next available row adjusted open per insCode","exit":"h-th subsequent available row adjusted close per insCode",
            "cohorts":"next cohort starts only after latest exit of prior cohort","weighting":"equal weight within cohort; sequential cohort-level compounding",
            "initial_capital_rial":a.initial_capital,"cost_note":"round-trip bps sensitivity only; not verified exchange fees"},
        "horizons":{}}

    for h in HORIZONS:
        pred=pd.read_csv(out/f"walkforward_predictions_{h}d.csv.gz")
        raw=panel.copy(); raw["insCode"]=raw.insCode.astype(str)
        g=raw.groupby("insCode",sort=False,observed=True)
        raw["entry_date"]=g.date.shift(-1); raw["entry_open"]=g.open.shift(-1)
        raw["exit_date"]=g.date.shift(-h); raw["exit_close"]=g.close.shift(-h)
        raw["dataset_return"]=raw.exit_close/raw.entry_open-1.0
        cols=["date","insCode","entry_date","entry_open","exit_date","exit_close","dataset_return"]
        pred["insCode"]=pred.insCode.astype(str)
        merged=pred.merge(raw[cols],on=["date","insCode"],how="left",validate="one_to_one")
        merged.replace([np.inf,-np.inf],np.nan,inplace=True)
        merged.dropna(subset=["predicted_return","actual_return","entry_date","entry_open","exit_date","exit_close","dataset_return"],inplace=True)
        if merged.empty: raise ValueError(f"No matched backtest rows H{h}")
        err=np.abs(merged.dataset_return.to_numpy()-merged.actual_return.to_numpy())
        max_error=float(err.max())
        if max_error>a.return_tolerance: raise ValueError(f"H{h} portfolio target mismatch {max_error}")
        cohorts=[]; positions=[]; next_after=-1
        for signal in np.sort(merged.date.unique()):
            signal=int(signal)
            if signal<=next_after: continue
            day=merged[merged.date==signal].sort_values(["predicted_return","insCode"],ascending=[False,True],kind="mergesort")
            day=day[(day.entry_date>signal)&(day.exit_date>=day.entry_date)]
            if day.empty: continue
            picks=day.head(max(1,int(math.ceil(len(day)*a.top_fraction)))).copy()
            latest=int(picks.exit_date.max()); cid=len(cohorts)+1
            cohorts.append({"cohort":cid,"signal_date":signal,"signal_year":signal//10000,
                "first_entry_date":int(picks.entry_date.min()),"last_exit_date":latest,
                "positions":len(picks),"eligible_symbols":len(day),
                "gross_portfolio_return":float(picks.dataset_return.mean())})
            for r in picks.itertuples(index=False):
                positions.append({"cohort":cid,"signal_date":signal,"signal_year":signal//10000,
                    "insCode":r.insCode,"predicted_return":float(r.predicted_return),
                    "entry_date":int(r.entry_date),"entry_adjusted_open":float(r.entry_open),
                    "exit_date":int(r.exit_date),"exit_adjusted_close":float(r.exit_close),
                    "gross_return":float(r.dataset_return)})
            next_after=latest
        if not cohorts: raise ValueError(f"No sequential cohorts H{h}")
        cdf=pd.DataFrame(cohorts); pdf=pd.DataFrame(positions)
        cdf.to_csv(out/f"walkforward_cohorts_{h}d.csv",index=False)
        pdf.to_csv(out/f"walkforward_positions_{h}d.csv",index=False)
        fdf=pd.DataFrame(fold_metrics[h]); fdf.to_csv(out/f"walkforward_fold_metrics_{h}d.csv",index=False)
        result={"fold_count":len(fdf),"folds":fold_metrics[h],
            "mean_fold_directional_accuracy":float(fdf.directional_accuracy.mean()),
            "mean_fold_baseline_directional_accuracy":float(fdf.baseline_majority_directional_accuracy.mean()),
            "mean_fold_directional_delta":float(fdf.directional_accuracy_delta_vs_majority.mean()),
            "cohort_count":len(cdf),"position_count":len(pdf),
            "first_signal_date":int(cdf.signal_date.min()),"last_signal_date":int(cdf.signal_date.max()),
            "last_exit_date":int(cdf.last_exit_date.max()),"max_abs_target_reconciliation_error":max_error,
            "annual_portfolio":[],"cost_scenarios":{}}
        for yr,grp in cdf.groupby("signal_year",sort=True):
            result["annual_portfolio"].append({"year":int(yr),"cohorts":len(grp),
                "mean_gross_return":float(grp.gross_portfolio_return.mean()),
                "win_rate":float((grp.gross_portfolio_return>0).mean())})
        gross=cdf.gross_portfolio_return.to_numpy(dtype=float)
        for bps in a.cost_bps:
            net=gross-float(bps)/10000.0
            equity=a.initial_capital*np.cumprod(1.0+net)
            peaks=np.maximum.accumulate(np.r_[a.initial_capital,equity])[1:]
            dd=equity/peaks-1.0
            result["cost_scenarios"][str(bps)]={"round_trip_cost_bps_per_position":float(bps),
                "mean_net_return_per_cohort":float(net.mean()),"win_rate_net":float(np.mean(net>0)),
                "final_equity_rial":float(equity[-1]),"total_return":float(equity[-1]/a.initial_capital-1),
                "max_drawdown_on_sequential_cohort_equity":float(dd.min()),
                "best_cohort_net_return":float(net.max()),"worst_cohort_net_return":float(net.min())}
        summary["horizons"][str(h)]=result
        print(f"[PORTFOLIO H{h}] folds={len(fdf)} cohorts={len(cdf)} positions={len(pdf)} target_error={max_error:.3g}",flush=True)
    save_json(out/"walkforward_v3_summary.json",summary)
    print(json.dumps(summary,ensure_ascii=False,indent=2),flush=True)
    print("WALKFORWARD_V3_SUCCESS",flush=True)

if __name__=="__main__":
    main()
