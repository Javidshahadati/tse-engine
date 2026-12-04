#!/usr/bin/env python3
# Rebuild a transparent, point-in-time 552-symbol TSE feature dataset.
# Source universe: all_symbols.csv (586 rows; proposed_exclude=False => exactly 552).
# Source prices: TSETMC instrument search + members chart API (raw a=0 and adjusted a=1).
# Never modifies input files. Writes only under --out.
#
# Install: pip install pandas numpy requests
# Run: python build_552_causal_dataset.py --universe all_symbols.csv --out tse_552_rebuild
# Resume: rerun the same command; per-symbol cache is retained.

import argparse, csv, gzip, json, math, os, random, re, sys, time
from pathlib import Path
from urllib.parse import quote
from datetime import datetime, timezone

import numpy as np
import pandas as pd
import requests

BASE = "https://cdn.tsetmc.com/api"
CHART = "https://members.tsetmc.com/tsev2/chart/data/Financial.aspx"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.tsetmc.com/"
}
SESSION = requests.Session()
SESSION.headers.update(HEADERS)
REQUEST_DELAY = 0.45

def norm_symbol(x):
    s = str(x or "").strip().replace("\u200c", "").replace("\u200f", "")
    return s.replace("ي", "ی").replace("ك", "ک")

def request_json(url, tries=5):
    err = None
    for i in range(tries):
        try:
            r = SESSION.get(url, timeout=(15, 60))
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(30, 2 ** i + random.random()))
                continue
            r.raise_for_status()
            payload = r.json()
            time.sleep(REQUEST_DELAY)
            return payload
        except Exception as e:
            err = repr(e)
            if i < tries - 1:
                time.sleep(min(20, 2 ** i + random.random()))
    raise RuntimeError(f"request_json failed: {url} :: {err}")

def request_text(url, tries=5):
    err = None
    for i in range(tries):
        try:
            r = SESSION.get(url, timeout=(15, 90))
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(min(30, 2 ** i + random.random()))
                continue
            r.raise_for_status()
            body = r.text
            time.sleep(REQUEST_DELAY)
            return body
        except Exception as e:
            err = repr(e)
            if i < tries - 1:
                time.sleep(min(20, 2 ** i + random.random()))
    raise RuntimeError(f"request_text failed: {url} :: {err}")

def resolve_symbol(symbol):
    url = f"{BASE}/Instrument/GetInstrumentSearch/{quote(symbol, safe='')}"
    obj = request_json(url)
    rows = obj.get("instrumentSearch") or []
    exact = [r for r in rows if norm_symbol(r.get("lVal18AFC")) == norm_symbol(symbol) and r.get("insCode")]
    if len(exact) == 1:
        return exact[0], exact
    # Fail closed on ambiguous exact ticker matches; never silently choose one.
    return None, exact or rows

def parse_chart(text):
    # TSETMC chart format: date,pmax,pmin,pf,pl,tvol,pc ; rows separated by semicolons.
    out, bad = [], []
    for line_no, part in enumerate(text.replace("\r", "").split(";"), 1):
        part = part.strip()
        if not part:
            continue
        vals = [x.strip() for x in part.split(",")]
        if len(vals) < 7:
            bad.append({"line": line_no, "raw": part[:200], "reason": "field_count"})
            continue
        try:
            d = int(float(vals[0]))
            if d < 19000101 or d > 21001231:
                raise ValueError("date_range")
            nums = [float(x) if x not in ("", "null", "None") else np.nan for x in vals[1:7]]
            # API order: date, high, low, open, last, volume, official close
            hi, lo, op, last, vol, close = nums
            out.append({"date": d, "open": op, "high": hi, "low": lo,
                        "last": last, "volume": vol, "close": close})
        except Exception as e:
            bad.append({"line": line_no, "raw": part[:200], "reason": str(e)})
    df = pd.DataFrame(out)
    if not df.empty:
        df = df.sort_values("date", kind="mergesort").reset_index(drop=True)
    return df, bad

def fetch_chart(inscode, adjusted):
    a = 1 if adjusted else 0
    url = f"{CHART}?i={inscode}&t=ph&a={a}"
    text = request_text(url)
    df, bad = parse_chart(text)
    if df.empty:
        raise RuntimeError(f"empty chart history (adjusted={a})")
    return df, bad

def fetch_events(inscode):
    result = {}
    for key, path in (
        ("price_adjust", f"{BASE}/ClosingPrice/GetPriceAdjustList/{inscode}"),
        ("share_change", f"{BASE}/Instrument/GetInstrumentShareChange/{inscode}")
    ):
        try:
            result[key] = request_json(path)
        except Exception as e:
            result[key] = {"_fetch_error": repr(e)}
    return result

def safe_name(s):
    return re.sub(r"[^0-9A-Za-z_\-\u0600-\u06FF]", "_", str(s))[:80]

def save_json_gz(path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    tmp.replace(path)

def load_universe(path):
    u = pd.read_csv(path)
    required = {"symbol", "proposed_exclude"}
    if not required.issubset(u.columns):
        raise ValueError(f"Universe file must contain columns {sorted(required)}")
    if len(u) != 586:
        raise ValueError(f"Expected original 586-row universe; got {len(u)}")
    flag = u["proposed_exclude"].astype(str).str.strip().str.lower().isin(["true", "1", "yes"])
    keep = u.loc[~flag, ["symbol"]].copy()
    keep["symbol"] = keep["symbol"].map(norm_symbol)
    keep = keep.drop_duplicates("symbol")
    if len(keep) != 552:
        raise ValueError(f"Expected exactly 552 retained symbols; got {len(keep)}")
    return keep.reset_index(drop=True)

def download_all(universe, out, delay):
    rawdir = out / "raw_cache"
    rawdir.mkdir(parents=True, exist_ok=True)
    map_path = out / "symbol_map.csv"
    map_rows = []
    unresolved = []
    if map_path.exists():
        try:
            old = pd.read_csv(map_path, dtype=str).fillna("")
            map_rows = old.to_dict("records")
        except Exception:
            map_rows = []
    mapped = {norm_symbol(x.get("symbol")): x for x in map_rows}

    # Resolve each ticker exactly; persist every mapping before downloading history.
    for i, row in universe.iterrows():
        sym = row["symbol"]
        if sym in mapped and mapped[sym].get("insCode"):
            continue
        try:
            chosen, candidates = resolve_symbol(sym)
            if chosen:
                rec = {"symbol": sym, "insCode": str(chosen["insCode"]),
                       "matched_symbol": str(chosen.get("lVal18AFC", "")),
                       "instrument_name": str(chosen.get("lVal30", "")),
                       "flow": str(chosen.get("flow", "")),
                       "cIsin": str(chosen.get("cIsin", "") or "")}
                mapped[sym] = rec
                print(f"[MAP {i+1}/552] {sym} -> {rec['insCode']}")
            else:
                unresolved.append({"symbol": sym, "candidate_count": len(candidates),
                                   "candidates": json.dumps(candidates, ensure_ascii=False)})
                print(f"[AMBIGUOUS/NOT FOUND] {sym} candidates={len(candidates)}")
        except Exception as e:
            unresolved.append({"symbol": sym, "candidate_count": 0, "candidates": repr(e)})
            print(f"[MAP FAIL] {sym}: {e}")
        pd.DataFrame(list(mapped.values())).to_csv(map_path, index=False, encoding="utf-8-sig")
        time.sleep(delay)

    if unresolved:
        pd.DataFrame(unresolved).to_csv(out / "unresolved_symbols.csv", index=False, encoding="utf-8-sig")

    for i, row in universe.iterrows():
        sym = row["symbol"]
        rec = mapped.get(sym)
        if not rec or not rec.get("insCode"):
            continue
        ins = rec["insCode"]
        dest = rawdir / f"{ins}.json.gz"
        if dest.exists():
            continue
        try:
            raw, raw_bad = fetch_chart(ins, adjusted=False)
            adj, adj_bad = fetch_chart(ins, adjusted=True)
            events = fetch_events(ins)
            # Preserve both source series and unparsed corporate-action payloads.
            payload = {
                "symbol": sym, "insCode": ins, "instrument": rec,
                "source": "TSETMC members Financial.aspx",
                "raw_adjustment_flag": 0, "adjusted_adjustment_flag": 1,
                "raw_chart_bad_lines": raw_bad, "adjusted_chart_bad_lines": adj_bad,
                "raw": raw.to_dict("records"), "adjusted": adj.to_dict("records"),
                "corporate_actions": events,
                "fetched_at_utc": datetime.now(timezone.utc).isoformat()
            }
            save_json_gz(dest, payload)
            print(f"[DATA {i+1}/552] {sym} raw={len(raw)} adjusted={len(adj)}")
        except Exception as e:
            with open(out / "download_failures.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"symbol": sym, "insCode": ins, "error": repr(e)}, ensure_ascii=False) + "\n")
            print(f"[DATA FAIL] {sym}: {e}")
        time.sleep(delay)

    return map_path

def rsi(close, n):
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1/n, adjust=False, min_periods=n).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1/n, adjust=False, min_periods=n).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - 100/(1+rs)

def true_range(h, l, c):
    pc = c.shift(1)
    return pd.concat([(h-l).abs(), (h-pc).abs(), (l-pc).abs()], axis=1).max(axis=1)

FEATURE_NAMES = [
"ret_1","ret_2","ret_5","ret_10","ret_20","ret_40","ret_60",
"close_sma_dev_5","close_sma_dev_10","close_sma_dev_20","close_sma_dev_40","close_sma_dev_60","close_sma_dev_120","close_sma_dev_200",
"ema_spread_5_10","ema_spread_10_20","ema_spread_20_50","ema_spread_50_100",
"volatility_5","volatility_20","volatility_60",
"atr_pct_5","atr_pct_14","atr_pct_20",
"rsi_7","rsi_14","rsi_21",
"macd_line_pct","macd_signal_pct","macd_hist_pct",
"bb_z20","bb_width20","bb_pos20",
"stoch_k14","stoch_d14","adx_14",
"volume_ret_1","volume_ret_5","volume_ret_20",
"volume_sma_ratio_5","volume_sma_ratio_20","volume_sma_ratio_60",
"turnover_proxy_ratio_5","turnover_proxy_ratio_20","turnover_proxy_ratio_60",
"volume_volatility_20","obv_trend_20","mfi_14",
"candle_body_pct","candle_range_pct","upper_wick_pct","lower_wick_pct","close_location",
"gap_pct","avg_range_pct_5","avg_range_pct_20",
"close_to_high_20","close_to_high_60","close_to_high_120",
"close_to_low_20","close_to_low_60","close_to_low_120",
"drawdown_20","drawdown_60","drawdown_120",
"price_efficiency_10","price_efficiency_20",
"log_volume","log_turnover_proxy",
"true_range_pct","chaikin_money_flow_20","volume_price_trend_20",
"return_skew_20","return_kurtosis_20","return_autocorr_20","body_to_range",
"intraday_return","overnight_gap","high_low_ratio",
"turnover_median_ratio_20_60","ret_rank_60",
"excess_ret_1_vs_universe","excess_ret_20_vs_universe",
"market_equal_weight_ret_1","market_equal_weight_ret_20","market_volatility_20",
"market_breadth_positive_1","market_median_volume_growth_20",
"market_cross_sectional_dispersion_20"
]
assert len(FEATURE_NAMES) == 89, len(FEATURE_NAMES)

def build_symbol_frame(payload):
    raw = pd.DataFrame(payload.get("raw", []))
    adj = pd.DataFrame(payload.get("adjusted", []))
    if raw.empty or adj.empty:
        raise ValueError("raw or adjusted history missing")
    for d in (raw, adj):
        d["date"] = pd.to_numeric(d["date"], errors="coerce")
        d.dropna(subset=["date"], inplace=True)
        d["date"] = d["date"].astype("int64")
        d.sort_values("date", inplace=True)
    # Use adjusted prices for return/indicator continuity; raw series remains independently audited.
    # Volume is taken from raw series and joined by date.
    raw = raw.drop_duplicates("date", keep="last")
    adj = adj.drop_duplicates("date", keep="last")
    raw = raw.rename(columns={"open":"raw_open","high":"raw_high","low":"raw_low","close":"raw_close",
                              "last":"raw_last","volume":"raw_volume"})
    d = adj.merge(raw[["date","raw_open","raw_high","raw_low","raw_close","raw_last","raw_volume"]],
                  on="date", how="inner", validate="one_to_one")
    for c in ["open","high","low","close","raw_open","raw_high","raw_low","raw_close","raw_volume"]:
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d = d.sort_values("date").reset_index(drop=True)
    if len(d) < 210:
        raise ValueError(f"only {len(d)} aligned raw/adjusted records (<210)")
    o,h,l,c,v = d["open"],d["high"],d["low"],d["close"],d["raw_volume"]
    ret = c.pct_change()
    f = pd.DataFrame(index=d.index)
    for n in [1,2,5,10,20,40,60]: f[f"ret_{n}"] = c.pct_change(n)
    for n in [5,10,20,40,60,120,200]: f[f"close_sma_dev_{n}"] = c/d.rolling(n).close.mean()-1
    emas = {n:c.ewm(span=n,adjust=False,min_periods=n).mean() for n in [5,10,20,50,100]}
    for a,b in [(5,10),(10,20),(20,50),(50,100)]: f[f"ema_spread_{a}_{b}"] = emas[a]/emas[b]-1
    for n in [5,20,60]: f[f"volatility_{n}"] = ret.rolling(n).std()
    tr = true_range(h,l,c)
    for n in [5,14,20]: f[f"atr_pct_{n}"] = tr.rolling(n).mean()/c
    for n in [7,14,21]: f[f"rsi_{n}"] = rsi(c,n)/100.0
    ema12=c.ewm(span=12,adjust=False,min_periods=12).mean()
    ema26=c.ewm(span=26,adjust=False,min_periods=26).mean()
    macd=ema12-ema26; sig=macd.ewm(span=9,adjust=False,min_periods=9).mean()
    f["macd_line_pct"]=macd/c; f["macd_signal_pct"]=sig/c; f["macd_hist_pct"]=(macd-sig)/c
    mid=c.rolling(20).mean(); sd=c.rolling(20).std()
    upper=mid+2*sd; lower=mid-2*sd
    f["bb_z20"]=(c-mid)/sd.replace(0,np.nan); f["bb_width20"]=(upper-lower)/mid
    f["bb_pos20"]=(c-lower)/(upper-lower).replace(0,np.nan)
    lo14=l.rolling(14).min(); hi14=h.rolling(14).max()
    k=100*(c-lo14)/(hi14-lo14).replace(0,np.nan)
    f["stoch_k14"]=k/100; f["stoch_d14"]=k.rolling(3).mean()/100
    up=h.diff(); dn=-l.diff()
    plus_dm=up.where((up>dn)&(up>0),0.0); minus_dm=dn.where((dn>up)&(dn>0),0.0)
    atr14=tr.ewm(alpha=1/14,adjust=False,min_periods=14).mean()
    pdi=100*plus_dm.ewm(alpha=1/14,adjust=False,min_periods=14).mean()/atr14
    mdi=100*minus_dm.ewm(alpha=1/14,adjust=False,min_periods=14).mean()/atr14
    dx=100*(pdi-mdi).abs()/(pdi+mdi).replace(0,np.nan)
    f["adx_14"]=dx.ewm(alpha=1/14,adjust=False,min_periods=14).mean()/100
    for n in [1,5,20]: f[f"volume_ret_{n}"]=v.pct_change(n)
    for n in [5,20,60]: f[f"volume_sma_ratio_{n}"]=v/v.rolling(n).mean()
    turnover=v*c
    for n in [5,20,60]: f[f"turnover_proxy_ratio_{n}"]=turnover/turnover.rolling(n).mean()
    f["volume_volatility_20"]=v.pct_change().rolling(20).std()
    obv=(np.sign(ret.fillna(0))*v.fillna(0)).cumsum()
    f["obv_trend_20"]=obv.pct_change(20)
    # Money Flow Index using adjusted typical price and raw volume.
    tp=(h+l+c)/3
    mf=tp*v
    pos=mf.where(tp.diff()>0,0).rolling(14).sum()
    neg=mf.where(tp.diff()<0,0).rolling(14).sum()
    f["mfi_14"]=(100-100/(1+pos/neg.replace(0,np.nan)))/100
    rng=(h-l).replace(0,np.nan)
    body=(c-o)
    f["candle_body_pct"]=body/c
    f["candle_range_pct"]=(h-l)/c
    f["upper_wick_pct"]=(h-pd.concat([o,c],axis=1).max(axis=1))/c
    f["lower_wick_pct"]=(pd.concat([o,c],axis=1).min(axis=1)-l)/c
    f["close_location"]=(c-l)/rng
    f["gap_pct"]=o/c.shift(1)-1
    for n in [5,20]: f[f"avg_range_pct_{n}"]=((h-l)/c).rolling(n).mean()
    for n in [20,60,120]: f[f"close_to_high_{n}"]=c/h.rolling(n).max()-1
    for n in [20,60,120]: f[f"close_to_low_{n}"]=c/l.rolling(n).min()-1
    for n in [20,60,120]: f[f"drawdown_{n}"]=c/c.rolling(n).max()-1
    for n in [10,20]: f[f"price_efficiency_{n}"]=c.diff(n).abs()/c.diff().abs().rolling(n).sum()
    f["log_volume"]=np.log1p(v.clip(lower=0))
    f["log_turnover_proxy"]=np.log1p(turnover.clip(lower=0))
    f["true_range_pct"]=tr/c
    mf_multiplier=((c-l)-(h-c))/(h-l).replace(0,np.nan)
    f["chaikin_money_flow_20"]=(mf_multiplier*v).rolling(20).sum()/v.rolling(20).sum()
    f["volume_price_trend_20"]=(v*ret).rolling(20).sum()/v.rolling(20).sum()
    f["return_skew_20"]=ret.rolling(20).skew()
    f["return_kurtosis_20"]=ret.rolling(20).kurt()
    f["return_autocorr_20"]=ret.rolling(21).corr(ret.shift(1))
    f["body_to_range"]=body/rng
    f["intraday_return"]=c/o-1
    f["overnight_gap"]=o/c.shift(1)-1
    f["high_low_ratio"]=h/l-1
    f["turnover_median_ratio_20_60"]=turnover.rolling(20).median()/turnover.rolling(60).median()
    f["ret_rank_60"]=np.nan  # filled cross-sectionally by date
    f["excess_ret_1_vs_universe"]=np.nan
    f["excess_ret_20_vs_universe"]=np.nan
    for col in ["market_equal_weight_ret_1","market_equal_weight_ret_20","market_volatility_20",
                "market_breadth_positive_1","market_median_volume_growth_20",
                "market_cross_sectional_dispersion_20"]:
        f[col]=np.nan
    f=f.replace([np.inf,-np.inf],np.nan)
    for col in FEATURE_NAMES:
        if col not in f.columns:
            raise AssertionError(f"feature missing: {col}")
    out=d[["date","open","high","low","close","raw_open","raw_high","raw_low","raw_close","raw_volume"]].copy()
    out["symbol"]=payload["symbol"]; out["insCode"]=str(payload["insCode"])
    for col in FEATURE_NAMES: out[col]=f[col].to_numpy()
    # Targets: signal is known after close(t); enter at next session open; exit at close after h records.
    for horizon in (20,40,60):
        entry=o.shift(-1)
        exitp=c.shift(-horizon)
        target=exitp/entry-1
        out[f"target_{horizon}"]=target
        out[f"target_valid_{horizon}"]=target.notna() & np.isfinite(target)
    return out

def make_market_features(panel):
    # Cross-sectional values are computed only from same-date observations (available after that close).
    p=panel.copy()
    p["ret_1_tmp"]=p["ret_1"]
    p["ret_20_tmp"]=p["ret_20"]
    p["ret_60_tmp"]=p["ret_60"]
    p["vol_growth_tmp"]=p["volume_ret_20"]
    agg=p.groupby("date").agg(
        mkt_ret1=("ret_1_tmp","mean"),
        mkt_ret20=("ret_20_tmp","mean"),
        mkt_breadth=("ret_1_tmp",lambda x: float((x>0).mean())),
        mkt_med_volgrowth=("vol_growth_tmp","median"),
        mkt_disp20=("ret_20_tmp","std")
    ).sort_index()
    agg["mkt_vol20"]=agg["mkt_ret1"].rolling(20,min_periods=10).std()
    p=p.merge(agg,left_on="date",right_index=True,how="left",validate="many_to_one")
    p["excess_ret_1_vs_universe"]=p["ret_1"]-p["mkt_ret1"]
    p["excess_ret_20_vs_universe"]=p["ret_20"]-p["mkt_ret20"]
    p["ret_rank_60"]=p.groupby("date")["ret_60"].rank(pct=True)
    mapping={
        "market_equal_weight_ret_1":"mkt_ret1",
        "market_equal_weight_ret_20":"mkt_ret20",
        "market_volatility_20":"mkt_vol20",
        "market_breadth_positive_1":"mkt_breadth",
        "market_median_volume_growth_20":"mkt_med_volgrowth",
        "market_cross_sectional_dispersion_20":"mkt_disp20"
    }
    # Six market/cross-section columns are in the declared feature list; map all.
    for dst,src in mapping.items(): p[dst]=p[src]
    return p.drop(columns=["ret_1_tmp","ret_20_tmp","ret_60_tmp","vol_growth_tmp",
                           "mkt_ret1","mkt_ret20","mkt_breadth","mkt_med_volgrowth","mkt_disp20","mkt_vol20"])

def quality_audit(panel, universe, out):
    checks={}
    checks["symbols_in_output"]=int(panel.symbol.nunique())
    checks["rows"]=int(len(panel))
    checks["duplicate_symbol_date"]=int(panel.duplicated(["symbol","date"]).sum())
    checks["missing_symbol"]=int(panel.symbol.isna().sum())
    checks["missing_date"]=int(panel.date.isna().sum())
    checks["feature_count"]=len(FEATURE_NAMES)
    checks["feature_columns_present"]=all(c in panel.columns for c in FEATURE_NAMES)
    checks["feature_infinite_cells"]=int(np.isinf(panel[FEATURE_NAMES].to_numpy(dtype=np.float64)).sum())
    checks["feature_nan_cells"]=int(panel[FEATURE_NAMES].isna().sum().sum())
    checks["all_null_features"]=[c for c in FEATURE_NAMES if panel[c].isna().all()]
    checks["constant_features"]=[c for c in FEATURE_NAMES if panel[c].nunique(dropna=True)<=1]
    raw_ohlc=panel[["raw_open","raw_high","raw_low","raw_close"]].apply(pd.to_numeric,errors="coerce")
    checks["raw_missing_or_nonfinite_ohlc_cells"]=int((~np.isfinite(raw_ohlc.to_numpy(dtype=float))).sum())
    checks["raw_nonpositive_ohlc_cells"]=int((raw_ohlc<=0).sum().sum())
    checks["raw_high_below_low"]=int((panel.raw_high<panel.raw_low).sum())
    checks["raw_open_outside_high_low"]=int(((panel.raw_open<panel.raw_low)|(panel.raw_open>panel.raw_high)).sum())
    checks["raw_close_outside_high_low"]=int(((panel.raw_close<panel.raw_low)|(panel.raw_close>panel.raw_high)).sum())
    checks["raw_volume_negative"]=int((panel.raw_volume<0).sum())
    checks["raw_volume_zero_rows"]=int((panel.raw_volume==0).sum())
    checks["raw_volume_missing_or_nonfinite"]=int((~np.isfinite(pd.to_numeric(panel.raw_volume,errors="coerce"))).sum())
    checks["universe_symbols"]=int(len(universe))
    checks["missing_symbols"] = sorted(set(universe.symbol)-set(panel.symbol))
    checks["target_valid_counts"]={str(h):int(panel[f"target_valid_{h}"].sum()) for h in (20,40,60)}
    checks["date_min"]=int(panel.date.min()) if len(panel) else None
    checks["date_max"]=int(panel.date.max()) if len(panel) else None
    # Recompute targets independently from the stored adjusted OHLC.
    target_checks={}
    ordered=panel.sort_values(["symbol","date"]).copy()
    for horizon in (20,40,60):
        expected=ordered.groupby("symbol",sort=False)["close"].shift(-horizon) / ordered.groupby("symbol",sort=False)["open"].shift(-1) - 1
        actual=pd.to_numeric(ordered[f"target_{horizon}"],errors="coerce")
        valid=expected.notna() & actual.notna()
        delta=(expected[valid]-actual[valid]).abs()
        target_checks[str(horizon)]={"matched":int(valid.sum()),"max_abs_error":float(delta.max()) if len(delta) else None}
    checks["target_formula_recalculation"]=target_checks
    checks["target_formula_pass"]=all(
        x["matched"]>0 and (x["max_abs_error"] is not None and x["max_abs_error"]<1e-6)
        for x in target_checks.values()
    )
    # Prefix invariance: adding later observations must not change earlier features.
    # This catches centered windows, negative shifts, and future-dependent rolling calculations.
    cross_cols={"ret_rank_60","excess_ret_1_vs_universe","excess_ret_20_vs_universe",
                "market_equal_weight_ret_1","market_equal_weight_ret_20","market_volatility_20",
                "market_breadth_positive_1","market_median_volume_growth_20",
                "market_cross_sectional_dispersion_20"}
    base_cols=[c for c in FEATURE_NAMES if c not in cross_cols]
    dates=sorted(panel.date.unique())
    cutoff=int(dates[max(1,int(len(dates)*0.70))-1]) if len(dates)>1 else int(dates[0])
    prefix_rows=panel[panel.date<=cutoff].copy()
    prefix_rebuilt=make_market_features(prefix_rows)
    merged=panel.loc[panel.date<=cutoff,["symbol","date"]+list(cross_cols)].merge(
        prefix_rebuilt[["symbol","date"]+list(cross_cols)],on=["symbol","date"],suffixes=("_full","_prefix"),validate="one_to_one")
    market_ok=True
    for c in cross_cols:
        a=merged[c+"_full"].to_numpy(dtype=float); b=merged[c+"_prefix"].to_numpy(dtype=float)
        if not np.allclose(a,b,rtol=1e-6,atol=1e-8,equal_nan=True):
            market_ok=False; break
    local_ok=True; local_tested=0
    prefix_counts=panel[panel.date<=cutoff].groupby("symbol").size()
    eligible_samples=prefix_counts[prefix_counts>=210].index.tolist()
    sample_syms=sorted(eligible_samples)[:min(5,len(eligible_samples))]
    for sym in sample_syms:
        # Find the symbol cache from the symbol map, then rebuild the prefix.
        mp=pd.read_csv(out/"symbol_map.csv",dtype=str).fillna("")
        hit=mp[mp.symbol.map(norm_symbol)==norm_symbol(sym)]
        if hit.empty: local_ok=False; continue
        fp=out/"raw_cache"/(str(hit.iloc[0].insCode)+".json.gz")
        if not fp.exists(): local_ok=False; continue
        with gzip.open(fp,"rt",encoding="utf-8") as f: payload=json.load(f)
        payload_prefix=dict(payload)
        payload_prefix["raw"]=[x for x in payload.get("raw",[]) if int(x.get("date",0))<=cutoff]
        payload_prefix["adjusted"]=[x for x in payload.get("adjusted",[]) if int(x.get("date",0))<=cutoff]
        try:
            full_sym=build_symbol_frame(payload)
            pref_sym=build_symbol_frame(payload_prefix)
            cmp=full_sym[full_sym.date<=cutoff][["date"]+base_cols].merge(
                pref_sym[["date"]+base_cols],on="date",suffixes=("_full","_prefix"),validate="one_to_one")
            for c in base_cols:
                a=cmp[c+"_full"].to_numpy(dtype=float); b=cmp[c+"_prefix"].to_numpy(dtype=float)
                if not np.allclose(a,b,rtol=1e-6,atol=1e-8,equal_nan=True):
                    local_ok=False; break
            local_tested+=1
        except Exception:
            local_ok=False
    checks["feature_prefix_invariance"]={"market_cross_sectional_pass":market_ok,
        "symbol_local_pass":local_ok,"sample_symbols_tested":local_tested,"cutoff_date":cutoff}
    checks["feature_prefix_invariance_pass"]=market_ok and local_ok and local_tested>0
    report={"created_utc":datetime.now(timezone.utc).isoformat(),"status":"BUILT_NOT_CERTIFIED",
            "checks":checks,
            "limitations":[
                "Adjusted prices use TSETMC chart API flag a=1; raw a=0 prices are retained separately.",
                "Corporate-action API payloads are archived unparsed for independent reconciliation.",
                "Current 552-symbol universe is a supplied survivor/universe filter; historical delisted-symbol survivorship is not resolved.",
                "Targets are gross returns without fees, slippage, or execution constraints.",
                "A successful build is not proof of no leakage; walk-forward train-only preprocessing and purge/embargo still require a separate validation run."
            ]}
    return report

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--universe",default="all_symbols.csv")
    ap.add_argument("--out",default="tse_552_rebuild")
    ap.add_argument("--delay",type=float,default=0.55)
    ap.add_argument("--download-only",action="store_true")
    args=ap.parse_args()
    global REQUEST_DELAY
    REQUEST_DELAY=max(0.35,min(2.0,float(args.delay)))
    universe=load_universe(args.universe)
    out=Path(args.out).expanduser().resolve(); out.mkdir(parents=True,exist_ok=True)
    print(f"UNIVERSE_OK: {len(universe)} retained from 586; exclusions={586-len(universe)}")
    download_all(universe,out,args.delay)
    if args.download_only:
        print("DOWNLOAD_ONLY_COMPLETE")
        return
    frames=[]; failed=[]; alignments=[]; event_api_failures=[]
    rawdir=out/"raw_cache"
    for _,r in universe.iterrows():
        sym=r.symbol
        # Resolve code from symbol_map.csv
        mp=pd.read_csv(out/"symbol_map.csv",dtype=str).fillna("")
        hit=mp[mp.symbol.map(norm_symbol)==sym]
        if hit.empty:
            failed.append({"symbol":sym,"reason":"unresolved_insCode"}); continue
        ins=hit.iloc[0].insCode
        fp=rawdir/f"{ins}.json.gz"
        if not fp.exists():
            failed.append({"symbol":sym,"reason":"raw_cache_missing"}); continue
        try:
            with gzip.open(fp,"rt",encoding="utf-8") as f: payload=json.load(f)
            raw_dates={int(x["date"]) for x in payload.get("raw",[]) if x.get("date") is not None}
            adj_dates={int(x["date"]) for x in payload.get("adjusted",[]) if x.get("date") is not None}
            alignments.append({"symbol":sym,"raw_dates":len(raw_dates),"adjusted_dates":len(adj_dates),
                "matched_dates":len(raw_dates & adj_dates),"raw_only_dates":len(raw_dates-adj_dates),
                "adjusted_only_dates":len(adj_dates-raw_dates)})
            actions=payload.get("corporate_actions",{})
            if actions.get("price_adjust",{}).get("_fetch_error") or actions.get("share_change",{}).get("_fetch_error"):
                event_api_failures.append({"symbol":sym,"insCode":ins,
                    "price_adjust_error":actions.get("price_adjust",{}).get("_fetch_error",""),
                    "share_change_error":actions.get("share_change",{}).get("_fetch_error","")})
            frames.append(build_symbol_frame(payload))
        except Exception as e:
            failed.append({"symbol":sym,"insCode":ins,"reason":repr(e)})
    if not frames:
        raise RuntimeError("No symbol histories could be converted. Inspect unresolved_symbols.csv and download_failures.jsonl.")
    panel=pd.concat(frames,ignore_index=True)
    panel=make_market_features(panel)
    # Store features as float32, targets as float32; keys remain stable strings/integers.
    for c in FEATURE_NAMES+[f"target_{h}" for h in (20,40,60)]:
        panel[c]=pd.to_numeric(panel[c],errors="coerce").astype("float32")
    panel=panel.sort_values(["symbol","date"]).reset_index(drop=True)
    report=quality_audit(panel,universe,out)
    report["failed_symbols"]=failed
    report["resolved_symbols"]=int(panel.symbol.nunique())
    report["raw_adjusted_alignment"]={
        "symbols_checked":len(alignments),
        "symbols_with_date_mismatch":sum(1 for x in alignments if x["raw_only_dates"] or x["adjusted_only_dates"]),
        "total_raw_only_dates":sum(x["raw_only_dates"] for x in alignments),
        "total_adjusted_only_dates":sum(x["adjusted_only_dates"] for x in alignments)
    }
    report["corporate_action_api_failures"]=event_api_failures
    report["output_rows"]=int(len(panel))
    report["feature_names"]=FEATURE_NAMES
    # Leakage guard: only features computed with trailing/current data; targets are separately named.
    report["feature_target_separation"]=not any(c in FEATURE_NAMES for c in ["target_20","target_40","target_60"])
    core_build_pass = (
        len(failed)==0
        and report["checks"]["symbols_in_output"]==552
        and report["checks"]["duplicate_symbol_date"]==0
        and report["checks"]["feature_infinite_cells"]==0
        and report["checks"]["feature_prefix_invariance_pass"]
        and report["checks"]["target_formula_pass"]
    )
    report["status"]="BUILT_NEEDS_EXTERNAL_QA" if core_build_pass else "PARTIAL_BUILD_NOT_CERTIFIED"
    panel.to_pickle(out/"features_causal_552_v1.pkl", protocol=4)
    (out/"quality_report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    pd.DataFrame(failed).to_csv(out/"build_failures.csv",index=False,encoding="utf-8-sig")
    manifest={
        "dataset":"features_causal_552_v1.pkl","rows":len(panel),"symbols":int(panel.symbol.nunique()),
        "feature_count":len(FEATURE_NAMES),"feature_names":FEATURE_NAMES,
        "targets":["target_20","target_40","target_60"],
        "source":"TSETMC search + members chart API raw/adjusted histories",
        "price_unit":"rial","created_utc":datetime.now(timezone.utc).isoformat(),
        "raw_cache":"raw_cache/","quality_report":"quality_report.json"
    }
    (out/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
    print("BUILD_STATUS:",report["status"])
    print("ROWS:",len(panel),"SYMBOLS:",panel.symbol.nunique(),"FEATURES:",len(FEATURE_NAMES))
    print("DATASET:",out/"features_causal_552_v1.pkl")
    print("REPORT:",out/"quality_report.json")
    print("FAILED_SYMBOLS:",len(failed))

if __name__=="__main__":
    main()
