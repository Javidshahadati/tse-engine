import os
import sys
import json
import glob
import gzip
import math
import sqlite3
import hashlib
import argparse
from datetime import datetime

import ijson

def number(x):
    try:
        if x is None:
            return None
        v = float(x)
        if not math.isfinite(v):
            return None
        return v
    except (ValueError, TypeError):
        return None

def ema(values, period):
    alpha = 2.0 / (period + 1.0)
    out = []
    current = None
    for value in values:
        if value is None:
            out.append(None)
        elif current is None:
            current = value
            out.append(current)
        else:
            current = alpha * value + (1.0-alpha) * current
            out.append(current)
    return out

def rsi14(values):
    result = [None] * len(values)
    gains = []
    losses = []

    for i in range(1, len(values)):
        a, b = values[i-1], values[i]
        if a is None or b is None:
            gains.append(None)
            losses.append(None)
        else:
            change = b - a
            gains.append(max(change, 0.0))
            losses.append(max(-change, 0.0))

        if i >= 14:
            window_g = gains[-14:]
            window_l = losses[-14:]
            if all(x is not None for x in window_g + window_l):
                avg_g = sum(window_g) / 14.0
                avg_l = sum(window_l) / 14.0
                if avg_l == 0:
                    result[i] = 100.0 if avg_g > 0 else 50.0
                else:
                    result[i] = 100.0 - 100.0 / (
                        1.0 + avg_g / avg_l
                    )
    return result

def rolling_mean(values, period):
    result = [None] * len(values)
    for i in range(period - 1, len(values)):
        w = values[i-period+1:i+1]
        if all(x is not None for x in w):
            result[i] = sum(w) / period
    return result

def rolling_vol(values, period):
    result = [None] * len(values)
    returns = [None]
    for i in range(1, len(values)):
        a, b = values[i-1], values[i]
        if a is not None and b is not None and a != 0:
            returns.append((b/a)-1.0)
        else:
            returns.append(None)

    for i in range(period, len(values)):
        w = returns[i-period+1:i+1]
        if all(x is not None for x in w):
            avg = sum(w) / period
            var = sum((x-avg)**2 for x in w) / period
            result[i] = math.sqrt(var)
    return result

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)

    files = sorted(glob.glob(
        os.path.join(args.input_dir, "ohlc_part_*.json.gz")
    ))
    if len(files) != 6:
        raise RuntimeError(
            f"Expected 6 OHLC chunks; found {len(files)}"
        )

    db_path = os.path.join(
        args.output_dir, "tse_dataset_v2.sqlite"
    )
    if os.path.exists(db_path):
        os.remove(db_path)

    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA temp_store=FILE")

    con.executescript("""
    CREATE TABLE dataset (
        symbol TEXT NOT NULL,
        date TEXT NOT NULL,
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume REAL,
        sma5 REAL,
        sma20 REAL,
        ema12 REAL,
        ema26 REAL,
        macd REAL,
        rsi14 REAL,
        volatility20 REAL,
        target_20 REAL,
        target_40 REAL,
        target_60 REAL,
        PRIMARY KEY(symbol,date)
    );

    CREATE TABLE symbol_stats (
        symbol TEXT PRIMARY KEY,
        source_rows INTEGER NOT NULL,
        valid_close_rows INTEGER NOT NULL,
        labeled_20 INTEGER NOT NULL,
        labeled_40 INTEGER NOT NULL,
        labeled_60 INTEGER NOT NULL
    );

    CREATE TABLE metadata (
        key TEXT PRIMARY KEY,
        value TEXT
    );
    """)

    total_rows = 0
    symbols = set()
    invalid_rows = 0
    chunk_report = []

    for file_index, path in enumerate(files, 1):
        print("READING:", os.path.basename(path), flush=True)
        chunk_rows = 0

        with gzip.open(path, "rb") as f:
            # One symbol is processed at a time; no full-market
            # JSON object is loaded into memory.
            for symbol, obj in ijson.kvitems(f, ""):
                if not isinstance(obj, dict):
                    raise RuntimeError(
                        f"Unexpected symbol object: {symbol}"
                    )

                records = obj.get("r")
                if not isinstance(records, list):
                    raise RuntimeError(
                        f"Missing records array: {symbol}"
                    )

                rows = []
                seen_dates = set()

                for rec in records:
                    if not isinstance(rec, dict):
                        invalid_rows += 1
                        continue

                    d = rec.get("d")
                    if d is None:
                        invalid_rows += 1
                        continue

                    date = str(d)
                    if date in seen_dates:
                        raise RuntimeError(
                            f"Duplicate date: {symbol} {date}"
                        )
                    seen_dates.add(date)

                    rows.append((
                        date,
                        number(rec.get("o")),
                        number(rec.get("h")),
                        number(rec.get("l")),
                        number(rec.get("c")),
                        number(rec.get("v"))
                    ))

                rows.sort(key=lambda x: x[0])

                closes = [r[4] for r in rows]

                sma5 = rolling_mean(closes, 5)
                sma20 = rolling_mean(closes, 20)
                ema12 = ema(closes, 12)
                ema26 = ema(closes, 26)
                rsi = rsi14(closes)
                vol20 = rolling_vol(closes, 20)

                macd = [
                    (a-b) if a is not None and b is not None
                    else None
                    for a, b in zip(ema12, ema26)
                ]

                output = []
                labeled20 = labeled40 = labeled60 = 0
                valid_closes = 0

                for i, row in enumerate(rows):
                    date, op, hi, lo, close, volume = row

                    if close is not None:
                        valid_closes += 1

                    def target(h):
                        j = i + h
                        if (
                            j < len(closes)
                            and close is not None
                            and closes[j] is not None
                            and close != 0
                        ):
                            return (closes[j] / close) - 1.0
                        return None

                    t20 = target(20)
                    t40 = target(40)
                    t60 = target(60)

                    labeled20 += t20 is not None
                    labeled40 += t40 is not None
                    labeled60 += t60 is not None

                    output.append((
                        symbol, date, op, hi, lo, close, volume,
                        sma5[i], sma20[i], ema12[i], ema26[i],
                        macd[i], rsi[i], vol20[i],
                        t20, t40, t60
                    ))

                con.executemany("""
                INSERT INTO dataset VALUES (
                    ?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?
                )
                """, output)

                con.execute("""
                INSERT INTO symbol_stats VALUES (?,?,?,?,?,?)
                """, (
                    symbol, len(rows), valid_closes,
                    labeled20, labeled40, labeled60
                ))

                symbols.add(symbol)
                total_rows += len(rows)
                chunk_rows += len(rows)

                if len(symbols) % 25 == 0:
                    con.commit()
                    print(
                        "PROGRESS symbols=", len(symbols),
                        "rows=", total_rows,
                        flush=True
                    )

        con.commit()
        chunk_report.append({
            "file": os.path.basename(path),
            "rows": chunk_rows
        })

    if len(symbols) != 604:
        raise RuntimeError(
            f"Expected 604 source symbols; got {len(symbols)}"
        )

    integrity = con.execute(
        "PRAGMA integrity_check"
    ).fetchone()[0]

    if integrity != "ok":
        raise RuntimeError(
            "SQLite integrity check failed: " + str(integrity)
        )

    stats = con.execute("""
        SELECT
          COUNT(*),
          SUM(valid_close_rows),
          SUM(labeled_20),
          SUM(labeled_40),
          SUM(labeled_60)
        FROM symbol_stats
    """).fetchone()

    metadata = {
        "dataset_version": "2.0",
        "created_utc": datetime.utcnow().isoformat() + "Z",
        "source": "GitHub Release dataset-ohlc-20261123",
        "source_chunks": json.dumps(chunk_report),
        "symbols": len(symbols),
        "source_rows": total_rows,
        "invalid_records_without_date": invalid_rows,
        "price_unit": "rial",
        "corporate_action_adjustment": "NOT_APPLIED",
        "target_definition": (
            "future close return by trading-record offset "
            "20/40/60; raw unadjusted close"
        ),
        "feature_definition": (
            "SMA5, SMA20, EMA12, EMA26, MACD, RSI14, "
            "rolling volatility20"
        ),
        "sqlite_integrity": integrity
    }

    con.executemany(
        "INSERT INTO metadata VALUES (?,?)",
        [(k, str(v)) for k, v in metadata.items()]
    )

    con.commit()
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()

    report = {
        "status": "COMPLETED",
        "symbols": stats[0],
        "source_rows": total_rows,
        "valid_close_rows": stats[1],
        "labeled_20": stats[2],
        "labeled_40": stats[3],
        "labeled_60": stats[4],
        "invalid_records_without_date": invalid_rows,
        "sqlite_integrity": integrity,
        "price_unit": "rial",
        "corporate_actions": "NOT_ADJUSTED",
        "chunks": chunk_report
    }

    report_path = os.path.join(
        args.output_dir, "dataset_v2_report.json"
    )
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    digest = hashlib.sha256()
    with open(db_path, "rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            digest.update(block)

    with open(
        os.path.join(args.output_dir, "SHA256.txt"),
        "w"
    ) as f:
        f.write(digest.hexdigest() + "  tse_dataset_v2.sqlite\n")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("BUILD_COMPLETE")

if __name__ == "__main__":
    main()
