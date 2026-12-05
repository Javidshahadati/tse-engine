#!/usr/bin/env python3
"""Train 20, 40 and 60 session models from the validated 506-symbol panel."""
import argparse, gc, json, math, time
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

HORIZONS = (20, 40, 60)

ID_PRICE = {
    "date", "symbol", "insCode",
    "open", "high", "low", "close",
    "raw_open", "raw_high", "raw_low", "raw_close", "raw_volume",
}
TARGETS = {f"target_{h}" for h in HORIZONS}
FLAGS = {f"target_valid_{h}" for h in HORIZONS}

def log(s):
    print(s, flush=True)

def bool_values(s):
    if pd.api.types.is_bool_dtype(s):
        return s.fillna(False).to_numpy(dtype=bool)
    return s.astype(str).str.strip().str.lower().isin(
        {"1", "true", "t", "yes", "y"}
    ).to_numpy(dtype=bool)

def validate(df):
    required = ID_PRICE | TARGETS | FLAGS
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing columns: {missing}")

    features = sorted(set(df.columns) - required)
    if len(features) != 89:
        raise ValueError(f"Expected 89 features; found {len(features)}")

    if df[["insCode", "date"]].isna().any().any():
        raise ValueError("Missing insCode/date")

    duplicates = int(df.duplicated(["insCode", "date"]).sum())
    if duplicates:
        raise ValueError(f"Duplicate insCode-date rows: {duplicates}")

    bad = []
    for c in features:
        if not pd.api.types.is_numeric_dtype(df[c]):
            bad.append(c)
        elif np.isinf(df[c].to_numpy(dtype=np.float64)).any():
            bad.append(c)
    if bad:
        raise ValueError(f"Invalid features: {bad}")

    df["insCode"] = df["insCode"].astype(str)
    df["date"] = pd.to_numeric(df["date"], errors="raise").astype("int64")
    df.sort_values(["insCode", "date"], kind="mergesort", inplace=True)

    groups = df.groupby("insCode", sort=False, observed=True)
    report = {
        "rows": int(len(df)),
        "symbols": int(df["symbol"].nunique()),
        "insCodes": int(df["insCode"].nunique()),
        "features": len(features),
        "duplicate_insCode_date": duplicates,
        "feature_nan_count": int(df[features].isna().sum().sum()),
        "horizons": {}
    }

    for h in HORIZONS:
        entry = groups["open"].shift(-1)
        future_close = groups["close"].shift(-h)
        calculated = (future_close / entry - 1).replace(
            [np.inf, -np.inf], np.nan
        )

        expected_valid = calculated.notna().to_numpy()
        stored_valid = bool_values(df[f"target_valid_{h}"])
        stored = pd.to_numeric(
            df[f"target_{h}"], errors="coerce"
        ).to_numpy(dtype=np.float64)
        calc = calculated.to_numpy(dtype=np.float64)

        mismatch = int(np.count_nonzero(expected_valid != stored_valid))
        comparable = expected_valid & np.isfinite(stored)
        max_error = (
            float(np.max(np.abs(calc[comparable] - stored[comparable])))
            if comparable.any() else None
        )
        missing_values = int(np.count_nonzero(expected_valid & ~np.isfinite(stored)))
        invalid_values = int(np.count_nonzero(~expected_valid & np.isfinite(stored)))

        passed = (
            mismatch == 0 and missing_values == 0 and
            invalid_values == 0 and
            (max_error is None or max_error <= 1e-5)
        )

        report["horizons"][str(h)] = {
            "expected_valid": int(expected_valid.sum()),
            "stored_valid": int(stored_valid.sum()),
            "flag_mismatches": mismatch,
            "missing_valid_values": missing_values,
            "finite_invalid_values": invalid_values,
            "max_abs_error": max_error,
            "pass": passed
        }

        log(f"[VALIDATE {h}] {'PASS' if passed else 'FAIL'}")
        if not passed:
            raise ValueError(f"Target {h} validation failed")

    report["overall_pass"] = True
    return features, report

def train_one(df, features, h, out, iterations, fraction):
    dates = np.sort(df["date"].unique())
    split = int(len(dates) * (1.0 - fraction))
    if split <= h or split >= len(dates):
        raise ValueError("Insufficient dates")

    test_start = int(dates[split])
    valid = bool_values(df[f"target_valid_{h}"])
    y = pd.to_numeric(
        df[f"target_{h}"], errors="coerce"
    ).to_numpy(dtype=np.float64)
    d = df["date"].to_numpy(dtype=np.int64)

    # Actual target-end date for each instrument.
    target_end = (
        df.groupby("insCode", sort=False, observed=True)["date"]
        .shift(-h)
        .to_numpy(dtype=np.float64)
    )

    target_end_before_test = (
        np.isfinite(target_end) &
        (target_end < test_start)
    )

    train_mask = (
        valid &
        np.isfinite(y) &
        (d < test_start) &
        target_end_before_test
    )

    test_mask = (
        valid &
        np.isfinite(y) &
        (d >= test_start)
    )

    if not np.all(target_end[train_mask] < test_start):
        raise ValueError(
            "PURGE FAILURE: training target overlaps test period"
        )

    leaked = int(np.count_nonzero(
        valid & np.isfinite(y) &
        (d < test_start) &
        np.isfinite(target_end) &
        (target_end >= test_start)
    ))

    log(
        f"[PURGE {h}] removed_cross_boundary={leaked:,} "
        f"train={train_mask.sum():,} test={test_mask.sum():,}"
    )

    if train_mask.sum() < 1000 or test_mask.sum() < 1000:
        raise ValueError("Insufficient train/test rows")

    log(
        f"[TRAIN {h}] train={train_mask.sum():,} "
        f"test={test_mask.sum():,} purge={h} sessions"
    )

    X_train = df.loc[train_mask, features].to_numpy(dtype=np.float32)
    X_test = df.loc[test_mask, features].to_numpy(dtype=np.float32)
    y_train = y[train_mask]
    y_test = y[test_mask]

    model = HistGradientBoostingRegressor(
        learning_rate=0.06,
        max_iter=iterations,
        max_leaf_nodes=15,
        max_bins=63,
        min_samples_leaf=100,
        l2_regularization=2.0,
        early_stopping=False,
        random_state=42
    )

    started = time.time()
    model.fit(X_train, y_train)
    elapsed = time.time() - started
    pred = model.predict(X_test)

    # Train-only baselines; test labels are not used for fitting.
    train_mean = float(np.mean(y_train))
    baseline_mean = np.full(y_test.shape, train_mean, dtype=np.float64)

    train_signs = np.sign(y_train).astype(np.int8)
    sign_values, sign_counts = np.unique(
        train_signs, return_counts=True
    )
    majority_direction = int(sign_values[np.argmax(sign_counts)])

    baseline_direction = np.full(
        y_test.shape, majority_direction, dtype=np.int8
    )

    model_directional_accuracy = float(
        np.mean(np.sign(pred) == np.sign(y_test))
    )
    majority_directional_accuracy = float(
        np.mean(baseline_direction == np.sign(y_test))
    )

    prediction_frame = df.loc[
        test_mask, ["date", "symbol", "insCode"]
    ].reset_index(drop=True).copy()

    prediction_frame["actual_return"] = y_test
    prediction_frame["predicted_return"] = pred
    prediction_frame["baseline_mean_return"] = baseline_mean
    prediction_frame["baseline_majority_direction"] = baseline_direction

    prediction_path = out / f"predictions_{h}d_test.csv.gz"
    prediction_frame.to_csv(
        prediction_path,
        index=False,
        compression="gzip"
    )

    metrics = {
        "horizon_sessions": h,
        "train_rows": int(train_mask.sum()),
        "test_rows": int(test_mask.sum()),
        "train_date_exclusive": test_start,
        "test_date_start": test_start,
        "test_date_end": int(d[test_mask].max()),
        "purge_method": "per_insCode_actual_target_end",
        "removed_cross_boundary_rows": leaked,
        "fit_seconds": round(elapsed, 2),
        "mae": float(mean_absolute_error(y_test, pred)),
        "rmse": float(math.sqrt(mean_squared_error(y_test, pred))),
        "r2": float(r2_score(y_test, pred)),
        "directional_accuracy": model_directional_accuracy,

        "baseline_mean_return": train_mean,
        "baseline_mean_mae": float(
            mean_absolute_error(y_test, baseline_mean)
        ),
        "baseline_mean_rmse": float(
            math.sqrt(mean_squared_error(y_test, baseline_mean))
        ),
        "baseline_mean_r2": float(
            r2_score(y_test, baseline_mean)
        ),

        "baseline_majority_direction": majority_direction,
        "baseline_majority_directional_accuracy":
            majority_directional_accuracy,

        "directional_accuracy_delta_vs_majority":
            model_directional_accuracy - majority_directional_accuracy,

        "predictions_file": prediction_path.name,
        "target_unit": "gross return fraction; transaction costs excluded"
    }

    joblib.dump({
        "model": model,
        "feature_columns": features,
        "horizon_sessions": h,
        "target_definition":
            "adjusted_close[t+h] / adjusted_open[t+1] - 1"
    }, out / f"model_{h}d.joblib", compress=3)

    log(
        f"[DONE {h}] MAE={metrics['mae']:.6f} "
        f"RMSE={metrics['rmse']:.6f} "
        f"R2={metrics['r2']:.6f}"
    )

    del (
        X_train, X_test, y_train, y_test, pred, model,
        baseline_mean, baseline_direction, prediction_frame
    )
    gc.collect()
    return metrics

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dataset", required=True)
    p.add_argument("--out", default="training_506_output")
    p.add_argument("--max-iter", type=int, default=80)
    p.add_argument("--test-fraction", type=float, default=0.20)
    a = p.parse_args()

    source = Path(a.dataset)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)

    if not source.is_file() or source.stat().st_size < 100_000_000:
        raise FileNotFoundError("Dataset missing or unexpectedly small")

    log(f"[LOAD] {source} ({source.stat().st_size:,} bytes)")
    df = pd.read_pickle(source)
    log(f"[LOAD] shape={df.shape}")

    features, validation = validate(df)
    (out / "target_validation.json").write_text(
        json.dumps(validation, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )

    results = []
    for h in HORIZONS:
        results.append(
            train_one(df, features, h, out, a.max_iter, a.test_fraction)
        )
        (out / "metrics.json").write_text(
            json.dumps({
                "dataset": source.name,
                "rows": len(df),
                "features": features,
                "split": "chronological 80/20; horizon-sized purge",
                "models": results
            }, ensure_ascii=False, indent=2),
            encoding="utf-8"
        )

    (out / "training_complete.json").write_text(
        json.dumps({
            "status": "complete",
            "trained_horizons": list(HORIZONS)
        }, indent=2),
        encoding="utf-8"
    )
    log("[SUCCESS] All three models trained.")

if __name__ == "__main__":
    main()
