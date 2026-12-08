
import os
import glob
import gzip
import json
import math
import sqlite3
import argparse
from datetime import datetime

import ijson

TOL = 1e-8


def number(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def same(a, b):
    if a is None or b is None:
        return a is None and b is None
    return abs(a-b) <= TOL * max(1.0, abs(a), abs(b))


def rolling_mean(values, period):
    out = [None] * len(values)
    for i in range(period-1, len(values)):
        w = values[i-period+1:i+1]
        if all(x is not None for x in w):
            out[i] = sum(w)/period
    return out


def ema(values, period):
    alpha = 2.0/(period+1.0)
    out = []
    current = None
    for x in values:
        if x is None:
            out.append(None)
        elif current is None:
            current = x
            out.append(current)
        else:
            current = alpha*x + (1-alpha)*current
            out.append(current)
    return out


def rsi14(values):
    out = [None]*len(values)
    gains, losses = [], []

    for i in range(1, len(values)):
        a, b = values[i-1], values[i]

        if a is None or b is None:
            gains.append(None)
            losses.append(None)
        else:
            change = b-a
            gains.append(max(change, 0.0))
            losses.append(max(-change, 0.0))

        if i >= 14:
            wg, wl = gains[-14:], losses[-14:]
            if all(x is not None for x in wg+wl):
                ag = sum(wg)/14
                al = sum(wl)/14
                if al == 0:
                    out[i] = 100.0 if ag > 0 else 50.0
                else:
                    out[i] = 100-100/(1+ag/al)
    return out


def volatility20(values):
    out = [None]*len(values)
    returns = [None]

    for i in range(1, len(values)):
        a, b = values[i-1], values[i]
        if a is not None and b is not None and a != 0:
            returns.append(b/a-1)
        else:
            returns.append(None)

    for i in range(20, len(values)):
        w = returns[i-19:i+1]
        if all(x is not None for x in w):
            avg = sum(w)/20
            var = sum((x-avg)**2 for x in w)/20
            out[i] = math.sqrt(var)
    return out


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--input-dir", required=True)
    p.add_argument("--db", required=True)
    p.add_argument("--output", required=True)
    args = p.parse_args()

    files = sorted(glob.glob(
        os.path.join(args.input_dir, "ohlc_part_*.json.gz")
    ))
    if len(files) != 6:
        raise RuntimeError("Expected 6 source chunks; got "+str(len(files)))

    con = sqlite3.connect(
        "file:" + os.path.abspath(args.db) + "?mode=ro",
        uri=True
    )

    report = {
        "started_utc": datetime.utcnow().isoformat()+"Z",
        "source_chunks": len(files),
        "symbols_checked": 0,
        "source_rows": 0,
        "database_rows_compared": 0,
        "ohlcv_comparisons": 0,
        "feature_comparisons": 0,
        "target_comparisons": 0,
        "mismatches": {},
        "invalid_dates": 0,
        "invalid_ohlc": 0,
        "suspicious_price_jumps": 0,
        "corporate_actions": "NOT_ADJUSTED"
    }

    def bad(name):
        report["mismatches"][name] = (
            report["mismatches"].get(name, 0)+1
        )

    for path in files:
        print("AUDITING", os.path.basename(path), flush=True)

        with gzip.open(path, "rb") as f:
            for symbol, obj in ijson.kvitems(f, ""):
                source = []
                seen = set()

                for rec in obj.get("r", []):
                    d = str(rec.get("d") or "")
                    if len(d) != 8 or not d.isdigit():
                        report["invalid_dates"] += 1
                        continue
                    if d in seen:
                        raise RuntimeError(
                            "Duplicate source date: "+symbol+" "+d
                        )
                    seen.add(d)

                    source.append((
                        d,
                        number(rec.get("o")),
                        number(rec.get("h")),
                        number(rec.get("l")),
                        number(rec.get("c")),
                        number(rec.get("v"))
                    ))

                source.sort(key=lambda x: x[0])
                n = len(source)
                closes = [r[4] for r in source]

                sma5 = rolling_mean(closes, 5)
                sma20 = rolling_mean(closes, 20)
                ema12 = ema(closes, 12)
                ema26 = ema(closes, 26)
                macd = [
                    a-b if a is not None and b is not None else None
                    for a, b in zip(ema12, ema26)
                ]
                rsi = rsi14(closes)
                vol = volatility20(closes)

                db_rows = con.execute("""
                    SELECT date, open, high, low, close, volume,
                           sma5, sma20, ema12, ema26, macd,
                           rsi14, volatility20,
                           target_20, target_40, target_60
                    FROM dataset
                    WHERE symbol=?
                    ORDER BY date
                """, (symbol,)).fetchall()

                report["symbols_checked"] += 1
                report["source_rows"] += n
                report["database_rows_compared"] += len(db_rows)

                if len(db_rows) != n:
                    bad("row_count")

                db_map = {r[0]: r[1:] for r in db_rows}

                for i, row in enumerate(source):
                    date, op, hi, lo, cl, volume = row
                    db = db_map.get(date)

                    if db is None:
                        bad("missing_database_date")
                        continue

                    # DB indexes:
                    # 0 open, 1 high, 2 low, 3 close, 4 volume
                    expected_ohlcv = [op, hi, lo, cl, volume]
                    for j, expected in enumerate(expected_ohlcv):
                        if not same(expected, db[j]):
                            bad("ohlcv")
                        report["ohlcv_comparisons"] += 1

                    if hi is not None and lo is not None and hi < lo:
                        report["invalid_ohlc"] += 1
                    if cl is not None and cl <= 0:
                        report["invalid_ohlc"] += 1

                    if i > 0:
                        prev = closes[i-1]
                        if prev and cl and prev > 0:
                            if abs(cl/prev-1) >= 0.30:
                                report["suspicious_price_jumps"] += 1

                    expected_features = [
                        sma5[i], sma20[i], ema12[i], ema26[i],
                        macd[i], rsi[i], vol[i]
                    ]

                    # DB indexes 5..11 are the seven features.
                    for j, expected in enumerate(expected_features):
                        if not same(expected, db[5+j]):
                            bad("feature_"+str(j))
                        report["feature_comparisons"] += 1

                    expected_targets = []
                    for h in (20, 40, 60):
                        future = i+h
                        value = None
                        if (
                            future < n and cl is not None
                            and closes[future] is not None and cl != 0
                        ):
                            value = closes[future]/cl-1
                        expected_targets.append(value)

                    # DB indexes 12, 13, 14 are targets.
                    for j, expected in enumerate(expected_targets):
                        if not same(expected, db[12+j]):
                            bad("target_"+str((j+1)*20))
                        report["target_comparisons"] += 1

                if report["symbols_checked"] % 25 == 0:
                    print(
                        "PROGRESS", report["symbols_checked"],
                        "symbols", flush=True
                    )

    integrity = con.execute("PRAGMA integrity_check").fetchone()[0]
    duplicates = con.execute("""
        SELECT COUNT(*) FROM (
            SELECT symbol,date FROM dataset
            GROUP BY symbol,date HAVING COUNT(*)>1
        )
    """).fetchone()[0]

    total = con.execute("SELECT COUNT(*) FROM dataset").fetchone()[0]
    symbols = con.execute(
        "SELECT COUNT(DISTINCT symbol) FROM dataset"
    ).fetchone()[0]

    con.close()

    report["sqlite_integrity"] = integrity
    report["duplicate_groups"] = duplicates
    report["database_total_rows"] = total
    report["database_symbols"] = symbols

    report["structural_pass"] = (
        integrity == "ok"
        and duplicates == 0
        and symbols == 604
        and total == 1842402
        and report["symbols_checked"] == 604
        and report["source_rows"] == 1842402
        and report["database_rows_compared"] == 1842402
        and report["invalid_dates"] == 0
        and report["invalid_ohlc"] == 0
    )

    report["mathematical_pass"] = (
        report["structural_pass"] and not report["mismatches"]
    )

    report["limitations"] = [
        "Corporate actions are not adjusted.",
        "Official dividend and capital-increase events were not checked.",
        "Price jumps are warnings, not proof of corporate actions.",
        "A passing audit does not prove trading profitability."
    ]

    report["final_status"] = (
        "PASS" if report["mathematical_pass"] else "FAIL"
    )
    report["finished_utc"] = datetime.utcnow().isoformat()+"Z"

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("FINAL STATUS:", report["final_status"], flush=True)

    if report["final_status"] != "PASS":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
