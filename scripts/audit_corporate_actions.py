
import os, gzip, glob, json, csv, time, math, requests, ijson
from datetime import datetime
from urllib.parse import quote

BASE = "https://cdn.tsetmc.com/api"
S = requests.Session()
S.headers.update({
    "User-Agent": "Mozilla/5.0",
    "Accept": "application/json"
})

def get(path):
    for attempt in range(4):
        try:
            r = S.get(BASE + path, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception:
            if attempt == 3:
                raise
            time.sleep(2 * (attempt + 1))

def get_rows(obj, key):
    x = obj.get(key, []) if isinstance(obj, dict) else []
    return x if isinstance(x, list) else []

def parse_date(x):
    try:
        return datetime.strptime(str(int(x)), "%Y%m%d").date()
    except Exception:
        return None

def number(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except Exception:
        return None

def main():
    os.makedirs("output/corporate_actions", exist_ok=True)

    files = sorted(glob.glob("data/ohlc/ohlc_part_*.json.gz"))
    if len(files) != 6:
        raise RuntimeError(f"Expected 6 chunks, found {len(files)}")

    jumps = []
    symbols = set()

    for path in files:
        print("SCANNING", os.path.basename(path), flush=True)

        with gzip.open(path, "rb") as f:
            for symbol, obj in ijson.kvitems(f, ""):
                records = []

                for rec in obj.get("r", []):
                    d = parse_date(rec.get("d"))
                    c = number(rec.get("c"))

                    if d and c is not None and c > 0:
                        records.append((d, c))

                records.sort()
                symbols.add(symbol)

                for i in range(1, len(records)):
                    pd, pc = records[i-1]
                    d, c = records[i]
                    change = c / pc - 1

                    if abs(change) >= 0.30:
                        jumps.append({
                            "symbol": symbol,
                            "date": d.isoformat(),
                            "date_int": d.strftime("%Y%m%d"),
                            "previous_date": pd.isoformat(),
                            "previous_close": pc,
                            "close": c,
                            "return_pct": round(change * 100, 6)
                        })

    print("JUMPS:", len(jumps), flush=True)

    by_symbol = {}
    for j in jumps:
        by_symbol.setdefault(j["symbol"], []).append(j)

    output = []
    errors = []
    totals = {
        "price_adjust_events": 0,
        "share_change_events": 0
    }

    for ix, (symbol, items) in enumerate(sorted(by_symbol.items()), 1):
        try:
            search = get(
                "/Instrument/GetInstrumentSearch/" + quote(symbol, safe="")
            )

            found = get_rows(search, "instrumentSearch")
            exact = [
                x for x in found
                if str(x.get("lVal18AFC", "")).strip() == symbol
            ]

            candidates = exact or found

            if not candidates:
                raise RuntimeError("No instrument search result")

            ins = str(candidates[0].get("insCode", ""))

            if not ins:
                raise RuntimeError("Missing insCode")

            ambiguous = len(candidates) > 1 and not exact

            time.sleep(0.5)

            price_data = get(
                "/ClosingPrice/GetPriceAdjustList/" + ins
            )

            time.sleep(0.5)

            share_data = get(
                "/Instrument/GetInstrumentShareChange/" + ins
            )

            price_events = get_rows(price_data, "priceAdjust")
            share_events = get_rows(
                share_data, "instrumentShareChange"
            )

            totals["price_adjust_events"] += len(price_events)
            totals["share_change_events"] += len(share_events)

            for j in items:
                jump_date = parse_date(j["date_int"])

                def nearby(events):
                    matches = []

                    for event in events:
                        ed = parse_date(event.get("dEven"))

                        if ed and jump_date:
                            distance = (ed - jump_date).days

                            if abs(distance) <= 10:
                                e = dict(event)
                                e["_event_date"] = ed.isoformat()
                                e["_distance_days"] = distance
                                matches.append(e)

                    return sorted(
                        matches,
                        key=lambda x: abs(x["_distance_days"])
                    )

                pm = nearby(price_events)
                sm = nearby(share_events)

                if pm and sm:
                    status = "PRICE_AND_SHARE_EVENT_NEARBY"
                elif pm:
                    status = "PRICE_ADJUST_EVENT_NEARBY"
                elif sm:
                    status = "SHARE_CHANGE_EVENT_NEARBY"
                else:
                    status = "NO_MATCHING_EVENT_RETURNED"

                j.update({
                    "insCode": ins,
                    "instrument_match_ambiguous": ambiguous,
                    "price_adjust_matches": pm,
                    "share_change_matches": sm,
                    "classification": status
                })

                output.append(j)

        except Exception as e:
            errors.append({
                "symbol": symbol,
                "error": str(e)
            })

            for j in items:
                j.update({
                    "insCode": None,
                    "instrument_match_ambiguous": None,
                    "price_adjust_matches": [],
                    "share_change_matches": [],
                    "classification": "API_OR_SYMBOL_LOOKUP_ERROR"
                })
                output.append(j)

        if ix % 20 == 0:
            print("PROGRESS", ix, "/", len(by_symbol), flush=True)

        time.sleep(0.25)

    output.sort(key=lambda x: (x["symbol"], x["date_int"]))

    fields = [
        "symbol", "date", "previous_date",
        "previous_close", "close", "return_pct",
        "insCode", "instrument_match_ambiguous",
        "classification",
        "price_adjust_matches",
        "share_change_matches"
    ]

    csv_path = (
        "output/corporate_actions/"
        "price_jumps_corporate_action_audit.csv"
    )

    with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()

        for item in output:
            row = dict(item)

            row["price_adjust_matches"] = json.dumps(
                row["price_adjust_matches"], ensure_ascii=False
            )

            row["share_change_matches"] = json.dumps(
                row["share_change_matches"], ensure_ascii=False
            )

            writer.writerow({
                k: row.get(k) for k in fields
            })

    counts = {}

    for item in output:
        key = item["classification"]
        counts[key] = counts.get(key, 0) + 1

    report = {
        "created_utc": datetime.utcnow().isoformat() + "Z",
        "source_chunks": len(files),
        "source_symbols": len(symbols),
        "jump_threshold_pct": 30,
        "jump_count": len(jumps),
        "symbols_with_jumps": len(by_symbol),
        "classified_jump_count": len(output),
        "classification_counts": counts,
        "official_api_event_totals": totals,
        "api_or_lookup_errors": errors,
        "matching_window_calendar_days": 10,
        "limitations": [
            "No returned event does not prove no corporate action.",
            "Nearby events are candidates, not proven causes.",
            "Ambiguous instrument matches require manual review.",
            "No source prices or datasets are modified.",
            "TSETMC API responses may be incomplete."
        ]
    }

    with open(
        "output/corporate_actions/"
        "corporate_action_audit_summary.json",
        "w", encoding="utf-8"
    ) as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    print("FINAL_REPORT_WRITTEN", flush=True)

if __name__ == "__main__":
    main()
